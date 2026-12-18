"""Persistent inventory of every Shelly device id a config entry has seen.

Why this exists
---------------
Shelly marks its v1 Cloud Control API as deprecated. ``/device/all_status``
is the only documented way to learn which device ids an account has: the v2
API (``/v2/devices/api/get``) answers only for ids the caller already knows,
and the real-time WebSocket sends no snapshot. If ``all_status`` disappears,
an installation that never wrote its ids down has no documented way to find
them again.

So every id the poll reports is remembered here, per config entry, at zero
extra requests. Nothing reads the inventory yet except diagnostics; it is
the id list a later v2 poll will start from.

Rules
-----
* **Absence is not removal.** ``all_status`` omits healthy devices
  spontaneously, so an id missing from a poll stays. Only an explicit
  removal drops it: the user deleting the device in Home Assistant, or
  ``detect_orphans`` detaching it after its trusted account check.
* **No resurrection.** A removed id leaves a tombstone. The registry and
  option seeds do not bring a tombstoned id back; only the account itself
  reporting it again in a poll does (and clears the tombstone). Tombstones
  are capped at :data:`TOMBSTONE_CAP`, oldest first.
* **Few writes.** Saves go through ``Store.async_delay_save`` and only when
  something changed: a new id, a new code or generation, a source added, a
  removal, or ``last_seen`` advancing by :data:`LAST_SEEN_RESOLUTION_S`.
  A steady 5 s poll therefore writes about once an hour. Home Assistant
  writes a pending delayed save at shutdown.

The ids are not secrets, but they are MACs: they never go into diagnostics
(see :meth:`DeviceIdStore.diagnostics`).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.helpers.storage import Store

from .const import DOMAIN, device_gen

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# Seconds between a change and its write. Well above the shortest poll
# interval, so a burst of discoveries is one write.
SAVE_DELAY_S = 60
# ``last_seen`` is kept to this precision. A finer value would make every
# poll a change and every change a write.
LAST_SEEN_RESOLUTION_S = 3600
# Most removed ids remembered against resurrection by a seed.
TOMBSTONE_CAP = 1000

SOURCE_POLL = "poll"
SOURCE_REGISTRY = "registry"
SOURCE_SELECTION = "selection"
_SEED_SOURCES = frozenset({SOURCE_REGISTRY, SOURCE_SELECTION})
_ALL_SOURCES = _SEED_SOURCES | {SOURCE_POLL}


def storage_key(entry_id: str) -> str:
    """Return the ``.storage`` key of one entry's inventory."""
    return f"{DOMAIN}.device_ids.{entry_id}"


def _new_store(hass: Any, entry_id: str) -> Store:
    # ``private`` restricts the file's permissions; the ids are MACs.
    return Store(hass, STORAGE_VERSION, storage_key(entry_id), True)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _clean_record(raw: Any, fallback_time: int) -> dict[str, Any] | None:
    """Return a well-formed record from stored data, or None if unusable."""
    if not isinstance(raw, Mapping):
        return None
    sources = raw.get("sources")
    clean_sources = (
        sorted({s for s in sources if s in _ALL_SOURCES})
        if isinstance(sources, list)
        else []
    )
    first_seen = _int_or_none(raw.get("first_seen"))
    return {
        "code": _str_or_none(raw.get("code")),
        "gen": _str_or_none(raw.get("gen")),
        "first_seen": first_seen if first_seen is not None else fallback_time,
        "last_seen": _int_or_none(raw.get("last_seen")),
        "sources": clean_sources,
    }


def _status_code(status: Mapping[str, Any]) -> str | None:
    dev_info = status.get("_dev_info")
    if not isinstance(dev_info, Mapping):
        dev_info = {}
    return _str_or_none(dev_info.get("code")) or _str_or_none(status.get("code"))


def _status_gen(status: Mapping[str, Any]) -> str | None:
    """The generation the integration classifies this record as.

    An empty record would be classified ``G1`` by structure alone; that is a
    guess about nothing, so it yields None and never replaces a stored value.
    """
    if not status:
        return None
    return _str_or_none(device_gen(dict(status)))


class DeviceIdStore:
    """One config entry's device-id inventory, backed by a ``Store``."""

    def __init__(
        self,
        hass: Any,
        entry_id: str,
        *,
        store: Any | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store if store is not None else _new_store(hass, entry_id)
        self._clock = clock
        self._devices: dict[str, dict[str, Any]] = {}
        # id -> wall-clock time of removal
        self._removed: dict[str, int] = {}
        self._dirty = False

    # ── Persistence ───────────────────────────────────────────────────

    async def async_load(self) -> None:
        """Load the stored inventory; damaged parts are dropped, not fatal."""
        data = await self._store.async_load()
        now = self._now()
        devices: dict[str, dict[str, Any]] = {}
        removed: dict[str, int] = {}
        if isinstance(data, Mapping):
            raw_devices = data.get("devices")
            if isinstance(raw_devices, Mapping):
                for did, raw in raw_devices.items():
                    if not isinstance(did, str) or not did:
                        continue
                    rec = _clean_record(raw, now)
                    if rec is not None:
                        devices[did] = rec
            raw_removed = data.get("removed")
            if isinstance(raw_removed, Mapping):
                for did, when in raw_removed.items():
                    stamp = _int_or_none(when)
                    if isinstance(did, str) and did and stamp is not None:
                        removed[did] = stamp
        self._devices = devices
        self._removed = removed
        self._dirty = False

    def _data(self) -> dict[str, Any]:
        self._dirty = False
        return {
            "devices": {did: dict(rec) for did, rec in self._devices.items()},
            "removed": dict(self._removed),
        }

    def _schedule_save(self) -> None:
        self._dirty = True
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    async def async_flush(self) -> None:
        """Write a pending change now and cancel the delayed write.

        Called on unload, so no delayed write of this instance can land after
        ``async_remove_entry`` deleted the file.
        """
        if self._dirty:
            await self._store.async_save(self._data())

    def _now(self) -> int:
        return int(self._clock())

    # ── Updates ───────────────────────────────────────────────────────

    def merge_poll(self, devices_status: Mapping[Any, Any]) -> int:
        """Merge one successful ``all_status`` answer; return new id count."""
        now = self._now()
        added = 0
        changed = False
        reported = {
            did: status
            for did, status in devices_status.items()
            if isinstance(did, str) and did and isinstance(status, Mapping)
        }
        # ``last_seen`` is refreshed for every reported id at once whenever
        # any of them is due, so the stamps stay aligned and a steady poll
        # costs one write per resolution period rather than one per device.
        refresh_last_seen = any(
            (rec := self._devices.get(did)) is None
            or rec["last_seen"] is None
            or now - rec["last_seen"] >= LAST_SEEN_RESOLUTION_S
            for did in reported
        )
        for did, status in reported.items():
            if self._removed.pop(did, None) is not None:
                changed = True
            code = _status_code(status)
            gen = _status_gen(status)
            rec = self._devices.get(did)
            if rec is None:
                self._devices[did] = {
                    "code": code,
                    "gen": gen,
                    "first_seen": now,
                    "last_seen": now,
                    "sources": [SOURCE_POLL],
                }
                added += 1
                changed = True
                continue
            if code is not None and rec["code"] != code:
                rec["code"] = code
                changed = True
            if gen is not None and rec["gen"] != gen:
                rec["gen"] = gen
                changed = True
            if SOURCE_POLL not in rec["sources"]:
                rec["sources"] = sorted({*rec["sources"], SOURCE_POLL})
                changed = True
            if refresh_last_seen and rec["last_seen"] != now:
                rec["last_seen"] = now
                changed = True
        if changed:
            self._schedule_save()
        return added

    def seed(self, ids: Iterable[Any], source: str) -> int:
        """Add ids known from elsewhere in Home Assistant; return new count.

        Seeds never resurrect a removed id, and never set ``last_seen``: they
        are evidence that the device existed, not that the account has it.
        """
        if source not in _SEED_SOURCES:
            raise ValueError(f"not a seed source: {source!r}")
        now = self._now()
        added = 0
        changed = False
        for did in ids:
            if not isinstance(did, str) or not did or did in self._removed:
                continue
            rec = self._devices.get(did)
            if rec is None:
                self._devices[did] = {
                    "code": None,
                    "gen": None,
                    "first_seen": now,
                    "last_seen": None,
                    "sources": [source],
                }
                added += 1
                changed = True
            elif source not in rec["sources"]:
                rec["sources"] = sorted({*rec["sources"], source})
                changed = True
        if changed:
            self._schedule_save()
        return added

    def forget(self, ids: Iterable[Any]) -> int:
        """Drop ids after an explicit removal; return how many were stored."""
        now = self._now()
        dropped = 0
        changed = False
        for did in ids:
            if not isinstance(did, str) or not did:
                continue
            if self._devices.pop(did, None) is not None:
                dropped += 1
                self._removed.pop(did, None)
                self._removed[did] = now
                changed = True
        if len(self._removed) > TOMBSTONE_CAP:
            # Dicts keep insertion order, and every tombstone is (re)inserted
            # at removal time: the first keys are the oldest.
            for did in list(self._removed)[: len(self._removed) - TOMBSTONE_CAP]:
                del self._removed[did]
        if changed:
            self._schedule_save()
        return dropped

    # ── Reading ───────────────────────────────────────────────────────

    @property
    def ids(self) -> frozenset[str]:
        """Every stored id."""
        return frozenset(self._devices)

    def get(self, device_id: str) -> dict[str, Any] | None:
        """A copy of one id's record."""
        rec = self._devices.get(device_id)
        if rec is None:
            return None
        return {**rec, "sources": list(rec["sources"])}

    def diagnostics(self, snapshot_ids: Iterable[str]) -> dict[str, Any]:
        """Counts only — never an id."""
        snapshot = set(snapshot_ids)
        stored = set(self._devices)
        by_gen: dict[str, int] = {}
        for rec in self._devices.values():
            key = rec["gen"] or "unknown"
            by_gen[key] = by_gen.get(key, 0) + 1
        seen = sum(1 for r in self._devices.values() if r["last_seen"] is not None)
        return {
            "stored": len(stored),
            "seen_by_poll": seen,
            "seed_only": len(stored) - seen,
            "by_gen": dict(sorted(by_gen.items())),
            "in_snapshot_not_stored": len(snapshot - stored),
            "stored_not_in_snapshot": len(stored - snapshot),
            "removed_tombstones": len(self._removed),
        }


def forget_device_ids(hass: Any, entry_id: str, ids: Iterable[str]) -> None:
    """Drop ids from a loaded entry's inventory; no-op if there is none."""
    coordinator = (getattr(hass, "data", None) or {}).get(DOMAIN, {}).get(entry_id)
    store = getattr(coordinator, "device_id_store", None)
    if store is not None:
        store.forget(ids)


async def async_remove_store(hass: Any, entry_id: str) -> None:
    """Delete an entry's inventory file (the entry itself was removed)."""
    await _new_store(hass, entry_id).async_remove()
