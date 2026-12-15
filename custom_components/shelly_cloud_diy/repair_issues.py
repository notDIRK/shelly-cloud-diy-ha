"""Repair issues raised by the Shelly Cloud DIY polling path.

**Why this module is not called ``repairs.py``:** ``repairs.py`` is Home
Assistant's repairs *platform* file, and this integration now has
one: ``repairs.py`` holds the Fix flow of the server-move card and nothing
else. The registry wrappers stay here. (Historically the split existed
because HA 2025.1 scanned every ``repairs.py`` eagerly on the first "Fix"
click anywhere and raised for one without ``async_create_fix_flow`` — so a
``repairs.py`` that is not a real platform is still a landmine; the one this
integration ships exposes the function. The minimum HA is 2025.11.)

Five of the six issues are informational (``is_fixable=False``) and
non-persistent. A sustained rate limit, a device that vanished from the
Shelly account, an unreachable local gateway, a welded relay contact and a
device running hot or short of memory are all resolved outside Home
Assistant, so a confirm-only Fix button would lie to the user and the card
would simply reappear on the next poll.

The sixth, an account Shelly moved to another cloud server (noticed either
from the poll or from a cloud-control token naming another server; one card
with two texts), is fixable: its Fix flow (``repairs.py``) probes the
candidate server once, compares how many of the entry's devices each server
reports, and only then rewrites the entry's server and key — the same write
as the Reconfigure dialog, which stays available. It is non-persistent too.

Every condition is re-derived from live polling (or the next sync cycle, or
the next cloud-control token) after a restart, so nothing needs to be
persisted.

Issue ids are suffixed with the config entry id: the issue registry keys
on ``(domain, issue_id)`` alone, so a second Shelly account would
otherwise clobber the first account's card.
"""
from __future__ import annotations

import logging
import math
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from .api.cloud_control import ShellyCloudControl
from .api.oauth import server_uri_from_access_token
from .const import CONF_SERVER_URI, DOMAIN, ORPHAN_FLOOR_ABS, ORPHAN_FLOOR_FRAC
from .device_health import summarise_findings

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .device_health import HealthFinding

_LOGGER = logging.getLogger(__name__)


# Both gates must hold. At the 5 s default poll interval the TIME gate is the
# binding one: 120 s is ~19 consecutive failed polls, since each failed poll
# also burns the 1.5 s in-call retry (_RATE_LIMIT_BACKOFF_S). At the 60 s
# maximum the COUNT gate binds: 5 polls is ~5 minutes. Either way the user
# must be losing every poll for at least two minutes before we say anything —
# long enough to outlast someone browsing the Shelly mobile app.
RATE_LIMIT_MIN_STREAK = 5
RATE_LIMIT_MIN_SECONDS = 120.0

# 24 hours, not minutes. A device that was genuinely sold or factory-reset is
# still gone tomorrow, so nothing here is urgent — and the entire value of this
# repair is that it is RIGHT. Ten minutes would have accused every Shelly BLU
# owner of selling hardware whenever the mains Shelly bridging it went down for
# a firmware update or a router reboot: BLU children appear in the cloud
# snapshot only while their gateway is bridging them. In practice the time gate
# always binds (24 h is >= 1440 polls even at the 60 s maximum interval); the
# streak gate is a cheap floor that keeps the verdict honest if the poll
# interval ever grows.
MISSING_DEVICE_MIN_STREAK = 10
MISSING_DEVICE_MIN_SECONDS = 86400.0

# One hour, not 24. This card is about an ACCOUNT-wide symptom — the poll
# succeeds, yet most of the devices Home Assistant knows for this entry are no
# longer in the answer — and its usual cause, Shelly moving the account to a
# different cloud server, leaves every entity unavailable until the user acts
# (#71). Waiting a day would mean a day of a dead dashboard with no hint
# anywhere. An hour still outlasts what produces the same picture for a short
# while: a router or gateway reboot, a firmware update rolling through a
# fleet, a cloud hiccup that briefly returns a short list. The streak gate is
# a floor for long poll intervals, as with MISSING_DEVICE_MIN_STREAK: at the
# 60 s maximum an hour is 60 polls, at the 5 s default 720.
ACCOUNT_MOVED_MIN_STREAK = 10
ACCOUNT_MOVED_MIN_SECONDS = 3600.0

# Share of the known devices that has to be missing. Deliberately NOT
# is_mass_absence: that guard exists to keep the orphan and missing-device
# checks from ACCUSING devices, so its absolute floor (more than five) never
# fires for a small fleet — and #71's shape on a four-device account is three
# missing and one stale left. Three quarters is far above what a single sold
# device or one offline BLU gateway takes out of any fleet bigger than a
# handful, and still reached by a server move that leaves a remnant behind.
#
# For small entries the share is capped at "all but one" (see
# is_account_moved_absence), because ceil(0.75 * k) would otherwise demand
# every device of a two- or three-device entry and miss exactly the shape of
# #71: one stale device left behind.
ACCOUNT_MOVED_MIN_FRACTION = 0.75

# An entry with one known device never gets the card: one device missing
# from a one-device account cannot be told apart from that device having
# been removed.
ACCOUNT_MOVED_MIN_KNOWN = 2

# At most this many device ids are listed in the repair card; the rest are
# summarised as a count so the card cannot render a 130-character id blob.
MISSING_DEVICE_MAX_LISTED = 5

# A resolved device name is user-supplied and can be arbitrarily long, so it
# is clamped before rendering: five entries of "Wohnzimmer Deckenlampe hinten
# (3494546e1f2a)" would otherwise blow past the bound MISSING_DEVICE_MAX_LISTED
# exists to enforce.
MISSING_DEVICE_MAX_NAME_LEN = 24

# When the clamp has to cut, it prefers the last word boundary at or after
# this offset, so "KG-SY-PSW-Licht-Buero-Dirk" ends on "…-Buero…" instead of
# mid-word "…-Di…". Below the floor the boundary is too early to be worth the
# characters it costs, and the hard cut is used instead.
MISSING_DEVICE_NAME_MIN_KEEP = 16

# Two unproductive syncs. Because the daily interval is 24 h and this counter
# is instance state on a service that async_setup_entry rebuilds on every
# reload, a naive "wait for the next daily run" would mean the repair never
# fires for exactly the population that needs it — someone actively editing
# their gateway URL, which reloads the entry each time. historical.py therefore
# schedules ONE 15-minute retry after the first unproductive run, so the second
# data point arrives inside the same session.
HISTORY_IMPORT_MIN_FAILURES = 2

# Delay of that one-shot retry. Exists purely so the second data point lands
# inside the same Home Assistant session rather than a day later.
HISTORY_IMPORT_RETRY_S = 900.0

# Same bound and the same reason as MISSING_DEVICE_MAX_LISTED: a fleet-wide
# condition must not render a card made of a hundred device ids.
RELAY_FAULT_MAX_LISTED = 5

ISSUE_RATE_LIMITED = "rate_limited"
ISSUE_MISSING_DEVICES = "missing_devices"
ISSUE_HISTORY_IMPORT_FAILED = "history_import_failed"
ISSUE_RELAY_FAULT = "relay_fault"
ISSUE_DEVICE_HEALTH = "device_health"
ISSUE_ACCOUNT_MOVED = "account_moved"

# Not an issue id of its own: the second translation key of the
# ``account_moved`` card, used when a cloud-control access token names a
# different server than the entry is configured for. One cause, one card —
# see async_manage_token_server_issue.
TRANSLATION_ACCOUNT_MOVED_REPORTED = "account_moved_reported"

# Issue ``data`` flag: a token has since named the configured server, so the
# card now waits for the device-count check to keep it (in its own text) or
# delete it. Stored on the issue, so it survives a reload with the card.
_COUNT_DECIDES = "count_decides"

# Issue ``data`` key of the token-reported text: the host the token named,
# read by the Fix flow to prefill its form. Only that text carries it — a
# hand-over (``count_decides``) drops it, because a later token named the
# configured server, so prefilling the old claim would be wrong.
DATA_REPORTED_SERVER = "reported_server"

# What a host name may consist of, at most as long as DNS allows. A claim
# that does not fit is not a server address — and it is remote text on its
# way into a repair card — so it is treated like a missing claim.
_HOST_RE = re.compile(r"^[a-z0-9.-]{1,253}$")


# ── Pure verdict helpers (no hass — unit-testable) ────────────────────


def issue_id(kind: str, entry_id: str) -> str:
    """Return the registry-unique id for ``kind`` on one config entry."""
    return f"{kind}_{entry_id}"


def rate_limit_verdict(
    streak: int, streak_started: float | None, now: float
) -> bool:
    """True when the rate limit has been sustained long enough to report."""
    return (
        streak >= RATE_LIMIT_MIN_STREAK
        and streak_started is not None
        and (now - streak_started) >= RATE_LIMIT_MIN_SECONDS
    )


def compute_missing_devices(
    enabled: set[str], seen: set[str], create_all: bool
) -> set[str]:
    """Return explicitly-enabled ids the cloud did not report.

    Returns an empty set when ``create_all`` is on: the enabled set is then
    DEFINED as the seen set, so the difference would be vacuous.
    """
    if create_all:
        return set()
    return enabled - seen


def is_mass_absence(missing: set[str], enabled: set[str]) -> bool:
    """True if so much of the selection is absent that the account or the API
    is the more likely explanation than N individual devices being sold.

    Mirrors the guard detect_orphans already applies (const.ORPHAN_FLOOR_*):
    this repair must not be less conservative than the pull-based service it
    tells the user to run. A total wipe-out counts too — if literally every
    selected device is gone, that is an account/server-side condition, not a
    fleet-wide garage sale. Deliberate trade: a user with a single enabled
    device that really was sold is never told. At 24 h of absence the false
    accusation is the worse error.
    """
    if not enabled or not missing:
        return False
    if missing >= enabled:          # everything selected has vanished
        return True
    return len(missing) > max(
        ORPHAN_FLOOR_ABS, int(ORPHAN_FLOOR_FRAC * len(enabled))
    )


def missing_devices_verdict(
    streak: int,
    streak_started: float | None,
    now: float,
    missing: set[str],
    enabled: set[str],
) -> bool:
    """True when the same ids have been absent long enough to report."""
    if not missing or is_mass_absence(missing, enabled):
        return False
    return (
        streak >= MISSING_DEVICE_MIN_STREAK
        and streak_started is not None
        and (now - streak_started) >= MISSING_DEVICE_MIN_SECONDS
    )


def account_known_ids(
    registered: set[str], selection: set[str] | None, create_all: bool
) -> set[str]:
    """Return the device ids the server-move check expects in every poll.

    ``registered`` is what the Home Assistant device registry holds for this
    entry: unlike the poll, it survives the cloud answering with the wrong
    fleet, including across a restart. An explicit selection narrows it, so
    a device the user deselected — whose registry row may linger — does not
    count as missing. In create-all mode, and without any selection list,
    every registered device is expected.
    """
    if create_all or selection is None:
        return set(registered)
    return registered & selection


def is_account_moved_absence(missing: set[str], known: set[str]) -> bool:
    """True if enough of the known devices are missing to suspect the server.

    Its own rule rather than ``is_mass_absence``, see
    ACCOUNT_MOVED_MIN_FRACTION. Threshold: ``min(ceil(0.75 * k), k - 1)``
    for ``k >= 2`` known devices: one of two, two of
    three, three of four, and three quarters of any larger fleet.

    "All but one" is safe as a floor because ABSENCE is a strong signal
    here: a device that is merely offline still appears in
    ``/device/all_status``, with stale data. A device that is not in the
    answer at all has been removed from the account — or the poll is
    asking the wrong server. The known exception is a Shelly BLU device,
    which is only listed while its gateway bridges it (see
    MISSING_DEVICE_MIN_SECONDS): a two-device entry of a gateway and one
    BLU child whose gateway stays down for an hour does get the card. The
    one-hour gate and the reset on any poll without the condition are what
    keep the brief omissions ``all_status`` is known for from counting.
    """
    k = len(known)
    if k < ACCOUNT_MOVED_MIN_KNOWN:
        return False
    threshold = min(math.ceil(ACCOUNT_MOVED_MIN_FRACTION * k), k - 1)
    return len(missing & known) >= threshold


def account_moved_verdict(
    streak: int,
    streak_started: float | None,
    now: float,
    missing: set[str],
    known: set[str],
) -> bool:
    """True when most known devices have been absent long enough to report.

    ``streak`` and ``streak_started`` describe the run of consecutive
    successful polls on which ``is_account_moved_absence`` held. The condition
    is re-checked on the current sets as well, so a poll that brought the
    devices back can never be reported, whatever the counters say.
    """
    if not is_account_moved_absence(missing, known):
        return False
    return (
        streak >= ACCOUNT_MOVED_MIN_STREAK
        and streak_started is not None
        and (now - streak_started) >= ACCOUNT_MOVED_MIN_SECONDS
    )


def server_host(uri: str | None) -> str | None:
    """Reduce a server URI to the host it names, or ``None`` if it names none.

    Normalised the way the poll client builds its base URL
    (``ShellyCloudControl._normalise_base_url``: bare host or ``https://``
    URL, trailing slash dropped), then reduced to the lower-cased host, so
    ``shelly-50-eu.shelly.cloud`` and ``https://shelly-50-eu.shelly.cloud/``
    compare equal.
    """
    if not isinstance(uri, str):
        return None
    try:
        base = ShellyCloudControl._normalise_base_url(uri)  # noqa: SLF001
        host = urlsplit(base).hostname
    except ValueError:
        return None
    if not host or not _HOST_RE.match(host):
        return None
    return host


def token_server_mismatch(
    reported_uri: str | None, configured_uri: str | None
) -> bool | None:
    """Compare the server a token names with the configured one.

    ``True``: they name different hosts. ``False``: the same host. ``None``:
    one of the two is missing or unreadable — nothing can be said, and
    nothing is done.
    """
    reported = server_host(reported_uri)
    configured = server_host(configured_uri)
    if reported is None or configured is None:
        return None
    return reported != configured


def history_import_verdict(
    consecutive_failures: int, gateway_url: str
) -> bool:
    """True when the historical import has been unproductive repeatedly.

    Users who never configured a gateway URL are never told about it.
    """
    return bool(gateway_url) and (
        consecutive_failures >= HISTORY_IMPORT_MIN_FAILURES
    )


def _clamp_name(name: str) -> str:
    """Trim a device name to keep the rendered card bounded.

    The cut lands on a word boundary where one sits late enough in the
    budget to be worth it, because the truncated half of a name is what the
    reader uses to recognise their device: a live card read
    "KG-SY-PSW-Licht-Buero-Di…", which looks like a rendering bug rather
    than a shortened name. Names without a usable separator still get the
    hard cut — the bound, not the prettiness, is what this function owes.
    """
    if len(name) <= MISSING_DEVICE_MAX_NAME_LEN:
        return name
    head = name[: MISSING_DEVICE_MAX_NAME_LEN - 1]
    cut = max(head.rfind(" "), head.rfind("-"), head.rfind("_"))
    if cut >= MISSING_DEVICE_NAME_MIN_KEEP:
        head = head[:cut]
    return head.rstrip(" -_") + "…"


def format_device_list(missing: set[str], names: dict[str, str]) -> str:
    """Render the missing ids for the card, readable and bounded.

    A bare ``3494546e1f2a`` is not shown anywhere in the HA UI, so where a
    label was resolved before the device vanished (a cloud alias, or the HA
    device-registry row that outlives it) we render ``Name (id)``. Falls
    back to the bare id. Names are clamped so the whole string stays
    bounded no matter what the user called their device.
    """
    ordered = sorted(missing)
    shown = ordered[:MISSING_DEVICE_MAX_LISTED]
    parts = [
        f"{_clamp_name(names[d])} ({d})" if names.get(d) else d for d in shown
    ]
    text = ", ".join(parts)
    if len(ordered) > len(shown):
        text += f", … (+{len(ordered) - len(shown)})"
    return text


# ── Registry wrappers ─────────────────────────────────────────────────
#
# Each takes the caller's already-computed ``active`` verdict and creates OR
# deletes in the same call. Existence is read from the issue registry, never
# tracked by the caller, so the two can never desync.


@callback
def async_manage_rate_limit_issue(
    hass: HomeAssistant, entry: ConfigEntry, *, active: bool
) -> None:
    """Create or clear the sustained-rate-limit issue for ``entry``."""
    iid = issue_id(ISSUE_RATE_LIMITED, entry.entry_id)
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_RATE_LIMITED,
            translation_placeholders={"entry_title": entry.title},
        )
    else:
        # A no-op when the id was never raised, so no existence probe.
        ir.async_delete_issue(hass, DOMAIN, iid)


@callback
def async_manage_missing_devices_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    active: bool,
    missing: set[str],
    names: dict[str, str],
) -> None:
    """Create or clear the missing-devices issue for ``entry``.

    When the missing set changes while the issue is raised, just call this
    again with the new set: ``async_get_or_create`` replaces the
    placeholders in place and, unlike delete-then-create, PRESERVES the
    user's "Ignore" (which the registry stores on the issue itself). Never
    add a delete-then-create here.
    """
    iid = issue_id(ISSUE_MISSING_DEVICES, entry.entry_id)
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISSING_DEVICES,
            translation_placeholders={
                "entry_title": entry.title,
                "count": str(len(missing)),
                "device_ids": format_device_list(missing, names),
            },
        )
    else:
        # A no-op when the id was never raised, so no existence probe.
        ir.async_delete_issue(hass, DOMAIN, iid)


def format_relay_fault_list(
    faults: set[tuple[str, int]], names: dict[str, str]
) -> str:
    """Render the affected switching channels for the card.

    The channel is only spelled out from the second one onwards: on a
    single-channel device "channel 1" is noise, on a 2PM it is the whole
    point of the line.
    """
    parts = []
    for device_id, channel in sorted(faults)[:RELAY_FAULT_MAX_LISTED]:
        label = (
            f"{_clamp_name(names[device_id])} ({device_id})"
            if names.get(device_id)
            else device_id
        )
        parts.append(label if channel == 0 else f"{label} channel {channel + 1}")
    text = ", ".join(parts)
    if len(faults) > len(parts):
        text += f", … (+{len(faults) - len(parts)})"
    return text


@callback
def async_manage_relay_fault_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    active: bool,
    faults: set[tuple[str, int]],
    names: dict[str, str],
) -> None:
    """Create or clear the stuck-contact issue for ``entry``.

    Upserts rather than delete-then-create for the same reason as the
    missing-devices card: a second failing actuator must not silently
    un-ignore the first one.
    """
    iid = issue_id(ISSUE_RELAY_FAULT, entry.entry_id)
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_RELAY_FAULT,
            translation_placeholders={
                "entry_title": entry.title,
                "count": str(len(faults)),
                "devices": format_relay_fault_list(faults, names),
            },
        )
    else:
        # A no-op when the id was never raised, so no existence probe.
        ir.async_delete_issue(hass, DOMAIN, iid)


@callback
def async_manage_device_health_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    active: bool,
    findings: dict[str, tuple[HealthFinding, ...]],
    names: dict[str, str],
) -> None:
    """Create or clear the aggregated device-health issue for ``entry``.

    **One card for the whole account, never one per device.** The account
    this was measured against would have produced 24 firmware cards alone;
    a repair panel with two dozen rows from a single integration is not a
    warning, it is a wall the user scrolls past.

    Upserts for the same reason as the missing-devices and relay cards: a
    second device going hot must not silently un-ignore the first one,
    which a delete-then-create would do.
    """
    iid = issue_id(ISSUE_DEVICE_HEALTH, entry.entry_id)
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_DEVICE_HEALTH,
            translation_placeholders={
                "entry_title": entry.title,
                "count": str(len(findings)),
                "summary": summarise_findings(findings),
                "devices": format_device_list(set(findings), names),
            },
        )
    else:
        # A no-op when the id was never raised, so no existence probe.
        ir.async_delete_issue(hass, DOMAIN, iid)


@callback
def async_manage_account_moved_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    active: bool,
    missing_count: int,
    known_count: int,
    server_uri: str,
) -> None:
    """Create or clear the "account may have moved server" issue.

    Upserts while raised, so a changing count updates the card in place and
    keeps the user's "Ignore". Never add a delete-then-create here.

    The card has a second, stronger source: a cloud-control token naming a
    different server (async_manage_token_server_issue). While the card shows
    THAT variant, this device-count path leaves it alone in both directions:
    it neither overwrites the named server with a count nor deletes the card
    because the devices happen to be reported — until a later token names the
    configured server and hands the card over (``count_decides``): then this
    path decides, upserting its own text (Ignore kept) or deleting.
    """
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    reported = _reported_card(hass, iid)
    if reported is not None and not (reported.data or {}).get(_COUNT_DECIDES):
        return
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ACCOUNT_MOVED,
            translation_placeholders={
                "entry_title": entry.title,
                "missing": str(missing_count),
                "known": str(known_count),
                "server_uri": server_uri,
            },
        )
    else:
        # Only a raised card is deleted. After a restart Home Assistant
        # restores this non-persistent issue INACTIVE, without its
        # translation key, keeping only the user's "Ignore" — and this path
        # cannot tell whose card it was. Deleting it on the first healthy
        # poll would throw away an Ignore of the token-reported variant, and
        # the next token refresh would raise that card un-ignored. If the
        # token signal is ever wrong in a way not yet measured, that Ignore
        # is the user's only way out, so it must stick.
        issue = ir.async_get(hass).async_get_issue(DOMAIN, iid)
        if issue is not None and issue.active:
            ir.async_delete_issue(hass, DOMAIN, iid)


def _reported_card(hass: HomeAssistant, iid: str) -> ir.IssueEntry | None:
    """The raised card if it shows the token-reported variant, else ``None``.

    Read from the issue registry, like every existence check here. A card
    restored inactive after a restart carries no translation key and counts
    as not shown.
    """
    issue = ir.async_get(hass).async_get_issue(DOMAIN, iid)
    if (
        issue is not None
        and issue.active
        and issue.translation_key == TRANSLATION_ACCOUNT_MOVED_REPORTED
    ):
        return issue
    return None


def _count_state(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[bool, tuple[int, int] | None]:
    """``(known, counts)`` of the device-count condition at the last poll.

    ``known`` is False when no loaded coordinator can say — the entry is not
    set up. ``counts`` is ``(missing, known_devices)`` while the condition
    holds, matured or not, else ``None``.
    """
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return False, None
    coordinator = data.get(DOMAIN, {}).get(entry.entry_id)
    if not hasattr(coordinator, "account_moved_counts"):
        return False, None
    counts = coordinator.account_moved_counts
    if counts is None:
        return True, None
    missing, known = counts
    return True, (int(missing), int(known))


@callback
def _retire_reported_card(
    hass: HomeAssistant, entry: ConfigEntry, issue: ir.IssueEntry
) -> None:
    """The reported server no longer applies: delete, re-text or hand over.

    Deleting while the device count still holds would let the count check
    raise the card again, as a NEW issue — without the user's Ignore. So:

    * count known not to hold: delete;
    * count holds (matured or not): upsert the count text now (Ignore kept),
      so the card never keeps a stale "Shelly reports …" text;
    * count unknown (entry not set up): mark the card ``count_decides``; the
      next setup re-runs this through async_reconcile_reported_server, and
      the count check's own verdicts honour the mark too.
    """
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    known, counts = _count_state(hass, entry)
    if known and counts is None:
        ir.async_delete_issue(hass, DOMAIN, iid)
        return
    if known:
        missing, known_devices = counts
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ACCOUNT_MOVED,
            translation_placeholders={
                "entry_title": entry.title,
                "missing": str(missing),
                "known": str(known_devices),
                "server_uri": str(entry.data.get(CONF_SERVER_URI, "")),
            },
        )
        return
    if (issue.data or {}).get(_COUNT_DECIDES):
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        iid,
        data={_COUNT_DECIDES: 1},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=TRANSLATION_ACCOUNT_MOVED_REPORTED,
        translation_placeholders=issue.translation_placeholders,
    )


@callback
def async_manage_token_server_issue(
    hass: HomeAssistant, entry: ConfigEntry, access_token: str
) -> None:
    """Compare a newly obtained access token's server with the entry's.

    Called with every access token the integration obtains — the sign-in in
    the config flow and every refresh. The token's ``user_api_url`` claim is
    the account's server as Shelly sees it. If its host differs from the
    configured ``server_uri``, the ``account_moved`` card is raised at once,
    in its "Shelly reports your account on …" variant: the signal is direct,
    so the hour the device-count path waits for does not apply.

    **One card per cause.** A server move is one cause, whichever signal saw
    it first, so this shares the ``account_moved`` issue id with the
    device-count path and only swaps the translation key. The registry keeps
    "Ignore" across that swap, because both are upserts of the same id.

    Never touches the entry's configuration and never blocks the token: it
    only reports. A missing or unreadable claim does nothing at all. A token
    naming the configured host retires the card only if the card shows this
    variant (see _retire_reported_card); a count-based card belongs to the
    poll.
    """
    configured = entry.data.get(CONF_SERVER_URI)
    reported_uri = server_uri_from_access_token(access_token)
    mismatch = token_server_mismatch(reported_uri, configured)
    if mismatch is None:
        return
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    reported = server_host(reported_uri)
    # The "Server move suspected" entity reads this, not the card: an
    # ignored card must not silence it.
    _note_token_server(hass, entry, reported if mismatch else None)
    if mismatch:
        _LOGGER.debug(
            "Shelly access token names server %s, entry is configured for %s",
            reported,
            server_host(configured),
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            data={DATA_REPORTED_SERVER: str(reported)},
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=TRANSLATION_ACCOUNT_MOVED_REPORTED,
            translation_placeholders={
                "entry_title": entry.title,
                "reported_server": str(reported),
                "server_uri": str(server_host(configured)),
            },
        )
    elif (issue := _reported_card(hass, iid)) is not None:
        _retire_reported_card(hass, entry, issue)


@callback
def async_reconcile_reported_server(
    hass: HomeAssistant, entry: ConfigEntry, *, cloud_control: bool
) -> None:
    """Retire the reported-server card at setup when it no longer applies.

    Run after the first poll, so the device count is known. Three cases:

    * the entry now points at the server the card names — a Reconfigure that
      followed the advice clears it on the reload it triggers, not at the
      next token refresh (up to twelve hours later);
    * cloud control is off — no token will ever confirm or clear the card,
      so it must not stay up forever;
    * a hand-off made while the entry was not set up (``count_decides``) —
      now the count can decide.

    Compares against the server the card itself names — no token is read
    here, because the stored access token can be older than the one that
    raised the card. Never raises a card.
    """
    iid = issue_id(ISSUE_ACCOUNT_MOVED, entry.entry_id)
    issue = _reported_card(hass, iid)
    if issue is None:
        return
    reported = (issue.translation_placeholders or {}).get("reported_server")
    if (
        not cloud_control
        or (issue.data or {}).get(_COUNT_DECIDES)
        or token_server_mismatch(reported, entry.data.get(CONF_SERVER_URI))
        is False
    ):
        _retire_reported_card(hass, entry, issue)
        return
    # The card stands, so the token that raised it still speaks for the
    # account. A reload builds a new coordinator that has not seen a token
    # yet; teach it the claim so the diagnostic entity agrees with the card
    # (ignored or not) until the next token decides.
    _note_token_server(hass, entry, server_host(reported))


@callback
def _note_token_server(
    hass: HomeAssistant | None, entry: ConfigEntry, host: str | None
) -> None:
    """Hand the latest token verdict to the entry's loaded coordinator.

    ``host`` is the server a token named when it differs from the
    configured one, ``None`` when a token named the configured server. No
    loaded coordinator (a sign-in while the entry is not set up): nothing
    to tell — the next setup re-learns it from the card or the next token.
    """
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return
    coordinator = data.get(DOMAIN, {}).get(entry.entry_id)
    setter = getattr(coordinator, "async_set_token_reported_server", None)
    if setter is not None:
        setter(host)


@callback
def async_manage_history_import_issue(
    hass: HomeAssistant, entry: ConfigEntry, *, active: bool
) -> None:
    """Create or clear the historical-import issue for ``entry``."""
    iid = issue_id(ISSUE_HISTORY_IMPORT_FAILED, entry.entry_id)
    if active:
        ir.async_create_issue(
            hass,
            DOMAIN,
            iid,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_HISTORY_IMPORT_FAILED,
            translation_placeholders={"entry_title": entry.title},
        )
    else:
        # A no-op when the id was never raised, so no existence probe.
        ir.async_delete_issue(hass, DOMAIN, iid)


def entry_id_from_issue_id(iid: str) -> str | None:
    """The config entry an ``account_moved`` issue id belongs to.

    The inverse of ``issue_id(ISSUE_ACCOUNT_MOVED, entry_id)``; ``None`` for
    any other issue.
    """
    prefix = f"{ISSUE_ACCOUNT_MOVED}_"
    if iid.startswith(prefix) and len(iid) > len(prefix):
        return iid[len(prefix):]
    return None


@callback
def async_clear_entry_issues(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Delete every issue this integration may hold for ``entry``."""
    for kind in (
        ISSUE_RATE_LIMITED,
        ISSUE_MISSING_DEVICES,
        ISSUE_HISTORY_IMPORT_FAILED,
        ISSUE_RELAY_FAULT,
        ISSUE_DEVICE_HEALTH,
        ISSUE_ACCOUNT_MOVED,
    ):
        # ``async_delete_issue`` on a non-existent id is an explicit no-op.
        ir.async_delete_issue(hass, DOMAIN, issue_id(kind, entry.entry_id))
