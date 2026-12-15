"""Reconfigure: point an existing entry at the server Shelly moved it to (#71).

Before this the only way out of a server move was to delete the entry and add
it again — adding it a second time created a SECOND entry next to the old one
rather than replacing it. Reconfigure edits the entry in place.

Every negative control changes exactly one variable against
``test_a_new_server_is_validated_stored_and_becomes_the_unique_id``.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from custom_components.shelly_cloud_diy import config_flow
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudAuthError,
    ShellyCloudRateLimitError,
    ShellyCloudTransportError,
)

OLD_SERVER = "https://shelly-50-eu.shelly.cloud"
NEW_SERVER = "https://shelly-323-eu.shelly.cloud"
KEY = "FAKE-AUTH-KEY-not-a-real-credential-0071"  # noqa: S105
OTHER_KEY = "FAKE-AUTH-KEY-not-a-real-credential-0072"  # noqa: S105
TOKEN = {"stub": "FAKE-cloud-control-stub"}  # noqa: S105


class _Entry:
    def __init__(
        self, entry_id: str, server: str, key: str, unique_id: str | None = None
    ) -> None:
        self.entry_id = entry_id
        self.data = {"auth_key": key, "server_uri": server, "oauth_token": TOKEN}
        self.options: dict[str, Any] = {"enabled_devices": ["aabbccddeeff"]}
        self.unique_id = (
            unique_id if unique_id is not None
            else config_flow._entry_unique_id(server, key)
        )


def _flow(monkeypatch, entry: _Entry, others: list[_Entry] = (), error=None):
    seen: list[tuple[str, str]] = []
    reloads: list[str] = []

    class _Api:
        def __init__(self, session, server_uri, auth_key) -> None:
            seen.append((server_uri, auth_key))

        async def validate(self) -> int:
            if error is not None:
                raise error
            return 3

    monkeypatch.setattr(config_flow, "ShellyCloudControl", _Api)
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: None)

    def _update(config_entry, **changes: Any) -> bool:
        if "unique_id" in changes:
            config_entry.unique_id = changes["unique_id"]
        if "data" in changes:
            config_entry.data = dict(changes["data"])
        return True

    flow = config_flow.ShellyCloudDiyConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda entry_id: entry,
            async_update_entry=_update,
            async_schedule_reload=reloads.append,
        )
    )
    flow.context = {"source": "reconfigure", "entry_id": entry.entry_id}
    flow._async_current_entries = lambda include_ignore=True: [entry, *others]
    return flow, seen, reloads


def _submit(flow, server: str = NEW_SERVER, key: str = KEY) -> dict[str, Any]:
    return asyncio.run(
        flow.async_step_reconfigure({"auth_key": key, "server_uri": server})
    )


def test_the_form_prefills_the_server_but_never_the_key(monkeypatch) -> None:
    flow, _seen, _reloads = _flow(monkeypatch, _Entry("e1", OLD_SERVER, KEY))
    form = asyncio.run(flow.async_step_reconfigure())
    assert form["step_id"] == "reconfigure"
    defaults = {
        str(field): field.default() if callable(field.default) else None
        for field in form["data_schema"].schema
    }
    assert defaults["server_uri"] == OLD_SERVER
    assert defaults["auth_key"] is None


def test_a_new_server_is_validated_stored_and_becomes_the_unique_id(
    monkeypatch,
) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    flow, seen, reloads = _flow(monkeypatch, entry)

    result = _submit(flow)

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert seen == [(NEW_SERVER, KEY)], "the pair is checked together"
    assert entry.data["server_uri"] == NEW_SERVER
    assert entry.data["auth_key"] == KEY
    assert entry.unique_id == config_flow._entry_unique_id(NEW_SERVER, KEY)
    assert entry.data["oauth_token"] == TOKEN, "cloud control is not touched"
    assert entry.options == {"enabled_devices": ["aabbccddeeff"]}
    assert reloads == ["e1"]


def test_a_rejected_key_changes_nothing(monkeypatch) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    before = (dict(entry.data), entry.unique_id)
    flow, _seen, reloads = _flow(
        monkeypatch, entry,
        error=ShellyCloudAuthError("no", confirmed=True, status=401),
    )

    result = _submit(flow)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    assert (entry.data, entry.unique_id) == before
    assert reloads == []


def test_an_unreachable_server_changes_nothing(monkeypatch) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    before = (dict(entry.data), entry.unique_id)
    flow, _seen, reloads = _flow(
        monkeypatch, entry, error=ShellyCloudTransportError("dns")
    )

    result = _submit(flow)

    assert result["errors"] == {"base": "cannot_connect"}
    assert (entry.data, entry.unique_id) == before
    assert reloads == []


def test_the_rate_limit_is_reported_as_such_not_as_a_bad_key(monkeypatch) -> None:
    """Shelly signals its 1 req/s limit as HTTP 401 ``max_req``; the client
    raises ShellyCloudRateLimitError for it. Negative control of
    test_a_rejected_key_changes_nothing: only the error differs."""
    entry = _Entry("e1", OLD_SERVER, KEY)
    before = (dict(entry.data), entry.unique_id)
    flow, _seen, reloads = _flow(
        monkeypatch, entry,
        error=ShellyCloudRateLimitError("max_req", status=401),
    )

    result = _submit(flow)

    assert result["errors"] == {"base": "rate_limited"}
    assert (entry.data, entry.unique_id) == before
    assert reloads == []


def test_a_pair_another_entry_already_has_is_refused(monkeypatch) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    before = (dict(entry.data), entry.unique_id)
    other = _Entry("e2", NEW_SERVER, KEY)
    flow, _seen, reloads = _flow(monkeypatch, entry, [other])

    result = _submit(flow)

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"
    assert (entry.data, entry.unique_id) == before
    assert reloads == []


def test_a_clash_with_an_entry_from_before_52_is_refused_too(monkeypatch) -> None:
    """Old entries carry the bare server URI as id; the stored pair decides."""
    entry = _Entry("e1", OLD_SERVER, KEY)
    other = _Entry("e2", NEW_SERVER, KEY, unique_id=NEW_SERVER)
    flow, _seen, reloads = _flow(monkeypatch, entry, [other])

    result = _submit(flow)

    assert result["reason"] == "already_configured"
    assert reloads == []


def test_another_home_on_the_new_server_is_no_clash(monkeypatch) -> None:
    """Same server, different key: a second home (#52), not a duplicate."""
    entry = _Entry("e1", OLD_SERVER, KEY)
    other = _Entry("e2", NEW_SERVER, OTHER_KEY)
    flow, _seen, reloads = _flow(monkeypatch, entry, [other])

    result = _submit(flow)

    assert result["reason"] == "reconfigure_successful"
    assert reloads == ["e1"]


def test_resubmitting_the_stored_pair_does_not_clash_with_itself(
    monkeypatch,
) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    flow, _seen, reloads = _flow(monkeypatch, entry)

    result = _submit(flow, server=OLD_SERVER)

    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == config_flow._entry_unique_id(OLD_SERVER, KEY)


def test_an_entry_from_before_52_gets_the_current_id_shape(monkeypatch) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY, unique_id=OLD_SERVER)
    flow, _seen, _reloads = _flow(monkeypatch, entry)

    _submit(flow)

    assert entry.unique_id == config_flow._entry_unique_id(NEW_SERVER, KEY)


def test_an_empty_key_is_asked_for_again(monkeypatch) -> None:
    entry = _Entry("e1", OLD_SERVER, KEY)
    flow, seen, reloads = _flow(monkeypatch, entry)

    result = _submit(flow, key="  ")

    assert result["errors"] == {"auth_key": "required"}
    assert seen == []
    assert reloads == []


# ── The shared write-and-reload path ─────────────────────────────────


def _forbid_the_reporting_helper(monkeypatch) -> None:
    """Newer HA logs a usage report for this helper on entries with an
    update listener; none of the flows may reach it."""

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("async_update_reload_and_abort was used")

    monkeypatch.setattr(
        config_flow.ShellyCloudDiyConfigFlow,
        "async_update_reload_and_abort",
        _boom,
    )


def test_reconfigure_does_not_use_the_reporting_helper(monkeypatch) -> None:
    _forbid_the_reporting_helper(monkeypatch)
    entry = _Entry("e1", OLD_SERVER, KEY)
    flow, _seen, reloads = _flow(monkeypatch, entry)

    assert _submit(flow)["reason"] == "reconfigure_successful"
    assert reloads == ["e1"]


def test_cloud_control_reauth_stores_the_token_and_schedules_a_reload(
    monkeypatch,
) -> None:
    _forbid_the_reporting_helper(monkeypatch)
    entry = _Entry("e1", OLD_SERVER, KEY)
    flow, _seen, reloads = _flow(monkeypatch, entry)
    flow.hass.config_entries.async_get_entry = lambda entry_id: entry
    new_token = SimpleNamespace(access_token="FAKE-renewed-stub")
    checked: list[tuple[str, str]] = []

    async def _sign_in(hass, server_uri, user_input):
        return new_token, {}

    monkeypatch.setattr(config_flow, "_async_sign_in", _sign_in)
    monkeypatch.setattr(config_flow, "token_to_storage", lambda token: token)
    # The server check runs on the new sign-in (#71 follow-up); its own
    # behaviour is pinned in test_token_server_check.py.
    monkeypatch.setattr(
        config_flow,
        "async_manage_token_server_issue",
        lambda hass, e, access: checked.append((e.entry_id, access)),
    )

    result = asyncio.run(
        flow.async_step_reauth_cloud_control({"email": "x", "password": "y"})
    )

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data["oauth_token"] == new_token
    assert entry.data["auth_key"] == KEY, "the poll credential is untouched"
    assert entry.unique_id == config_flow._entry_unique_id(OLD_SERVER, KEY)
    assert reloads == ["e1"]
    assert checked == [("e1", "FAKE-renewed-stub")]


# ── Server URIs are compared the way the client reads them ───────────


def test_a_clash_written_without_scheme_is_still_a_clash(monkeypatch) -> None:
    """``shelly-x`` and ``https://shelly-x/`` are the same server."""
    entry = _Entry("e1", OLD_SERVER, KEY)
    other = _Entry(
        "e2", "shelly-323-eu.shelly.cloud/", KEY, unique_id="legacy-id"
    )
    flow, _seen, reloads = _flow(monkeypatch, entry, [other])

    result = _submit(flow)

    assert result["reason"] == "already_configured"
    assert reloads == []


def test_a_different_host_without_scheme_is_no_clash(monkeypatch) -> None:
    """Negative control of the test above: only the host differs."""
    entry = _Entry("e1", OLD_SERVER, KEY)
    other = _Entry(
        "e2", "shelly-324-eu.shelly.cloud/", KEY, unique_id="legacy-id"
    )
    flow, _seen, reloads = _flow(monkeypatch, entry, [other])

    result = _submit(flow)

    assert result["reason"] == "reconfigure_successful"
    assert reloads == ["e1"]
