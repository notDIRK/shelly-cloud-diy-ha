"""Server move: a real Fix button, and a signal that cannot be ignored away.

A user's account was moved by Shelly to another cloud server. The repair card
told him so — and he clicked "Ignore". After that nothing anywhere said a
word, and the device he had just added never appeared.

Two answers, pinned here:

* the ``account_moved`` card (both texts) gets a **Fix** flow: it asks for the
  server (prefilled with the one Shelly reports, if known) and optionally a
  new key, probes the candidate server with ONE status poll, shows how many of
  the entry's devices each server reports, and only then switches — never
  silently when the new server is not better;
* a per-entry **service device** carries two diagnostic entities, "Cloud
  server" and "Server move suspected", which stay on whatever the card's
  state.

Every negative control changes exactly ONE variable against the positive case
beside it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.shelly_cloud_diy import config_flow
from custom_components.shelly_cloud_diy import repair_issues as ri
from custom_components.shelly_cloud_diy import repairs
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudAuthError,
    ShellyCloudError,
    ShellyCloudRateLimitError,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.const import DOMAIN

OLD = "shelly-50-eu.shelly.cloud"
NEW = "shelly-323-eu.shelly.cloud"
KEY = "FAKE-AUTH-KEY-not-a-real-credential-b86a"  # noqa: S105
NEW_KEY = "FAKE-AUTH-KEY-not-a-real-credential-b86b"  # noqa: S105
ENTRY_ID = "entry-test"
IID = f"account_moved_{ENTRY_ID}"
FLEET = {f"dev{i:02d}" for i in range(20)}

_COMPONENT_DIR = os.path.join(
    os.path.dirname(__file__), "..", "custom_components", "shelly_cloud_diy"
)


# ── A fake issue registry with Home Assistant's upsert semantics ──────


@dataclass
class _Issue:
    active: bool
    translation_key: str | None
    translation_placeholders: dict[str, str] | None
    data: dict[str, Any] | None = None
    is_fixable: bool | None = None
    dismissed_version: str | None = None


@dataclass
class _Registry:
    issues: dict[tuple[str, str], _Issue] = field(default_factory=dict)

    def async_get_issue(self, domain: str, iid: str) -> _Issue | None:
        return self.issues.get((domain, iid))

    def get(self, iid: str = IID) -> _Issue | None:
        return self.issues.get((DOMAIN, iid))

    def ignore(self, iid: str = IID) -> None:
        self.issues[(DOMAIN, iid)] = replace(
            self.issues[(DOMAIN, iid)], dismissed_version="2026.12"
        )


class _FakeIr:
    IssueSeverity = SimpleNamespace(WARNING="warning")

    def __init__(self, registry: _Registry) -> None:
        self.reg = registry

    def async_get(self, hass: Any) -> _Registry:
        return self.reg

    def async_create_issue(
        self, hass, domain, iid, *, is_fixable, is_persistent, severity,
        translation_key, translation_placeholders=None, data=None, **_kw,
    ) -> None:
        old = self.reg.issues.get((domain, iid))
        self.reg.issues[(domain, iid)] = _Issue(
            active=True,
            translation_key=translation_key,
            translation_placeholders=translation_placeholders,
            data=data,
            is_fixable=is_fixable,
            dismissed_version=old.dismissed_version if old else None,
        )

    def async_delete_issue(self, hass, domain, iid) -> None:
        self.reg.issues.pop((domain, iid), None)


@pytest.fixture
def reg(monkeypatch) -> _Registry:
    registry = _Registry()
    fake = _FakeIr(registry)
    monkeypatch.setattr(ri, "ir", fake)
    monkeypatch.setattr(repairs, "ir", fake)
    return registry


# ── Fakes for the entry, the coordinator and hass ─────────────────────


class _Entry:
    def __init__(self, entry_id: str = ENTRY_ID, server: str = OLD,
                 key: str = KEY) -> None:
        self.entry_id = entry_id
        self.title = "Shelly Cloud"
        self.source = "user"
        self.data = {"auth_key": key, "server_uri": server,
                     "oauth_token": {"stub": "FAKE"}}
        self.options: dict[str, Any] = {"create_all_initially": True}
        self.unique_id = config_flow._entry_unique_id(server, key)


class _Coordinator:
    """What the fix flow and the entities read from the real coordinator."""

    def __init__(self, reported: int, known: set[str] = FLEET) -> None:
        self.account_known_device_ids = frozenset(known)
        self.account_device_counts = (reported, len(known))
        self.listener_calls = 0

    def async_update_listeners(self) -> None:
        self.listener_calls += 1


def _hass(entry: _Entry, coordinator: Any, others: list[_Entry] = ()):
    reloads: list[str] = []

    def _update(config_entry, **changes: Any) -> bool:
        if "unique_id" in changes:
            config_entry.unique_id = changes["unique_id"]
        if "data" in changes:
            config_entry.data = dict(changes["data"])
        return True

    entries = [entry, *others]
    hass = SimpleNamespace(
        data={DOMAIN: {entry.entry_id: coordinator}},
        config_entries=SimpleNamespace(
            async_get_entry=lambda eid: next(
                (e for e in entries if e.entry_id == eid), None
            ),
            async_entries=lambda domain=None, include_ignore=True, **_kw: [
                e for e in entries if include_ignore or e.source != "ignore"
            ],
            async_update_entry=_update,
            async_schedule_reload=reloads.append,
        ),
    )
    return hass, reloads


class _Probe:
    """Stands in for the API client; records every (server, key) it saw."""

    def __init__(self, monkeypatch, *, seen: set[str] | None = None,
                 error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        probe = self

        class _Api:
            def __init__(self, session, server_uri, auth_key) -> None:
                probe.calls.append((server_uri, auth_key))

            async def get_all_status(self) -> dict[str, Any]:
                if error is not None:
                    raise error
                return {"devices_status": {d: {} for d in (seen or set())}}

            async def validate(self) -> int:  # pragma: no cover - not used
                raise AssertionError("the fix flow polls, it does not validate")

        monkeypatch.setattr(config_flow, "ShellyCloudControl", _Api)
        monkeypatch.setattr(config_flow, "async_get_clientsession", lambda h: None)


def _flow(hass, data: dict[str, Any] | None = None):
    flow = asyncio.run(repairs.async_create_fix_flow(hass, IID, data))
    flow.hass = hass
    flow.issue_id = IID
    flow.data = data
    return flow


def _run(coro):
    return asyncio.run(coro)


def _defaults(form: dict[str, Any]) -> dict[str, Any]:
    return {
        str(f): f.default() if callable(f.default) else None
        for f in form["data_schema"].schema
    }


# ── Part A: the card is fixable, in both texts ────────────────────────


def test_the_count_card_is_fixable(reg) -> None:
    ri.async_manage_account_moved_issue(
        None, _Entry(), active=True, missing_count=19, known_count=20,
        server_uri=OLD,
    )
    assert reg.get().is_fixable is True


def test_the_reported_card_is_fixable_and_names_the_server_in_its_data(
    reg,
) -> None:
    from tests.test_token_server_check import _token

    ri.async_manage_token_server_issue(None, _Entry(), _token(f"https://{NEW}"))
    issue = reg.get()
    assert issue.is_fixable is True
    assert issue.data == {"reported_server": NEW}


def test_the_other_cards_stay_informational(reg) -> None:
    """Negative control: only account_moved got a fix flow."""
    ri.async_manage_rate_limit_issue(None, _Entry(), active=True)
    assert reg.get(f"rate_limited_{ENTRY_ID}").is_fixable is False


# ── Part B: the form ──────────────────────────────────────────────────


def test_the_form_prefills_the_reported_server_and_never_the_key(
    monkeypatch,
) -> None:
    hass, _ = _hass(_Entry(), _Coordinator(1))
    form = _run(_flow(hass, {"reported_server": NEW}).async_step_init())
    assert form["type"] == "form"
    assert form["step_id"] == "server"
    defaults = _defaults(form)
    assert defaults["server_uri"] == NEW
    assert defaults["auth_key"] is None
    assert form["description_placeholders"] == {
        "entry_title": "Shelly Cloud",
        "configured_server": OLD,
        "reported_server": NEW,
        "current_reported": "1",
        "known": "20",
    }
    assert KEY not in json.dumps(form["description_placeholders"])


def test_without_a_reported_server_the_configured_one_is_prefilled(
    monkeypatch,
) -> None:
    """Negative control: only the issue data's reported server is missing."""
    hass, _ = _hass(_Entry(), _Coordinator(1))
    form = _run(_flow(hass, None).async_step_init())
    assert form["step_id"] == "server_manual"
    assert _defaults(form)["server_uri"] == OLD


def test_an_entry_that_is_gone_aborts(monkeypatch) -> None:
    hass, _ = _hass(_Entry(entry_id="someone-else"), _Coordinator(1))
    result = _run(_flow(hass, None).async_step_init())
    assert result == {**result, "type": "abort", "reason": "entry_missing"}


# ── Part C: the probe and the comparison ──────────────────────────────


def test_a_better_server_is_shown_then_applied_on_confirm(
    monkeypatch, reg,
) -> None:
    entry = _Entry()
    ri.async_manage_account_moved_issue(
        None, entry, active=True, missing_count=19, known_count=20,
        server_uri=OLD,
    )
    hass, reloads = _hass(entry, _Coordinator(1))
    probe = _Probe(monkeypatch, seen=FLEET | {"extra1"})
    flow = _flow(hass, {"reported_server": NEW})

    result = _run(flow.async_step_server({"server_uri": NEW}))

    assert probe.calls == [(NEW, KEY)], "ONE poll, current key kept"
    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "entry_title": "Shelly Cloud",
        "current_server": OLD,
        "current_reported": "1",
        "new_server": NEW,
        "new_reported": "20",
        "known": "20",
        "total": "21",
    }
    assert entry.data["server_uri"] == OLD, "nothing switched before confirm"
    assert reloads == []

    done = _run(flow.async_step_confirm({}))

    assert done["type"] == "abort"
    assert done["reason"] == "server_changed"
    assert entry.data["server_uri"] == NEW
    assert entry.data["auth_key"] == KEY
    assert entry.data["oauth_token"] == {"stub": "FAKE"}
    assert entry.options == {"create_all_initially": True}
    assert entry.unique_id == config_flow._entry_unique_id(NEW, KEY)
    assert reloads == [ENTRY_ID]
    assert reg.get() is None, "the card is gone"


def test_a_new_key_typed_into_the_form_is_used_and_stored(
    monkeypatch, reg,
) -> None:
    entry = _Entry()
    hass, _ = _hass(entry, _Coordinator(1))
    probe = _Probe(monkeypatch, seen=FLEET)
    flow = _flow(hass, {"reported_server": NEW})
    _run(flow.async_step_server({"server_uri": NEW, "auth_key": f" {NEW_KEY} "}))
    assert probe.calls == [(NEW, NEW_KEY)]
    _run(flow.async_step_confirm({}))
    assert entry.data["auth_key"] == NEW_KEY
    assert entry.unique_id == config_flow._entry_unique_id(NEW, NEW_KEY)


def test_a_server_that_is_not_better_needs_an_explicit_confirmation(
    monkeypatch,
) -> None:
    """Negative control of the better case: only the probe's answer differs."""
    entry = _Entry()
    hass, reloads = _hass(entry, _Coordinator(1))
    _Probe(monkeypatch, seen={"dev00"})
    flow = _flow(hass, {"reported_server": NEW})

    result = _run(flow.async_step_server({"server_uri": NEW}))

    assert result["step_id"] == "confirm_not_better"
    assert result["description_placeholders"]["new_reported"] == "1"
    assert _defaults(result) == {"switch_anyway": False}, "default: do not switch"

    kept = _run(flow.async_step_confirm_not_better({"switch_anyway": False}))
    assert kept["type"] == "abort"
    assert kept["reason"] == "kept_current_server"
    assert entry.data["server_uri"] == OLD
    assert reloads == []


def test_a_server_that_is_not_better_switches_when_confirmed(
    monkeypatch, reg,
) -> None:
    """Negative control of the above: only the checkbox differs."""
    entry = _Entry()
    hass, reloads = _hass(entry, _Coordinator(1))
    _Probe(monkeypatch, seen={"dev00"})
    flow = _flow(hass, {"reported_server": NEW})
    _run(flow.async_step_server({"server_uri": NEW}))
    done = _run(flow.async_step_confirm_not_better({"switch_anyway": True}))
    assert done["reason"] == "server_changed"
    assert entry.data["server_uri"] == NEW
    assert reloads == [ENTRY_ID]


def test_an_equal_count_is_not_better(monkeypatch) -> None:
    """The boundary: Y == X must not count as an improvement."""
    hass, _ = _hass(_Entry(), _Coordinator(5))
    _Probe(monkeypatch, seen={f"dev{i:02d}" for i in range(5)})
    result = _run(_flow(hass, {"reported_server": NEW}).async_step_server(
        {"server_uri": NEW}
    ))
    assert result["step_id"] == "confirm_not_better"


def test_one_more_device_is_better(monkeypatch) -> None:
    """Negative control of the boundary: one more device reported."""
    hass, _ = _hass(_Entry(), _Coordinator(5))
    _Probe(monkeypatch, seen={f"dev{i:02d}" for i in range(6)})
    result = _run(_flow(hass, {"reported_server": NEW}).async_step_server(
        {"server_uri": NEW}
    ))
    assert result["step_id"] == "confirm"


def test_devices_outside_the_entry_do_not_count_as_reported(monkeypatch) -> None:
    """Y counts the entry's known devices only; Z counts everything."""
    hass, _ = _hass(_Entry(), _Coordinator(1))
    _Probe(monkeypatch, seen={f"other{i}" for i in range(30)})
    result = _run(_flow(hass, {"reported_server": NEW}).async_step_server(
        {"server_uri": NEW}
    ))
    assert result["step_id"] == "confirm_not_better"
    assert result["description_placeholders"]["new_reported"] == "0"
    assert result["description_placeholders"]["total"] == "30"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ShellyCloudAuthError("no", confirmed=True, status=401), "invalid_auth"),
        (ShellyCloudAuthError("no", status=401), "invalid_auth"),
        (ShellyCloudRateLimitError("max_req", status=401), "rate_limited"),
        (ShellyCloudTransportError("down"), "cannot_connect"),
        (ShellyCloudError("odd", status=500), "unknown"),
    ],
)
def test_a_failed_probe_stays_on_the_form_and_changes_nothing(
    monkeypatch, error: Exception, code: str,
) -> None:
    entry = _Entry()
    before = (dict(entry.data), entry.unique_id)
    hass, reloads = _hass(entry, _Coordinator(1))
    _Probe(monkeypatch, error=error)
    result = _run(_flow(hass, {"reported_server": NEW}).async_step_server(
        {"server_uri": NEW}
    ))
    assert result["type"] == "form"
    assert result["step_id"] == "server"
    assert result["errors"] == {"base": code}
    assert (entry.data, entry.unique_id) == before
    assert reloads == []


def test_the_same_server_and_key_is_not_probed(monkeypatch) -> None:
    hass, _ = _hass(_Entry(), _Coordinator(1))
    probe = _Probe(monkeypatch, seen=FLEET)
    result = _run(_flow(hass, None).async_step_server(
        {"server_uri": f"https://{OLD}/"}
    ))
    assert result["errors"] == {"base": "same_server"}
    assert probe.calls == []


def test_the_same_server_with_a_new_key_is_probed(monkeypatch) -> None:
    """Negative control of the above: only the key field differs."""
    hass, _ = _hass(_Entry(), _Coordinator(1))
    probe = _Probe(monkeypatch, seen=FLEET)
    _run(_flow(hass, None).async_step_server(
        {"server_uri": f"https://{OLD}/", "auth_key": NEW_KEY}
    ))
    assert probe.calls == [(f"https://{OLD}/", NEW_KEY)]


def test_a_pair_another_entry_already_polls_is_refused(monkeypatch) -> None:
    entry = _Entry()
    other = _Entry(entry_id="other", server=NEW, key=KEY)
    hass, reloads = _hass(entry, _Coordinator(1), others=[other])
    _Probe(monkeypatch, seen=FLEET)
    flow = _flow(hass, {"reported_server": NEW})
    _run(flow.async_step_server({"server_uri": NEW}))
    result = _run(flow.async_step_confirm({}))
    assert result["reason"] == "already_configured"
    assert entry.data["server_uri"] == OLD
    assert reloads == []


def test_the_key_never_reaches_the_log(monkeypatch, caplog) -> None:
    hass, _ = _hass(_Entry(), _Coordinator(1))
    _Probe(monkeypatch, error=ShellyCloudError("odd", status=500))
    with caplog.at_level(logging.DEBUG):
        _run(_flow(hass, {"reported_server": NEW}).async_step_server(
            {"server_uri": NEW, "auth_key": NEW_KEY}
        ))
    assert caplog.records, "the unexpected error is logged"
    assert NEW_KEY not in caplog.text
    assert KEY not in caplog.text


def test_without_a_loaded_coordinator_the_registry_decides_what_is_known(
    monkeypatch,
) -> None:
    """Entry not set up: N from the device registry, X unknown, so the user
    has to confirm explicitly."""
    hass, _ = _hass(_Entry(), None)
    monkeypatch.setattr(repairs, "entry_shelly_ids", lambda reg, eid: set(FLEET))
    monkeypatch.setattr(repairs.dr, "async_get", lambda h: None)
    _Probe(monkeypatch, seen=FLEET)
    result = _run(_flow(hass, {"reported_server": NEW}).async_step_server(
        {"server_uri": NEW}
    ))
    assert result["step_id"] == "confirm_not_better"
    assert result["description_placeholders"]["current_reported"] == "?"
    assert result["description_placeholders"]["new_reported"] == "20"
    assert result["description_placeholders"]["known"] == "20"


def test_an_unrelated_issue_gets_the_plain_confirm_flow() -> None:
    from homeassistant.components.repairs import ConfirmRepairFlow

    flow = asyncio.run(
        repairs.async_create_fix_flow(None, "rate_limited_x", None)
    )
    assert isinstance(flow, ConfirmRepairFlow)


# ── Part D: the coordinator signal behind the binary sensor ───────────


def _coordinator(monkeypatch, registered: set[str]):
    from custom_components.shelly_cloud_diy import coordinator as coordinator_mod
    from custom_components.shelly_cloud_diy.coordinator import (
        ShellyCloudCoordinator,
    )

    monkeypatch.setattr(
        coordinator_mod, "async_manage_account_moved_issue",
        lambda *a, **k: None,
    )
    coord = object.__new__(ShellyCloudCoordinator)
    coord.hass = None
    coord._entry = SimpleNamespace(
        entry_id=ENTRY_ID, title="t", data={"server_uri": OLD},
        options={"create_all_initially": True},
    )
    coord._registered_shelly_ids = lambda: set(registered)
    coord._moved_streak = 0
    coord._moved_since = None
    coord._moved_reported = False
    coord.async_update_listeners = lambda: None
    return coord


def test_the_coordinator_counts_reported_known_devices_on_every_poll(
    monkeypatch,
) -> None:
    coord = _coordinator(monkeypatch, FLEET)
    coord._evaluate_account_moved(set(FLEET) | {"extra"})
    assert coord.account_device_counts == (20, 20)
    assert coord.account_known_device_ids == frozenset(FLEET)
    coord._evaluate_account_moved({"dev00"})
    assert coord.account_device_counts == (1, 20)


def test_suspicion_follows_the_matured_count_verdict(monkeypatch) -> None:
    coord = _coordinator(monkeypatch, FLEET)
    assert coord.server_move_suspected is False
    coord._moved_reported = True
    assert coord.server_move_suspected is True


def test_suspicion_follows_a_token_naming_another_server(monkeypatch, reg) -> None:
    from tests.test_token_server_check import _token

    real = _coordinator(monkeypatch, FLEET)
    hass = SimpleNamespace(data={DOMAIN: {ENTRY_ID: real}})
    calls: list[int] = []
    real.async_update_listeners = lambda: calls.append(1)

    ri.async_manage_token_server_issue(hass, _Entry(), _token(f"https://{NEW}"))
    assert real.token_reported_server == NEW
    assert real.server_move_suspected is True
    assert calls == [1]

    reg.ignore()                                  # Ignore changes nothing here
    assert real.server_move_suspected is True

    ri.async_manage_token_server_issue(hass, _Entry(), _token(f"https://{OLD}"))
    assert real.token_reported_server is None
    assert real.server_move_suspected is False


def test_a_claimless_token_leaves_the_suspicion_alone(monkeypatch, reg) -> None:
    """Negative control: only the second token's claim is missing."""
    from tests.test_token_server_check import _token

    real = _coordinator(monkeypatch, FLEET)
    hass = SimpleNamespace(data={DOMAIN: {ENTRY_ID: real}})
    ri.async_manage_token_server_issue(hass, _Entry(), _token(f"https://{NEW}"))
    ri.async_manage_token_server_issue(hass, _Entry(), _token(with_claim=False))
    assert real.token_reported_server == NEW


def test_setup_relearns_the_reported_server_from_a_standing_card(
    monkeypatch, reg,
) -> None:
    """A reload keeps the card (issue registry) but builds a new coordinator."""
    from tests.test_token_server_check import _token

    ri.async_manage_token_server_issue(None, _Entry(), _token(f"https://{NEW}"))
    reg.ignore()
    real = _coordinator(monkeypatch, FLEET)
    hass = SimpleNamespace(data={DOMAIN: {ENTRY_ID: real}})
    ri.async_reconcile_reported_server(hass, _Entry(), cloud_control=True)
    assert real.token_reported_server == NEW


# ── Part E: the diagnostic entities on the account device ─────────────


def _account_entities():
    from custom_components.shelly_cloud_diy.entities.account import (
        ShellyCloudServerSensor,
        ShellyServerMoveSuspectedSensor,
    )

    return ShellyCloudServerSensor, ShellyServerMoveSuspectedSensor


def _entity_coordinator(**kw):
    base = dict(
        server_move_suspected=False,
        token_reported_server=None,
        account_device_counts=(20, 20),
        last_update_success=True,
    )
    base.update(kw)
    return SimpleNamespace(**base, async_add_listener=lambda *a, **k: None)


def test_the_cloud_server_sensor_shows_the_configured_host() -> None:
    server_cls, _ = _account_entities()
    entity = server_cls(_entity_coordinator(), _Entry(server=f"https://{OLD}/"))
    assert entity.native_value == OLD
    assert entity.unique_id == f"{ENTRY_ID}_cloud_server"
    assert entity.entity_category == "diagnostic"
    assert entity.translation_key == "cloud_server"


def test_the_suspicion_sensor_is_a_diagnostic_problem_sensor() -> None:
    _, moved_cls = _account_entities()
    entity = moved_cls(
        _entity_coordinator(
            server_move_suspected=True, token_reported_server=NEW,
            account_device_counts=(1, 20),
        ),
        _Entry(),
    )
    assert entity.is_on is True
    assert entity.device_class == "problem"
    assert entity.entity_category == "diagnostic"
    assert entity.unique_id == f"{ENTRY_ID}_server_move_suspected"
    assert entity.translation_key == "server_move_suspected"
    assert entity.extra_state_attributes == {
        "reported_server": NEW,
        "missing_devices": 19,
        "known_devices": 20,
    }


def test_the_suspicion_sensor_is_off_without_a_signal() -> None:
    """Negative control: only the coordinator's verdict differs."""
    _, moved_cls = _account_entities()
    entity = moved_cls(_entity_coordinator(), _Entry())
    assert entity.is_on is False
    assert entity.extra_state_attributes == {
        "reported_server": None, "missing_devices": 0, "known_devices": 20,
    }


def test_both_entities_sit_on_one_account_service_device() -> None:
    server_cls, moved_cls = _account_entities()
    a = server_cls(_entity_coordinator(), _Entry()).device_info
    b = moved_cls(_entity_coordinator(), _Entry()).device_info
    assert a == b
    assert a["entry_type"] == "service"
    assert a["translation_key"] == "account"
    assert a["translation_placeholders"] == {"entry_title": "Shelly Cloud"}
    (identifier,) = a["identifiers"]
    assert identifier[1] == ENTRY_ID
    # Not a Shelly id: every device walk in this integration keys on
    # (DOMAIN, <shelly id>), so the account device must not carry one.
    assert identifier[0] != DOMAIN


def test_the_account_device_is_not_a_shelly_device_to_the_registry_walks() -> None:
    """entry_shelly_ids feeds the server-move check, orphans and the rest."""
    from custom_components.shelly_cloud_diy.utils import registry as reg_utils

    server_cls, _ = _account_entities()
    info = server_cls(_entity_coordinator(), _Entry()).device_info
    account = SimpleNamespace(identifiers=info["identifiers"], disabled_by=None)
    shelly = SimpleNamespace(identifiers={(DOMAIN, "dev00")}, disabled_by=None)
    fake_dr = SimpleNamespace(
        async_entries_for_config_entry=lambda r, eid: [account, shelly]
    )
    original = reg_utils.dr
    reg_utils.dr = fake_dr
    try:
        assert reg_utils.entry_shelly_ids(None, ENTRY_ID) == {"dev00"}
    finally:
        reg_utils.dr = original


# ── Part F: translations ──────────────────────────────────────────────


def _load(rel: str) -> dict:
    with open(os.path.join(_COMPONENT_DIR, rel), encoding="utf-8") as fh:
        return json.load(fh)


FILES = ("strings.json", "translations/en.json", "translations/de.json")
FIX_STEPS = {"server", "server_manual", "confirm", "confirm_not_better"}
FIX_ERRORS = {"invalid_auth", "rate_limited", "cannot_connect", "unknown",
              "same_server"}
FIX_ABORTS = {"server_changed", "kept_current_server", "already_configured",
              "entry_missing"}


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("key", ["account_moved", "account_moved_reported"])
def test_both_card_texts_carry_the_fix_flow(name: str, key: str) -> None:
    fix = _load(name)["issues"][key]["fix_flow"]
    assert set(fix["step"]) == FIX_STEPS
    assert set(fix["error"]) == FIX_ERRORS
    assert set(fix["abort"]) == FIX_ABORTS


@pytest.mark.parametrize(
    ("name", "action"),
    [
        ("translations/en.json", "Find Shelly devices no longer in your account"),
        ("translations/de.json", "Shelly-Geräte finden, die nicht mehr in deinem Konto sind"),
    ],
)
def test_the_manual_step_keeps_the_hints_of_the_old_card(
    name: str, action: str
) -> None:
    """A fixable card shows no description (hassfest forbids one), so the
    two "it may not be a server move" hints the card text used to carry —
    a BLU gateway that is offline, devices removed on purpose — live in the
    flow step that opens when no server is reported."""
    step = _load(name)["issues"]["account_moved"]["fix_flow"]["step"]["server_manual"]
    assert "BLU" in step["description"]
    assert f"**{action}**" in step["description"]


@pytest.mark.parametrize("name", FILES)
def test_the_new_entities_and_the_device_are_translated(name: str) -> None:
    data = _load(name)
    assert data["entity"]["sensor"]["cloud_server"]["name"]
    assert data["entity"]["binary_sensor"]["server_move_suspected"]["name"]
    assert "{entry_title}" in data["device"]["account"]["name"]


def test_the_german_fix_flow_is_translated_with_umlauts() -> None:
    en = _load("translations/en.json")["issues"]
    de = _load("translations/de.json")["issues"]
    for key in ("account_moved", "account_moved_reported"):
        for step, body in de[key]["fix_flow"]["step"].items():
            assert body["description"] != en[key]["fix_flow"]["step"][step][
                "description"
            ], (key, step)
    blob = json.dumps(de, ensure_ascii=False)
    assert "ü" in blob and "ä" in blob
    for spelled_out in ("ueber", "Geraet", "waehl", "fuer "):
        assert spelled_out not in blob, spelled_out


@pytest.mark.parametrize("key", ["account_moved", "account_moved_reported"])
def test_fix_flow_placeholders_match_the_code(key: str) -> None:
    import re

    supplied = {
        "server": {"entry_title", "configured_server", "reported_server",
                   "current_reported", "known"},
        "server_manual": {"entry_title", "configured_server",
                          "current_reported", "known"},
        "confirm": {"entry_title", "current_server", "current_reported",
                    "new_server", "new_reported", "known", "total"},
    }
    supplied["confirm_not_better"] = supplied["confirm"]
    for name in ("translations/en.json", "translations/de.json"):
        steps = _load(name)["issues"][key]["fix_flow"]["step"]
        for step, body in steps.items():
            used = set(re.findall(r"\{(\w+)\}", json.dumps(body)))
            assert used <= supplied[step], (name, step, used - supplied[step])
