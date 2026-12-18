"""The lights that existed before #66 must come out exactly as they did.

Written and run green against the unmodified ``light.py`` first, then kept
unchanged while the Gen2+ colour lights were added. What is pinned is what a
user would notice: the unique ids (a change would orphan entities and their
history), the names, the colour modes, and the exact command each action
sends through ``send_command``. (That went to the v1 light endpoint until
#79; the coordinator now translates the same action to v2 ``set/light``,
pinned in ``test_v2_control_commands.py``.)

Payload shapes: Gen1 RGBW2 per the Gen1 API (``lights`` list, ``mode``,
``gain``, ``red``/``green``/``blue``/``white``) — the #6 shape; Gen2 ``light:N``
verbatim from the recorded account snapshot (Plus RGBW PM in light profile).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.light import ColorMode

from custom_components.shelly_cloud_diy import light as light_platform
from custom_components.shelly_cloud_diy.const import DOMAIN

GEN1_ID = "e8db84aabb01"
GEN2_ID = "d8132add92f8"

GEN1_RGBW2_COLOR = {
    "lights": [
        {"ison": True, "mode": "color", "red": 255, "green": 10, "blue": 0,
         "white": 0, "gain": 40, "effect": 0},
    ],
    "wifi_sta": {"connected": True, "rssi": -60},
}
GEN1_RGBW2_WHITE = {
    "lights": [
        {"ison": False, "mode": "white", "brightness": 30},
        {"ison": True, "mode": "white", "brightness": 80},
    ],
    "wifi_sta": {"connected": True, "rssi": -60},
}
# Verbatim from .planning/messungen/snapshot.json (light:0, light:1).
GEN2_LIGHTS = {
    "light:0": {"id": 0, "source": "SHC", "output": False, "brightness": 50,
                "temperature": {"tC": 55.5, "tF": 131.9}, "voltage": 25.1,
                "flags": ["uncalibrated"], "_attrs": {"inputs": [0]}},
    "light:1": {"id": 1, "source": "init", "output": False, "brightness": 50,
                "temperature": {"tC": 55.5, "tF": 131.9}, "voltage": 25.1,
                "flags": ["uncalibrated"], "_attrs": {"inputs": [1]}},
    "wifi": {"rssi": -55},
}


class _Coordinator:
    def __init__(self, devices: dict[str, dict[str, Any]]) -> None:
        self.devices = {
            did: {"status": status, "online": True} for did, status in devices.items()
        }
        self.data = self.devices
        self.last_update_success = True
        self.sent: list[dict[str, Any]] = []
        self.light_calls: list[tuple] = []

    def is_enabled(self, _device_id: str) -> bool:
        return True

    async def send_command(self, **kwargs: Any) -> dict:
        self.sent.append(kwargs)
        return {"data": {"isok": True}}

    async def async_set_light(self, *args: Any) -> None:  # must stay unused here
        self.light_calls.append(args)


def build(coordinator: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Run the real platform setup and return the entities it adds."""
    monkeypatch.setattr(light_platform, "async_dispatcher_connect", lambda *a: None)
    entry = SimpleNamespace(entry_id="e1", async_on_unload=lambda *_: None)
    hass = SimpleNamespace(data={DOMAIN: {"e1": coordinator}})
    added: list[Any] = []
    asyncio.run(
        light_platform.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    )
    for entity in added:
        entity.async_write_ha_state = lambda: None  # no hass in a unit test
    return added


def _by_uid(entities: list[Any]) -> dict[str, Any]:
    return {e.unique_id: e for e in entities}


def test_the_unique_ids_and_names_are_unchanged(monkeypatch) -> None:
    coord = _Coordinator({GEN1_ID: GEN1_RGBW2_WHITE, GEN2_ID: GEN2_LIGHTS})
    got = {e.unique_id: e.name for e in build(coord, monkeypatch)}
    assert got == {
        f"{GEN1_ID}_light_0": "Light",
        f"{GEN1_ID}_light_1": "Light 2",
        f"{GEN2_ID}_light_0": "Light",
        f"{GEN2_ID}_light_1": "Light 2",
    }


def test_gen1_color_mode_is_rgbw_and_reads_gain(monkeypatch) -> None:
    light = _by_uid(build(_Coordinator({GEN1_ID: GEN1_RGBW2_COLOR}), monkeypatch))[
        f"{GEN1_ID}_light_0"
    ]
    assert light.supported_color_modes == {ColorMode.RGBW}
    assert light.color_mode == ColorMode.RGBW
    assert light.is_on is True
    assert light.brightness == int(40 * 255 / 100)
    assert light.rgbw_color == (255, 10, 0, 0)


def test_gen1_and_gen2_brightness_lights_stay_brightness_only(monkeypatch) -> None:
    ents = _by_uid(
        build(_Coordinator({GEN1_ID: GEN1_RGBW2_WHITE, GEN2_ID: GEN2_LIGHTS}), monkeypatch)
    )
    for uid in (f"{GEN1_ID}_light_1", f"{GEN2_ID}_light_0"):
        assert ents[uid].supported_color_modes == {ColorMode.BRIGHTNESS}
        assert ents[uid].rgbw_color is None
    assert ents[f"{GEN1_ID}_light_1"].brightness == int(80 * 255 / 100)
    assert ents[f"{GEN2_ID}_light_0"].is_on is False
    assert ents[f"{GEN2_ID}_light_0"].brightness == int(50 * 255 / 100)


def test_the_commands_go_through_send_command_as_before(monkeypatch) -> None:
    coord = _Coordinator({GEN1_ID: GEN1_RGBW2_COLOR, GEN2_ID: GEN2_LIGHTS})
    ents = _by_uid(build(coord, monkeypatch))

    asyncio.run(ents[f"{GEN1_ID}_light_0"].async_turn_on(
        brightness=128, rgbw_color=(1, 2, 3, 4)))
    asyncio.run(ents[f"{GEN2_ID}_light_1"].async_turn_on(brightness=255))
    asyncio.run(ents[f"{GEN2_ID}_light_1"].async_turn_off())

    assert coord.sent == [
        {"device_id": GEN1_ID, "cmd": "light", "channel": 0,
         "action": {"on": True, "red": 1, "green": 2, "blue": 3, "white": 4,
                    "gain": 50}},
        {"device_id": GEN2_ID, "cmd": "light", "channel": 1,
         "action": {"on": True, "brightness": 100}},
        {"device_id": GEN2_ID, "cmd": "light", "channel": 1,
         "action": {"on": False}},
    ]
    assert coord.light_calls == [], "the v2 colour path must not touch old lights"
