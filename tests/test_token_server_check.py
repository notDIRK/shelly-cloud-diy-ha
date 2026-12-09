"""A cloud-control token naming another server raises the #71 card at once.

Follow-up to #71. The device-count check (``test_account_moved.py``) needs an
hour of a mostly empty poll before it speaks. Entries with cloud control on
hold a more direct signal: every OAuth access token is a JWT whose
``user_api_url`` claim names the account's server (measured 2026-12-08 on a
live account). When that host differs from the configured ``server_uri``,
the ``account_moved`` card is raised immediately, in its "Shelly reports your
account on …" variant — same issue id, second translation key, one card per
cause.

What is NOT known, and not testable without a real migration: whether a token
refreshed after a move actually names the new server. These tests pin the
behaviour for both answers; they cannot prove which one Shelly gives.

The issue registry is replaced by a small fake with Home Assistant's
semantics (upsert keeps ``dismissed_version``; a restart restores a
non-persistent issue inactive and without its translation key), so this file
runs in both matrix venvs. Every negative control changes exactly ONE
variable against the positive case beside it.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
import os
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest

import custom_components.shelly_cloud_diy as integration
from custom_components.shelly_cloud_diy import config_flow
from custom_components.shelly_cloud_diy import repair_issues as ri
from custom_components.shelly_cloud_diy.api.oauth import (
    OAuthToken,
    server_uri_from_access_token,
)
from custom_components.shelly_cloud_diy.const import (
    CONF_CLOUD_CONTROL,
    CONF_OAUTH_TOKEN,
    DOMAIN,
)

OLD = "shelly-50-eu.shelly.cloud"
NEW = "shelly-323-eu.shelly.cloud"
IID = "account_moved_entry-test"
REPORTED = "account_moved_reported"


def _seg(obj: Any) -> str:
    raw = json.dumps(obj).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _jwt(claims: dict[str, Any]) -> str:
    """A token shaped like Shelly's: header.claims.signature (unsigned here)."""
    return f"{_seg({'alg': 'HS256', 'typ': 'JWT'})}.{_seg(claims)}.c2ln"


def _token(user_api_url: Any = None, *, with_claim: bool = True) -> str:
    """The measured claim set; only ``user_api_url`` ever varies."""
    claims: dict[str, Any] = {
        "exp": 1_900_000_000,
        "from": "oauth",
        "iat": 1_899_956_800,
        "n": 1,
        "sn": 1,
        "sub": "user",
        "user_id": 4711,
    }
    if with_claim:
        claims["user_api_url"] = user_api_url
    return _jwt(claims)


# ── A fake issue registry with Home Assistant's semantics ─────────────


@dataclass
class _Issue:
    active: bool
    translation_key: str | None
    translation_placeholders: dict[str, str] | None
    severity: Any = None
    data: dict[str, Any] | None = None
    is_fixable: bool | None = None
    is_persistent: bool | None = None
    dismissed_version: str | None = None


@dataclass
class _Registry:
    issues: dict[tuple[str, str], _Issue] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    def async_get_issue(self, domain: str, iid: str) -> _Issue | None:
        return self.issues.get((domain, iid))

    def ignore(self, iid: str) -> None:
        issue = self.issues[(DOMAIN, iid)]
        self.issues[(DOMAIN, iid)] = replace(issue, dismissed_version="2026.12")

    def restart(self) -> None:
        """What HA's registry restores for a non-persistent issue."""
        for key, issue in self.issues.items():
            self.issues[key] = _Issue(
                active=False,
                translation_key=None,
                translation_placeholders=None,
                dismissed_version=issue.dismissed_version,
            )

    def get(self, iid: str = IID) -> _Issue | None:
        return self.issues.get((DOMAIN, iid))


class _FakeIr:
    """Drop-in for the ``issue_registry`` module as repair_issues uses it."""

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
            severity=severity,
            data=data,
            is_fixable=is_fixable,
            is_persistent=is_persistent,
            dismissed_version=old.dismissed_version if old else None,
        )
        self.reg.log.append(f"create:{translation_key}")

    def async_delete_issue(self, hass, domain, iid) -> None:
        if self.reg.issues.pop((domain, iid), None) is not None:
            self.reg.log.append("delete")


@pytest.fixture
def reg(monkeypatch) -> _Registry:
    registry = _Registry()
    monkeypatch.setattr(ri, "ir", _FakeIr(registry))
    return registry


def _entry(server: str = OLD) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="entry-test", title="Shelly Cloud", data={"server_uri": server}
    )


def _hass(count: bool | None) -> Any:
    """A hass whose loaded coordinator reports the count condition.

    ``None``: no coordinator is loaded, so the condition is unknown.
    """
    if count is None:
        return None
    coordinator = SimpleNamespace(account_moved_condition=count)
    return SimpleNamespace(data={DOMAIN: {"entry-test": coordinator}})


def _check(entry: SimpleNamespace, token: str, *, count: bool | None = False) -> None:
    ri.async_manage_token_server_issue(_hass(count), entry, token)


def _count_card(active: bool) -> None:
    """The poll's device-count path, as the coordinator calls it."""
    ri.async_manage_account_moved_issue(
        None, _entry(), active=active, missing_count=19, known_count=20,
        server_uri=OLD,
    )


# ── Part A: reading the claim ─────────────────────────────────────────


def test_the_claim_is_read_from_the_access_token() -> None:
    assert server_uri_from_access_token(_token(f"https://{NEW}")) == f"https://{NEW}"


@pytest.mark.parametrize(
    "token",
    [
        _token(with_claim=False),
        _token(""),
        _token(None),
        _token(42),
        "not-a-jwt",
        "a.!!!.c",
        "",
    ],
    ids=["no-claim", "empty", "null", "number", "no-dots", "bad-b64", "blank"],
)
def test_a_missing_or_malformed_claim_reads_as_nothing(token: str) -> None:
    assert server_uri_from_access_token(token) is None


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (OLD, f"https://{OLD}"),
        (OLD, f"https://{OLD}/"),
        (f"{OLD}/", f"https://{OLD}"),
        (OLD.upper(), f"https://{OLD}"),
        (f"https://{OLD}:443", OLD),
    ],
)
def test_the_same_host_in_any_spelling_is_no_mismatch(left: str, right: str) -> None:
    assert ri.token_server_mismatch(left, right) is False


def test_a_different_host_is_a_mismatch() -> None:
    assert ri.token_server_mismatch(f"https://{NEW}", OLD) is True


@pytest.mark.parametrize("bad", [None, "", "   ", "https://", "x" * 300])
def test_an_unreadable_side_says_nothing(bad: Any) -> None:
    assert ri.token_server_mismatch(bad, OLD) is None
    assert ri.token_server_mismatch(f"https://{NEW}", bad) is None


# ── Part B: one token, one verdict ────────────────────────────────────


def test_a_token_naming_the_configured_server_raises_nothing(reg) -> None:
    _check(_entry(), _token(f"https://{OLD}"))
    assert reg.get() is None
    assert reg.log == []


def test_a_token_naming_another_server_raises_the_card_at_once(reg) -> None:
    """Positive case of the pair above: only the claim's host differs."""
    _check(_entry(), _token(f"https://{NEW}"))
    issue = reg.get()
    assert issue is not None and issue.active
    assert issue.translation_key == REPORTED
    assert issue.translation_placeholders == {
        "entry_title": "Shelly Cloud",
        "reported_server": NEW,
        "server_uri": OLD,
    }
    assert issue.severity == "warning"
    assert issue.is_fixable is False
    assert issue.is_persistent is False


def test_a_token_without_the_claim_raises_nothing(reg) -> None:
    """Negative control: the positive token with the claim removed."""
    _check(_entry(), _token(with_claim=False))
    assert reg.log == []


@pytest.mark.parametrize(
    ("configured", "claim"),
    [
        (OLD, f"https://{OLD}"),
        (f"https://{OLD}", f"https://{OLD}"),
        (f"https://{OLD}/", f"https://{OLD}"),
        (OLD, f"https://{OLD}/"),
        (OLD, OLD),
    ],
)
def test_the_same_host_with_or_without_scheme_or_slash_raises_nothing(
    reg, configured: str, claim: str
) -> None:
    _check(_entry(configured), _token(claim))
    assert reg.log == []


def test_the_entry_configuration_is_never_changed(reg) -> None:
    entry = _entry()
    before = dict(entry.data)
    _check(entry, _token(f"https://{NEW}"))
    assert entry.data == before


def test_neither_card_nor_log_carries_the_token(reg, caplog) -> None:
    token = _token(f"https://{NEW}")
    with caplog.at_level(logging.DEBUG, logger=ri.__name__):
        _check(_entry(), token)
    rendered = json.dumps(reg.get().translation_placeholders)
    for part in token.split("."):
        assert part not in rendered
        assert part not in caplog.text
    assert NEW in caplog.text, "the debug line names the reported host"


# ── Part C: a later token decides ─────────────────────────────────────


def test_a_later_matching_token_clears_the_card(reg) -> None:
    _check(_entry(), _token(f"https://{NEW}"))
    _check(_entry(), _token(f"https://{OLD}"))
    assert reg.get() is None


def test_a_later_token_without_the_claim_leaves_the_card(reg) -> None:
    """Negative control of the above: only the second token's claim is gone."""
    _check(_entry(), _token(f"https://{NEW}"))
    _check(_entry(), _token(with_claim=False))
    assert reg.get() is not None and reg.get().active


def test_a_matching_token_does_not_clear_a_count_based_card(reg) -> None:
    """The count card belongs to the poll; a token cannot speak for devices."""
    _count_card(active=True)
    _check(_entry(), _token(f"https://{OLD}"))
    assert reg.get().translation_key == "account_moved"


def test_a_mismatching_token_takes_over_a_count_based_card(reg) -> None:
    """One card per cause: the named server replaces the count, Ignore kept."""
    _count_card(active=True)
    reg.ignore(IID)
    _check(_entry(), _token(f"https://{NEW}"))
    assert reg.get().translation_key == REPORTED
    assert reg.get().dismissed_version == "2026.12"
    assert len(reg.issues) == 1


# ── Part C2: a matching token never costs an Ignore the count would need ─


def test_a_matching_token_while_the_count_holds_keeps_the_card(reg) -> None:
    """Negative control of test_a_later_matching_token_clears_the_card:
    only the count condition differs."""
    _check(_entry(), _token(f"https://{NEW}"))
    reg.ignore(IID)
    _check(_entry(), _token(f"https://{OLD}"), count=True)
    assert reg.get() is not None and reg.get().active
    assert reg.get().data == {"count_decides": 1}
    assert "delete" not in reg.log


def test_the_count_then_takes_the_card_over_with_the_ignore(reg) -> None:
    _check(_entry(), _token(f"https://{NEW}"))
    reg.ignore(IID)
    _check(_entry(), _token(f"https://{OLD}"), count=True)
    _count_card(active=True)                     # the hour has matured
    issue = reg.get()
    assert issue.translation_key == "account_moved"
    assert issue.translation_placeholders["missing"] == "19"
    assert issue.dismissed_version == "2026.12"
    assert not issue.data
    assert "delete" not in reg.log


def test_an_unknown_count_hands_over_and_a_healthy_poll_then_deletes(reg) -> None:
    """No coordinator loaded (e.g. a sign-in while the entry is not set up)."""
    _check(_entry(), _token(f"https://{NEW}"))
    _check(_entry(), _token(f"https://{OLD}"), count=None)
    assert reg.get().data == {"count_decides": 1}
    _count_card(active=False)
    assert reg.get() is None


def test_a_new_mismatch_takes_the_card_back_from_the_count(reg) -> None:
    _check(_entry(), _token(f"https://{NEW}"))
    _check(_entry(), _token(f"https://{OLD}"), count=True)
    _check(_entry(), _token(f"https://{NEW}"))
    assert not reg.get().data
    _count_card(active=False)                    # healthy poll: stands aside
    assert reg.get().translation_key == REPORTED


def test_the_coordinator_exposes_the_count_condition() -> None:
    from custom_components.shelly_cloud_diy.coordinator import (
        ShellyCloudCoordinator,
    )

    coord = ShellyCloudCoordinator.__new__(ShellyCloudCoordinator)
    coord._moved_streak = 0
    assert coord.account_moved_condition is False
    coord._moved_streak = 3
    assert coord.account_moved_condition is True


# ── Part D: the poll's count path stands aside for the reported card ──


def test_a_healthy_poll_does_not_delete_the_reported_card(reg) -> None:
    _check(_entry(), _token(f"https://{NEW}"))
    _count_card(active=False)
    assert reg.get().translation_key == REPORTED


def test_a_healthy_poll_still_deletes_a_count_based_card(reg) -> None:
    """Negative control of the above: only the card's variant differs."""
    _count_card(active=True)
    _count_card(active=False)
    assert reg.get() is None


def test_a_matured_count_does_not_overwrite_the_named_server(reg) -> None:
    _check(_entry(), _token(f"https://{NEW}"))
    _count_card(active=True)
    issue = reg.get()
    assert issue.translation_key == REPORTED
    assert issue.translation_placeholders["reported_server"] == NEW


# ── Part E: Ignore survives a fresh coordinator and a restart ─────────


def test_ignore_survives_a_reload_while_the_mismatch_persists(reg) -> None:
    """Reload = fresh coordinator + manager; the registry keeps the card.

    The fresh coordinator polls first (healthy fleet, or a remnant whose
    hour has not matured), then the fresh manager refreshes and still sees
    the other server.
    """
    _check(_entry(), _token(f"https://{NEW}"))
    reg.ignore(IID)
    _count_card(active=False)                    # first poll after reload
    _check(_entry(), _token(f"https://{NEW}"))   # first refresh after reload
    assert reg.get().active
    assert reg.get().dismissed_version == "2026.12"
    assert "delete" not in reg.log


def test_ignore_survives_a_restart_while_the_mismatch_persists(reg) -> None:
    """HA restores the card inactive, without its key; the poll must not purge it."""
    _check(_entry(), _token(f"https://{NEW}"))
    reg.ignore(IID)
    reg.restart()
    _count_card(active=False)                    # first poll after restart
    assert reg.get() is not None, "the restored Ignore was purged"
    _check(_entry(), _token(f"https://{NEW}"))   # next refresh
    assert reg.get().active
    assert reg.get().dismissed_version == "2026.12"


def test_ignore_is_not_kept_once_a_matching_token_cleared_the_card(reg) -> None:
    """Negative control: a genuine clear and re-raise starts un-ignored."""
    _check(_entry(), _token(f"https://{NEW}"))
    reg.ignore(IID)
    _check(_entry(), _token(f"https://{OLD}"))
    _check(_entry(), _token(f"https://{NEW}"))
    assert reg.get().dismissed_version is None


# ── Part F: Reconfigure to the reported server clears on reload ───────


def test_reconfiguring_to_the_reported_server_clears_the_card(reg) -> None:
    _check(_entry(OLD), _token(f"https://{NEW}"))
    ri.async_reconcile_reported_server(_hass(False), _entry(f"https://{NEW}/"))
    assert reg.get() is None


def test_reconfiguring_while_the_count_holds_hands_the_card_over(reg) -> None:
    """Negative control of the above: only the count condition differs."""
    _check(_entry(OLD), _token(f"https://{NEW}"))
    reg.ignore(IID)
    ri.async_reconcile_reported_server(_hass(True), _entry(NEW))
    assert reg.get().data == {"count_decides": 1}
    assert reg.get().dismissed_version == "2026.12"


def test_a_reload_on_the_old_server_keeps_the_card(reg) -> None:
    """Negative control: only the configured server differs."""
    _check(_entry(OLD), _token(f"https://{NEW}"))
    ri.async_reconcile_reported_server(_hass(False), _entry(OLD))
    assert reg.get() is not None and reg.get().active


def test_reconcile_never_touches_a_count_based_card(reg) -> None:
    _count_card(active=True)
    ri.async_reconcile_reported_server(_hass(False), _entry(NEW))
    assert reg.get().translation_key == "account_moved"


def test_reconcile_never_raises_a_card(reg) -> None:
    ri.async_reconcile_reported_server(_hass(False), _entry(NEW))
    assert reg.log == []


# ── Part G: every place that obtains a token runs the check ───────────


class _OptsEntry:
    def __init__(self) -> None:
        self.entry_id = "e1"
        self.data = {"auth_key": "NOTAREALKEY", "server_uri": OLD}
        self.options: dict[str, Any] = {}


def _recorder(monkeypatch, module) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        module,
        "async_manage_token_server_issue",
        lambda hass, entry, access: seen.append((entry.entry_id, access)),
    )
    return seen


def test_every_refresh_is_checked_while_cloud_control_is_on(monkeypatch) -> None:
    seen = _recorder(monkeypatch, integration)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        integration, "async_get_clientsession", lambda hass: SimpleNamespace()
    )
    monkeypatch.setattr(
        integration, "ShellyCloudWebSocket", lambda *a, **k: SimpleNamespace()
    )
    monkeypatch.setattr(
        integration,
        "ShellyTokenManager",
        lambda *a, **kw: captured.setdefault(
            "m", SimpleNamespace(**kw, async_get_token=None, async_force_refresh=None)
        ),
    )
    entry = _OptsEntry()
    entry.data[CONF_OAUTH_TOKEN] = {
        "access_token": "OLD-FAKE", "refresh_token": "R-FAKE", "expires_at": 1.0,
    }
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=lambda e, **kw: None)
    )

    async def _enable(ws: Any) -> None:
        return None

    coordinator = SimpleNamespace(async_enable_cloud_control=_enable)
    asyncio.run(integration._async_setup_cloud_control(hass, entry, coordinator))
    persist = captured["m"].on_token_refreshed

    # Not rotated, so not written — but checked all the same.
    same = OAuthToken(access_token="NEW-FAKE", expires_at=9.0, refresh_token="R-FAKE")
    asyncio.run(persist(same))
    assert seen == [("e1", "NEW-FAKE")]

    # Cloud control switched off meanwhile: nothing is checked any more.
    del entry.data[CONF_OAUTH_TOKEN]
    asyncio.run(persist(same))
    assert seen == [("e1", "NEW-FAKE")]


def test_the_options_sign_in_is_checked_only_when_kept(monkeypatch) -> None:
    seen = _recorder(monkeypatch, config_flow)
    entry = _OptsEntry()
    flow = config_flow.ShellyCloudDiyOptionsFlow()

    def _update(config_entry: Any, **kwargs: Any) -> None:
        if "data" in kwargs:
            config_entry.data = dict(kwargs["data"])

    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda entry_id: entry,
            async_get_entry=lambda entry_id: entry,
            async_update_entry=_update,
            async_schedule_reload=lambda entry_id: None,
        )
    )
    flow.handler = entry.entry_id

    flow._pending_token = OAuthToken(
        access_token="SIGNIN-FAKE", expires_at=1.0, refresh_token="R-FAKE"
    )
    # Cloud control left off: the sign-in is dropped, and so is the check.
    flow._save({CONF_CLOUD_CONTROL: False})
    assert seen == []
    flow._save({CONF_CLOUD_CONTROL: True})
    assert seen == [("e1", "SIGNIN-FAKE")]


def test_setup_reconciles_the_card_on_every_load() -> None:
    """Pinned by reading the source: the reload after Reconfigure must clear."""
    path = os.path.join(os.path.dirname(integration.__file__), "__init__.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    setup = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup_entry"
    )
    called = {
        n.func.id for n in ast.walk(setup)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "async_reconcile_reported_server" in called
