"""A command that fails must show an error in Home Assistant, not only a log line.

Before this change ``send_command`` raised only for auth refusals; every other
failure — Shelly answering with an error, a timeout, the rate limit, an
invalid action, an unknown command — was logged and turned into ``None``. A
user pressing a cover, switch, Gen1 light or gas mute control saw nothing
happen. The colour-light path (``async_set_light``) already raised for every
failure; ``send_command`` now follows the same rule.

The message is built from the command, the device and the kind of failure,
never from the error's text: a v1 ``isok: false`` answer carries Shelly's
body unredacted, and a server is free to echo the key it was sent. So the
tests put a fake key into the error text — plain, percent-encoded and
form-encoded — and assert it reaches neither the raised error, nor anything
in its ``__cause__`` / ``__context__`` chain, nor the log.
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, quote_plus

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudControl,
    ShellyCloudError,
    ShellyCloudRateLimitError,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.button import (
    ShellyGasMuteButton,
    ShellyGasUnmuteButton,
)
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.cover import ShellyCover
from custom_components.shelly_cloud_diy.light import ShellyLight
from custom_components.shelly_cloud_diy.switch import ShellySwitch

# Characters that change under URL encoding, so all three forms differ.
FAKE_KEY = "FAKE/key+not=a real credential-0abb"  # noqa: S105
KEY_FORMS = (FAKE_KEY, quote(FAKE_KEY, safe=""), quote_plus(FAKE_KEY))
DEVICE = "aabbccddeeff"


# ── Fakes ─────────────────────────────────────────────────────────────


class _Api:
    """Every command endpoint, failing alike (or succeeding with ``None``)."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.calls: list[str] = []

    async def _do(self, name: str) -> dict:
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        return {}

    async def relay_control(self, *_: Any, **__: Any) -> dict:
        return await self._do("relay")

    async def light_control(self, *_: Any, **__: Any) -> dict:
        return await self._do("light")

    async def roller_control(self, *_: Any, gen2: bool = False, **__: Any) -> dict:
        return await self._do("roller_v2" if gen2 else "roller_v1")


@pytest.fixture
def scheduled(monkeypatch) -> list:
    delays: list = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: delays.append(delay),
    )
    return delays


def _coordinator(api: Any, status: dict[str, Any] | None = None) -> ShellyCloudCoordinator:
    coordinator = object.__new__(ShellyCloudCoordinator)
    coordinator._api = api
    coordinator.hass = SimpleNamespace()
    coordinator._entry = SimpleNamespace(async_start_reauth=lambda hass: None)
    coordinator.devices = {DEVICE: {"status": status or {}, "online": True}}
    coordinator.data = coordinator.devices
    coordinator.last_update_success = True
    return coordinator


def _chain(err: BaseException) -> list[BaseException]:
    """Every exception reachable through ``__cause__`` / ``__context__``."""
    seen: list[BaseException] = []
    todo: list[BaseException | None] = [err]
    while todo:
        current = todo.pop()
        if current is None or any(current is s for s in seen):
            continue
        seen.append(current)
        todo += [current.__cause__, current.__context__]
    return seen


def _assert_key_free(err: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    for link in _chain(err):
        for form in KEY_FORMS:
            assert form.lower() not in str(link).lower(), type(link)
            assert form.lower() not in repr(link).lower(), type(link)
    for form in KEY_FORMS:
        assert form.lower() not in caplog.text.lower()


PATHS = {
    "relay": lambda c: c.send_command(DEVICE, "relay", 0, "on"),
    "light": lambda c: c.send_command(DEVICE, "light", 0, {"on": True, "brightness": 50}),
    "roller_v1": lambda c: c.send_command(DEVICE, "roller", 0, "open", gen2=False),
    "roller_v2": lambda c: c.send_command(DEVICE, "roller", 1, 40, gen2=True),
}

ERRORS = {
    # The v1 ``isok: false`` wording: Shelly's own answer, unredacted.
    "api_error": lambda key: ShellyCloudError(
        f"Shelly Cloud API error on /device/relay/control: {{'bad': '{key}'}}"
    ),
    "transport": lambda key: ShellyCloudTransportError(
        f"HTTP error calling /device/relay/control: https://x/?key={key}"
    ),
    "rate_limit": lambda key: ShellyCloudRateLimitError(f"Rate limit exceeded {key}"),
}


# ── Coordinator seam ──────────────────────────────────────────────────


@pytest.mark.parametrize("form", KEY_FORMS, ids=["plain", "percent", "plus"])
@pytest.mark.parametrize("kind", sorted(ERRORS))
@pytest.mark.parametrize("path", sorted(PATHS))
def test_a_failed_command_raises_without_the_key(
    scheduled, caplog, path, kind, form
) -> None:
    caplog.set_level(logging.DEBUG)
    api = _Api(ERRORS[kind](form))
    coordinator = _coordinator(api)

    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(PATHS[path](coordinator))

    raised = excinfo.value
    assert api.calls == [path]
    assert DEVICE in str(raised)
    assert raised.__cause__ is None
    assert raised.__context__ is None, "the original error must not ride along"
    _assert_key_free(raised, caplog)
    assert scheduled == [], "a failed command must not schedule a refresh"
    # A log line stays, for the bug report.
    assert DEVICE in caplog.text


def test_the_rate_limit_is_named_as_such(scheduled) -> None:
    coordinator = _coordinator(_Api(ShellyCloudRateLimitError("Rate limit exceeded")))
    with pytest.raises(HomeAssistantError, match="(?i)rate limit"):
        asyncio.run(PATHS["relay"](coordinator))


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.send_command(DEVICE, "relay", 0, 5),
        lambda c: c.send_command(DEVICE, "roller", 0, [40]),
        lambda c: c.send_command(DEVICE, "self_test", 0, "start"),
    ],
    ids=["relay-action", "roller-action", "unknown-cmd"],
)
def test_an_invalid_command_raises_and_sends_nothing(scheduled, call) -> None:
    api = _Api(None)
    coordinator = _coordinator(api)
    with pytest.raises(HomeAssistantError):
        asyncio.run(call(coordinator))
    assert api.calls == []
    assert scheduled == []


def test_a_value_the_client_refuses_raises_a_home_assistant_error(scheduled) -> None:
    """The client's own range checks (``ValueError``) reach the UI too."""
    api = _Api(ValueError("go_to_pos must be 0..100"))
    coordinator = _coordinator(api)
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coordinator.send_command(DEVICE, "roller", 0, 150))
    assert not isinstance(excinfo.value, ValueError)
    assert scheduled == []


@pytest.mark.parametrize("path", sorted(PATHS))
def test_an_accepted_command_still_returns_and_refreshes(scheduled, path) -> None:
    """Negative control: only the failure path changed."""
    coordinator = _coordinator(_Api(None))
    assert asyncio.run(PATHS[path](coordinator)) == {"data": {}}
    assert scheduled == [coordinator_module.POST_COMMAND_REFRESH_DELAY]


# ── HTTP seam: Shelly's own answer, through the real client ───────────


class _Resp:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self, encoding: Any = None, errors: str = "strict") -> str:  # aiohttp signature
        return self._body

    async def json(self, content_type=None) -> Any:
        return json.loads(self._body)

    def raise_for_status(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


@pytest.mark.parametrize("form", KEY_FORMS, ids=["plain", "percent", "plus"])
@pytest.mark.parametrize(
    ("status", "gen2"),
    # v1: HTTP 200 with ``isok: false`` — ShellyCloudError carries the body
    # as is. v2: HTTP 400 — the client redacts, but the coordinator must not
    # depend on that.
    [(200, False), (400, True)],
    ids=["v1-isok-false", "v2-http-400"],
)
def test_shelly_echoing_the_key_never_reaches_the_ui_or_log(
    scheduled, caplog, status, gen2, form
) -> None:
    caplog.set_level(logging.DEBUG)
    body = json.dumps({"isok": False, "errors": {"wrong_channel": f"echo {form}"}})
    session = SimpleNamespace(post=lambda *a, **k: _Resp(status, body))
    client = ShellyCloudControl(session, "shelly-42-eu.shelly.cloud", FAKE_KEY)  # type: ignore[arg-type]
    coordinator = _coordinator(client)

    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coordinator.send_command(DEVICE, "roller", 0, "stop", gen2=gen2))

    _assert_key_free(excinfo.value, caplog)
    assert scheduled == []


# ── Entity seam: a failure leaves no optimistic state behind ──────────


def _entity(cls, coordinator, *args: Any):
    entity = cls(coordinator, DEVICE, *args)
    entity.async_write_ha_state = lambda: None  # no hass in a unit test
    return entity


def _failing(status: dict[str, Any]) -> ShellyCloudCoordinator:
    return _coordinator(_Api(ShellyCloudError("boom")), status)


@pytest.mark.parametrize("gen2", [False, True])
def test_a_failed_switch_command_raises_and_keeps_the_polled_state(
    scheduled, gen2
) -> None:
    status = {"switch:0": {"output": False}} if gen2 else {"relays": [{"ison": False}]}
    switch = _entity(ShellySwitch, _failing(status), 0, "switch:0", gen2)
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_on())
    assert switch.is_on is False


def test_an_accepted_switch_command_shows_at_once(scheduled) -> None:
    """Negative control: the same turn-on, accepted."""
    coordinator = _coordinator(_Api(None), {"switch:0": {"output": False}})
    switch = _entity(ShellySwitch, coordinator, 0, "switch:0", True)
    asyncio.run(switch.async_turn_on())
    assert switch.is_on is True


@pytest.mark.parametrize("gen2", [False, True])
def test_a_failed_light_command_raises_and_keeps_the_polled_state(
    scheduled, gen2
) -> None:
    status = (
        {"light:0": {"output": True, "brightness": 40}}
        if gen2
        else {"lights": [{"ison": True, "mode": "white", "brightness": 40}]}
    )
    light = _entity(ShellyLight, _failing(status), 0, "light:0", gen2)
    with pytest.raises(HomeAssistantError):
        asyncio.run(light.async_turn_off())
    assert light.is_on is True
    with pytest.raises(HomeAssistantError):
        asyncio.run(light.async_turn_on(brightness=255))
    assert light.brightness == int(40 * 255 / 100)


def test_an_accepted_light_command_shows_at_once(scheduled) -> None:
    """Negative control: the same turn-off, accepted."""
    coordinator = _coordinator(_Api(None), {"light:0": {"output": True, "brightness": 40}})
    light = _entity(ShellyLight, coordinator, 0, "light:0", True)
    asyncio.run(light.async_turn_off())
    assert light.is_on is False


@pytest.mark.parametrize("gen2", [False, True])
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.async_open_cover(),
        lambda c: c.async_close_cover(),
        lambda c: c.async_stop_cover(),
        lambda c: c.async_set_cover_position(position=30),
    ],
    ids=["open", "close", "stop", "position"],
)
def test_a_failed_cover_command_raises(scheduled, gen2, call) -> None:
    status = (
        {"cover:0": {"current_pos": 70, "state": "stopped"}}
        if gen2
        else {"rollers": [{"current_pos": 70, "state": "stop"}]}
    )
    cover = _entity(ShellyCover, _failing(status), 0, "cover:0", gen2)
    with pytest.raises(HomeAssistantError):
        asyncio.run(call(cover))
    assert cover.current_cover_position == 70
    assert cover.is_opening is False and cover.is_closing is False


@pytest.mark.parametrize("cls", [ShellyGasMuteButton, ShellyGasUnmuteButton])
def test_a_failed_gas_mute_press_raises(scheduled, cls) -> None:
    button = _entity(cls, _failing({"gas_sensor": {"alarm_state": "none"}}))
    with pytest.raises(HomeAssistantError):
        asyncio.run(button.async_press())
