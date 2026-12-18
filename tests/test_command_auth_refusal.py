"""An auth refusal on a command asks for a new key only when Shelly named it.

Review finding after #66: the cover path (``send_command`` → then v1
``/device/relay/roller/control`` or v2 ``/v2/devices/api/set/cover``; since
#79 always v2 ``set/cover``) raised
``ConfigEntryAuthFailed`` on any auth refusal. Raised from an entity service
call that is only an error message — Home Assistant opens the reauth flow for
it during setup or a coordinator update, never here — so the dialog never
appeared, and an unexplained 401 was dressed up as "your key is dead".

Every HTTP command path now goes through one helper and follows the poll's
rule (#50):

* refusal names the key (``confirmed=True``) → the entry's reauth flow is
  started, a plain ``HomeAssistantError`` reaches the user;
* refusal without a reason → ``HomeAssistantError``, no reauth.

The negative controls change exactly one variable: ``confirmed`` at the
coordinator seam, the error name in Shelly's body at the HTTP seam.

The cloud-relay (WebSocket) paths are not covered here: they never see a
``ShellyCloudAuthError``. Their UNAUTHORIZED handling (reauth for the OAuth
token, only once the device answered on the session) is pinned in
``test_cloud_ws.py``.
"""

from __future__ import annotations

import asyncio
import json
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest
from homeassistant import config_entries as ha_config_entries
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntry
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudAuthError,
    ShellyCloudControl,
)
from custom_components.shelly_cloud_diy.const import DOMAIN
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.cover import ShellyCover

FAKE_KEY = "FAKE-AUTH-KEY-not-a-real-credential-cover"  # noqa: S105
DEVICE = "aabbccddeeff"


# ── Fakes ─────────────────────────────────────────────────────────────


class _Api:
    """Every command endpoint the coordinator calls, failing alike."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.calls: list[str] = []

    async def _do(self, name: str) -> dict:
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        return {}

    async def switch_set(self, *_: Any, **__: Any) -> dict:
        return await self._do("switch")

    async def cover_set(self, *_: Any, **__: Any) -> dict:
        return await self._do("cover")

    async def light_set(self, *_: Any, **__: Any) -> dict:
        return await self._do("light")


class _Flows:
    """The slice of ``hass.config_entries.flow`` a reauth start touches."""

    def __init__(self) -> None:
        self.inits: list[dict] = []

    def async_progress_by_handler(self, handler, match_context=None, **_: Any):
        return [
            {"context": i["context"]}
            for i in self.inits
            if i["handler"] == handler
            and all(i["context"].get(k) == v for k, v in (match_context or {}).items())
        ]

    async def async_init(self, handler, *, context=None, data=None):
        self.inits.append({"handler": handler, "context": dict(context or {})})
        # A form is what the real reauth flow shows: the flow stays open.
        return {"type": FlowResultType.FORM, "flow_id": f"flow{len(self.inits)}"}


class _Hass:
    def __init__(self) -> None:
        self.config_entries = SimpleNamespace(flow=_Flows())
        self.tasks: list[asyncio.Task] = []

    def async_create_task(self, target, name=None, eager_start=True):
        task = asyncio.get_running_loop().create_task(target)
        self.tasks.append(task)
        return task


def _entry() -> ConfigEntry:
    """A real ConfigEntry, so the real ``async_start_reauth`` runs."""
    return ConfigEntry(
        data={},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id="entry1",
        minor_version=1,
        options={},
        source=SOURCE_USER,
        subentries_data=None,
        title="Shelly Cloud",
        unique_id="account",
        version=1,
    )


@pytest.fixture
def rig(monkeypatch):
    """A coordinator on a real entry, a fake hass, and scheduled refreshes."""
    # The real start also files a repair issue for an open reauth form;
    # that needs a full hass and is not what is under test.
    monkeypatch.setattr(
        ha_config_entries.ir, "async_create_issue", lambda *a, **k: None
    )
    scheduled: list = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: scheduled.append(delay),
    )

    def build(api: Any) -> tuple[ShellyCloudCoordinator, _Hass]:
        coordinator = object.__new__(ShellyCloudCoordinator)
        hass = _Hass()
        coordinator._api = api
        coordinator.hass = hass
        coordinator._entry = _entry()
        return coordinator, hass

    return build, scheduled


def _reauth_flows(hass: _Hass) -> list[dict]:
    return [
        i for i in hass.config_entries.flow.inits
        if i["context"].get("source") == SOURCE_REAUTH
    ]


# Each command family, as the platforms call it.
PATHS = {
    "relay": lambda c: c.send_command(DEVICE, "relay", 0, "on"),
    "light": lambda c: c.send_command(DEVICE, "light", 0, {"on": True, "brightness": 50}),
    "roller_open": lambda c: c.send_command(DEVICE, "roller", 0, "open"),
    "roller_position": lambda c: c.send_command(DEVICE, "roller", 1, 40),
    "set_light": lambda c: c.async_set_light(DEVICE, 0, {"on": True}),
}
# The client method each path reaches (all v2 since #79).
CALLS = {
    "relay": "switch",
    "light": "light",
    "roller_open": "cover",
    "roller_position": "cover",
    "set_light": "light",
}


async def _run(coordinator, hass: _Hass, call, times: int = 1) -> list[Exception]:
    errors: list[Exception] = []
    for _ in range(times):
        try:
            await call(coordinator)
        except Exception as err:  # noqa: BLE001 — collected for the asserts
            errors.append(err)
    for task in hass.tasks:
        await task
    return errors


# ── Coordinator seam: only ``confirmed`` differs ──────────────────────


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("confirmed", [True, False])
def test_only_a_refusal_naming_the_key_starts_reauth(rig, path, confirmed) -> None:
    build, scheduled = rig
    # The key in the refusal's own text proves the user-facing message is
    # built without it, whatever Shelly sent back.
    err = ShellyCloudAuthError(
        f"refused {FAKE_KEY}", confirmed=confirmed, status=401, detail=FAKE_KEY
    )
    api = _Api(err)
    coordinator, hass = build(api)

    errors = asyncio.run(_run(coordinator, hass, PATHS[path]))

    assert api.calls == [CALLS[path]]
    assert len(errors) == 1
    raised = errors[0]
    assert isinstance(raised, HomeAssistantError)
    assert not isinstance(raised, ConfigEntryAuthFailed)
    assert FAKE_KEY not in str(raised)
    assert raised.__cause__ is None and raised.__suppress_context__
    assert len(_reauth_flows(hass)) == (1 if confirmed else 0)
    assert scheduled == [], "a refused command must not schedule a refresh"
    if confirmed:
        assert "Authorization cloud key" in str(raised)
    else:
        assert "HTTP 401" in str(raised) and "without naming a reason" in str(raised)


@pytest.mark.parametrize("path", sorted(PATHS))
def test_repeated_confirmed_refusals_open_one_reauth_flow(rig, path) -> None:
    build, _ = rig
    api = _Api(ShellyCloudAuthError("refused", confirmed=True, status=401))
    coordinator, hass = build(api)

    async def _twice_then_again() -> list[Exception]:
        errors = await _run(coordinator, hass, PATHS[path], times=2)
        # And once more after the first flow is surely open.
        errors += await _run(coordinator, hass, PATHS[path])
        return errors

    errors = asyncio.run(_twice_then_again())
    assert len(errors) == 3
    assert len(_reauth_flows(hass)) == 1
    assert hass.config_entries.flow.inits[0]["context"]["entry_id"] == "entry1"


@pytest.mark.parametrize("path", sorted(PATHS))
def test_an_accepted_command_is_unaffected(rig, path) -> None:
    build, scheduled = rig
    api = _Api(None)
    coordinator, hass = build(api)
    errors = asyncio.run(_run(coordinator, hass, PATHS[path]))
    assert errors == []
    assert _reauth_flows(hass) == []
    assert scheduled == [coordinator_module.POST_COMMAND_REFRESH_DELAY]


# ── Entity seam: the cover's service call surfaces the error ──────────


@pytest.mark.parametrize("gen2", [False, True])
@pytest.mark.parametrize("confirmed", [True, False])
def test_a_cover_service_call_raises_and_reauths_only_when_named(
    rig, gen2, confirmed
) -> None:
    build, _ = rig
    coordinator, hass = build(
        _Api(ShellyCloudAuthError("refused", confirmed=confirmed, status=401))
    )
    cover = object.__new__(ShellyCover)
    cover.coordinator = coordinator
    cover._device_id = DEVICE
    cover._channel = 0
    cover._is_gen2 = gen2

    errors = asyncio.run(_run(coordinator, hass, lambda _c: cover.async_close_cover()))
    assert len(errors) == 1 and isinstance(errors[0], HomeAssistantError)
    assert len(_reauth_flows(hass)) == (1 if confirmed else 0)


# ── HTTP seam: Shelly's answer, end to end through the real client ────


class _Resp:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self, encoding: Any = None, errors: str = "strict") -> str:  # aiohttp signature
        return self._body

    async def json(self, content_type=None) -> Any:
        return json.loads(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


@pytest.mark.parametrize("gen2", [False, True])
@pytest.mark.parametrize(
    ("error_name", "confirmed"),
    [("invalid_auth_key", True), ("invalid_token", False)],
)
def test_a_cover_refusal_from_shelly_reauths_only_when_it_names_the_key(
    rig, gen2, error_name, confirmed
) -> None:
    """Only the error name in Shelly's 401 body differs between the cases."""
    build, scheduled = rig
    body = json.dumps({"isok": False, "errors": {error_name: f"bad {FAKE_KEY}"}})
    session = SimpleNamespace(post=lambda *a, **k: _Resp(401, body))
    client = ShellyCloudControl(session, "shelly-42-eu.shelly.cloud", FAKE_KEY)  # type: ignore[arg-type]
    coordinator, hass = build(client)

    errors = asyncio.run(
        _run(
            coordinator,
            hass,
            lambda c: c.send_command(DEVICE, "roller", 0, "stop"),
        )
    )
    assert len(errors) == 1
    assert isinstance(errors[0], HomeAssistantError)
    assert not isinstance(errors[0], ConfigEntryAuthFailed)
    assert FAKE_KEY not in str(errors[0])
    assert len(_reauth_flows(hass)) == (1 if confirmed else 0)
    assert scheduled == []
