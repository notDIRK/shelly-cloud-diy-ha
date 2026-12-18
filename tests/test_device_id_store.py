"""Unit tests for the persistent device-id inventory (``device_id_store``).

Why the inventory exists: Shelly marks its v1 Cloud API deprecated, and
``/device/all_status`` is the only documented way to learn which device ids
an account has. The v2 API answers only for ids the caller already knows. So
every id the poll has ever reported is remembered, per config entry, at zero
extra requests — the list a later v2 poll will need.

What these tests pin:

* a poll merges ids with code, generation and first/last seen;
* an id missing from one poll is NOT dropped (``all_status`` omits healthy
  devices spontaneously) — only an explicit removal drops it;
* a removed id is not resurrected by the registry/selection seed, only by
  the account itself reporting it again;
* the 5 s poll does not turn into a disk write every cycle;
* the poll makes no additional HTTP request because of the inventory;
* diagnostics carry counts, never ids.

Each negative control changes exactly one variable against its positive
twin. No running Home Assistant is needed: the persistence layer is a fake
with ``Store``'s interface. The real ``Store`` is exercised in
``test_device_id_store_harness.py``.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.shelly_cloud_diy import coordinator as coordinator_mod
from custom_components.shelly_cloud_diy import device_id_store as store_mod
from custom_components.shelly_cloud_diy.const import DOMAIN
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.device_id_store import (
    LAST_SEEN_RESOLUTION_S,
    SAVE_DELAY_S,
    SOURCE_POLL,
    SOURCE_REGISTRY,
    SOURCE_SELECTION,
    STORAGE_VERSION,
    TOMBSTONE_CAP,
    DeviceIdStore,
    storage_key,
)

GEN3 = "ecda3bc59ec8"
PLUG = "d0ef76c7a454"
BLU = "XB1234567890"
T0 = 1_766_000_000


class FakeStore:
    """``helpers.storage.Store`` as far as the inventory uses it.

    ``backing`` plays the file on disk: shared between instances it survives
    a "restart" (a new ``DeviceIdStore`` on the same key).
    """

    def __init__(self, backing: dict[str, Any] | None = None) -> None:
        self.backing = backing if backing is not None else {}
        self.delay_saves: list[float] = []
        self.pending = None
        self.saves = 0
        self.removed = False

    async def async_load(self) -> Any:
        return self.backing.get("data")

    def async_delay_save(self, data_func: Any, delay: float = 0) -> None:
        self.delay_saves.append(delay)
        self.pending = data_func

    async def async_save(self, data: Any) -> None:
        self.pending = None
        self.saves += 1
        self.backing["data"] = json.loads(json.dumps(data))

    def fire(self) -> None:
        """The delay elapsed: write what the data function returns now."""
        if self.pending is not None:
            self.backing["data"] = json.loads(json.dumps(self.pending()))
            self.pending = None

    async def async_remove(self) -> None:
        self.removed = True
        self.backing.clear()


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _store(backing: dict[str, Any] | None = None, now: float = T0):
    fake = FakeStore(backing)
    clock = Clock(now)
    inv = DeviceIdStore(None, "entry1", store=fake, clock=clock)
    asyncio.run(inv.async_load())
    return inv, fake, clock


def _gen3() -> dict[str, Any]:
    return {
        "sys": {"mac": GEN3.upper(), "uptime": 1},
        "cloud": {"connected": True},
        "switch:0": {"id": 0, "output": True},
        "code": "S3SW-001X16EU",
    }


def _blu() -> dict[str, Any]:
    return {
        "_dev_info": {"id": BLU, "code": "SBHT-003C", "gen": "GBLE", "online": 1},
        "_updated": "2026-12-18 10:00:00",
        "temperature:0": {"id": 0, "tC": 21.0},
    }


# ── Merge ─────────────────────────────────────────────────────────────


def test_poll_merges_ids_with_code_gen_and_times() -> None:
    inv, fake, _ = _store()
    added = inv.merge_poll({GEN3: _gen3(), BLU: _blu()})
    assert added == 2
    assert inv.ids == frozenset({GEN3, BLU})
    rec = inv.get(GEN3)
    assert rec == {
        "code": "S3SW-001X16EU",
        "gen": "G2",
        "first_seen": T0,
        "last_seen": T0,
        "sources": [SOURCE_POLL],
    }
    assert fake.delay_saves == [SAVE_DELAY_S]


def test_bluetooth_ids_are_kept_with_their_generation() -> None:
    """XB ids are exactly the devices v2 cannot list for us — they must stay."""
    inv, _, _ = _store()
    inv.merge_poll({BLU: _blu()})
    assert inv.get(BLU)["gen"] == "GBLE"
    assert inv.get(BLU)["code"] == "SBHT-003C"


def test_non_dict_records_and_non_string_ids_are_skipped() -> None:
    inv, _, _ = _store()
    inv.merge_poll({GEN3: "garbage", 42: {}, PLUG: {}})
    assert inv.ids == frozenset({PLUG})


def test_empty_code_never_overwrites_a_known_code() -> None:
    inv, _, _ = _store()
    inv.merge_poll({GEN3: _gen3()})
    bare = _gen3()
    del bare["code"]
    inv.merge_poll({GEN3: bare})
    assert inv.get(GEN3)["code"] == "S3SW-001X16EU"


def test_empty_status_does_not_overwrite_a_known_generation() -> None:
    """``device_gen({})`` guesses G1 — a guess must not replace a reading."""
    inv, _, _ = _store()
    inv.merge_poll({BLU: _blu()})
    inv.merge_poll({BLU: {}})
    assert inv.get(BLU)["gen"] == "GBLE"


# ── Absence is not removal ────────────────────────────────────────────


def test_poll_without_a_device_keeps_it() -> None:
    inv, _, _ = _store()
    inv.merge_poll({GEN3: _gen3(), PLUG: {}})
    inv.merge_poll({GEN3: _gen3()})
    assert PLUG in inv.ids


def test_explicit_removal_drops_it() -> None:
    """Negative control of the test above: same two polls, plus ``forget``."""
    inv, _, _ = _store()
    inv.merge_poll({GEN3: _gen3(), PLUG: {}})
    inv.forget([PLUG])
    inv.merge_poll({GEN3: _gen3()})
    assert PLUG not in inv.ids


def test_forget_unknown_id_changes_nothing() -> None:
    inv, fake, _ = _store()
    assert inv.forget(["nope"]) == 0
    assert fake.delay_saves == []


# ── Removed ids are not resurrected ───────────────────────────────────


def test_seed_does_not_resurrect_a_removed_id() -> None:
    inv, _, _ = _store()
    inv.merge_poll({PLUG: {}})
    inv.forget([PLUG])
    inv.seed([PLUG], SOURCE_REGISTRY)
    inv.seed([PLUG], SOURCE_SELECTION)
    assert PLUG not in inv.ids


def test_the_account_reporting_it_again_does() -> None:
    """Negative control: same removal, then a poll sighting instead of a seed."""
    inv, _, _ = _store()
    inv.merge_poll({PLUG: {}})
    inv.forget([PLUG])
    inv.merge_poll({PLUG: {}})
    assert PLUG in inv.ids
    # The sighting cleared the tombstone, so a later seed is fine again.
    assert inv.diagnostics(set())["removed_tombstones"] == 0


def test_tombstones_are_capped() -> None:
    inv, _, clock = _store()
    for i in range(TOMBSTONE_CAP + 5):
        clock.now = T0 + i
        did = f"{i:012x}"
        inv.merge_poll({did: {}})
        inv.forget([did])
    assert inv.diagnostics(set())["removed_tombstones"] == TOMBSTONE_CAP
    # The oldest went first: the earliest removals are seedable again.
    inv.seed([f"{0:012x}"], SOURCE_REGISTRY)
    assert f"{0:012x}" in inv.ids
    inv.seed([f"{TOMBSTONE_CAP + 4:012x}"], SOURCE_REGISTRY)
    assert f"{TOMBSTONE_CAP + 4:012x}" not in inv.ids


# ── Seed from registry / selection ────────────────────────────────────


def test_seed_adds_unknown_ids_without_a_sighting() -> None:
    inv, fake, _ = _store()
    assert inv.seed([GEN3, PLUG], SOURCE_REGISTRY) == 2
    rec = inv.get(PLUG)
    assert rec == {
        "code": None,
        "gen": None,
        "first_seen": T0,
        "last_seen": None,
        "sources": [SOURCE_REGISTRY],
    }
    assert fake.delay_saves == [SAVE_DELAY_S]


def test_seed_only_adds_its_source_to_a_polled_id() -> None:
    inv, _, clock = _store()
    inv.merge_poll({GEN3: _gen3()})
    clock.now = T0 + 10
    assert inv.seed([GEN3], SOURCE_SELECTION) == 0
    rec = inv.get(GEN3)
    assert rec["sources"] == sorted([SOURCE_POLL, SOURCE_SELECTION])
    assert rec["first_seen"] == T0 and rec["last_seen"] == T0


def test_seed_ignores_non_strings_and_blanks() -> None:
    inv, _, _ = _store()
    inv.seed([None, "", 5, PLUG], SOURCE_SELECTION)
    assert inv.ids == frozenset({PLUG})


def test_seed_rejects_poll_as_a_source() -> None:
    inv, _, _ = _store()
    with pytest.raises(ValueError):
        inv.seed([PLUG], SOURCE_POLL)


# ── Write frequency ───────────────────────────────────────────────────


def test_an_unchanged_poll_schedules_no_write() -> None:
    inv, fake, clock = _store()
    inv.merge_poll({GEN3: _gen3()})
    fake.delay_saves.clear()
    clock.now = T0 + 5
    inv.merge_poll({GEN3: _gen3()})
    assert fake.delay_saves == []
    assert inv.get(GEN3)["last_seen"] == T0


def test_last_seen_advances_once_per_resolution() -> None:
    """Negative control of the test above: only the elapsed time differs."""
    inv, fake, clock = _store()
    inv.merge_poll({GEN3: _gen3()})
    fake.delay_saves.clear()
    clock.now = T0 + LAST_SEEN_RESOLUTION_S
    inv.merge_poll({GEN3: _gen3()})
    assert fake.delay_saves == [SAVE_DELAY_S]
    assert inv.get(GEN3)["last_seen"] == T0 + LAST_SEEN_RESOLUTION_S


def test_save_delay_is_well_above_the_poll_interval() -> None:
    assert SAVE_DELAY_S >= 60
    assert LAST_SEEN_RESOLUTION_S >= 3600


# ── Persistence ───────────────────────────────────────────────────────


def test_restart_loads_the_inventory() -> None:
    inv, fake, _ = _store()
    inv.merge_poll({GEN3: _gen3(), BLU: _blu()})
    inv.forget([GEN3])
    fake.fire()
    again, _, _ = _store(fake.backing, now=T0 + 99)
    assert again.ids == frozenset({BLU})
    assert again.get(BLU)["gen"] == "GBLE"
    # The tombstone survived the restart too.
    again.seed([GEN3], SOURCE_REGISTRY)
    assert GEN3 not in again.ids


def test_flush_writes_immediately() -> None:
    inv, fake, _ = _store()
    inv.merge_poll({GEN3: _gen3()})
    asyncio.run(inv.async_flush())
    assert fake.saves == 1
    assert GEN3 in fake.backing["data"]["devices"]


def test_flush_without_changes_writes_nothing() -> None:
    inv, fake, _ = _store()
    asyncio.run(inv.async_flush())
    assert fake.saves == 0


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "garbage",
        {"devices": "garbage"},
        {"devices": {GEN3: "garbage", PLUG: {"first_seen": "x", "sources": 5}}},
        {"devices": {}, "removed": {GEN3: "x", PLUG: T0}},
    ],
)
def test_damaged_data_is_tolerated(stored: Any) -> None:
    inv, _, _ = _store({"data": stored} if stored is not None else {})
    # Whatever survived is well-formed and usable.
    inv.merge_poll({BLU: _blu()})
    assert BLU in inv.ids
    for did in inv.ids:
        rec = inv.get(did)
        assert isinstance(rec["first_seen"], int)
        assert isinstance(rec["sources"], list)


def test_storage_key_is_per_entry() -> None:
    assert storage_key("abc") == f"{DOMAIN}.device_ids.abc"
    assert storage_key("abc") != storage_key("abd")
    assert STORAGE_VERSION == 1


def test_remove_store_deletes_the_file(monkeypatch) -> None:
    created: list[tuple[Any, ...]] = []
    fakes: list[FakeStore] = []

    def fake_store(hass, version, key, private=False, **kw):
        created.append((version, key, private))
        fakes.append(FakeStore({"data": {}}))
        return fakes[-1]

    monkeypatch.setattr(store_mod, "Store", fake_store)
    asyncio.run(store_mod.async_remove_store(object(), "entry1"))
    assert created == [(STORAGE_VERSION, storage_key("entry1"), True)]
    assert fakes[0].removed


# ── Diagnostics ───────────────────────────────────────────────────────


def test_diagnostics_counts_without_ids() -> None:
    inv, _, _ = _store()
    inv.merge_poll({GEN3: _gen3(), BLU: _blu()})
    inv.seed([PLUG], SOURCE_SELECTION)
    inv.merge_poll({"aabbccddeeff": {}})
    inv.forget(["aabbccddeeff"])
    out = inv.diagnostics({GEN3, "112233445566"})
    assert out == {
        "stored": 3,
        "seen_by_poll": 2,
        "seed_only": 1,
        "by_gen": {"G2": 1, "GBLE": 1, "unknown": 1},
        "in_snapshot_not_stored": 1,
        "stored_not_in_snapshot": 2,
        "removed_tombstones": 1,
    }
    dumped = json.dumps(out)
    for did in (GEN3, BLU, PLUG, "aabbccddeeff", "112233445566"):
        assert did not in dumped


def test_config_diagnostics_reports_the_store_block() -> None:
    from custom_components.shelly_cloud_diy.diagnostics import _config_diagnostics

    inv, _, _ = _store()
    inv.merge_poll({GEN3: _gen3()})
    entry = SimpleNamespace(
        entry_id="entry1", data={}, options={"create_all_initially": True}
    )
    coord = SimpleNamespace(
        devices={GEN3: {}},
        create_all_initially=True,
        offline_after_s=1800.0,
        relay_fault_detection=True,
        is_enabled=lambda d: True,
        device_id_store=inv,
    )
    out = _config_diagnostics(entry, coord)
    assert out["device_id_store"]["stored"] == 1
    assert GEN3 not in json.dumps(out)


def test_config_diagnostics_without_store() -> None:
    """Negative control: same coordinator, only the store attribute missing."""
    from custom_components.shelly_cloud_diy.diagnostics import _config_diagnostics

    entry = SimpleNamespace(
        entry_id="entry1", data={}, options={"create_all_initially": True}
    )
    coord = SimpleNamespace(
        devices={GEN3: {}},
        create_all_initially=True,
        offline_after_s=1800.0,
        relay_fault_detection=True,
        is_enabled=lambda d: True,
    )
    assert _config_diagnostics(entry, coord)["device_id_store"] is None
    assert _config_diagnostics(entry, None)["device_id_store"] is None


# ── The poll: merged, and not one request more ────────────────────────


@pytest.fixture
def _inert_repair_issues(monkeypatch):
    for name, fn in {
        "async_manage_rate_limit_issue": lambda hass, entry, *, active: None,
        "async_manage_missing_devices_issue": (
            lambda hass, entry, *, active, missing, names: None
        ),
        "async_manage_account_moved_issue": (
            lambda hass, entry, *, active, missing_count, known_count, server_uri: None
        ),
        "async_manage_relay_fault_issue": (
            lambda hass, entry, *, active, faults, names: None
        ),
        "async_manage_device_health_issue": (
            lambda hass, entry, *, active, findings, names: None
        ),
    }.items():
        monkeypatch.setattr(coordinator_mod, name, fn)
    # Newly seen devices are announced to the platforms; there are none here.
    monkeypatch.setattr(coordinator_mod, "async_dispatcher_send", lambda *a: None)


class _CountingApi:
    """Records every attribute the coordinator touches on the API."""

    def __init__(self, devices_status: dict[str, Any], fail: bool = False) -> None:
        self._devices_status = devices_status
        self._fail = fail
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        if name != "get_all_status":
            raise AttributeError(name)

        async def get_all_status() -> dict[str, Any]:
            if self._fail:
                raise coordinator_mod.ShellyCloudTransportError("down")
            return {"devices_status": self._devices_status}

        return get_all_status


class _StubHass:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.tasks: list[Any] = []

    def async_create_task(self, coro: Any) -> None:
        # The follow-up lookups are separate requests with their own pacing;
        # count them so the test can prove the inventory adds none.
        self.tasks.append(coro.cr_code.co_name)
        coro.close()


def _coordinator(api: _CountingApi, store: DeviceIdStore | None):
    coord = object.__new__(ShellyCloudCoordinator)
    coord._api = api
    coord.hass = _StubHass()
    coord._entry = SimpleNamespace(options={"create_all_initially": True})
    coord.devices = {}
    coord._known_device_ids = set()
    # Pretend names and configs are resolved so no follow-up lookup is
    # scheduled — the request count is then the poll's alone.
    coord.device_names = {}
    coord._names_attempted = {GEN3, BLU, PLUG}
    coord._name_lookup_in_flight = False
    coord.virtual_configs = {}
    coord._vcomp_config_in_flight = False
    coord._sleep_seen = {}
    coord.checkins = {}
    coord._rate_limit_streak = 0
    coord._rate_limit_since = None
    coord._rate_limit_reported = False
    coord._missing_streak = {}
    coord._missing_since = {}
    coord._moved_streak = 0
    coord._moved_since = None
    coord._moved_reported = False
    coord._registered_shelly_ids = lambda: set()
    coord._relay_fault_streak = {}
    coord._relay_fault_since = {}
    coord._relay_healthy_since = {}
    coord.relay_faults = set()
    coord._health_streak = {}
    coord._health_since = {}
    coord.device_health = {}
    if store is not None:
        coord.device_id_store = store
    return coord


def _poll(coord: ShellyCloudCoordinator) -> Any:
    return asyncio.run(coord._async_update_data())


def test_poll_feeds_the_inventory(_inert_repair_issues) -> None:
    inv, _, _ = _store()
    coord = _coordinator(_CountingApi({GEN3: _gen3(), BLU: _blu()}), inv)
    _poll(coord)
    assert inv.ids == frozenset({GEN3, BLU})


def test_inventory_costs_no_request(_inert_repair_issues) -> None:
    """Two polls with the inventory: exactly two requests, both all_status."""
    inv, _, _ = _store()
    api = _CountingApi({GEN3: _gen3(), BLU: _blu()})
    coord = _coordinator(api, inv)
    _poll(coord)
    _poll(coord)
    assert api.calls == ["get_all_status", "get_all_status"]
    assert coord.hass.tasks == []


def test_same_request_count_without_inventory(_inert_repair_issues) -> None:
    """Negative control: identical setup, only the store left out."""
    api = _CountingApi({GEN3: _gen3(), BLU: _blu()})
    coord = _coordinator(api, None)
    _poll(coord)
    _poll(coord)
    assert api.calls == ["get_all_status", "get_all_status"]
    assert coord.hass.tasks == []


def test_unselected_devices_are_inventoried_too(_inert_repair_issues) -> None:
    """The inventory is the ACCOUNT's ids, not the user's selection."""
    inv, _, _ = _store()
    coord = _coordinator(_CountingApi({GEN3: _gen3(), PLUG: {}}), inv)
    coord._entry = SimpleNamespace(
        options={"create_all_initially": False, "enabled_devices": [GEN3]}
    )
    _poll(coord)
    assert inv.ids == frozenset({GEN3, PLUG})


def test_failed_poll_leaves_the_inventory_alone(_inert_repair_issues) -> None:
    inv, fake, _ = _store()
    inv.merge_poll({PLUG: {}})
    fake.delay_saves.clear()
    coord = _coordinator(_CountingApi({GEN3: _gen3()}, fail=True), inv)
    with pytest.raises(coordinator_mod.UpdateFailed):
        _poll(coord)
    assert inv.ids == frozenset({PLUG})
    assert fake.delay_saves == []


def test_a_broken_inventory_never_fails_the_poll(_inert_repair_issues) -> None:
    class Broken:
        def merge_poll(self, devices_status: Any) -> int:
            raise RuntimeError("boom")

    coord = _coordinator(_CountingApi({GEN3: _gen3()}), None)
    coord.device_id_store = Broken()
    result = _poll(coord)
    assert GEN3 in result


# ── Removal paths call ``forget`` ─────────────────────────────────────


def test_ui_device_removal_forgets_the_id(monkeypatch) -> None:
    import custom_components.shelly_cloud_diy as init_mod

    inv, _, _ = _store()
    inv.merge_poll({PLUG: {}, GEN3: _gen3()})
    monkeypatch.setattr(init_mod, "_purge_device_entities", lambda *a: None)
    monkeypatch.setattr(init_mod, "async_dispatcher_send", lambda *a: None)
    hass = SimpleNamespace(
        data={DOMAIN: {"entry1": SimpleNamespace(device_id_store=inv)}}
    )
    entry = SimpleNamespace(entry_id="entry1")
    device = SimpleNamespace(id="ha-dev", identifiers={(DOMAIN, PLUG)})
    assert asyncio.run(
        init_mod.async_remove_config_entry_device(hass, entry, device)
    )
    assert inv.ids == frozenset({GEN3})


def test_ui_device_removal_without_loaded_entry_still_works(monkeypatch) -> None:
    import custom_components.shelly_cloud_diy as init_mod

    monkeypatch.setattr(init_mod, "_purge_device_entities", lambda *a: None)
    monkeypatch.setattr(init_mod, "async_dispatcher_send", lambda *a: None)
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(entry_id="entry1")
    device = SimpleNamespace(id="ha-dev", identifiers={(DOMAIN, PLUG)})
    assert asyncio.run(
        init_mod.async_remove_config_entry_device(hass, entry, device)
    )


def test_forget_helper_resolves_the_entry() -> None:
    inv, _, _ = _store()
    inv.merge_poll({PLUG: {}, GEN3: _gen3()})
    hass = SimpleNamespace(
        data={DOMAIN: {"entry1": SimpleNamespace(device_id_store=inv)}}
    )
    store_mod.forget_device_ids(hass, "entry1", [PLUG])
    assert inv.ids == frozenset({GEN3})
    # Unknown entry / no store: silently nothing.
    store_mod.forget_device_ids(hass, "other", [GEN3])
    store_mod.forget_device_ids(SimpleNamespace(data={}), "entry1", [GEN3])
    assert inv.ids == frozenset({GEN3})


def test_orphan_removal_forgets_the_id() -> None:
    """Static: ``detect_orphans`` forgets every device it detaches.

    The removal branch needs a full device/entity/area registry to run, which
    this venv does not have; the call is pinned structurally instead — it
    must sit in the same block as the ``remove_config_entry_id`` detach.
    """
    from custom_components.shelly_cloud_diy.services import orphans

    tree = ast.parse(inspect.getsource(orphans))
    found = False
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        src = [ast.unparse(stmt) for stmt in body]
        detach = [i for i, s in enumerate(src) if "remove_config_entry_id" in s]
        forget = [i for i, s in enumerate(src) if "forget_device_ids(" in s]
        if detach and forget and forget[0] > detach[0]:
            found = True
    assert found


def test_last_seen_stamps_stay_aligned() -> None:
    """Devices first seen at different times still cost one write per period.

    A device added half an hour after the others is due half an hour later;
    without alignment that is a second write every hour, per such device.
    """
    inv, fake, clock = _store()
    inv.merge_poll({GEN3: _gen3()})
    clock.now = T0 + 1800
    inv.merge_poll({GEN3: _gen3(), PLUG: {}})  # new id: due -> all refreshed
    assert inv.get(GEN3)["last_seen"] == T0 + 1800
    fake.delay_saves.clear()
    writes = 0
    for step in range(1, 3 * 720 + 1):  # three hours of 5 s polls
        clock.now = T0 + 1800 + 5 * step
        inv.merge_poll({GEN3: _gen3(), PLUG: {}})
        writes += len(fake.delay_saves)
        fake.delay_saves.clear()
    assert writes == 3
