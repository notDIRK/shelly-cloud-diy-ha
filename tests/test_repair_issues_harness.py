"""Live issue-registry tests for the ``repair_issues`` registry wrappers.

``tests/test_repair_issues.py`` is deliberately pure-logic: it stubs the
four ``async_manage_*`` / ``async_clear_entry_issues`` wrappers so it can
run against any Home Assistant version in the two-venv runner. That leaves
the wrappers themselves — and the load-bearing assumption they rest on —
unexecuted.

The assumption: ``ir.async_create_issue`` is an idempotent upsert. Calling
it on every poll while the condition holds must

* not churn the registry (no spurious ``create``/``update`` events, stable
  ``created`` timestamp), and
* **not destroy a user's "Ignore"** — the registry stores the dismissal on
  the issue itself as ``dismissed_version``.

That is why ``repair_issues.py`` carries no ``_issue_raised`` guard
booleans. If the assumption were false the repair card would come back
seconds after every dismissal, so it is verified here against a REAL
``homeassistant.helpers.issue_registry`` on a real ``hass`` object.

This file needs ``pytest-homeassistant-custom-component``, which is
deliberately NOT installed in the two matrix venvs (it hard-pins
``homeassistant==``, which would collapse the min/max bracket). It lives in
a third, isolated venv and is skipped cleanly everywhere else::

    ~/.venvs/shelly-diy-harness/bin/python -m pytest \\
        tests/test_repair_issues_harness.py \\
        -p pytest_homeassistant_custom_component -o asyncio_mode=auto

The plugin and the asyncio mode are passed on the command line rather than
via a conftest/ini so that ``pytest tests/`` in the two matrix venvs is
completely untouched; there this module simply reports SKIPPED.

The harness pins ``homeassistant==2025.1.4`` (this repo's stated minimum,
and the newest HA that ``pytest-homeassistant-custom-component`` ships a
release for), so these tests execute against the OLD end of the bracket.
They transfer to the new end by inspection: ``IssueRegistry
.async_get_or_create/.async_delete/.async_ignore`` and the module-level
``async_create_issue/async_delete_issue/async_ignore_issue`` are
byte-identical between 2025.1.4 and 2026.7.2, as is the ``IssueEntry``
field set. If a future HA changes any of them, re-run this file.
"""
from __future__ import annotations

import pytest

pytest.importorskip(
    "pytest_homeassistant_custom_component",
    reason="live issue-registry harness venv not present in this environment",
)

from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_capture_events,
)

from homeassistant.const import __version__ as HA_VERSION  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402

from custom_components.shelly_cloud_diy.const import DOMAIN  # noqa: E402
from custom_components.shelly_cloud_diy.repair_issues import (  # noqa: E402
    ISSUE_HISTORY_IMPORT_FAILED,
    ISSUE_MISSING_DEVICES,
    ISSUE_RATE_LIMITED,
    ISSUE_RELAY_FAULT,
    async_clear_entry_issues,
    async_manage_history_import_issue,
    async_manage_missing_devices_issue,
    async_manage_rate_limit_issue,
    async_manage_relay_fault_issue,
    format_device_list,
    format_relay_fault_list,
    issue_id,
)

pytestmark = pytest.mark.asyncio


# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def entry() -> MockConfigEntry:
    """A config entry standing in for one Shelly Cloud account."""
    return MockConfigEntry(
        domain=DOMAIN, title="Shelly Cloud", entry_id="entry_one"
    )


@pytest.fixture
def other_entry() -> MockConfigEntry:
    """A second account, used to prove per-entry isolation."""
    return MockConfigEntry(
        domain=DOMAIN, title="Second Account", entry_id="entry_two"
    )


@pytest.fixture
def events(hass: HomeAssistant) -> list:
    """Every issue-registry update event fired during a test."""
    return async_capture_events(hass, ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED)


def _actions(events: list) -> list[str]:
    return [e.data["action"] for e in events]


# ── 1. Each wrapper creates the issue it advertises ───────────────────


async def test_rate_limit_wrapper_creates_expected_issue(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The rate-limit wrapper writes a real, correctly-shaped issue."""
    async_manage_rate_limit_issue(hass, entry, active=True)

    reg = ir.async_get(hass)
    iid = issue_id(ISSUE_RATE_LIMITED, entry.entry_id)
    issue = reg.async_get_issue(DOMAIN, iid)

    assert issue is not None
    assert issue.issue_id == f"rate_limited_{entry.entry_id}"
    assert issue.domain == DOMAIN
    assert issue.translation_key == ISSUE_RATE_LIMITED
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.active is True
    assert issue.dismissed_version is None
    assert issue.translation_placeholders == {"entry_title": "Shelly Cloud"}


async def test_missing_devices_wrapper_creates_expected_issue(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The missing-devices wrapper renders count + formatted id list."""
    missing = {"3494546e1f2a", "3494546e1f2b"}
    names = {"3494546e1f2a": "Wohnzimmer"}

    async_manage_missing_devices_issue(
        hass, entry, active=True, missing=missing, names=names
    )

    reg = ir.async_get(hass)
    iid = issue_id(ISSUE_MISSING_DEVICES, entry.entry_id)
    issue = reg.async_get_issue(DOMAIN, iid)

    assert issue is not None
    assert issue.issue_id == f"missing_devices_{entry.entry_id}"
    assert issue.translation_key == ISSUE_MISSING_DEVICES
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.translation_placeholders == {
        "entry_title": "Shelly Cloud",
        "count": "2",
        "device_ids": format_device_list(missing, names),
    }
    # The rendered list is what the user actually reads.
    assert (
        issue.translation_placeholders["device_ids"]
        == "Wohnzimmer (3494546e1f2a), 3494546e1f2b"
    )


async def test_history_import_wrapper_creates_expected_issue(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The historical-import wrapper writes a real, correct issue."""
    async_manage_history_import_issue(hass, entry, active=True)

    reg = ir.async_get(hass)
    iid = issue_id(ISSUE_HISTORY_IMPORT_FAILED, entry.entry_id)
    issue = reg.async_get_issue(DOMAIN, iid)

    assert issue is not None
    assert issue.issue_id == f"history_import_failed_{entry.entry_id}"
    assert issue.translation_key == ISSUE_HISTORY_IMPORT_FAILED
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.translation_placeholders == {"entry_title": "Shelly Cloud"}


async def test_issue_ids_are_namespaced_per_entry(
    hass: HomeAssistant, entry: MockConfigEntry, other_entry: MockConfigEntry
) -> None:
    """Two accounts raise two distinct cards, not one clobbered card."""
    async_manage_rate_limit_issue(hass, entry, active=True)
    async_manage_rate_limit_issue(hass, other_entry, active=True)

    reg = ir.async_get(hass)
    first = reg.async_get_issue(
        DOMAIN, issue_id(ISSUE_RATE_LIMITED, entry.entry_id)
    )
    second = reg.async_get_issue(
        DOMAIN, issue_id(ISSUE_RATE_LIMITED, other_entry.entry_id)
    )
    assert first is not None and second is not None
    assert first.issue_id != second.issue_id
    assert first.translation_placeholders["entry_title"] == "Shelly Cloud"
    assert second.translation_placeholders["entry_title"] == "Second Account"


# ── 2. THE CORE CLAIM: repeated calls do not churn ────────────────────


@pytest.mark.parametrize("polls", [2, 20])
async def test_repeated_rate_limit_calls_do_not_churn(
    hass: HomeAssistant, entry: MockConfigEntry, events: list, polls: int
) -> None:
    """Re-raising an unchanged issue fires exactly one create, ever.

    This is what licenses calling the wrapper unconditionally from every
    poll instead of guarding it with an ``_issue_raised`` boolean.
    """
    async_manage_rate_limit_issue(hass, entry, active=True)
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    iid = issue_id(ISSUE_RATE_LIMITED, entry.entry_id)
    first = reg.async_get_issue(DOMAIN, iid)
    assert _actions(events) == ["create"]

    for _ in range(polls):
        async_manage_rate_limit_issue(hass, entry, active=True)
    await hass.async_block_till_done()

    again = reg.async_get_issue(DOMAIN, iid)
    # Same object — async_get_or_create did not even build a replacement.
    assert again is first
    assert again.created == first.created
    # And no further registry traffic: no update events at all.
    assert _actions(events) == ["create"]


async def test_repeated_missing_devices_calls_do_not_churn(
    hass: HomeAssistant, entry: MockConfigEntry, events: list
) -> None:
    """An unchanged missing set re-raised 20x stays one create."""
    missing = {"aaaa", "bbbb"}
    for _ in range(20):
        async_manage_missing_devices_issue(
            hass, entry, active=True, missing=missing, names={}
        )
    await hass.async_block_till_done()

    assert _actions(events) == ["create"]


async def test_missing_devices_set_change_updates_in_place(
    hass: HomeAssistant, entry: MockConfigEntry, events: list
) -> None:
    """A CHANGED missing set updates once — never delete-then-create.

    A delete+create would reset the user's Ignore; an update preserves it.
    """
    async_manage_missing_devices_issue(
        hass, entry, active=True, missing={"aaaa"}, names={}
    )
    await hass.async_block_till_done()

    async_manage_missing_devices_issue(
        hass, entry, active=True, missing={"aaaa", "bbbb"}, names={}
    )
    await hass.async_block_till_done()

    assert _actions(events) == ["create", "update"]
    assert "remove" not in _actions(events)

    reg = ir.async_get(hass)
    issue = reg.async_get_issue(
        DOMAIN, issue_id(ISSUE_MISSING_DEVICES, entry.entry_id)
    )
    assert issue.translation_placeholders["count"] == "2"


async def test_repeated_history_import_calls_do_not_churn(
    hass: HomeAssistant, entry: MockConfigEntry, events: list
) -> None:
    """The historical-import wrapper is idempotent too."""
    for _ in range(20):
        async_manage_history_import_issue(hass, entry, active=True)
    await hass.async_block_till_done()

    assert _actions(events) == ["create"]


# ── 3. THE DISMISSAL CLAIM (the one that matters most) ────────────────


@pytest.mark.parametrize(
    ("raise_issue", "kind"),
    [
        (
            lambda hass, entry: async_manage_rate_limit_issue(
                hass, entry, active=True
            ),
            ISSUE_RATE_LIMITED,
        ),
        (
            lambda hass, entry: async_manage_missing_devices_issue(
                hass, entry, active=True, missing={"aaaa"}, names={}
            ),
            ISSUE_MISSING_DEVICES,
        ),
        (
            lambda hass, entry: async_manage_history_import_issue(
                hass, entry, active=True
            ),
            ISSUE_HISTORY_IMPORT_FAILED,
        ),
    ],
    ids=["rate_limited", "missing_devices", "history_import_failed"],
)
async def test_user_dismissal_survives_further_polls(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    events: list,
    raise_issue,
    kind: str,
) -> None:
    """Ignoring a card must stick even though every poll re-raises it.

    If this fails, ``repair_issues.py`` needs its guard booleans back.
    """
    raise_issue(hass, entry)
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    iid = issue_id(kind, entry.entry_id)

    # The user clicks "Ignore" in the Repairs panel.
    ir.async_ignore_issue(hass, DOMAIN, iid, True)
    await hass.async_block_till_done()

    dismissed = reg.async_get_issue(DOMAIN, iid)
    assert dismissed.dismissed_version == HA_VERSION
    events.clear()

    # ~100 more polls with the condition still active.
    for _ in range(100):
        raise_issue(hass, entry)
    await hass.async_block_till_done()

    still = reg.async_get_issue(DOMAIN, iid)
    assert still is not None
    assert still.dismissed_version == HA_VERSION, (
        "re-raising the issue destroyed the user's Ignore — "
        "the no-guard design in repair_issues.py is invalid"
    )
    assert still.created == dismissed.created
    assert _actions(events) == []


async def test_dismissal_survives_a_changing_missing_set(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Even a placeholder-changing re-raise keeps the dismissal.

    This is the case the docstring on ``async_manage_missing_devices_issue``
    warns about: a delete-then-create here would silently un-ignore.
    """
    async_manage_missing_devices_issue(
        hass, entry, active=True, missing={"aaaa"}, names={}
    )
    await hass.async_block_till_done()

    iid = issue_id(ISSUE_MISSING_DEVICES, entry.entry_id)
    ir.async_ignore_issue(hass, DOMAIN, iid, True)
    await hass.async_block_till_done()

    async_manage_missing_devices_issue(
        hass, entry, active=True, missing={"aaaa", "bbbb", "cccc"}, names={}
    )
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    issue = reg.async_get_issue(DOMAIN, iid)
    assert issue.dismissed_version == HA_VERSION
    assert issue.translation_placeholders["count"] == "3"


async def test_dismissal_does_not_survive_a_genuine_clear_and_reraise(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Deleting genuinely resets the dismissal — the intended semantics.

    The condition resolving and then recurring later is a NEW event and
    should show the user a fresh card.
    """
    async_manage_rate_limit_issue(hass, entry, active=True)
    iid = issue_id(ISSUE_RATE_LIMITED, entry.entry_id)
    ir.async_ignore_issue(hass, DOMAIN, iid, True)
    await hass.async_block_till_done()

    async_manage_rate_limit_issue(hass, entry, active=False)
    async_manage_rate_limit_issue(hass, entry, active=True)
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, iid).dismissed_version is None


# ── 4. active=False deletes; deleting nothing is a no-op ──────────────


@pytest.mark.parametrize(
    ("raise_issue", "clear_issue", "kind"),
    [
        (
            lambda hass, entry: async_manage_rate_limit_issue(
                hass, entry, active=True
            ),
            lambda hass, entry: async_manage_rate_limit_issue(
                hass, entry, active=False
            ),
            ISSUE_RATE_LIMITED,
        ),
        (
            lambda hass, entry: async_manage_missing_devices_issue(
                hass, entry, active=True, missing={"aaaa"}, names={}
            ),
            lambda hass, entry: async_manage_missing_devices_issue(
                hass, entry, active=False, missing=set(), names={}
            ),
            ISSUE_MISSING_DEVICES,
        ),
        (
            lambda hass, entry: async_manage_history_import_issue(
                hass, entry, active=True
            ),
            lambda hass, entry: async_manage_history_import_issue(
                hass, entry, active=False
            ),
            ISSUE_HISTORY_IMPORT_FAILED,
        ),
    ],
    ids=["rate_limited", "missing_devices", "history_import_failed"],
)
async def test_inactive_deletes_and_repeat_delete_is_a_noop(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    events: list,
    raise_issue,
    clear_issue,
    kind: str,
) -> None:
    """``active=False`` removes the card; deleting again does not raise."""
    reg = ir.async_get(hass)
    iid = issue_id(kind, entry.entry_id)

    # Deleting before anything was ever raised must be a silent no-op.
    clear_issue(hass, entry)
    await hass.async_block_till_done()
    assert reg.async_get_issue(DOMAIN, iid) is None
    assert _actions(events) == []

    raise_issue(hass, entry)
    clear_issue(hass, entry)
    await hass.async_block_till_done()
    assert reg.async_get_issue(DOMAIN, iid) is None
    assert _actions(events) == ["create", "remove"]

    # And again, on an id that is now gone.
    events.clear()
    for _ in range(5):
        clear_issue(hass, entry)
    await hass.async_block_till_done()
    assert _actions(events) == []


# ── 5. async_clear_entry_issues is entry-scoped ───────────────────────


async def test_clear_entry_issues_removes_only_this_entry(
    hass: HomeAssistant, entry: MockConfigEntry, other_entry: MockConfigEntry
) -> None:
    """Unloading one account must not wipe the other account's cards."""
    for target in (entry, other_entry):
        async_manage_rate_limit_issue(hass, target, active=True)
        async_manage_missing_devices_issue(
            hass, target, active=True, missing={"aaaa"}, names={}
        )
        async_manage_history_import_issue(hass, target, active=True)
        async_manage_relay_fault_issue(
            hass, target, active=True, faults={("aaaa", 0)}, names={}
        )
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    kinds = (
        ISSUE_RATE_LIMITED,
        ISSUE_MISSING_DEVICES,
        ISSUE_HISTORY_IMPORT_FAILED,
        ISSUE_RELAY_FAULT,
    )
    assert len(reg.issues) == 8

    async_clear_entry_issues(hass, entry)
    await hass.async_block_till_done()

    for kind in kinds:
        assert (
            reg.async_get_issue(DOMAIN, issue_id(kind, entry.entry_id))
            is None
        )
        assert (
            reg.async_get_issue(DOMAIN, issue_id(kind, other_entry.entry_id))
            is not None
        )
    assert len(reg.issues) == 4


async def test_clear_entry_issues_on_a_clean_entry_is_a_noop(
    hass: HomeAssistant, entry: MockConfigEntry, events: list
) -> None:
    """A setup that never raised anything unloads without registry traffic."""
    async_clear_entry_issues(hass, entry)
    await hass.async_block_till_done()

    assert ir.async_get(hass).issues == {}
    assert _actions(events) == []


async def test_relay_fault_wrapper_creates_expected_issue(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The stuck-contact wrapper renders the affected channels.

    Worth running against the real registry rather than only as a pure
    function: this card is the one surface a user sees without having gone
    looking for a diagnostic entity first, so a placeholder the registry
    refuses to render would make the whole feature silent.
    """
    faults = {("5432044e9768", 0), ("3494546e1f2a", 1)}
    names = {"5432044e9768": "Büro Licht"}

    async_manage_relay_fault_issue(
        hass, entry, active=True, faults=faults, names=names
    )
    await hass.async_block_till_done()

    reg = ir.async_get(hass)
    issue = reg.async_get_issue(
        DOMAIN, issue_id(ISSUE_RELAY_FAULT, entry.entry_id)
    )

    assert issue is not None
    assert issue.translation_key == ISSUE_RELAY_FAULT
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.translation_placeholders == {
        "entry_title": "Shelly Cloud",
        "count": "2",
        "devices": format_relay_fault_list(faults, names),
    }
    rendered = issue.translation_placeholders["devices"]
    assert "Büro Licht (5432044e9768)" in rendered
    assert "3494546e1f2a channel 2" in rendered


async def test_relay_fault_card_survives_a_second_failing_actuator(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Upsert, not delete-then-create: a user who dismissed the card for one
    welded relay must not have it reappear un-ignored because a second one
    joined the list."""
    reg = ir.async_get(hass)
    iid = issue_id(ISSUE_RELAY_FAULT, entry.entry_id)

    async_manage_relay_fault_issue(
        hass, entry, active=True, faults={("aaaa", 0)}, names={}
    )
    await hass.async_block_till_done()
    ir.async_ignore_issue(hass, DOMAIN, iid, True)
    await hass.async_block_till_done()
    dismissed = reg.async_get_issue(DOMAIN, iid).dismissed_version
    assert dismissed is not None

    async_manage_relay_fault_issue(
        hass, entry, active=True, faults={("aaaa", 0), ("bbbb", 0)}, names={}
    )
    await hass.async_block_till_done()

    issue = reg.async_get_issue(DOMAIN, iid)
    assert issue.dismissed_version == dismissed, "the Ignore was destroyed"
    assert issue.translation_placeholders["count"] == "2"


# ── #71 follow-up: the token-reported variant of the account_moved card ──


def _jwt_with_server(server: str) -> str:
    import base64
    import json

    def seg(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'HS256'})}.{seg({'exp': 1, 'user_api_url': server})}.c2ln"


async def test_ignore_survives_the_swap_between_the_two_account_moved_texts(
    hass: HomeAssistant,
) -> None:
    """Count card ignored, then a token names another server: one card, still ignored.

    ``test_token_server_check.py`` relies on a fake registry that keeps
    ``dismissed_version`` when an upsert changes the translation key. This
    proves the real registry does.
    """
    from custom_components.shelly_cloud_diy.repair_issues import (
        ISSUE_ACCOUNT_MOVED,
        TRANSLATION_ACCOUNT_MOVED_REPORTED,
        async_manage_account_moved_issue,
        async_manage_token_server_issue,
    )

    entry = MockConfigEntry(
        domain=DOMAIN, title="Shelly Cloud", entry_id="entry_one",
        data={"server_uri": "shelly-50-eu.shelly.cloud"},
    )
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    reg = ir.async_get(hass)

    async_manage_account_moved_issue(
        hass, entry, active=True, missing_count=3, known_count=4,
        server_uri="shelly-50-eu.shelly.cloud",
    )
    ir.async_ignore_issue(hass, DOMAIN, iid, True)
    async_manage_token_server_issue(
        hass, entry, _jwt_with_server("https://shelly-323-eu.shelly.cloud")
    )
    await hass.async_block_till_done()

    issue = reg.async_get_issue(DOMAIN, iid)
    assert issue.translation_key == TRANSLATION_ACCOUNT_MOVED_REPORTED
    assert issue.dismissed_version == HA_VERSION
    assert issue.translation_placeholders["reported_server"] == "shelly-323-eu.shelly.cloud"

    # A healthy poll leaves the reported card alone …
    async_manage_account_moved_issue(
        hass, entry, active=False, missing_count=0, known_count=4,
        server_uri="",
    )
    assert reg.async_get_issue(DOMAIN, iid) is not None
    # … a token naming the configured server hands it to the count check
    # (no coordinator is loaded here, so the count is unknown) — Ignore kept …
    async_manage_token_server_issue(
        hass, entry, _jwt_with_server("https://shelly-50-eu.shelly.cloud/")
    )
    handed = reg.async_get_issue(DOMAIN, iid)
    assert handed.data == {"count_decides": 1}
    assert handed.dismissed_version == HA_VERSION
    # … the count still holds: its own text comes back, still ignored …
    async_manage_account_moved_issue(
        hass, entry, active=True, missing_count=3, known_count=4,
        server_uri="shelly-50-eu.shelly.cloud",
    )
    back = reg.async_get_issue(DOMAIN, iid)
    assert back.translation_key == ISSUE_ACCOUNT_MOVED
    assert back.dismissed_version == HA_VERSION
    assert not back.data
    # … and only the devices returning deletes it.
    async_manage_account_moved_issue(
        hass, entry, active=False, missing_count=0, known_count=4,
        server_uri="",
    )
    assert reg.async_get_issue(DOMAIN, iid) is None


# ── The server-move card's Fix flow, through Home Assistant ────
#
# The pure tests (test_server_move_fix_flow.py) drive the flow class
# directly. These run it the way the UI does: the real repairs component
# loads this integration's ``repairs.py`` through its platform loader (the
# eager scan that once made a ``repairs.py`` a landmine on this HA version),
# and the real RepairsFlowManager routes steps, serialises the forms and
# handles the abort. Only the Shelly client and the entry reload are faked —
# no network, no integration setup.

_OLD = "shelly-50-eu.shelly.cloud"
_NEW = "shelly-323-eu.shelly.cloud"
_KEY = "FAKE-AUTH-KEY-not-a-real-credential-b86h"  # noqa: S105


async def _fix_flow_setup(hass, monkeypatch, seen: set[str], error=None):
    import importlib.util
    import sys
    from types import ModuleType, SimpleNamespace

    # This venv pins HA 2025.1.4 and does not carry the integration's own
    # requirement ``aioshelly``, which only supplies display names for device
    # models (entities/descriptions.py). The flow never reads one, so a stub
    # with an empty table is enough; with aioshelly installed it is unused.
    if importlib.util.find_spec("aioshelly") is None:
        stub, const = ModuleType("aioshelly"), ModuleType("aioshelly.const")
        const.MODEL_NAMES = {}
        stub.const = const
        monkeypatch.setitem(sys.modules, "aioshelly", stub)
        monkeypatch.setitem(sys.modules, "aioshelly.const", const)

    from homeassistant.components.repairs import repairs_flow_manager
    from homeassistant.setup import async_setup_component

    from custom_components.shelly_cloud_diy import config_flow
    from custom_components.shelly_cloud_diy.repair_issues import (
        ISSUE_ACCOUNT_MOVED,
        async_manage_token_server_issue,
    )

    assert await async_setup_component(hass, "repairs", {})
    entry = MockConfigEntry(
        domain=DOMAIN, title="Shelly Cloud", entry_id="entry_one",
        data={"server_uri": _OLD, "auth_key": _KEY},
        options={"create_all_initially": True},
        unique_id=config_flow._entry_unique_id(_OLD, _KEY),
    )
    entry.add_to_hass(hass)
    # Marks the integration loaded, so the repairs platform loader finds
    # ``custom_components/shelly_cloud_diy/repairs.py`` — without setting
    # the integration up.
    hass.config.components.add(DOMAIN)
    hass.data[DOMAIN] = {
        entry.entry_id: SimpleNamespace(
            account_device_counts=(1, 4),
            account_known_device_ids=frozenset({"a", "b", "c", "d"}),
            async_set_token_reported_server=lambda host: None,
        )
    }
    async_manage_token_server_issue(
        hass, entry, _jwt_with_server(f"https://{_NEW}")
    )

    calls: list[tuple[str, str]] = []

    class _Api:
        def __init__(self, session, server_uri, auth_key) -> None:
            calls.append((server_uri, auth_key))

        async def get_all_status(self):
            if error is not None:
                raise error
            return {"devices_status": {d: {} for d in seen}}

    monkeypatch.setattr(config_flow, "ShellyCloudControl", _Api)
    # No real aiohttp session: it would start a shutdown thread the harness
    # rightly flags as lingering.
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda h: None)
    reloads: list[str] = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reloads.append)
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    return entry, repairs_flow_manager(hass), iid, calls, reloads


def _serialisable(result) -> None:
    """What the websocket API does with every form before the UI sees it."""
    import voluptuous_serialize
    from homeassistant.helpers import config_validation as cv

    voluptuous_serialize.convert(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )


async def test_fix_flow_switches_to_a_better_server_through_the_real_manager(
    hass: HomeAssistant, enable_custom_integrations, monkeypatch
) -> None:
    entry, manager, iid, calls, reloads = await _fix_flow_setup(
        hass, monkeypatch, seen={"a", "b", "c", "d", "x"}
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, iid).is_fixable is True

    result = await manager.async_init(DOMAIN, data={"issue_id": iid})
    assert result["type"] == "form"
    assert result["step_id"] == "server"
    _serialisable(result)

    result = await manager.async_configure(result["flow_id"], {"server_uri": _NEW})
    assert calls == [(_NEW, _KEY)]
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["new_reported"] == "4"
    _serialisable(result)

    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] == "abort"
    assert result["reason"] == "server_changed"
    assert entry.data["server_uri"] == _NEW
    assert entry.data["auth_key"] == _KEY
    assert reloads == [entry.entry_id]
    assert ir.async_get(hass).async_get_issue(DOMAIN, iid) is None


async def test_fix_flow_keeps_the_server_when_the_new_one_is_not_better(
    hass: HomeAssistant, enable_custom_integrations, monkeypatch
) -> None:
    """Negative control of the above: only the probe's answer differs."""
    entry, manager, iid, _calls, reloads = await _fix_flow_setup(
        hass, monkeypatch, seen={"a"}
    )
    result = await manager.async_init(DOMAIN, data={"issue_id": iid})
    result = await manager.async_configure(result["flow_id"], {"server_uri": _NEW})
    assert result["step_id"] == "confirm_not_better"
    _serialisable(result)

    result = await manager.async_configure(
        result["flow_id"], {"switch_anyway": False}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "kept_current_server"
    assert entry.data["server_uri"] == _OLD
    assert reloads == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, iid) is not None


async def test_fix_flow_reports_the_rate_limit_not_a_bad_key(
    hass: HomeAssistant, enable_custom_integrations, monkeypatch
) -> None:
    from custom_components.shelly_cloud_diy.api.cloud_control import (
        ShellyCloudRateLimitError,
    )

    entry, manager, iid, _calls, reloads = await _fix_flow_setup(
        hass, monkeypatch, seen=set(),
        error=ShellyCloudRateLimitError("max_req", status=401),
    )
    result = await manager.async_init(DOMAIN, data={"issue_id": iid})
    result = await manager.async_configure(result["flow_id"], {"server_uri": _NEW})
    assert result["type"] == "form"
    assert result["errors"] == {"base": "rate_limited"}
    assert entry.data["server_uri"] == _OLD
    assert reloads == []
