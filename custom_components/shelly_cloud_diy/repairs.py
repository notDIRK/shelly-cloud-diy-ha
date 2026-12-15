"""Repairs platform: the Fix flow of the server-move card.

Shelly can move an account to another cloud server; the old server may keep
accepting the key while reporting a stale remnant of the fleet. The
``account_moved`` card (both of its texts, see ``repair_issues``) says so —
and until now could only be read or ignored. This flow makes it fixable:

1. **server** / **server_manual** — a form prefilled with the server Shelly
   reports for the account (from a cloud-control token, when one named it)
   or else the configured one, plus an optional new key; left empty, the
   current key is kept. Whether the old key also works on the new server is
   not known, so the flow simply tries it and asks for the key shown for
   that server if it is refused.
2. **Probe** — ONE ``/device/all_status`` poll of the candidate server with
   that key, through the same client and the same error mapping as the
   Reconfigure dialog. The rate limit (HTTP 401 ``max_req``) is reported as
   such, never as a wrong key.
3. **confirm** / **confirm_not_better** — how many of the devices this entry
   knows each server reports. Only a server reporting MORE of them is
   offered as a plain confirm; otherwise the user must tick a box, and the
   default is to keep the current server.
4. On confirm: the same write as Reconfigure (``async_store_credentials``:
   server and key change, devices, entities and options stay), a reload,
   the card is deleted, and the flow ends with a success message.

Every other issue of this integration is informational; should Home
Assistant ever ask for one, the plain confirm flow is returned.

The key is held on the flow instance between two steps and nowhere else: it
is never put into a placeholder, a log line or the issue's data.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.config_entries import SOURCE_IGNORE
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from .config_flow import (
    _same_server,
    async_probe_account,
    async_store_credentials,
    pair_taken_by_other_entry,
    server_from_input,
)
from .const import (
    CONF_AUTH_KEY,
    CONF_CREATE_ALL_INITIALLY,
    CONF_ENABLED_DEVICES,
    CONF_SERVER_URI,
    DOMAIN,
)
from .repair_issues import (
    DATA_REPORTED_SERVER,
    ISSUE_ACCOUNT_MOVED,
    account_known_ids,
    entry_id_from_issue_id,
    issue_id,
    server_host,
)
from .utils.registry import entry_shelly_ids

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResult

_LOGGER = logging.getLogger(__name__)

# Checkbox of the "not better" step. Unticked by default: switching to a
# server that does not report more of the entry's devices must be a choice.
CONF_SWITCH_ANYWAY = "switch_anyway"

# Rendered for the current server's count when no loaded coordinator knows
# it (entry not set up). Language-neutral on purpose.
_UNKNOWN_COUNT = "?"


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the Fix flow for ``issue_id``."""
    entry_id = entry_id_from_issue_id(issue_id)
    if entry_id is None:
        return ConfirmRepairFlow()
    reported = (data or {}).get(DATA_REPORTED_SERVER)
    return ServerMoveRepairFlow(
        entry_id, reported if isinstance(reported, str) else None
    )


class ServerMoveRepairFlow(RepairsFlow):
    """Probe a candidate server, compare, and switch only when confirmed."""

    def __init__(self, entry_id: str, reported_server: str | None) -> None:
        """Remember which entry the card is about and what Shelly reported."""
        self._entry_id = entry_id
        self._reported = server_host(reported_server)
        # Set by the probe, read by the confirm steps. The key lives here
        # and nowhere else for the length of the dialog.
        self._candidate_server: str | None = None
        self._candidate_key: str | None = None

    # ── helpers ────────────────────────────────────────────────────────

    def _entry(self) -> ConfigEntry | None:
        return self.hass.config_entries.async_get_entry(self._entry_id)

    def _coordinator(self) -> Any:
        data = getattr(self.hass, "data", None)
        if not isinstance(data, dict):
            return None
        return data.get(DOMAIN, {}).get(self._entry_id)

    def _baseline(self, entry: ConfigEntry) -> tuple[frozenset[str], int | None]:
        """The devices this entry knows, and how many the current server reports.

        From the loaded coordinator — the same set the server-move check
        measures — when there is one. Without it (entry not set up) the
        known set is rebuilt the same way from the device registry, and the
        current count is unknown.
        """
        coordinator = self._coordinator()
        counts = getattr(coordinator, "account_device_counts", None)
        if counts is not None:
            return (
                frozenset(getattr(coordinator, "account_known_device_ids", ())),
                int(counts[0]),
            )
        raw = entry.options.get(CONF_ENABLED_DEVICES)
        selection = (
            {d for d in raw if isinstance(d, str)} if isinstance(raw, list) else None
        )
        known = account_known_ids(
            entry_shelly_ids(dr.async_get(self.hass), entry.entry_id),
            selection,
            bool(entry.options.get(CONF_CREATE_ALL_INITIALLY, False)),
        )
        return frozenset(known), None

    @staticmethod
    def _host(uri: str) -> str:
        return server_host(uri) or uri

    # ── steps ──────────────────────────────────────────────────────────

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Start with the server form."""
        return await self.async_step_server()

    async def async_step_server_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The same form, for a card that names no reported server."""
        return await self.async_step_server(user_input)

    async def async_step_server(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the server (and optionally a key), then probe it once."""
        entry = self._entry()
        if entry is None:
            return self.async_abort(reason="entry_missing")
        configured = str(entry.data.get(CONF_SERVER_URI, ""))
        default_server = self._reported or configured
        errors: dict[str, str] = {}

        if user_input is not None:
            server_uri = server_from_input(user_input, default_server)
            typed_key = str(user_input.get(CONF_AUTH_KEY) or "").strip()
            current_key = str(entry.data.get(CONF_AUTH_KEY, ""))
            key = typed_key or current_key
            if _same_server(server_uri, configured) and key == current_key:
                # Nothing would change; a probe would only repeat the poll.
                errors["base"] = "same_server"
            else:
                seen, errors = await async_probe_account(
                    self.hass, server_uri, key, "server-move repair"
                )
                if not errors and seen is not None:
                    self._candidate_server = server_uri
                    self._candidate_key = key
                    return self._show_comparison(entry, configured, seen)

        known, current = self._baseline(entry)
        return self.async_show_form(
            step_id="server" if self._reported else "server_manual",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SERVER_URI, default=default_server): str,
                    # Never prefilled: a credential is not echoed into a form.
                    vol.Optional(CONF_AUTH_KEY): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "entry_title": str(entry.title),
                "configured_server": self._host(configured),
                **(
                    {"reported_server": self._reported} if self._reported else {}
                ),
                "current_reported": (
                    str(current) if current is not None else _UNKNOWN_COUNT
                ),
                "known": str(len(known)),
            },
        )

    def _show_comparison(
        self, entry: ConfigEntry, configured: str, seen: set[str]
    ) -> FlowResult:
        """Show what each server reports; plain confirm only if better."""
        known, current = self._baseline(entry)
        new = len(known & seen)
        better = current is not None and new > current
        placeholders = {
            "entry_title": str(entry.title),
            "current_server": self._host(configured),
            "current_reported": (
                str(current) if current is not None else _UNKNOWN_COUNT
            ),
            "new_server": self._host(self._candidate_server or ""),
            "new_reported": str(new),
            "known": str(len(known)),
            "total": str(len(seen)),
        }
        if better:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=placeholders,
            )
        return self.async_show_form(
            step_id="confirm_not_better",
            data_schema=vol.Schema(
                {vol.Optional(CONF_SWITCH_ANYWAY, default=False): bool}
            ),
            description_placeholders=placeholders,
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The candidate reports more of the entry's devices: switch."""
        if self._candidate_server is None:
            return await self.async_step_server()
        return self._switch()

    async def async_step_confirm_not_better(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Switch only if the user ticked the box; otherwise keep everything."""
        if self._candidate_server is None:
            return await self.async_step_server()
        if not (user_input or {}).get(CONF_SWITCH_ANYWAY):
            return self.async_abort(reason="kept_current_server")
        return self._switch()

    def _switch(self) -> FlowResult:
        """Rewrite the entry like Reconfigure does, reload, close the card."""
        entry = self._entry()
        if entry is None:
            return self.async_abort(reason="entry_missing")
        server_uri = str(self._candidate_server)
        key = str(self._candidate_key)
        entries = [
            e
            for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.source != SOURCE_IGNORE
        ]
        if pair_taken_by_other_entry(entries, entry, server_uri, key):
            return self.async_abort(reason="already_configured")
        async_store_credentials(self.hass, entry, server_uri, key)
        self._candidate_key = None
        # An abort leaves the issue to us (the repairs manager only deletes
        # it on create_entry); the reload re-derives it if it still holds.
        ir.async_delete_issue(
            self.hass, DOMAIN, issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
        )
        _LOGGER.info(
            "Shelly Cloud DIY: %s switched to cloud server %s by the "
            "server-move repair",
            entry.title,
            self._host(server_uri),
        )
        return self.async_abort(reason="server_changed")
