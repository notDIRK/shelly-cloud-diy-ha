"""The Shelly Gas buttons are gone, and so are their leftover entities.

**Self-Test** sent ``cmd="self_test"`` through ``send_command``, which only
knows ``relay`` / ``light`` / ``roller`` — every press ended in "Unknown
command" and nothing was sent. The Shelly Cloud Control API documents no gas
self-test command; only the Gen1 *local* API has ``GET /self_test``.

**Mute Alarm / Unmute Alarm** sent a *relay* on/off command to the gas
sensor. The Cloud Control API documents no gas mute/unmute command either,
and what a relay command does on a gas device is unknown — it might switch
an attached gas valve. (Decision D-b6b.)

Undocumented means it does not exist for this integration, so all three are
removed rather than repaired. Users who had them would otherwise keep
"no longer provided" entities; the button platform removes them from the
entity registry — this entry's buttons of this integration only.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.shelly_cloud_diy import button as button_platform
from custom_components.shelly_cloud_diy.const import DOMAIN

GAS = "c8c9a3aabbcc"
GAS_STATUS = {
    "gas_sensor": {"alarm_state": "none", "self_test_state": "not_completed"},
    "concentration": {"ppm": 0, "is_valid": True},
    "valves": [{"state": "opened"}],
}
REMOVED_SUFFIXES = ("_gas_self_test", "_gas_mute", "_gas_unmute")


class _Coordinator:
    def __init__(self) -> None:
        self.devices = {GAS: {"status": GAS_STATUS, "online": True}}
        self.data = self.devices
        self.last_update_success = True

    def is_enabled(self, _device_id: str) -> bool:
        return True


class _Entities:
    def __init__(self, entries: list[Any]) -> None:
        self._entries = entries

    def get_entries_for_config_entry_id(self, config_entry_id: str) -> list[Any]:
        return [e for e in self._entries if e.config_entry_id == config_entry_id]


class _Registry:
    """The slice of the entity registry the cleanup reads and writes."""

    def __init__(self, entries: list[Any]) -> None:
        self.entries = list(entries)
        self.entities = _Entities(self.entries)
        self.removed: list[str] = []

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)
        self.entries[:] = [e for e in self.entries if e.entity_id != entity_id]


def _reg_entry(entity_id: str, unique_id: str, entry_id: str = "e1", platform: str = DOMAIN):
    return SimpleNamespace(
        entity_id=entity_id,
        unique_id=unique_id,
        config_entry_id=entry_id,
        platform=platform,
        domain=entity_id.split(".", 1)[0],
    )


def _setup(monkeypatch, registry: _Registry) -> list[Any]:
    monkeypatch.setattr(button_platform, "async_dispatcher_connect", lambda *a: None)
    monkeypatch.setattr(button_platform.er, "async_get", lambda hass: registry)
    coordinator = _Coordinator()
    entry = SimpleNamespace(entry_id="e1", async_on_unload=lambda *_: None)
    hass = SimpleNamespace(data={DOMAIN: {"e1": coordinator}})
    added: list[Any] = []
    asyncio.run(
        button_platform.async_setup_entry(hass, entry, lambda ents: added.extend(ents))
    )
    return added


def test_a_gas_device_gets_no_buttons(monkeypatch) -> None:
    assert _setup(monkeypatch, _Registry([])) == []
    for name in ("ShellyGasSelfTestButton", "ShellyGasMuteButton", "ShellyGasUnmuteButton"):
        assert not hasattr(button_platform, name), name


@pytest.mark.parametrize("suffix", REMOVED_SUFFIXES)
def test_the_leftover_gas_button_of_this_entry_is_removed(monkeypatch, suffix) -> None:
    registry = _Registry(
        [
            # This entry's stale button: goes.
            _reg_entry("button.gas_leftover", f"{GAS}{suffix}"),
            # This entry's live button (a BLU TRV calibrate): stays.
            _reg_entry("button.calibrate", "aabbcc_blutrv:200_calibrate"),
            # Another entry of this integration (a second account): stays.
            _reg_entry("button.other_gas", f"ddeeff001122{suffix}", "e2"),
            # Same entry, another platform with the same suffix: stays.
            _reg_entry("sensor.gas_lookalike", f"{GAS}{suffix}"),
            # Same entry id, but owned by a different integration: stays.
            _reg_entry("button.foreign_gas", f"{GAS}{suffix}", platform="other"),
            # Same entry, a button whose id only resembles it: stays.
            _reg_entry("button.gas_resembling", f"{GAS}{suffix}d"),
        ]
    )
    _setup(monkeypatch, registry)
    assert registry.removed == ["button.gas_leftover"]


def test_all_three_leftovers_go_in_one_setup(monkeypatch) -> None:
    registry = _Registry(
        [_reg_entry(f"button.g{i}", f"{GAS}{s}") for i, s in enumerate(REMOVED_SUFFIXES)]
    )
    _setup(monkeypatch, registry)
    assert sorted(registry.removed) == ["button.g0", "button.g1", "button.g2"]


def test_the_gas_sensors_are_not_buttons_and_stay(monkeypatch) -> None:
    """The gas device's real entities (sensor, binary sensor) are untouched."""
    registry = _Registry(
        [
            _reg_entry("sensor.gas_state", f"{GAS}_gas_sensor_state"),
            _reg_entry("sensor.gas_ppm", f"{GAS}_gas_concentration"),
            _reg_entry("binary_sensor.gas_alarm", f"{GAS}_gas_alarm"),
        ]
    )
    _setup(monkeypatch, registry)
    assert registry.removed == []
