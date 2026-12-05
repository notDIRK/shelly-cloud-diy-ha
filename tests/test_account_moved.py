"""Most of the fleet silently gone: Shelly may have moved the account (#71).

Reported case: Shelly moved an account from one ``shelly-<n>-eu`` cloud host
to another. The old host kept answering the poll with the same key — but with
a single stale device. Nothing failed, so nothing said a word; almost every
entity went unavailable and the user had to delete and re-add the entry.

There is no documented way to ask which server an account lives on, so the
integration detects the symptom: the devices Home Assistant has registered
for the entry, measured against what a SUCCESSFUL poll returns. When most of
them are missing for over an hour, a repair card says so and points at
Reconfigure.

Every negative control below changes exactly ONE variable against the
positive case it sits next to, so a test that stays silent proves the
variable, not some other difference in the setup.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.shelly_cloud_diy import coordinator as coordinator_mod
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudRateLimitError,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator
from custom_components.shelly_cloud_diy.repair_issues import (
    ACCOUNT_MOVED_MIN_FRACTION,
    ACCOUNT_MOVED_MIN_SECONDS,
    ACCOUNT_MOVED_MIN_STREAK,
    account_known_ids,
    account_moved_verdict,
    is_account_moved_absence,
)

SERVER = "shelly-50-eu.shelly.cloud"
POLL_S = 60.0          # the slowest poll interval the options allow


def _ids(count: int, prefix: str = "dev") -> set[str]:
    return {f"{prefix}{i:03d}" for i in range(count)}


FLEET = _ids(20)
STALE_REMNANT = {"dev000"}                 # what the old server kept serving
ONE_GONE = FLEET - {"dev019"}              # a single device sold or offline


# ── Part A: which devices are expected at all ─────────────────────────


def test_create_all_expects_every_registered_device() -> None:
    assert account_known_ids(FLEET, {"dev000"}, True) == FLEET


def test_no_selection_list_expects_every_registered_device() -> None:
    assert account_known_ids(FLEET, None, False) == FLEET


def test_a_selection_narrows_the_registry() -> None:
    """A deselected device whose registry row lingers is not expected."""
    selection = _ids(5)
    assert account_known_ids(FLEET, selection, False) == selection


def test_a_selected_but_never_registered_device_is_not_expected() -> None:
    """The registry, not the selection, is the record of what existed."""
    assert account_known_ids(_ids(3), {"dev000", "zzz"}, False) == {"dev000"}


def test_an_empty_selection_expects_nothing() -> None:
    assert account_known_ids(FLEET, set(), False) == set()


# ── Part B: the absence rule (its own, not is_mass_absence) ───────────


def test_rule_small_fleet_three_of_four_fires() -> None:
    """#71's shape on a four-device account: one stale device left."""
    assert is_account_moved_absence(_ids(3), _ids(4)) is True


def test_rule_small_fleet_two_of_four_does_not() -> None:
    """Negative control of the test above: one device fewer missing."""
    assert is_account_moved_absence(_ids(2), _ids(4)) is False


def test_rule_single_device_entry_never_fires() -> None:
    """One known, one missing: indistinguishable from a removed device."""
    assert is_account_moved_absence(_ids(1), _ids(1)) is False


def test_rule_two_device_entry_one_missing_fires() -> None:
    """#71's shape on the smallest entry that can show it: one stale left."""
    assert is_account_moved_absence(_ids(1), _ids(2)) is True


def test_rule_two_device_entry_nothing_missing_does_not() -> None:
    assert is_account_moved_absence(set(), _ids(2)) is False


def test_rule_three_device_entry_two_missing_fires() -> None:
    assert is_account_moved_absence(_ids(2), _ids(3)) is True


def test_rule_three_device_entry_one_missing_does_not() -> None:
    """Negative control of the test above: one device fewer missing."""
    assert is_account_moved_absence(_ids(1), _ids(3)) is False


def test_rule_large_fleet_thirty_of_hundred_does_not() -> None:
    assert is_account_moved_absence(_ids(30), _ids(100)) is False


def test_rule_large_fleet_boundary() -> None:
    assert is_account_moved_absence(_ids(75), _ids(100)) is True
    assert is_account_moved_absence(_ids(74), _ids(100)) is False


def test_rule_ignores_missing_ids_that_are_not_known() -> None:
    assert is_account_moved_absence(_ids(3, "zz"), _ids(4)) is False


def test_rule_fraction_matches_constant() -> None:
    assert ACCOUNT_MOVED_MIN_FRACTION == 0.75


# ── Part B2: the pure verdict ─────────────────────────────────────────

NOW = 1_000_000.0


def _verdict(
    *,
    streak: int = ACCOUNT_MOVED_MIN_STREAK,
    elapsed: float | None = ACCOUNT_MOVED_MIN_SECONDS,
    missing: set[str] = FLEET - STALE_REMNANT,
    known: set[str] = FLEET,
) -> bool:
    started = None if elapsed is None else NOW - elapsed
    return account_moved_verdict(streak, started, NOW, missing, known)


def test_verdict_the_reported_case_is_raised() -> None:
    assert _verdict() is True


def test_verdict_one_device_missing_in_a_large_fleet_is_not() -> None:
    assert _verdict(missing={"dev019"}) is False


def test_verdict_less_than_an_hour_is_not() -> None:
    assert _verdict(elapsed=ACCOUNT_MOVED_MIN_SECONDS - 1) is False


def test_verdict_too_few_polls_is_not() -> None:
    assert _verdict(streak=ACCOUNT_MOVED_MIN_STREAK - 1) is False


def test_verdict_without_a_start_time_is_not() -> None:
    assert _verdict(elapsed=None) is False


def test_verdict_nothing_known_is_never_raised() -> None:
    """A fresh entry with an empty registry has nothing to miss."""
    assert _verdict(missing=set(), known=set()) is False


def test_gates_match_constants() -> None:
    assert ACCOUNT_MOVED_MIN_SECONDS == 3600.0
    assert ACCOUNT_MOVED_MIN_STREAK == 10


# ── Part C: the real coordinator method, HA faked out ─────────────────


class _Sink:
    """Records issue upserts and deletes like the issue registry would."""

    def __init__(self) -> None:
        self.raised: dict[str, str] | None = None
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(
        self, hass, entry, *, active, missing_count, known_count, server_uri
    ) -> None:
        if active:
            placeholders = {
                "missing": str(missing_count),
                "known": str(known_count),
                "server_uri": server_uri,
            }
            if self.raised == placeholders:
                return          # unchanged upsert — no event
            self.raised = placeholders
            self.calls.append(("create", placeholders))
        elif self.raised is not None:
            self.raised = None
            self.calls.append(("delete", {}))

    @property
    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _Driver:
    def __init__(
        self,
        monkeypatch,
        *,
        registered: set[str] = FLEET,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.clock = _Clock()
        self.sink = _Sink()
        coord = ShellyCloudCoordinator.__new__(ShellyCloudCoordinator)
        coord.hass = None
        coord._entry = SimpleNamespace(
            entry_id="entry-test",
            data={"server_uri": SERVER},
            options=options if options is not None else {"create_all_initially": True},
        )
        coord._moved_streak = 0
        coord._moved_since = None
        coord._moved_reported = False
        coord._registered_shelly_ids = lambda: set(registered)
        self.coord = coord
        monkeypatch.setattr(coordinator_mod, "time", self.clock)
        monkeypatch.setattr(
            coordinator_mod, "async_manage_account_moved_issue", self.sink
        )

    def polls(self, seen: set[str], count: int) -> None:
        for _ in range(count):
            self.coord._evaluate_account_moved(set(seen))
            self.clock.now += POLL_S


# An hour plus the poll that crosses it, at the 60 s interval.
HOUR_OF_POLLS = int(ACCOUNT_MOVED_MIN_SECONDS / POLL_S) + 1


def test_the_reported_case_raises_the_card(monkeypatch) -> None:
    d = _Driver(monkeypatch)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS)
    assert d.sink.kinds == ["create"]
    assert d.sink.raised == {
        "missing": "19", "known": "20", "server_uri": SERVER,
    }


def test_three_of_four_raises_the_card(monkeypatch) -> None:
    d = _Driver(monkeypatch, registered=_ids(4))
    d.polls({"dev003"}, HOUR_OF_POLLS)
    assert d.sink.raised == {"missing": "3", "known": "4", "server_uri": SERVER}


def test_two_of_four_raises_nothing(monkeypatch) -> None:
    """Negative control of the test above: one device more still reports."""
    d = _Driver(monkeypatch, registered=_ids(4))
    d.polls({"dev002", "dev003"}, HOUR_OF_POLLS)
    assert d.sink.calls == []


def test_one_device_missing_in_a_large_fleet_raises_nothing(monkeypatch) -> None:
    d = _Driver(monkeypatch)
    d.polls(ONE_GONE, HOUR_OF_POLLS)
    assert d.sink.calls == []


def test_mass_absence_shorter_than_an_hour_raises_nothing(monkeypatch) -> None:
    d = _Driver(monkeypatch)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS - 1)
    assert d.sink.calls == []


def test_recovery_clears_the_card_and_restarts_the_clock(monkeypatch) -> None:
    d = _Driver(monkeypatch)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS)
    assert d.sink.kinds == ["create"]

    d.polls(FLEET, 1)
    assert d.sink.kinds == ["create", "delete"]

    # A fresh episode serves its own hour; nothing is inherited.
    d.polls(STALE_REMNANT, HOUR_OF_POLLS - 1)
    assert d.sink.kinds == ["create", "delete"]


def test_a_single_good_poll_inside_the_hour_resets_the_streak(monkeypatch) -> None:
    d = _Driver(monkeypatch)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS - 5)
    d.polls(FLEET, 1)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS - 5)
    assert d.sink.calls == []


def test_a_changing_count_updates_the_card_in_place(monkeypatch) -> None:
    """Upsert, never delete-then-create: the user's "Ignore" must survive."""
    d = _Driver(monkeypatch)
    d.polls(STALE_REMNANT, HOUR_OF_POLLS)
    d.polls(set(), 1)
    assert d.sink.kinds == ["create", "create"]
    assert d.sink.raised["missing"] == "20"


def test_deselected_leftovers_do_not_count(monkeypatch) -> None:
    """Four devices selected and all reporting; sixteen deselected rows linger."""
    selected = _ids(4)
    d = _Driver(
        monkeypatch, options={"enabled_devices": sorted(selected)}
    )
    d.polls(selected, HOUR_OF_POLLS * 2)
    assert d.sink.calls == []


def test_without_a_selection_the_same_leftovers_do_count(monkeypatch) -> None:
    """Negative control of the test above: only the selection is removed."""
    selected = _ids(4)
    d = _Driver(monkeypatch, options={})
    d.polls(selected, HOUR_OF_POLLS * 2)
    assert d.sink.kinds == ["create"]


def test_an_empty_registry_never_raises(monkeypatch) -> None:
    """Fresh setup: nothing registered yet, so nothing can be missing."""
    d = _Driver(monkeypatch, registered=set())
    d.polls(STALE_REMNANT, HOUR_OF_POLLS)
    assert d.sink.calls == []


# ── Part D: a failed poll never reaches the evaluation ────────────────


class _FailingApi:
    def __init__(self, err: Exception) -> None:
        self.err = err

    async def get_all_status(self) -> dict[str, Any]:
        raise self.err


@pytest.mark.parametrize(
    "err",
    [
        ShellyCloudTransportError("down"),
        ShellyCloudRateLimitError("max_req"),
    ],
    ids=["transport", "rate-limit"],
)
def test_failed_polls_do_not_reach_the_check(monkeypatch, err) -> None:
    coord = ShellyCloudCoordinator.__new__(ShellyCloudCoordinator)
    coord.hass = None
    coord._entry = SimpleNamespace(entry_id="entry-test", title="t")
    coord._api = _FailingApi(err)
    coord._rate_limit_streak = 0
    coord._rate_limit_since = None
    coord._rate_limit_reported = False
    monkeypatch.setattr(
        coordinator_mod,
        "async_manage_rate_limit_issue",
        lambda hass, entry, *, active: None,
    )
    reached: list[set[str]] = []
    coord._evaluate_account_moved = reached.append

    with pytest.raises(UpdateFailed):
        asyncio.run(coord._async_update_data())
    assert reached == []


# ── Part E: Ignore survives a reload (no delete before the condition ends) ─


def test_a_fresh_coordinator_leaves_a_standing_card_alone(monkeypatch) -> None:
    """After a reload the streak is zero; the condition still holds.

    Deleting here would discard the user's Ignore, which the issue registry
    keeps on the issue itself, and the card would come back un-ignored an
    hour later.
    """
    d = _Driver(monkeypatch)
    d.sink.raised = {"missing": "19", "known": "20", "server_uri": SERVER}
    d.polls(STALE_REMNANT, 1)
    assert d.sink.calls == []
    assert d.sink.raised is not None


def test_a_fresh_coordinator_deletes_the_card_once_devices_are_back(
    monkeypatch,
) -> None:
    """Negative control of the test above: only the poll's answer changes."""
    d = _Driver(monkeypatch)
    d.sink.raised = {"missing": "19", "known": "20", "server_uri": SERVER}
    d.polls(FLEET, 1)
    assert d.sink.kinds == ["delete"]


# ── Part F: the real poll path ────────────────────────────────────────


class _PollApi:
    def __init__(self, devices_status: dict[str, Any]) -> None:
        self.devices_status = devices_status

    async def get_all_status(self) -> dict[str, Any]:
        return {"devices_status": self.devices_status}


class _StubHass:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def async_create_task(self, coro: Any) -> None:
        coro.close()


def _mains() -> dict[str, Any]:
    return {"_updated": "2026-12-05 10:00:00", "cloud": {"connected": True}}


class _MissingSink:
    """Like ``_Sink``, for the per-device card."""

    def __init__(self) -> None:
        self.raised: set[str] | None = None
        self.calls: list[str] = []

    def __call__(self, hass, entry, *, active, missing, names) -> None:
        if active:
            if self.raised == set(missing):
                return
            self.raised = set(missing)
            self.calls.append("create")
        elif self.raised is not None:
            self.raised = None
            self.calls.append("delete")


class _PollDriver:
    """Drives the REAL ``_async_update_data``, with HA's edges faked."""

    def __init__(
        self,
        monkeypatch,
        *,
        registered: set[str],
        options: dict[str, Any],
    ) -> None:
        self.clock = _Clock()
        self.moved = _Sink()
        self.missing = _MissingSink()
        coord = object.__new__(ShellyCloudCoordinator)
        coord._api = _PollApi({})
        coord.hass = _StubHass()
        coord._entry = SimpleNamespace(
            entry_id="entry-test", title="t",
            data={"server_uri": SERVER}, options=options,
        )
        coord.devices = {}
        coord._known_device_ids = set()
        coord.device_names = {}
        coord._names_attempted = set()
        coord._name_lookup_in_flight = False
        coord.virtual_configs = {}
        coord._vcomp_config_in_flight = False
        coord._sleep_seen = {}
        coord.checkins = {}
        coord._rate_limit_streak = 0
        coord._rate_limit_since = None
        coord._rate_limit_reported = False
        coord._ambiguous_auth_streak = 0
        coord._ambiguous_auth_since = None
        coord._missing_streak = {}
        coord._missing_since = {}
        coord._moved_streak = 0
        coord._moved_since = None
        coord._moved_reported = False
        coord._registered_shelly_ids = lambda: set(registered)
        coord._display_names = lambda ids: {}
        coord._relay_fault_streak = {}
        coord._relay_fault_since = {}
        coord._relay_healthy_since = {}
        coord.relay_faults = set()
        coord._health_streak = {}
        coord._health_since = {}
        coord.device_health = {}
        self.coord = coord

        monkeypatch.setattr(coordinator_mod, "time", self.clock)
        monkeypatch.setattr(
            coordinator_mod, "async_manage_account_moved_issue", self.moved
        )
        monkeypatch.setattr(
            coordinator_mod, "async_manage_missing_devices_issue", self.missing
        )
        for name, stub in {
            "async_manage_rate_limit_issue": lambda hass, entry, *, active: None,
            "async_manage_relay_fault_issue":
                lambda hass, entry, *, active, faults, names: None,
            "async_manage_device_health_issue":
                lambda hass, entry, *, active, findings, names: None,
            "async_dispatcher_send": lambda *a, **k: None,
        }.items():
            monkeypatch.setattr(coordinator_mod, name, stub)

    def polls(self, reported: set[str], count: int, step: float = POLL_S) -> None:
        self.coord._api.devices_status = {did: _mains() for did in reported}
        for _ in range(count):
            asyncio.run(self.coord._async_update_data())
            self.clock.now += step


def test_the_poll_hands_the_check_every_reported_id(monkeypatch) -> None:
    """Unfiltered: deselected ids in the answer count as seen."""
    d = _PollDriver(
        monkeypatch, registered=_ids(4),
        options={"enabled_devices": ["dev000"]},
    )
    received: list[set[str]] = []
    real = d.coord._evaluate_account_moved
    d.coord._evaluate_account_moved = lambda seen: (
        received.append(set(seen)) or real(seen)
    )
    d.polls(_ids(4) | {"elsewhere"}, 1)
    assert received == [_ids(4) | {"elsewhere"}]


def test_a_server_move_raises_the_card_through_the_real_poll(monkeypatch) -> None:
    d = _PollDriver(monkeypatch, registered=FLEET, options={})
    d.polls(STALE_REMNANT, HOUR_OF_POLLS)
    assert d.moved.raised == {"missing": "19", "known": "20", "server_uri": SERVER}


def test_a_healthy_fleet_raises_nothing_through_the_real_poll(monkeypatch) -> None:
    """Negative control of the test above: only the poll's answer changes."""
    d = _PollDriver(monkeypatch, registered=FLEET, options={})
    d.polls(FLEET, HOUR_OF_POLLS)
    assert d.moved.calls == []


# ── Part G: one cause, one card ───────────────────────────────────────

SMALL = _ids(4)
# Long steps: the per-device card needs 24 h, which at 60 s would be 1440
# polls. Two-hour steps serve both gates in a dozen polls.
DAY_OF_POLLS = 14
STEP_2H = 7200.0


def test_a_server_move_does_not_also_raise_the_per_device_card(
    monkeypatch,
) -> None:
    d = _PollDriver(
        monkeypatch, registered=SMALL,
        options={"enabled_devices": sorted(SMALL)},
    )
    d.polls({"dev003"}, DAY_OF_POLLS, STEP_2H)
    assert d.moved.kinds == ["create"]
    assert d.missing.calls == []


def test_without_the_server_move_condition_the_per_device_card_comes(
    monkeypatch,
) -> None:
    """Negative control of the test above: only the registry is empty, so
    the server-move condition cannot hold and nothing suppresses the
    per-device card for the same three absent ids."""
    d = _PollDriver(
        monkeypatch, registered=set(),
        options={"enabled_devices": sorted(SMALL)},
    )
    d.polls({"dev003"}, DAY_OF_POLLS, STEP_2H)
    assert d.missing.calls == ["create"]
    assert d.missing.raised == {"dev000", "dev001", "dev002"}


def test_a_standing_per_device_card_is_left_alone_during_a_server_move(
    monkeypatch,
) -> None:
    d = _PollDriver(
        monkeypatch, registered=SMALL,
        options={"enabled_devices": sorted(SMALL)},
    )
    d.missing.raised = {"dev000"}
    d.polls({"dev003"}, 3)
    assert d.missing.calls == []
    assert d.missing.raised == {"dev000"}


# ── Part H: which registry devices count ──────────────────────────────


def _device(
    shelly_id: str,
    entry_id: str,
    *,
    disabled: bool = False,
    domain: str = "shelly_cloud_diy",
):
    import attr
    from homeassistant.helpers import device_registry as dr

    fields = {a.name for a in attr.fields(dr.DeviceEntry)}
    kwargs: dict[str, Any] = {"identifiers": {(domain, shelly_id)}}
    if "config_entry_id" in fields:          # HA 2026.11+: one entry
        kwargs["config_entry_id"] = entry_id
    else:
        kwargs["config_entries"] = {entry_id}
    if disabled:
        kwargs["disabled_by"] = dr.DeviceEntryDisabler.USER
    return dr.DeviceEntry(**kwargs)


def _registry(*devices):
    """The registry's real device container, so its per-entry index is real."""
    from homeassistant.helpers import device_registry as dr

    items = dr.ActiveDeviceRegistryItems()
    for device in devices:
        items[device.id] = device
    return SimpleNamespace(devices=items)


def test_registry_ids_are_this_entrys_enabled_devices_only() -> None:
    from custom_components.shelly_cloud_diy.utils.registry import entry_shelly_ids

    reg = _registry(
        _device("mine01", "entry-test"),
        _device("mine02", "entry-test"),
        _device("muted0", "entry-test", disabled=True),
        _device("theirs", "entry-other"),
        _device("x", "entry-test", domain="another_domain"),
    )
    assert entry_shelly_ids(reg, "entry-test") == {"mine01", "mine02"}
