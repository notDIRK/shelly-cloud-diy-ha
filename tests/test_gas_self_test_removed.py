"""The Shelly Gas "Self-Test" button is gone, and so is its leftover entity.

The button sent ``cmd="self_test"`` through ``send_command``, which only knows
``relay`` / ``light`` / ``roller`` — so every press ended in "Unknown command"
and nothing was sent. The Shelly Cloud Control API documents no gas self-test
command (v1, v2 and the cloud relay alike); only the Gen1 *local* API has
``GET /self_test``. Undocumented means it does not exist for this
integration, so the button is removed rather than repaired.

Users who had the button would otherwise keep a "no longer provided" entity.
The button platform removes it from the entity registry — this entry's
button with that unique id only. Mute / Unmute stay as they were.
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


def test_no_self_test_button_is_created_and_mute_unmute_stay(monkeypatch) -> None:
    added = _setup(monkeypatch, _Registry([]))
    uids = sorted(e.unique_id for e in added)
    assert uids == [f"{GAS}_gas_mute", f"{GAS}_gas_unmute"]
    names = {e.unique_id: e.name for e in added}
    assert names[f"{GAS}_gas_mute"] == "Mute Alarm"
    assert names[f"{GAS}_gas_unmute"] == "Unmute Alarm"
    assert not hasattr(button_platform, "ShellyGasSelfTestButton")


def test_the_leftover_self_test_entity_of_this_entry_is_removed(monkeypatch) -> None:
    registry = _Registry(
        [
            # This entry's stale button: goes.
            _reg_entry("button.gas_self_test", f"{GAS}_gas_self_test"),
            # This entry's live buttons: stay.
            _reg_entry("button.gas_mute_alarm", f"{GAS}_gas_mute"),
            _reg_entry("button.gas_unmute_alarm", f"{GAS}_gas_unmute"),
            # Another entry of this integration (a second account): stays.
            _reg_entry("button.other_gas_self_test", "ddeeff001122_gas_self_test", "e2"),
            # Same entry, another platform with a look-alike id: stays.
            _reg_entry("sensor.gas_self_test", f"{GAS}_gas_self_test"),
            # Same entry id, but owned by a different integration: stays.
            _reg_entry(
                "button.foreign_gas_self_test", f"{GAS}_gas_self_test", platform="other"
            ),
        ]
    )
    _setup(monkeypatch, registry)
    assert registry.removed == ["button.gas_self_test"]


def test_nothing_is_removed_when_there_is_no_leftover(monkeypatch) -> None:
    """Negative control: a clean registry stays untouched."""
    registry = _Registry([_reg_entry("button.gas_mute_alarm", f"{GAS}_gas_mute")])
    _setup(monkeypatch, registry)
    assert registry.removed == []
