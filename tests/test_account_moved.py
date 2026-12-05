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


def test_rule_two_device_entry_fires_only_when_both_are_gone() -> None:
    assert is_account_moved_absence(_ids(2), _ids(2)) is True
    assert is_account_moved_absence(_ids(1), _ids(2)) is False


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
