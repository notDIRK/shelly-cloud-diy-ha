"""Every device command goes through Shelly's v2 control API (#79).

Measured 2026-12-18 against the live cloud: the deprecated v1 control
endpoints (``/device/relay/control``, ``/device/light/control``,
``/device/relay/roller/control``) answer HTTP 401 ``invalid_header`` /
``invalid_token`` for the auth_key, for a real device and a bogus one alike,
while the v1 reads and v2 ``set/switch`` keep working. So every relay, light
and cover command now goes to the documented v2 ``set/switch`` /
``set/light`` / ``set/cover`` endpoints, for every generation.

The requests are pinned end to end: from the entity (or ``send_command``)
through the coordinator and the real client to the session, asserting the
exact URL, the key in the query string and the exact JSON body. Shapes per
the Cloud Control API "Communication v2" docs.

Negative controls change exactly one variable: the polled state for a
toggle (known vs. unknown), the error field of a refusal (code vs. free
text), the error name in a 401 body (``invalid_auth_key`` vs. the measured
``invalid_token``).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy import light as light_platform
from custom_components.shelly_cloud_diy.api import cloud_control as cloud_control_module
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudControl,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.const import DOMAIN
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.cover import ShellyCover
from custom_components.shelly_cloud_diy.switch import ShellySwitch

FAKE_KEY = "FAKE-AUTH-KEY-not-a-real-credential-0079"  # noqa: S105
SERVER = "shelly-42-eu.shelly.cloud"
BASE = f"https://{SERVER}"
DEVICE = "aabbccddeeff"

# The 401 body measured on 2026-12-18 on every v1 control endpoint.
LIVE_V1_REFUSAL = json.dumps({
    "isok": False,
    "errors": {
        "invalid_header": "Unauthorized! Wrong authorization header provided!",
        "invalid_token": "The login information is invalid! Please login again!",
    },
})


# ── Fakes ─────────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self, encoding: Any = None, errors: str = "strict") -> str:
        return self._body

    async def json(self, content_type: Any = None) -> Any:
        return json.loads(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


class _Session:
    """Records every POST; answers each with the next queued response."""

    def __init__(self, *answers: tuple[int, str]) -> None:
        self.posts: list[dict[str, Any]] = []
        self._answers = list(answers) or [(200, "")]

    def post(self, url: str, **kwargs: Any) -> _Resp:
        self.posts.append({"url": url, **kwargs})
        status, body = (
            self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        )
        return _Resp(status, body)


@pytest.fixture
def scheduled(monkeypatch) -> list:
    delays: list = []
    monkeypatch.setattr(
        coordinator_module,
        "async_call_later",
        lambda hass, delay, action: delays.append(delay),
    )
    monkeypatch.setattr(cloud_control_module, "_RATE_LIMIT_BACKOFF_S", 0)
    return delays


def _coordinator(
    session: _Session, devices: dict[str, dict[str, Any]] | None = None
) -> ShellyCloudCoordinator:
    coordinator = object.__new__(ShellyCloudCoordinator)
    coordinator._api = ShellyCloudControl(session, SERVER, FAKE_KEY)  # type: ignore[arg-type]
    coordinator.hass = SimpleNamespace()
    coordinator.reauths = []  # type: ignore[attr-defined]
    coordinator._entry = SimpleNamespace(
        async_start_reauth=lambda hass: coordinator.reauths.append(1)  # type: ignore[attr-defined]
    )
    coordinator.devices = {
        did: {"status": status, "online": True}
        for did, status in (devices or {DEVICE: {}}).items()
    }
    coordinator.data = coordinator.devices
    coordinator.last_update_success = True
    coordinator.is_enabled = lambda _device_id: True  # type: ignore[method-assign]
    return coordinator


def _sent(session: _Session) -> list[tuple[str, dict | None, Any]]:
    """(url, query params, JSON body) of every request, in order."""
    return [(p["url"], p.get("params"), p.get("json")) for p in session.posts]


def _entity(cls, coordinator, *args: Any):
    entity = cls(coordinator, DEVICE, *args)
    entity.async_write_ha_state = lambda: None
    return entity


def _lights(coordinator) -> dict[str, Any]:
    """Run the real light platform setup; entities by unique id."""
    entry = SimpleNamespace(entry_id="e1", async_on_unload=lambda *_: None)
    hass = SimpleNamespace(data={DOMAIN: {"e1": coordinator}})
    added: list[Any] = []
    original = light_platform.async_dispatcher_connect
    light_platform.async_dispatcher_connect = lambda *a: None
    try:
        asyncio.run(
            light_platform.async_setup_entry(hass, entry, lambda e: added.extend(e))
        )
    finally:
        light_platform.async_dispatcher_connect = original
    for entity in added:
        entity.async_write_ha_state = lambda: None
    return {e.unique_id: e for e in added}


KEY_PARAMS = {"auth_key": FAKE_KEY}
SWITCH = f"{BASE}/v2/devices/api/set/switch"
COVER = f"{BASE}/v2/devices/api/set/cover"
LIGHT = f"{BASE}/v2/devices/api/set/light"


# ── Switch: Gen1 and Gen2+ both on set/switch ─────────────────────────


@pytest.mark.parametrize(
    ("gen2", "status", "key"),
    [
        (False, {"relays": [{"ison": False}, {"ison": False}]}, "relays.1"),
        (True, {"switch:1": {"output": False}}, "switch:1"),
    ],
    ids=["gen1", "gen2"],
)
def test_a_switch_turns_on_and_off_through_set_switch(scheduled, gen2, status, key) -> None:
    session = _Session()
    switch = _entity(ShellySwitch, _coordinator(session, {DEVICE: status}), 1, key, gen2)
    asyncio.run(switch.async_turn_on())
    asyncio.run(switch.async_turn_off())
    assert _sent(session) == [
        (SWITCH, KEY_PARAMS, {"id": DEVICE, "channel": 1, "on": True}),
        (SWITCH, KEY_PARAMS, {"id": DEVICE, "channel": 1, "on": False}),
    ]


def test_no_command_reaches_a_v1_control_endpoint(scheduled) -> None:
    """Every command family, and not one ``/device/...`` control URL."""
    session = _Session()
    coordinator = _coordinator(
        session, {DEVICE: {"relays": [{"ison": True}], "lights": [{"ison": True}]}}
    )
    for call in (
        lambda: coordinator.send_command(DEVICE, "relay", 0, "on"),
        lambda: coordinator.send_command(DEVICE, "relay", 0, "toggle"),
        lambda: coordinator.send_command(DEVICE, "light", 0, {"on": True, "brightness": 5}),
        lambda: coordinator.send_command(DEVICE, "roller", 0, "open"),
        lambda: coordinator.send_command(DEVICE, "roller", 0, 30),
    ):
        asyncio.run(call())
    urls = [p["url"] for p in session.posts]
    assert len(urls) == 5
    assert all(u.startswith(f"{BASE}/v2/devices/api/set/") for u in urls), urls
    # The key never travels as a v1 form field on a command.
    assert all("data" not in p for p in session.posts)


# ── Toggle: resolved from the poll, refused when unknown ──────────────


@pytest.mark.parametrize(
    ("cmd", "status", "expected_on"),
    [
        ("relay", {"relays": [{"ison": True}]}, False),
        ("relay", {"relays": [{"ison": False}]}, True),
        ("relay", {"switch:0": {"output": True}}, False),
        ("relay", {"switch:0": {"output": False}}, True),
        ("light", {"lights": [{"ison": True}]}, False),
        ("light", {"light:0": {"output": False}}, True),
    ],
    ids=["gen1-relay-on", "gen1-relay-off", "gen2-switch-on", "gen2-switch-off",
         "gen1-light-on", "gen2-light-off"],
)
def test_a_toggle_is_resolved_from_the_polled_state(scheduled, cmd, status, expected_on) -> None:
    session = _Session()
    coordinator = _coordinator(session, {DEVICE: status})
    asyncio.run(coordinator.send_command(DEVICE, cmd, 0, "toggle"))
    url = SWITCH if cmd == "relay" else LIGHT
    assert _sent(session) == [
        (url, KEY_PARAMS, {"id": DEVICE, "channel": 0, "on": expected_on})
    ]


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"switch:0": {"output": None}},
        {"relays": []},
        {"switch:1": {"output": True}},  # another channel's state
    ],
    ids=["no-status", "output-missing", "no-channel", "other-channel"],
)
def test_a_toggle_with_an_unknown_state_is_refused_and_nothing_sent(
    scheduled, status
) -> None:
    session = _Session()
    coordinator = _coordinator(session, {DEVICE: status})
    with pytest.raises(HomeAssistantError, match="(?i)toggle.*unknown"):
        asyncio.run(coordinator.send_command(DEVICE, "relay", 0, "toggle"))
    assert session.posts == []
    assert scheduled == []


def test_the_default_action_is_a_toggle_and_resolves_too(scheduled) -> None:
    """``send_command``'s default action is ``"toggle"``; it must not guess."""
    session = _Session()
    coordinator = _coordinator(session, {DEVICE: {"switch:0": {"output": True}}})
    asyncio.run(coordinator.send_command(DEVICE, "relay", 0))
    assert _sent(session)[0][2] == {"id": DEVICE, "channel": 0, "on": False}


# ── Cover: Gen1 rollers and Gen2+ covers both on set/cover ────────────


@pytest.mark.parametrize(
    ("gen2", "status", "key"),
    [
        (False, {"rollers": [{"current_pos": 50, "state": "stop"}]}, "rollers.0"),
        (True, {"cover:0": {"current_pos": 50, "state": "stopped"}}, "cover:0"),
    ],
    ids=["gen1", "gen2"],
)
def test_a_cover_is_driven_through_set_cover(scheduled, gen2, status, key) -> None:
    session = _Session()
    cover = _entity(ShellyCover, _coordinator(session, {DEVICE: status}), 0, key, gen2)
    asyncio.run(cover.async_open_cover())
    asyncio.run(cover.async_close_cover())
    asyncio.run(cover.async_stop_cover())
    asyncio.run(cover.async_set_cover_position(position=30))
    assert _sent(session) == [
        (COVER, KEY_PARAMS, {"id": DEVICE, "channel": 0, "position": "open"}),
        (COVER, KEY_PARAMS, {"id": DEVICE, "channel": 0, "position": "close"}),
        (COVER, KEY_PARAMS, {"id": DEVICE, "channel": 0, "position": "stop"}),
        (COVER, KEY_PARAMS, {"id": DEVICE, "channel": 0, "position": 30}),
    ]


def test_the_second_cover_of_a_dual_cover_gets_its_channel(scheduled) -> None:
    session = _Session()
    asyncio.run(_coordinator(session).send_command(DEVICE, "roller", 1, 40))
    assert _sent(session) == [
        (COVER, KEY_PARAMS, {"id": DEVICE, "channel": 1, "position": 40})
    ]


@pytest.mark.parametrize("action", [101, -1, "up", True, None, 4.5])
def test_a_bad_cover_action_is_refused_before_sending(scheduled, action) -> None:
    session = _Session()
    with pytest.raises(HomeAssistantError, match="(?i)invalid"):
        asyncio.run(_coordinator(session).send_command(DEVICE, "roller", 0, action))
    assert session.posts == []


# ── Lights: every family on set/light ─────────────────────────────────

GEN1_RGBW2_COLOR = {"lights": [{"ison": False, "mode": "color", "red": 0, "green": 0,
                                "blue": 0, "white": 0, "gain": 40}]}
GEN1_RGBW2_WHITE = {"lights": [{"ison": False, "mode": "white", "brightness": 30},
                               {"ison": False, "mode": "white", "brightness": 30}]}
# Gen1 Bulb (SHBLB-1) per the Gen1 API: colour mode like the RGBW2,
# white mode with brightness + temp.
GEN1_BULB_COLOR = {"lights": [{"ison": False, "mode": "color", "red": 1, "green": 2,
                               "blue": 3, "white": 0, "gain": 50, "temp": 4750,
                               "brightness": 50, "effect": 0}]}
GEN1_BULB_WHITE = {"lights": [{"ison": False, "mode": "white", "red": 1, "green": 2,
                               "blue": 3, "white": 0, "gain": 50, "temp": 4750,
                               "brightness": 50, "effect": 0}]}
# Gen1 Duo / Vintage / Dimmer: no mode field, brightness only (Duo adds temp).
GEN1_DUO = {"lights": [{"ison": False, "brightness": 20, "white": 0, "temp": 2700}]}
GEN1_DIMMER = {"lights": [{"ison": False, "brightness": 20}]}
GEN2_LIGHT = {"light:1": {"id": 1, "output": False, "brightness": 50}}


@pytest.mark.parametrize(
    ("status", "uid", "kwargs", "body"),
    [
        (GEN1_RGBW2_COLOR, "light_0", {"brightness": 128, "rgbw_color": (1, 2, 3, 4)},
         {"channel": 0, "on": True, "red": 1, "green": 2, "blue": 3, "white": 4,
          "gain": 50}),
        (GEN1_RGBW2_WHITE, "light_1", {"brightness": 255},
         {"channel": 1, "on": True, "brightness": 100}),
        (GEN1_BULB_COLOR, "light_0", {"rgbw_color": (9, 8, 7, 0)},
         {"channel": 0, "on": True, "red": 9, "green": 8, "blue": 7, "white": 0}),
        (GEN1_BULB_WHITE, "light_0", {"brightness": 51},
         {"channel": 0, "on": True, "brightness": 20}),
        (GEN1_DUO, "light_0", {"brightness": 255},
         {"channel": 0, "on": True, "brightness": 100}),
        (GEN1_DIMMER, "light_0", {},
         {"channel": 0, "on": True}),
        (GEN2_LIGHT, "light_1", {"brightness": 128},
         {"channel": 1, "on": True, "brightness": 50}),
    ],
    ids=["gen1-rgbw2-colour", "gen1-rgbw2-white", "gen1-bulb-colour",
         "gen1-bulb-white", "gen1-duo", "gen1-dimmer", "gen2-light"],
)
def test_a_light_turns_on_through_set_light(scheduled, status, uid, kwargs, body) -> None:
    session = _Session()
    light = _lights(_coordinator(session, {DEVICE: status}))[f"{DEVICE}_{uid}"]
    asyncio.run(light.async_turn_on(**kwargs))
    asyncio.run(light.async_turn_off())
    channel = body["channel"]
    assert _sent(session) == [
        (LIGHT, KEY_PARAMS, {"id": DEVICE, **body}),
        (LIGHT, KEY_PARAMS, {"id": DEVICE, "channel": channel, "on": False}),
    ]
    # No ``mode`` for these lights: they keep the mode they are in.
    assert all("mode" not in p["json"] for p in session.posts)


def test_a_gen3_multicolor_bulb_still_uses_the_same_set_light(scheduled) -> None:
    """The #66 path, through the same client method and endpoint."""
    session = _Session()
    status = {"rgbcct:0": {"id": 0, "output": False, "mode": "rgb", "brightness": 50,
                           "rgb": [255, 0, 0], "ct": 4000}}
    light = _lights(_coordinator(session, {DEVICE: status}))[f"{DEVICE}_rgbcct_0"]
    asyncio.run(light.async_turn_on(color_temp_kelvin=3000, brightness=255))
    asyncio.run(light.async_turn_on(rgb_color=(1, 2, 3)))
    assert _sent(session) == [
        (LIGHT, KEY_PARAMS, {"id": DEVICE, "channel": 0, "on": True, "temperature": 3000,
                             "mode": "white", "brightness": 100}),
        (LIGHT, KEY_PARAMS, {"id": DEVICE, "channel": 0, "on": True, "red": 1,
                             "green": 2, "blue": 3, "mode": "color"}),
    ]


@pytest.mark.parametrize(
    ("temp", "expected"),
    [(3000, 3000), (6500, 6500), (2700, 2700), (7000, 7000), (2000, 2700), (9000, 7000)],
)
def test_v1_temp_becomes_v2_temperature_clamped(scheduled, temp, expected) -> None:
    session = _Session()
    asyncio.run(_coordinator(session).send_command(
        DEVICE, "light", 0, {"on": True, "temp": temp}
    ))
    assert _sent(session)[0][2] == {
        "id": DEVICE, "channel": 0, "on": True, "temperature": expected
    }


def test_a_light_action_with_nothing_to_send_is_refused(scheduled) -> None:
    session = _Session()
    with pytest.raises(HomeAssistantError, match="(?i)invalid"):
        asyncio.run(_coordinator(session).send_command(DEVICE, "light", 0, {}))
    assert session.posts == []


# ── Errors: the v2 code names the reason; the rules stay ──────────────


@pytest.mark.parametrize(
    ("status", "code", "words"),
    [
        (400, "DEVICE_OFFLINE", "offline"),
        (400, "DEVICE_INVALID_CHANNEL", "no such channel"),
        (404, "DEVICE_NOT_FOUND", "does not know this device"),
        (500, "UNEXPECTED_SUBSERVICE_ERROR", "internal error"),
        (400, "SOMETHING_NEW", "answered SOMETHING_NEW"),
    ],
)
def test_a_v2_refusal_names_its_reason_in_the_ui(scheduled, status, code, words) -> None:
    body = json.dumps({"error": code, "data": {"messages": ["whatever"]}})
    session = _Session((status, body))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(_coordinator(session).send_command(DEVICE, "relay", 0, "on"))
    assert words in str(excinfo.value)
    assert DEVICE in str(excinfo.value)
    assert scheduled == []


def test_a_free_text_error_field_is_not_shown(scheduled) -> None:
    """Negative control: the same refusal, ``error`` free text not a code."""
    body = json.dumps({"error": "device offline", "data": {"messages": []}})
    session = _Session((400, body))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(_coordinator(session).send_command(DEVICE, "relay", 0, "on"))
    assert "offline" not in str(excinfo.value)
    assert "could not be reached or answered with an error" in str(excinfo.value)


def test_the_client_keeps_the_code_on_the_error() -> None:
    body = json.dumps({"error": "DEVICE_OFFLINE", "data": {"messages": ["x"]}})
    api = ShellyCloudControl(_Session((400, body)), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.switch_set(DEVICE, on=True))
    assert excinfo.value.code == "DEVICE_OFFLINE"
    assert excinfo.value.status == 400
    assert "DEVICE_OFFLINE" in str(excinfo.value)


def test_a_code_shaped_key_is_never_taken_as_a_code() -> None:
    """A value masking would change is not a code, even if it looks like one."""
    key = "UPPERCASE_KEY_0079"  # noqa: S105 - fake, deliberately code-shaped
    body = json.dumps({"error": key})
    api = ShellyCloudControl(_Session((400, body)), SERVER, key)  # type: ignore[arg-type]
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.switch_set(DEVICE, on=True))
    assert excinfo.value.code is None
    assert key not in str(excinfo.value)


def test_the_measured_v1_style_401_does_not_start_reauth(scheduled) -> None:
    session = _Session((401, LIVE_V1_REFUSAL))
    coordinator = _coordinator(session)
    with pytest.raises(HomeAssistantError, match="without naming a reason"):
        asyncio.run(coordinator.send_command(DEVICE, "relay", 0, "on"))
    assert coordinator.reauths == []


def test_a_401_naming_the_key_starts_reauth(scheduled) -> None:
    """Negative control: only the error name in the 401 body differs."""
    body = LIVE_V1_REFUSAL.replace("invalid_token", "invalid_auth_key")
    session = _Session((401, body))
    coordinator = _coordinator(session)
    with pytest.raises(HomeAssistantError, match="Authorization cloud key"):
        asyncio.run(coordinator.send_command(DEVICE, "relay", 0, "on"))
    assert coordinator.reauths == [1]


def test_the_rate_limit_is_retried_once_then_named(scheduled) -> None:
    limited = json.dumps({"isok": False, "errors": {"max_req": "Request limit reached!"}})
    session = _Session((401, limited), (401, limited))
    coordinator = _coordinator(session)
    with pytest.raises(HomeAssistantError, match="(?i)rate limit"):
        asyncio.run(coordinator.send_command(DEVICE, "relay", 0, "on"))
    assert len(session.posts) == 2
    assert coordinator.reauths == []


def test_a_rate_limit_that_clears_on_retry_is_success(scheduled) -> None:
    """Negative control: the second answer is 200 instead of the limit."""
    limited = json.dumps({"isok": False, "errors": {"max_req": "Request limit reached!"}})
    session = _Session((401, limited), (200, ""))
    coordinator = _coordinator(session)
    assert asyncio.run(coordinator.send_command(DEVICE, "relay", 0, "on")) == {"data": {}}
    assert len(session.posts) == 2
