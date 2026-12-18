"""Live ``helpers.storage.Store`` tests for the device-id inventory.

``tests/test_device_id_store.py`` drives the inventory against a fake store.
This file checks the three things only the real ``Store`` can answer:

* a change is written by the DELAYED save, not immediately;
* a new instance on the same key ("after a restart") loads what was written;
* the unload flush cancels the pending delayed write, so deleting the entry
  really deletes the file — without it, the pending write lands afterwards
  and recreates it.

Needs ``pytest-homeassistant-custom-component`` (third venv, HA 2025.1.4),
skipped elsewhere. Run like the other harness file::

    ~/.venvs/shelly-diy-harness/bin/python -m pytest \\
        tests/test_device_id_store_harness.py \\
        -p pytest_homeassistant_custom_component -o asyncio_mode=auto

``hass_storage`` is the plugin's in-memory stand-in for ``.storage``; the
real ``Store`` writes through it. ``Store.__init__``/``async_load``/
``async_delay_save``/``async_save``/``async_remove`` were compared between
2025.1.4, 2025.11.0 and 2026.7.2: same names, same parameters used here
(2026.x adds keyword-only ``max_readable_version``/``serialize_in_event_loop``,
not used).
"""
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip(
    "pytest_homeassistant_custom_component",
    reason="live storage harness venv not present in this environment",
)

from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.shelly_cloud_diy import async_remove_entry  # noqa: E402
from custom_components.shelly_cloud_diy.const import DOMAIN  # noqa: E402
from custom_components.shelly_cloud_diy.device_id_store import (  # noqa: E402
    SAVE_DELAY_S,
    DeviceIdStore,
    storage_key,
)

pytestmark = pytest.mark.asyncio

ENTRY = "entry_one"
GEN3 = "ecda3bc59ec8"
BLU = "XB1234567890"
STATUS = {
    GEN3: {"sys": {"uptime": 1}, "switch:0": {"output": True}, "code": "S3SW"},
    BLU: {"_dev_info": {"gen": "GBLE", "code": "SBHT-003C"}, "_updated": "x"},
}


async def _elapse(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_change_is_written_by_the_delayed_save(
    hass: HomeAssistant, hass_storage: dict
) -> None:
    inv = DeviceIdStore(hass, ENTRY)
    await inv.async_load()
    inv.merge_poll(STATUS)
    await hass.async_block_till_done()
    assert storage_key(ENTRY) not in hass_storage  # not yet: delayed
    await _elapse(hass, SAVE_DELAY_S + 1)
    written = hass_storage[storage_key(ENTRY)]
    assert written["version"] == 1
    assert set(written["data"]["devices"]) == {GEN3, BLU}


async def test_restart_loads_what_was_written(
    hass: HomeAssistant, hass_storage: dict
) -> None:
    inv = DeviceIdStore(hass, ENTRY)
    await inv.async_load()
    inv.merge_poll(STATUS)
    await inv.async_flush()

    again = DeviceIdStore(hass, ENTRY)
    await again.async_load()
    assert again.ids == frozenset({GEN3, BLU})
    assert again.get(BLU)["gen"] == "GBLE"

    other = DeviceIdStore(hass, "entry_two")
    await other.async_load()
    assert other.ids == frozenset()


async def test_flush_then_remove_leaves_no_file(
    hass: HomeAssistant, hass_storage: dict
) -> None:
    inv = DeviceIdStore(hass, ENTRY)
    await inv.async_load()
    inv.merge_poll(STATUS)
    await inv.async_flush()  # what async_unload_entry does
    entry = MockConfigEntry(domain=DOMAIN, entry_id=ENTRY)
    await async_remove_entry(hass, entry)
    assert storage_key(ENTRY) not in hass_storage
    await _elapse(hass, SAVE_DELAY_S + 1)
    assert storage_key(ENTRY) not in hass_storage


async def test_without_flush_the_pending_write_recreates_it(
    hass: HomeAssistant, hass_storage: dict
) -> None:
    """Negative control of the test above: only the flush is left out."""
    inv = DeviceIdStore(hass, ENTRY)
    await inv.async_load()
    inv.merge_poll(STATUS)
    entry = MockConfigEntry(domain=DOMAIN, entry_id=ENTRY)
    await async_remove_entry(hass, entry)
    assert storage_key(ENTRY) not in hass_storage
    await _elapse(hass, SAVE_DELAY_S + 1)
    assert storage_key(ENTRY) in hass_storage
