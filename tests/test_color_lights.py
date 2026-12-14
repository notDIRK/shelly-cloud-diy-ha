"""Gen2+ colour lights: the Shelly Multicolor Bulb Gen3, issue #66.

The report: the bulb is detected, but there is no on/off and no colour. The
attached diagnostics held no device status, so every payload here is built
from Shelly's own documentation, and each one says which part is verbatim:

* ``rgbcct:0`` — the ``RGBCCT.GetStatus`` example of the Gen2+ API
  (shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/RGBCCT), verbatim.
  The device page (…/gen2/Devices/Gen3/ShellyRGBCCTBulbG3) lists exactly one
  ``rgbcct:0`` as the bulb's light.
* ``cct:0`` — Duo Bulb Gen3 (…/Devices/Gen3/ShellyDuoBulbG3), fields from the
  CCT component's status table.
* ``rgbw:0`` / ``rgb:0`` — fields from the RGBW / RGB status tables.
* ``wifi`` / ``sys`` — the ordinary Gen2+ shape, not from any report.

Commands: the documented Cloud Control API v2 ``set/light`` endpoint
(…/cloud-control-api/communication-v2), whose parameters are split by mode —
``white``: ``temperature`` + ``brightness``; ``color``: ``red``/``green``/
``blue``/``white`` + ``gain``. The mapping from Home Assistant's arguments
follows the native integration's ``RpcShellyLightBase.async_turn_on``.
"""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy import light as light_platform
from custom_components.shelly_cloud_diy import sensor as sensor_platform
from custom_components.shelly_cloud_diy.api import cloud_control
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudControl,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.const import DOMAIN, is_gen2_status
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.diagnostics import _coverage_diagnostics

BULB = "b48a0a123db4"  # the MAC in the docs' own examples

# RGBCCT.GetStatus example, verbatim from the Gen2+ API docs.
DOC_RGBCCT = {
    "id": 0,
    "source": "timer",
    "tag": None,
    "mode": "rgb",
    "output": True,
    "brightness": 50,
    "rgb": [0, 0, 127],
    "ct": 4600,
    "timer_started_at": 1626942399.36,
    "timer_duration": 60,
    "transition": {
        "target": {"output": True, "brightness": 50, "rgb": [20, 30, 40], "ct": 6500},
        "started_at": 1626942399.36,
        "duration": 20,
    },
    "aenergy": {"total": 0.55},
    "apower": 2,
}


def bulb_status(**rgbcct: Any) -> dict[str, Any]:
    """The bulb's poll payload; ``rgbcct`` overrides fields of ``rgbcct:0``."""
    component = {**copy.deepcopy(DOC_RGBCCT), **rgbcct}
    for key in [k for k, v in rgbcct.items() if v is _DROP]:
        component.pop(key)
    return {
        "rgbcct:0": component,
        # Not from any report: the ordinary Gen2+ blocks.
        "wifi": {"sta_ip": "192.0.2.20", "status": "got ip", "rssi": -58},
        "sys": {"mac": "B48A0A123DB4", "available_updates": {}},
        "_updated": "2026-12-09 10:00:00",
        "serial": 1,
    }


_DROP = object()


class _Coordinator:
    def __init__(self, devices: dict[str, dict[str, Any]]) -> None:
        self.devices = {
            did: {"status": status, "online": True} for did, status in devices.items()
        }
        self.data = self.devices
        self.last_update_success = True
        self.light_calls: list[tuple[str, int, dict]] = []
        self.sent: list[dict] = []

    def is_enabled(self, _device_id: str) -> bool:
        return True

    async def async_set_light(self, device_id: str, channel: int, command: dict) -> None:
        self.light_calls.append((device_id, channel, command))

    async def send_command(self, **kwargs: Any) -> dict:  # must stay unused
        self.sent.append(kwargs)
        return {"data": {"isok": True}}


def lights(devices: dict[str, dict[str, Any]], monkeypatch) -> tuple[_Coordinator, dict]:
    """Run the real light platform setup; return coordinator and entities by uid."""
    coord = _Coordinator(devices)
    monkeypatch.setattr(light_platform, "async_dispatcher_connect", lambda *a: None)
    entry = SimpleNamespace(entry_id="e1", async_on_unload=lambda *_: None)
    hass = SimpleNamespace(data={DOMAIN: {"e1": coord}})
    added: list[Any] = []
    asyncio.run(
        light_platform.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    )
    for entity in added:
        entity.async_write_ha_state = lambda: None  # no hass in a unit test
    return coord, {e.unique_id: e for e in added}


def bulb(monkeypatch, **rgbcct: Any) -> tuple[_Coordinator, Any]:
    coord, ents = lights({BULB: bulb_status(**rgbcct)}, monkeypatch)
    assert list(ents) == [f"{BULB}_rgbcct_0"]
    return coord, ents[f"{BULB}_rgbcct_0"]


def sent(coord: _Coordinator) -> list[dict]:
    assert all(did == BULB and ch == 0 for did, ch, _ in coord.light_calls)
    return [cmd for _, _, cmd in coord.light_calls]


# ── Entities ──────────────────────────────────────────────────────────


def test_the_bulb_gets_one_colour_light(monkeypatch) -> None:
    _, light = bulb(monkeypatch)
    assert light.name == "Light"
    assert light.supported_color_modes == {ColorMode.RGB, ColorMode.COLOR_TEMP}
    assert (light.min_color_temp_kelvin, light.max_color_temp_kelvin) == (2700, 6500)


def test_a_payload_that_is_not_an_object_builds_nothing(monkeypatch) -> None:
    status = bulb_status()
    status["rgbcct:0"] = None
    _, ents = lights({BULB: status}, monkeypatch)
    assert ents == {}


def test_each_kind_gets_its_own_colour_modes_and_id(monkeypatch) -> None:
    devices = {
        "aa0000000001": {"cct:0": {"id": 0, "output": True, "brightness": 30, "ct": 3000}},
        "aa0000000002": {"rgbw:0": {"id": 0, "output": True, "brightness": 70,
                                    "rgb": [255, 0, 0], "white": 40}},
        "aa0000000003": {"rgb:1": {"id": 1, "output": False, "brightness": 10,
                                   "rgb": [1, 2, 3]}},
    }
    _, ents = lights(devices, monkeypatch)
    assert {uid: (e.name, e.supported_color_modes, e.color_mode) for uid, e in ents.items()} == {
        "aa0000000001_cct_0": ("Light", {ColorMode.COLOR_TEMP}, ColorMode.COLOR_TEMP),
        "aa0000000002_rgbw_0": ("Light", {ColorMode.RGBW}, ColorMode.RGBW),
        "aa0000000003_rgb_1": ("Light 2", {ColorMode.RGB}, ColorMode.RGB),
    }
    assert ents["aa0000000001_cct_0"].color_temp_kelvin == 3000
    assert ents["aa0000000002_rgbw_0"].rgbw_color == (255, 0, 0, 40)
    assert ents["aa0000000003_rgb_1"].rgb_color == (1, 2, 3)
    assert ents["aa0000000003_rgb_1"].is_on is False


def test_colour_ids_live_apart_from_plain_light_ids(monkeypatch) -> None:
    """``light:0`` and ``rgb:0`` on one device: two entities, not one.

    No documented device carries both, so this guards the id space rather
    than a payload: a colour light must never be swallowed by — or take
    over — the ``<device>_light_<N>`` id a plain light already owns.
    """
    status = {
        "light:0": {"id": 0, "output": True, "brightness": 50},
        "rgb:0": {"id": 0, "output": True, "brightness": 50, "rgb": [1, 2, 3]},
    }
    _, ents = lights({"aa0000000009": status}, monkeypatch)
    assert sorted(ents) == ["aa0000000009_light_0", "aa0000000009_rgb_0"]
    # Two light components, so the colour one names its kind; the plain
    # light keeps the name it always had.
    assert ents["aa0000000009_light_0"].name == "Light"
    assert ents["aa0000000009_rgb_0"].name == "RGB light"


def test_mixed_colour_components_name_their_kind(monkeypatch) -> None:
    status = {
        "rgb:0": {"id": 0, "output": True, "brightness": 50, "rgb": [1, 2, 3]},
        "cct:0": {"id": 0, "output": True, "brightness": 50, "ct": 3000},
        "cct:1": {"id": 1, "output": True, "brightness": 50, "ct": 3000},
    }
    _, ents = lights({"aa000000000a": status}, monkeypatch)
    assert {uid: e.name for uid, e in ents.items()} == {
        "aa000000000a_rgb_0": "RGB light",
        "aa000000000a_cct_0": "CCT light",
        "aa000000000a_cct_1": "CCT light 2",
    }


def test_a_payload_that_is_not_an_object_does_not_count_as_a_light(monkeypatch) -> None:
    """Negative control for the kind names: the second key is unreadable."""
    status = {
        "rgbcct:0": copy.deepcopy(DOC_RGBCCT),
        "rgb:0": None,
    }
    _, ents = lights({BULB: status}, monkeypatch)
    assert {uid: e.name for uid, e in ents.items()} == {f"{BULB}_rgbcct_0": "Light"}


def test_the_bulb_gets_power_and_energy_sensors(monkeypatch) -> None:
    status = bulb_status()
    built = sensor_platform._create_rpc_sensors(BULB, status, set(), None)
    uids = {e.unique_id for e in built}
    # Same id scheme as the existing ``switch:0`` metering sensors.
    assert {f"{BULB}_rgbcct:0_apower", f"{BULB}_rgbcct:0_aenergy"} <= uids
    # The doc example carries no voltage/current/temperature: none invented.
    assert not {u for u in uids if u.startswith(f"{BULB}_rgbcct:0_")} - {
        f"{BULB}_rgbcct:0_apower", f"{BULB}_rgbcct:0_aenergy"}


def test_diagnostics_no_longer_report_the_bulb_light_as_a_gap() -> None:
    report = _coverage_diagnostics(None, BULB, bulb_status())
    assert "rgbcct:0" in report["covered_keys"]
    assert report["generation"] != "G1"


def test_a_bulb_without_a_wifi_block_is_still_gen2() -> None:
    """The structural rule alone: drop ``wifi``, keep ``rgbcct:0``."""
    status = bulb_status()
    del status["wifi"]
    assert is_gen2_status(status) is True
    # Negative control, one variable: the colour component goes too.
    del status["rgbcct:0"]
    assert is_gen2_status(status) is False


# ── State ─────────────────────────────────────────────────────────────


def test_rgb_mode_state_is_read_as_documented(monkeypatch) -> None:
    _, light = bulb(monkeypatch)
    assert light.is_on is True
    assert light.color_mode == ColorMode.RGB
    assert light.brightness == 128  # 50 %
    assert light.rgb_color == (0, 0, 127)
    assert light.color_temp_kelvin is None, "ct is not valid in rgb mode"


def test_cct_mode_state_is_read_as_documented(monkeypatch) -> None:
    """Same payload, only ``mode`` changed."""
    _, light = bulb(monkeypatch, mode="cct")
    assert light.color_mode == ColorMode.COLOR_TEMP
    assert light.color_temp_kelvin == 4600
    assert light.rgb_color is None, "rgb is not valid in cct mode"
    assert light.brightness == 128


def test_off_is_off(monkeypatch) -> None:
    _, light = bulb(monkeypatch, output=False)
    assert light.is_on is False


@pytest.mark.parametrize(
    ("field", "value", "reader"),
    [
        ("output", _DROP, "is_on"),
        ("brightness", _DROP, "brightness"),
        ("rgb", _DROP, "rgb_color"),
        ("rgb", [1, 2], "rgb_color"),
        ("rgb", "red", "rgb_color"),
        ("brightness", True, "brightness"),
    ],
)
def test_a_missing_or_malformed_field_reads_as_unknown(
    monkeypatch, field: str, value: Any, reader: str
) -> None:
    _, light = bulb(monkeypatch, **{field: value})
    assert getattr(light, reader) is None


def test_a_missing_ct_in_cct_mode_reads_as_unknown(monkeypatch) -> None:
    _, light = bulb(monkeypatch, mode="cct", ct=_DROP)
    assert light.color_temp_kelvin is None


def test_a_missing_mode_reads_as_rgb(monkeypatch) -> None:
    _, light = bulb(monkeypatch, mode=_DROP)
    assert light.color_mode == ColorMode.RGB


def test_the_light_does_not_depend_on_cloud_control(monkeypatch) -> None:
    """``set/light`` is plain HTTP: no relay, so no relay in availability."""
    coord, light = bulb(monkeypatch)
    coord.cloud_control_connected = False
    assert light.available is True


# ── Commands ──────────────────────────────────────────────────────────


def test_off_and_plain_on(monkeypatch) -> None:
    coord, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_off())
    asyncio.run(light.async_turn_on())
    assert sent(coord) == [{"on": False}, {"on": True}]
    assert coord.sent == [], "never through the v1 light path"


def test_brightness_in_rgb_mode_is_gain(monkeypatch) -> None:
    coord, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_on(brightness=128))
    assert sent(coord) == [{"on": True, "gain": 50}]


def test_brightness_in_cct_mode_is_brightness(monkeypatch) -> None:
    """Negative control for the one above: only the bulb's ``mode`` differs."""
    coord, light = bulb(monkeypatch, mode="cct")
    asyncio.run(light.async_turn_on(brightness=128))
    assert sent(coord) == [{"on": True, "brightness": 50}]


def test_the_lowest_brightness_is_never_zero(monkeypatch) -> None:
    coord, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_on(brightness=1))
    assert sent(coord) == [{"on": True, "gain": 1}]


def test_a_colour_switches_to_colour_mode(monkeypatch) -> None:
    coord, light = bulb(monkeypatch, mode="cct")
    asyncio.run(light.async_turn_on(rgb_color=(255, 64, 0), brightness=255))
    assert sent(coord) == [
        {"on": True, "red": 255, "green": 64, "blue": 0, "mode": "color", "gain": 100}
    ]


def test_a_colour_temperature_switches_to_white_mode(monkeypatch) -> None:
    coord, light = bulb(monkeypatch)  # currently rgb
    asyncio.run(light.async_turn_on(color_temp_kelvin=4000, brightness=64))
    assert sent(coord) == [
        {"on": True, "temperature": 4000, "mode": "white", "brightness": 25}
    ]


@pytest.mark.parametrize(("asked", "sent_k"), [(9000, 6500), (2000, 2700)])
def test_a_colour_temperature_is_kept_in_the_bulb_range(
    monkeypatch, asked: int, sent_k: int
) -> None:
    coord, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_on(color_temp_kelvin=asked))
    assert sent(coord)[0]["temperature"] == sent_k


def test_single_mode_components_never_send_a_mode(monkeypatch) -> None:
    devices = {
        "aa0000000001": {"cct:0": {"id": 0, "output": True, "brightness": 30, "ct": 3000}},
        "aa0000000002": {"rgbw:0": {"id": 0, "output": True, "brightness": 70,
                                    "rgb": [255, 0, 0], "white": 40}},
        "aa0000000003": {"rgb:1": {"id": 1, "output": False, "brightness": 10,
                                   "rgb": [1, 2, 3]}},
    }
    coord, ents = lights(devices, monkeypatch)
    asyncio.run(ents["aa0000000001_cct_0"].async_turn_on(
        color_temp_kelvin=5000, brightness=255))
    asyncio.run(ents["aa0000000002_rgbw_0"].async_turn_on(
        rgbw_color=(1, 2, 3, 4), brightness=255))
    asyncio.run(ents["aa0000000003_rgb_1"].async_turn_on(rgb_color=(9, 8, 7)))
    assert coord.light_calls == [
        ("aa0000000001", 0, {"on": True, "temperature": 5000, "brightness": 100}),
        ("aa0000000002", 0, {"on": True, "red": 1, "green": 2, "blue": 3,
                             "white": 4, "gain": 100}),
        ("aa0000000003", 1, {"on": True, "red": 9, "green": 8, "blue": 7}),
    ]


# ── Coordinator ───────────────────────────────────────────────────────


class _Api:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self._error = error

    async def light_set(self, device_id: str, **kwargs: Any) -> dict:
        self.calls.append((device_id, kwargs))
        if self._error:
            raise self._error
        return {}


def _coordinator(api: _Api, monkeypatch) -> tuple[ShellyCloudCoordinator, list]:
    coordinator = object.__new__(ShellyCloudCoordinator)
    coordinator._api = api
    coordinator.hass = None
    scheduled: list = []
    monkeypatch.setattr(
        coordinator_module, "async_call_later",
        lambda hass, delay, action: scheduled.append(delay),
    )
    return coordinator, scheduled


def test_the_coordinator_sends_and_asks_the_poll(monkeypatch) -> None:
    api = _Api()
    coordinator, scheduled = _coordinator(api, monkeypatch)
    asyncio.run(coordinator.async_set_light(BULB, 0, {"on": True, "gain": 5}))
    assert api.calls == [(BULB, {"channel": 0, "on": True, "gain": 5})]
    assert scheduled == [coordinator_module.POST_COMMAND_REFRESH_DELAY]


def test_a_refused_command_raises_instead_of_being_logged(monkeypatch) -> None:
    api = _Api(ShellyCloudTransportError("Shelly Cloud answered HTTP 400"))
    coordinator, scheduled = _coordinator(api, monkeypatch)
    with pytest.raises(HomeAssistantError, match="HTTP 400"):
        asyncio.run(coordinator.async_set_light(BULB, 0, {"on": True}))
    assert scheduled == []


# ── HTTP client ───────────────────────────────────────────────────────


FAKE_KEY = "FAKE-AUTH-KEY-not-a-real-credential-0066"  # noqa: S105


def _client(monkeypatch) -> tuple[ShellyCloudControl, list]:
    client = ShellyCloudControl(None, "shelly-42-eu.shelly.cloud", FAKE_KEY)  # type: ignore[arg-type]
    calls: list = []

    async def _post_json(
        path: str, payload: dict, params: dict | None = None, *, command: bool = False
    ) -> Any:
        assert command is True, "set/light must use the command success rule"
        calls.append((path, payload, params))
        return {}

    monkeypatch.setattr(client, "_post_json", _post_json)
    return client, calls


def test_set_light_is_the_documented_request(monkeypatch) -> None:
    client, calls = _client(monkeypatch)
    asyncio.run(client.light_set(BULB, channel=0, on=True, mode="white",
                                 temperature=4000, brightness=25))
    assert calls == [(
        "/v2/devices/api/set/light",
        {"id": BULB, "channel": 0, "on": True, "mode": "white",
         "temperature": 4000, "brightness": 25},
        {"auth_key": FAKE_KEY},
    )]


def test_unset_parameters_are_not_sent(monkeypatch) -> None:
    client, calls = _client(monkeypatch)
    asyncio.run(client.light_set(BULB, on=False))
    assert calls[0][1] == {"id": BULB, "channel": 0, "on": False}


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"mode": "rgb"},
        {"temperature": 2600},
        {"temperature": 7001},
        {"brightness": 101},
        {"gain": -1},
        {"red": 256},
        {"white": 256},
    ],
)
def test_out_of_range_commands_are_refused_before_sending(monkeypatch, kwargs) -> None:
    client, calls = _client(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(client.light_set(BULB, **kwargs))
    assert calls == []


def test_the_edges_of_the_documented_ranges_are_accepted(monkeypatch) -> None:
    client, calls = _client(monkeypatch)
    asyncio.run(client.light_set(BULB, temperature=2700, brightness=0, gain=100,
                                 red=255, white=0, mode="color"))
    asyncio.run(client.light_set(BULB, temperature=7000))
    assert len(calls) == 2


# ── Optimistic state after an accepted command (review of #66) ───────


def test_an_accepted_colour_shows_at_once(monkeypatch) -> None:
    _, light = bulb(monkeypatch, mode="cct", output=False)
    asyncio.run(light.async_turn_on(rgb_color=(255, 64, 0), brightness=255))
    assert light.is_on is True
    assert light.color_mode == ColorMode.RGB
    assert light.rgb_color == (255, 64, 0)
    assert light.brightness == 255


def test_an_accepted_colour_temperature_shows_at_once(monkeypatch) -> None:
    _, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_on(color_temp_kelvin=3000, brightness=64))
    assert light.color_mode == ColorMode.COLOR_TEMP
    assert light.color_temp_kelvin == 3000
    assert light.brightness == _pct(25)


def test_an_accepted_off_shows_at_once(monkeypatch) -> None:
    _, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_off())
    assert light.is_on is False


def test_a_refused_command_leaves_the_state_alone(monkeypatch) -> None:
    """Negative control: the same off, but the coordinator raises."""
    coord, light = bulb(monkeypatch)

    async def _refuse(*_: Any) -> None:
        raise HomeAssistantError("refused")

    coord.async_set_light = _refuse
    with pytest.raises(HomeAssistantError):
        asyncio.run(light.async_turn_off())
    assert light.is_on is True


def test_an_ignored_command_snaps_back_after_the_grace_window(monkeypatch) -> None:
    """The cloud said yes, the bulb did nothing: the poll wins in the end."""
    from custom_components.shelly_cloud_diy.entities import base

    now = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: now[0])
    _, light = bulb(monkeypatch)
    asyncio.run(light.async_turn_off())
    assert light.is_on is False
    now[0] += base.OPTIMISTIC_GRACE_S
    assert light.is_on is True, "the bulb still reports on, so on it is"


def _pct(percent: int) -> int:
    return round(255 * percent / 100)


# ── Reauthentication (review of #66) ──────────────────────────────────


@pytest.mark.parametrize("confirmed", [True, False])
def test_only_a_refusal_naming_the_key_asks_for_a_new_one(monkeypatch, confirmed) -> None:
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.shelly_cloud_diy.api.cloud_control import ShellyCloudAuthError

    api = _Api(ShellyCloudAuthError("refused", confirmed=confirmed, status=401))
    coordinator, scheduled = _coordinator(api, monkeypatch)
    reauth: list = []
    coordinator._entry = SimpleNamespace(async_start_reauth=lambda hass: reauth.append(hass))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coordinator.async_set_light(BULB, 0, {"on": True}))
    # A plain error either way: ConfigEntryAuthFailed from a service call
    # opens no reauth dialog, so the flow is started explicitly instead.
    assert not isinstance(excinfo.value, ConfigEntryAuthFailed)
    assert len(reauth) == (1 if confirmed else 0)
    assert scheduled == []


def test_a_non_json_2xx_through_the_real_client_is_success(monkeypatch) -> None:
    """End to end from the HTTP answer: "OK" must not become an error."""

    class _Resp:
        status = 200

        async def text(self, encoding: Any = None, errors: str = "strict") -> str:  # aiohttp signature
            return "OK"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    session = SimpleNamespace(post=lambda *a, **k: _Resp())
    client = ShellyCloudControl(session, "shelly-42-eu.shelly.cloud", FAKE_KEY)  # type: ignore[arg-type]
    coordinator, scheduled = _coordinator(client, monkeypatch)  # type: ignore[arg-type]
    asyncio.run(coordinator.async_set_light(BULB, 0, {"on": True}))
    assert scheduled == [coordinator_module.POST_COMMAND_REFRESH_DELAY]
