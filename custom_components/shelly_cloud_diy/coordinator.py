"""DataUpdateCoordinator for Shelly Cloud DIY.

Polls the Shelly Cloud Control API (``POST /device/all_status``) at a
configurable interval and exposes the full fleet state to the entity
platforms through ``coordinator.devices``.

The coordinator also provides :meth:`send_command` as a thin, platform-
facing adapter around the Cloud Control API's command endpoints so that
platform files (``switch.py``, ``light.py``, ``cover.py``) do not need to
know about the raw HTTP shape.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api.cloud_control import (
    ShellyCloudAuthError,
    ShellyCloudControl,
    ShellyCloudError,
    ShellyCloudRateLimitError,
    ShellyCloudTransportError,
)
from .api.cloud_ws import (
    DeviceOwnership,
    ShellyCloudWebSocket,
    ShellyCloudWsAuthError,
    ShellyCloudWsCommandError,
)
from .const import (
    BLUTRV_CALL_TIMEOUT_S,
    BLUTRV_KEY_RE,
    BLUTRV_MAX_TEMP_C,
    BLUTRV_MIN_TEMP_C,
    CLOUD_CONTROL_DEFAULT,
    CONF_CLOUD_CONTROL,
    CONF_CREATE_ALL_INITIALLY,
    CONF_DEVICE_HEALTH_DETECTION,
    CONF_DEVICE_HEALTH_FIRMWARE,
    CONF_ENABLED_DEVICES,
    CONF_OFFLINE_AFTER,
    CONF_POLL_INTERVAL,
    CONF_RELAY_FAULT_DETECTION,
    CONF_SERVER_URI,
    DEVICE_HEALTH_DETECTION_DEFAULT,
    DEVICE_HEALTH_FIRMWARE_DEFAULT,
    DOMAIN,
    OFFLINE_AFTER_DEFAULT,
    OWNERSHIP_REPROBE_INTERVAL_S,
    POLL_INTERVAL_DEFAULT,
    RELAY_FAULT_DETECTION_DEFAULT,
    SCRIPT_KEY_RE,
    SIGNAL_NEW_DEVICE,
    VIRTUAL_BOOLEAN_KEY_RE,
    VIRTUAL_ENUM_KEY_RE,
    VIRTUAL_NUMBER_KEY_RE,
    VIRTUAL_TEXT_KEY_RE,
    device_gen,
    is_gen2_status,
)
from .device_health import (
    HealthFinding,
    evaluate_device_health,
    finding_key,
    health_verdict,
)
from .device_id_store import DeviceIdStore
from .relay_fault import (
    iter_relay_readings,
    relay_clear_verdict,
    relay_fault_verdict,
)
from .repair_issues import (
    account_known_ids,
    account_moved_verdict,
    async_manage_account_moved_issue,
    async_manage_device_health_issue,
    async_manage_missing_devices_issue,
    async_manage_rate_limit_issue,
    async_manage_relay_fault_issue,
    compute_missing_devices,
    is_account_moved_absence,
    is_mass_absence,
    missing_devices_verdict,
    rate_limit_verdict,
)
from .utils.registry import async_get_own_device, entry_shelly_ids

# When an unexplained 401/403 stops being "the cloud is having a minute" and
# becomes "ask the user for a new key". BOTH gates must pass: a poll every 5 s
# reaches a high count in no time, and a slow poll reaches a long elapsed time
# on two attempts — neither alone is a sustained condition. Five minutes is
# chosen against the one thing measured here: a rate-limited account recovers
# in about five minutes, and that is the longest Shelly-side wobble this
# integration has ever observed. Shelly *naming* the key skips all of it. (#50)
AMBIGUOUS_AUTH_MIN_STREAK = 4
AMBIGUOUS_AUTH_MIN_SECONDS = 300.0

# Gap between the v1 poll completing and the v2 name lookup firing, so we
# stay under the 1 req/s per-account rate limit that both endpoints share.
_V2_NAME_LOOKUP_GAP_S = 1.2

# Status/config keys whose v2 ``settings`` entry is worth a one-time fetch, so
# the entities built from them can render real names, units and options. (#9)
#
# ``script`` joined the set in #48. It costs no extra request on a device that
# already carries a virtual component — the whole ``settings`` blob is fetched
# and filtered — and it is what turns "Script 1" into the script's own name.
# On a device whose *only* entry here is a script it does cost one lazy,
# cached, batched fetch, which is the price of naming it.
#
# ``presencezone`` joined in #74 on the same terms: the Shelly Presence Gen4
# keeps the zone's user-set ``name`` in the zone's config (PresenceZone component, Gen2+ API docs), and the native integration
# names zone entities from exactly that field.
_VIRTUAL_COMPONENT_KEY_RE = re.compile(
    r"^(number|enum|text|boolean|script|presencezone):\d+$"
)

# The components this integration can WRITE over the cloud relay. Measured on
# real hardware, never assumed: ``Boolean.Set`` on 2026-08-09, the other four
# on 2026-09-27 (each verified by reading the device's own value back locally
# afterwards). The documented HTTP API can write none of them. (#9, #48)
_RELAY_WRITABLE_KEY_RES = (
    VIRTUAL_BOOLEAN_KEY_RE,
    VIRTUAL_NUMBER_KEY_RE,
    VIRTUAL_TEXT_KEY_RE,
    VIRTUAL_ENUM_KEY_RE,
    SCRIPT_KEY_RE,
)

# A Shelly BLU TRV's own BLE address, as the gateway reports it under
# ``blutrv_rinfo:<id>.device_info``. Which key holds it is NOT confirmed here:
# the sanitised snapshot that proved the alias lookup works did not include
# the block, and the reporter's own implementation reads ``mac`` or ``id``.
# All three spellings are accepted rather than guessed at, and the day a
# verbatim block turns up this shrinks to one. (#48)
_BLE_ADDRESS_FIELDS = ("mac", "id", "addr")

_BLUTRV_RINFO_KEY_RE = re.compile(r"^blutrv_rinfo:(\d+)$")


def _is_gateway_radio_timeout(err: ShellyCloudWsCommandError) -> bool:
    """True for the gateway's own "the valve did not answer in time" (#58).

    The relay delivered the call — the device-side error is the gateway's,
    wrapped as ``JRPC_ERROR`` with the message ``Error: Timeout``. Our own
    relay timeout is a different exception and is not covered here.
    """
    return (
        err.code == "JRPC_ERROR"
        and isinstance(err.detail, str)
        and err.detail.strip().lower() == "error: timeout"
    )


def _normalise_ble_address(value: Any) -> str | None:
    """Reduce a BLE address to bare lower-case hex, or None.

    The same address is spelled ``f8:44:77:28:bf:0a`` in one payload and
    ``F84477 28BF0A`` in another, so the comparison is made on the hex
    digits alone. Anything shorter than an address is rejected rather than
    padded — a partial match here would attach a stranger's name to a valve.
    """
    if not isinstance(value, str):
        return None
    compact = "".join(ch for ch in value.lower() if ch in "0123456789abcdef")
    return compact[-12:] if len(compact) >= 12 else None


def resolve_blu_trv_aliases(
    statuses: dict[str, dict[str, Any]],
    records: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Map each gateway's BLU TRVs to the alias set in the Shelly app.

    A BLU TRV has no cloud identity of its own, but it *does* have a record
    of its own in the account's ``/interface/device/list`` listing — a
    gateway child carrying the valve's BLE address and the name the user
    typed. The valve's address is read from the gateway's own status, and the
    two are matched on the address.

    Measured by @gerok1984 on a BLU Gateway Gen3 with two valves, including
    the two roads that do **not** work: the valve's v2 config and the
    ``bthomedevice:<id>`` it points at both answer ``name: null``. The child
    channel number (``2200`` for valve 200) is not used either — it looks
    like a derivation and he established it is not a reliable one. (#48)

    Args:
        statuses: ``{device_id: status}`` for the devices to resolve.
        records: The raw ``data.devices`` map of the alias listing.

    Returns:
        ``{gateway_id: {"blutrv:<id>": alias}}``, omitting every gateway and
        every valve with no alias. An unmatched valve keeps its positional
        fallback name, which is a better answer than a guessed one.
    """
    by_address: dict[str, str] = {}
    for record in records.values():
        if not isinstance(record, dict):
            continue
        address = _normalise_ble_address(record.get("addr"))
        if address is None or address in by_address:
            continue
        name = record.get("name")
        if isinstance(name, str) and name.strip():
            by_address[address] = name.strip()
    if not by_address:
        return {}

    aliases: dict[str, dict[str, str]] = {}
    for device_id, status in statuses.items():
        if not isinstance(status, dict):
            continue
        found: dict[str, str] = {}
        for key, value in status.items():
            match = _BLUTRV_RINFO_KEY_RE.match(key) if isinstance(key, str) else None
            if match is None or not isinstance(value, dict):
                continue
            info = value.get("device_info")
            if not isinstance(info, dict):
                continue
            address = next(
                (
                    normalised
                    for field in _BLE_ADDRESS_FIELDS
                    if (normalised := _normalise_ble_address(info.get(field)))
                ),
                None,
            )
            if address is None:
                continue
            if alias := by_address.get(address):
                found[f"blutrv:{match.group(1)}"] = alias
        if found:
            aliases[device_id] = found
    return aliases


# ── Deep-sleep (battery) device freshness ─────────────────────────────
#
# Battery devices (H&T, Flood, Door/Window, …) are awake for a few seconds
# every ``sys.wakeup_period`` and spend the rest in deep sleep. Shelly Cloud
# keeps serving the last snapshot such a device pushed, and that snapshot is
# typically captured seconds after boot — before the device's cloud session
# is up. So ``cloud.connected`` is ``false`` in it and stays false forever,
# even though the readings it carries are current. Availability therefore
# cannot be derived from the transport flag for these devices; it has to come
# from "is the device still checking in?". (#13)
#
# Multiplier applied to ``wakeup_period`` to get the staleness window. Matches
# ``UPDATE_PERIOD_MULTIPLIER`` in HA core's native Shelly integration, so a
# device that misses a single check-in is still considered alive but one that
# stops reporting altogether goes unavailable.
SLEEP_STALE_MULTIPLIER = 2.2

# Period assumed for a device that reports itself sleeping but exposes no
# usable ``wakeup_period`` (Gen1 battery devices publish no such field).
SLEEP_ASSUMED_PERIOD_S = 2 * 3600

# Lower bound on the staleness window. Deliberately generous — briefly showing
# a dead device as available is far less harmful than flapping a working one.
SLEEP_STALE_FLOOR_S = 4 * 3600

# Hard ceiling on the staleness window, so a device configured with an absurd
# wakeup period cannot stay "available" indefinitely after it dies.
SLEEP_STALE_CAP_S = 24 * 3600

# ── Offline detection: "is this device still reporting?" ──────────────
#
# Measured against a live 64-device account on 2026-08-16, because every
# cheaper signal turned out to be a lie:
#
#   * ``cloud.connected`` stayed ``true`` 13 minutes after a device was
#     physically unplugged, and read ``true`` for all 35 mains devices —
#     including ones that had not reported in a quarter of an hour.
#   * ``_dev_info.online`` read ``true`` for all 29 BLE/BLU devices,
#     including one that had been silent for three days.
#   * Disappearing from ``/device/all_status`` does happen, but takes up to
#     ~10 minutes and the endpoint also omits devices spontaneously.
#
# What is trustworthy is that the device pushed *something* — which is what
# ``checkin_marker`` fingerprints. So "reporting" means "we have seen a new
# fingerprint recently enough", measured on our own monotonic clock.

# Multiplier applied to the widest check-in gap actually observed for a
# device, to derive its personal staleness window. A device that normally
# reports every 25 minutes must not be called dead at 30.
REPORT_GAP_MARGIN = 2.0

# Floor applied until a device's cadence is actually known. Learned gaps live
# in memory only, so every HA restart starts from zero knowledge — and a user
# who tightened the window for their metering plug would otherwise get a false
# alarm on their quiet devices after every restart. Measured worst case for a
# healthy mains device was a 29-minute gap (an idle Plus RGBW PM), so an hour
# of grace covers it with margin. Once one real gap has been observed the
# configured window takes over, which for a device reporting every minute is
# roughly two minutes after startup.
REPORT_UNLEARNED_FLOOR_S = 60 * 60

# Ceiling on what a single observed gap may teach us. A device that really
# was offline for hours would otherwise "learn" that outage as its normal
# cadence and could never report an outage again.
REPORT_LEARN_CAP_S = 2 * 3600

# Base window for BLE/BLU devices bridged through a gateway. They are
# battery beacons: measured median silence 19 minutes, maximum 3 days, with
# nothing wrong. They cannot run a heartbeat (no scripting, no mains), so
# the only safe base is a generous one.
REPORT_STALE_BLE_S = 24 * 3600

# Hard ceiling on any device's staleness window, so neither the learned gap
# nor a misconfigured option can push detection out indefinitely.
REPORT_STALE_CAP_S = 7 * 24 * 3600

# Delay before the post-command status refresh (seconds). Long enough for the
# Shelly Cloud to propagate the new state (so the poll confirms rather than
# reverts the optimistic entity state) and to keep the command + its refresh
# from bursting past the 1 req/s budget. (#6)
POST_COMMAND_REFRESH_DELAY = 2.0

# The colour-temperature range Shelly documents for the v2 ``set/light``
# ``temperature`` parameter. (#79)
_V2_LIGHT_MIN_KELVIN = 2700
_V2_LIGHT_MAX_KELVIN = 7000

# What the documented v2 command error codes mean, for the UI. A code that is
# not listed is shown as Shelly sent it. (#79, Cloud Control API
# "Communication v2", error responses)
_V2_ERROR_REASONS = {
    "DEVICE_OFFLINE": "the device is offline",
    "DEVICE_FAILED_COMMAND": "the device did not carry out the command",
    "DEVICE_INVALID_MODE": (
        "the device is not in a mode that accepts this command"
    ),
    "DEVICE_INVALID_CHANNEL": "the device has no such channel",
    "BAD_REQUEST": "Shelly Cloud rejected the command as malformed",
    "DEVICE_NOT_FOUND": "Shelly Cloud does not know this device on your account",
    "INSTANCE_NOT_FOUND": (
        "Shelly Cloud does not know this device on your account"
    ),
    "UNEXPECTED_SUBSERVICE_ERROR": "Shelly Cloud had an internal error",
}

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


def still_deep_sleeping(status: dict[str, Any], period: int) -> bool:
    """Return whether ``status`` was pushed by a device that just woke up.

    Needed only to tell two externally powered devices apart (#32): one that
    stopped sleeping when it got permanent power, and one that kept its
    wakeup schedule regardless. Only the first makes the transport flag
    meaningful again.

    Two independent signals, either of which is enough:

    * the cloud's own ``_sleeping`` marker, and
    * a boot out of deep sleep whose uptime has not yet outlived one wakeup
      period — a device that stays awake pushes later snapshots, so its
      uptime grows past the period and the evidence expires by itself.
    """
    if status.get("_sleeping") is True:
        return True

    sys_block = status.get("sys")
    if not isinstance(sys_block, dict):
        return False
    reason = sys_block.get("wakeup_reason")
    if not isinstance(reason, dict) or reason.get("boot") != "deepsleep_wake":
        return False

    uptime = sys_block.get("uptime")
    if not isinstance(uptime, (int, float)) or isinstance(uptime, bool):
        return False
    return 0 <= uptime < period


def sleep_period_s(status: dict[str, Any]) -> int:
    """Return the deep-sleep period of ``status`` in seconds, 0 if not sleeping.

    A non-zero result marks the device as a battery/deep-sleep device, which
    is what :attr:`ShellyBaseEntity.available` keys off. Gen2/Gen3 devices
    publish ``sys.wakeup_period``; devices that only carry the cloud's
    ``_sleeping`` marker fall back to :data:`SLEEP_ASSUMED_PERIOD_S`.

    External power alone does not end deep sleep. An H&T Gen3 running off
    USB-C with the batteries removed keeps waking on its old schedule, so its
    cached snapshot still shows ``cloud.connected: false`` for a live device
    and the entities flapped between available and unavailable (#32). The
    device is therefore only demoted to "mains, transport flag is honest
    again" (#13) when nothing in the snapshot says it is still sleeping.
    """
    if not isinstance(status, dict):
        return 0

    sys_block = status.get("sys")
    raw = sys_block.get("wakeup_period") if isinstance(sys_block, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        period = int(raw)
    elif status.get("_sleeping") is True:
        period = SLEEP_ASSUMED_PERIOD_S
    else:
        return 0

    power = status.get("devicepower:0")
    external = power.get("external") if isinstance(power, dict) else None
    if isinstance(external, dict) and external.get("present") is True:
        return period if still_deep_sleeping(status, period) else 0

    return period


def sleep_window_s(status: dict[str, Any]) -> float:
    """Return how long a deep-sleep device may stay silent, 0 if it is not one.

    Split out of :meth:`ShellyCloudCoordinator._evaluate_sleep_state` so that
    offline detection can reuse the *length* of the window. Reusing the
    deadline instead would be wrong twice over: it shrinks as the device stays
    silent, and offline detection measures from its own last-check-in stamp,
    so the two would compound into roughly half the intended tolerance.
    """
    period = sleep_period_s(status)
    if not period:
        return 0.0
    return min(
        max(period * SLEEP_STALE_MULTIPLIER, SLEEP_STALE_FLOOR_S),
        SLEEP_STALE_CAP_S,
    )


def checkin_marker(status: dict[str, Any]) -> tuple[Any, ...]:
    """Return the fields that change whenever the device pushes a new snapshot.

    Used as a change-detection fingerprint rather than reading any of these
    as a clock: ``ts`` can lag the rest of the payload by hours, ``_updated``
    carries no timezone, and device clocks drift. Comparing the fingerprint
    against the previous poll and stamping *our own* monotonic time when it
    changes sidesteps all three. (#13)
    """
    if not isinstance(status, dict):
        return ()
    sys_block = status.get("sys") if isinstance(status.get("sys"), dict) else {}
    return (
        status.get("_updated"),
        status.get("serial"),
        sys_block.get("unixtime"),
        sys_block.get("uptime"),
        status.get("ts"),
    )


@dataclass
class CheckinRecord:
    """What we know about one device's reporting behaviour.

    Timestamps are ``time.monotonic`` values stamped by us, never clocks read
    out of the payload: ``_updated`` carries no timezone, ``ts`` can lag the
    rest of the payload by hours, and device clocks drift. The payload fields
    are only ever compared for *change* (see :func:`checkin_marker`).
    """

    marker: tuple[Any, ...]
    last_checkin: float
    base_window_s: float
    # Widest gap between two consecutive check-ins we have actually seen for
    # this device. Starts at 0 and only ever grows, so the window adapts
    # towards fewer false alarms and never towards more.
    widest_gap_s: float = 0.0
    # True while the device is missing from the poll, and set as soon as it
    # goes missing so the gap that spans the absence is not mistaken for the
    # device's normal cadence.
    absent: bool = False
    # True once we have watched the fingerprint CHANGE at least once. First
    # sight counts as a check-in for the Reporting sensor's benefit of the
    # doubt, but it is no evidence the device is alive: after an HA restart a
    # dead device's last snapshot looks exactly like a live one. Availability
    # (#68) may only lean on check-ins we have actually seen happen.
    seen_push: bool = False

    @property
    def stale_after_s(self) -> float:
        """Seconds of silence after which this device counts as not reporting.

        Until we have seen this device report twice we do not know its cadence,
        so the floor applies and the device is given the benefit of the doubt.
        """
        if self.widest_gap_s <= 0.0:
            window = max(self.base_window_s, REPORT_UNLEARNED_FLOOR_S)
        else:
            window = max(self.base_window_s, self.widest_gap_s * REPORT_GAP_MARGIN)
        return min(window, REPORT_STALE_CAP_S)

    def is_reporting(self, now: float) -> bool:
        """Whether the last check-in is still inside the staleness window."""
        return (now - self.last_checkin) < self.stale_after_s


class ShellyCloudCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Poll the Shelly Cloud Control API and publish device state to HA.

    ``self.devices`` is the authoritative device snapshot. Each entry has
    the shape::

        {
            "status": <full status dict, including _dev_info>,
            "online": bool,
            "sleeping": bool,
            "sleep_stale_at": float | None,
            "device_code": str,
            "name": str | None,
        }

    The platform files (``switch.py``, ``sensor.py``, …) read from this
    structure; ``entities/base.py`` provides the shared access helpers.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: ShellyCloudControl,
    ) -> None:
        """Initialise the coordinator.

        The poll interval is taken from ``entry.options`` so that the user
        can change it at runtime via the options flow without reinstalling.
        """
        interval_s = int(
            entry.options.get(CONF_POLL_INTERVAL, POLL_INTERVAL_DEFAULT)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval_s),
            # Passed explicitly rather than left to the ContextVar the base
            # class falls back on: Home Assistant reports that fallback as
            # deprecated and removes it in 2026.8. The parameter exists in
            # every version this integration supports (checked against the
            # 2025.1.4 floor), so no version gate is needed.
            config_entry=entry,
        )

        # The base class now also exposes this as ``self.config_entry``.
        # Kept under its own name because the whole module and the test
        # harnesses address it as ``_entry``; renaming is a separate change.
        self._entry = entry
        self._api = api
        self.devices: dict[str, dict[str, Any]] = {}
        self._known_device_ids: set[str] = set()
        # Cache of device_id → user-set name fetched from the v2 API. Names
        # are resolved lazily after the first successful poll and whenever
        # new devices appear; we never re-fetch already-known names (they
        # change rarely and cost rate-limit budget).
        self.device_names: dict[str, str] = {}
        # What the last authentication refusal said, for diagnostics, and the
        # streak that decides whether an unexplained one is worth a repair.
        # A refusal nobody can explain afterwards is the complaint in #50.
        self.last_auth_failure: dict[str, Any] | None = None
        self._ambiguous_auth_streak = 0
        self._ambiguous_auth_since: float | None = None
        # Gateway device id -> ``blutrv:<id>`` -> the valve's Shelly-App
        # alias. Filled from the same alias listing the device names come
        # from, so it costs no request of its own. (#48)
        self.blu_trv_names: dict[str, dict[str, str]] = {}
        # Ids covered by a completed name lookup, including those the account
        # has no alias for — keeps a never-renamed device from re-triggering
        # the lookup on every poll. (#13)
        self._names_attempted: set[str] = set()
        # Populated by ``_refresh_device_names`` when it schedules itself.
        self._name_lookup_in_flight = False
        # Cache of device_id → {component_key → v2 config dict} for Gen2/Gen3
        # virtual components. Fetched lazily once per device (config changes
        # rarely) so the read-only virtual entities can show real names,
        # units and enum options instead of generic labels. (#9)
        self.virtual_configs: dict[str, dict[str, dict]] = {}
        # Populated by ``_refresh_virtual_configs`` when it schedules itself.
        self._vcomp_config_in_flight = False
        # device_id → (checkin fingerprint, monotonic timestamp of the poll
        # where that fingerprint first appeared). Drives the staleness window
        # for deep-sleep battery devices. (#13)
        self._sleep_seen: dict[str, tuple[tuple, float]] = {}
        # device_id → CheckinRecord, for EVERY device rather than only the
        # sleeping ones. Kept separate from ``_sleep_seen`` on purpose: that
        # one drops mains devices by design (#13), while offline detection
        # needs exactly those. Entries survive a device's absence from the
        # poll — that absence is the very thing the "Reporting" sensor has to
        # be able to report — and are bounded by the size of the account.
        self.checkins: dict[str, CheckinRecord] = {}
        # Repair bookkeeping. Streaks are counted here, never in the issue
        # registry, so a self-healing rate limit cannot flap an issue card.
        self._rate_limit_streak = 0
        self._rate_limit_since: float | None = None
        # Whether the WARNING has already been logged for the current
        # episode, so the log fires on the transition rather than on a
        # streak count the UI does not yet agree with.
        self._rate_limit_reported = False
        # Absence is tracked PER DEVICE, not per set: id -> consecutive
        # successful polls absent, and id -> monotonic first-absent time.
        # Set-level bookkeeping would restart every device's 24 h clock
        # whenever any one device joined or left the missing set, so a
        # WORSENING condition (a second device vanishing) would hide the
        # existing card for a full day and destroy the user's "Ignore".
        self._missing_streak: dict[str, int] = {}
        self._missing_since: dict[str, float] = {}
        # Server-move bookkeeping (#71). Unlike the per-device maps above
        # this is ONE streak for the whole entry: the symptom is that most of
        # the fleet is gone at once, and a poll on which that stops being
        # true ends the episode.
        self._moved_streak = 0
        self._moved_since: float | None = None
        self._moved_reported = False
        self._moved_counts: tuple[int, int] | None = None
        # ``(reported, known)`` of the entry's devices at the last successful
        # poll, and the known ids themselves — the baseline the server-move
        # Fix flow compares a candidate server against. Unlike
        # ``_moved_counts`` set on every successful poll.
        self._account_counts: tuple[int, int] | None = None
        self._account_known: frozenset[str] = frozenset()
        # The server the latest cloud-control token named, while it differs
        # from the configured one (see repair_issues._note_token_server).
        self._token_reported_server: str | None = None
        # Relay-fault bookkeeping, keyed per (device_id, channel) because a
        # 2PM can have one welded contact and one healthy one. Streaks count
        # consecutive polls where the channel reported "open, but drawing
        # power"; ``_relay_healthy_since`` runs the other way and drives the
        # deliberately slower clear (see relay_fault.STUCK_CLEAR_SECONDS).
        self._relay_fault_streak: dict[tuple[str, int], int] = {}
        self._relay_fault_since: dict[tuple[str, int], float | None] = {}
        self._relay_healthy_since: dict[tuple[str, int], float | None] = {}
        # The published verdicts. Read by the "Relay fault" binary sensors
        # and by the repair card; entries survive a device's absence from a
        # poll, since a device that dies with a welded contact is still
        # welded shut.
        self.relay_faults: set[tuple[str, int]] = set()
        # Device-health bookkeeping, keyed per (device_id, check, component)
        # so a device can complete the streak for its Wi-Fi signal while its
        # temperature finding is still too young to mention. Same reason as
        # the relay maps above: the count is in CHECK-INS, not polls.
        self._health_streak: dict[tuple[str, str, str], int] = {}
        self._health_since: dict[tuple[str, str, str], float] = {}
        # The published verdicts, device_id -> confirmed findings. Read by
        # the aggregated repair card. Entries survive a device going quiet:
        # a device that dropped off the cloud at 84 °C is not cooler for
        # having stopped talking about it.
        self.device_health: dict[str, tuple[HealthFinding, ...]] = {}

        # ── Cloud control (opt-in, OFF by default) ────────────────────
        # Every field below stays inert unless the option is on: no
        # transport is built, no probe runs, nothing is dispatched. That is
        # the whole contract of the option — see const.CONF_CLOUD_CONTROL.
        self._cloud_ws: ShellyCloudWebSocket | None = None
        # device_id -> DEFINITE ownership verdict. Only ``OWNED`` and
        # ``NOT_ROUTABLE`` are ever stored: an inconclusive probe is not a
        # verdict about the device and must never harden into one.
        self.device_ownership: dict[str, DeviceOwnership] = {}
        # Devices the relay could not classify, kept apart from the verdicts
        # above so they are re-asked rather than written off.
        self._ownership_unresolved: set[str] = set()
        self._ownership_task: asyncio.Task | None = None

        # Persistent inventory of every device id this entry has seen (see
        # ``device_id_store``). Attached by ``async_setup_entry`` after it
        # loaded the file; fed by every successful poll, read by nothing
        # but diagnostics yet.
        self.device_id_store: DeviceIdStore | None = None

    # ── Offline detection bookkeeping ─────────────────────────────────

    def _base_window_s(self, status: dict[str, Any]) -> float:
        """Return the base staleness window for one device.

        Three classes, because their normal silence differs by orders of
        magnitude (all three measured on a live account, see the constants
        above):

        * **deep-sleep battery devices** — reuse the window (#13) already
          derived from ``wakeup_period``, so both features agree on what
          "still checking in" means for them.
        * **BLE/BLU beacons** — silent for hours to days by design.
        * **mains devices** — the user-configurable window.
        """
        if sleep := sleep_window_s(status):
            return sleep
        if device_gen(status) == "GBLE":
            return REPORT_STALE_BLE_S
        return self.offline_after_s

    def _record_checkin(
        self,
        device_id: str,
        status: dict[str, Any],
        now: float,
    ) -> None:
        """Update the check-in record for a device present in this poll."""
        marker = checkin_marker(status)
        base = self._base_window_s(status)
        record = self.checkins.get(device_id)

        if record is None:
            # First sight counts as a check-in: we have no evidence the device
            # is gone, and the alternative would flag every device as offline
            # for one window after each HA restart.
            self.checkins[device_id] = CheckinRecord(
                marker=marker, last_checkin=now, base_window_s=base
            )
            return

        record.base_window_s = base
        if record.marker == marker:
            # Present but silent — the window keeps running.
            record.absent = False
            return

        gap = now - record.last_checkin
        # Only learn a cadence from a gap the device spent *present and
        # silent*. A gap that spans an absence is not evidence of a slow
        # device, and learning from it would let one real outage widen the
        # window until the next outage could never be detected.
        if not record.absent and gap <= REPORT_LEARN_CAP_S:
            record.widest_gap_s = max(record.widest_gap_s, gap)
        record.marker = marker
        record.last_checkin = now
        record.absent = False
        record.seen_push = True

    def is_reporting(self, device_id: str) -> bool | None:
        """Whether ``device_id`` has checked in recently enough.

        ``None`` when we have never seen the device, so a freshly created
        entity reports *unknown* rather than asserting an outage it has no
        evidence for.
        """
        record = self.checkins.get(device_id)
        if record is None:
            return None
        return record.is_reporting(time.monotonic())

    def has_fresh_push(self, device_id: str) -> bool:
        """Whether ``device_id`` pushed a new snapshot inside its window.

        Stricter than :meth:`is_reporting`: a device we have only seen once
        (for example right after an HA restart) does not qualify, because its
        snapshot may be the last one a dead device ever sent. Used as the
        availability fallback for devices whose cached ``cloud.connected``
        reads ``false`` while fresh readings keep arriving. (#68)
        """
        record = self.checkins.get(device_id)
        return (
            record is not None
            and record.seen_push
            and record.is_reporting(time.monotonic())
        )

    @property
    def offline_after_s(self) -> float:
        """Configured base window for mains devices, in seconds."""
        minutes = self._options.get(CONF_OFFLINE_AFTER, OFFLINE_AFTER_DEFAULT)
        try:
            minutes = float(minutes)
        except (TypeError, ValueError):
            minutes = OFFLINE_AFTER_DEFAULT
        return max(minutes, 1.0) * 60.0

    @property
    def relay_fault_detection(self) -> bool:
        """Whether the welded-contact detector is switched on."""
        return bool(
            self._options.get(
                CONF_RELAY_FAULT_DETECTION, RELAY_FAULT_DETECTION_DEFAULT
            )
        )

    # ── Relay-fault bookkeeping ───────────────────────────────────────

    def _evaluate_relay_faults(self, now: float) -> None:
        """Judge every metered switching channel in the current snapshot.

        Only devices that checked in on THIS poll are judged — evidence has
        to be fresh in both directions. A device that freezes keeps
        re-serving its last payload for as long as the cloud caches it, so
        counting polls would let one stale snapshot be repeated into a
        verdict; and by the same token a repeated agreeing payload must not
        be allowed to clear one.

        Standing verdicts therefore survive a device going quiet, which is
        the correct behaviour rather than a side effect: a welded contact
        does not unweld when the device drops off the cloud, and the load
        it is feeding keeps running.
        """
        if not self.relay_fault_detection:
            if self.relay_faults:
                self.relay_faults.clear()
                self._relay_fault_streak.clear()
                self._relay_fault_since.clear()
                self._relay_healthy_since.clear()
            async_manage_relay_fault_issue(
                self.hass, self._entry, active=False, faults=set(), names={}
            )
            return

        for device_id, info in self.devices.items():
            if not self.is_enabled(device_id):
                continue
            # ``_record_checkin`` stamps this poll's ``now`` on the record
            # exactly when the payload fingerprint changed, so equality here
            # IS "the device reported something new this time round".
            record = self.checkins.get(device_id)
            if record is None or record.last_checkin != now:
                continue
            for reading in iter_relay_readings(info.get("status", {})):
                key = (device_id, reading.channel)
                if reading.disagrees:
                    self._relay_fault_streak[key] = (
                        self._relay_fault_streak.get(key, 0) + 1
                    )
                    if self._relay_fault_since.get(key) is None:
                        self._relay_fault_since[key] = now
                    self._relay_healthy_since[key] = None
                    if relay_fault_verdict(
                        self._relay_fault_streak[key],
                        self._relay_fault_since.get(key),
                        now,
                    ):
                        self.relay_faults.add(key)
                    continue

                # Agreement. The streak restarts immediately — a raised
                # verdict does NOT, because a single spurious zero-watt
                # sample must not retract a standing warning.
                self._relay_fault_streak[key] = 0
                self._relay_fault_since[key] = None
                if self._relay_healthy_since.get(key) is None:
                    self._relay_healthy_since[key] = now
                if key in self.relay_faults and relay_clear_verdict(
                    self._relay_healthy_since.get(key), now
                ):
                    self.relay_faults.discard(key)

        async_manage_relay_fault_issue(
            self.hass,
            self._entry,
            active=bool(self.relay_faults),
            faults=set(self.relay_faults),
            names=self._display_names({d for d, _ in self.relay_faults}),
        )

    def has_relay_fault(self, device_id: str, channel: int) -> bool:
        """Whether this channel is currently judged to have a stuck contact."""
        return (device_id, channel) in self.relay_faults

    def relay_fault_power(self, device_id: str, channel: int) -> float | None:
        """Return the load currently measured on a channel reporting *off*.

        Surfaced on the entity because the number is the whole argument: it
        is the difference between "something is drawing 85 W through a relay
        that says it is open" and an unexplained warning.
        """
        status = self.devices.get(device_id, {}).get("status", {})
        for reading in iter_relay_readings(status):
            if reading.channel == channel:
                return reading.power if not reading.output else None
        return None

    # ── Device-health bookkeeping ("Doctor") ──────────────────────────

    @property
    def device_health_detection(self) -> bool:
        """Whether the threshold health checks are switched on."""
        return bool(
            self._options.get(
                CONF_DEVICE_HEALTH_DETECTION, DEVICE_HEALTH_DETECTION_DEFAULT
            )
        )

    @property
    def device_health_firmware(self) -> bool:
        """Whether a pending firmware update counts as a finding."""
        return bool(
            self._options.get(
                CONF_DEVICE_HEALTH_FIRMWARE, DEVICE_HEALTH_FIRMWARE_DEFAULT
            )
        )

    def _evaluate_device_health(self, now: float) -> None:
        """Re-judge the health thresholds against the current snapshot.

        Only devices that checked in on THIS poll are judged, for the same
        reason ``_evaluate_relay_faults`` does it: a device that freezes
        keeps re-serving its last payload for as long as the cloud caches
        it, so counting polls would let one stale snapshot be repeated into
        a verdict — and by the same token a repeated payload must not be
        allowed to clear one either.

        Unlike the relay detector, clearing is immediate on the first
        contradicting check-in rather than delayed. The asymmetry there
        exists because a welded contact can produce an innocent-looking
        sample in the middle of a live fault; nothing here can. A device
        that now reports 45 °C is not hiding a hot chip, so holding the
        finding open for another five minutes would only mean showing the
        user something that has stopped being true.
        """
        if not self.device_health_detection:
            if self.device_health:
                self.device_health.clear()
                self._health_streak.clear()
                self._health_since.clear()
            async_manage_device_health_issue(
                self.hass, self._entry, active=False, findings={}, names={}
            )
            return

        include_firmware = self.device_health_firmware

        for device_id, info in self.devices.items():
            if not self.is_enabled(device_id):
                continue
            # ``_record_checkin`` stamps this poll's ``now`` on the record
            # exactly when the payload fingerprint changed, so equality here
            # IS "the device reported something new this time round".
            record = self.checkins.get(device_id)
            if record is None or record.last_checkin != now:
                continue

            findings = evaluate_device_health(
                info.get("status", {}), include_firmware=include_firmware
            )
            present = {finding_key(device_id, f): f for f in findings}

            # Findings that vanished on a fresh check-in lose their history
            # outright, so a flapping value has to serve both gates again
            # from scratch rather than accumulating a streak over an hour.
            for key in [
                k for k in self._health_streak if k[0] == device_id
            ]:
                if key not in present:
                    del self._health_streak[key]
                    self._health_since.pop(key, None)

            confirmed: list[HealthFinding] = []
            for key, finding in present.items():
                self._health_streak[key] = self._health_streak.get(key, 0) + 1
                self._health_since.setdefault(key, now)
                if health_verdict(
                    self._health_streak[key], self._health_since[key], now
                ):
                    confirmed.append(finding)

            if confirmed:
                self.device_health[device_id] = tuple(sorted(confirmed))
            else:
                self.device_health.pop(device_id, None)

        # Devices the user unticked (or that left the account) must not keep
        # a card alive: the finding is about hardware we no longer look at.
        # Their streak history goes with them — it is only ever pruned on a
        # fresh check-in, and a device that has left will never file one, so
        # without this the maps would keep every departed device forever.
        # Derived from the streak map as well as the verdicts, because a
        # device can leave while a finding of its own is still too young to
        # have been published.
        gone = {
            device_id
            for device_id in {*self.device_health, *(k[0] for k in self._health_streak)}
            if device_id not in self.devices or not self.is_enabled(device_id)
        }
        for device_id in gone:
            self.device_health.pop(device_id, None)
        for key in [k for k in self._health_streak if k[0] in gone]:
            del self._health_streak[key]
            self._health_since.pop(key, None)

        async_manage_device_health_issue(
            self.hass,
            self._entry,
            active=bool(self.device_health),
            findings=dict(self.device_health),
            names=self._display_names(set(self.device_health)),
        )

    def health_findings(self, device_id: str) -> tuple[HealthFinding, ...]:
        """Confirmed findings for one device, empty when it is healthy."""
        return self.device_health.get(device_id, ())

    # ── Deep-sleep freshness bookkeeping (#13) ────────────────────────

    def _evaluate_sleep_state(
        self, device_id: str, status: dict[str, Any], now: float
    ) -> tuple[bool, float | None]:
        """Return ``(sleeping, stale_at)`` for one device's status snapshot.

        ``sleeping`` marks a deep-sleep battery device — for those the cloud's
        transport flag is meaningless and availability is decided by whether
        the device is still checking in. ``stale_at`` is the monotonic
        deadline at which the last check-in stops counting; ``None`` for
        devices this does not apply to.

        Returning a deadline rather than a boolean matters when polling breaks:
        the entity keeps re-evaluating against its own clock, so a sleeping
        device eventually goes unavailable during a prolonged cloud outage
        instead of freezing on the last verdict. It also avoids tying
        availability to ``last_update_success``, which a single transient
        ``401 max_req`` would flip for the whole fleet at once.

        ``now`` is a monotonic timestamp supplied by the caller so the whole
        decision stays deterministic and testable.
        """
        period = sleep_period_s(status)
        if not period:
            # Mains device (or a battery device now on external power) — drop
            # any history so it cannot leak into a later evaluation, and leave
            # availability to ``online``.
            self._sleep_seen.pop(device_id, None)
            return False, None

        marker = checkin_marker(status)
        previous = self._sleep_seen.get(device_id)
        if previous is None or previous[0] != marker:
            # First sight, or the device pushed a new snapshot: (re)start the
            # window. First sight counts as a check-in — we have no evidence
            # the device is gone, and the alternative would make every battery
            # device unavailable for one window after every HA restart.
            self._sleep_seen[device_id] = (marker, now)
            last_seen = now
        else:
            last_seen = previous[1]

        return True, last_seen + sleep_window_s(status)

    # ── Properties platform code may inspect ──────────────────────────

    @property
    def api(self) -> ShellyCloudControl:
        """Expose the API client for platform-level calls if needed."""
        return self._api

    # ── Per-device opt-in gate (v0.4.0) ───────────────────────────────

    @property
    def _options(self) -> dict[str, Any]:
        return dict(self._entry.options)

    @property
    def create_all_initially(self) -> bool:
        """Whether every account-visible device should be materialised.

        Set to ``True`` for v0.3.x upgraders (via the migration in
        ``async_setup_entry``) and for users who tick "create entities for
        all devices" during setup. Users can later untick this in the
        options flow and switch to a curated subset.
        """
        return bool(self._options.get(CONF_CREATE_ALL_INITIALLY, False))

    @property
    def enabled_ids(self) -> set[str]:
        """Return the set of device_ids that should produce HA entities.

        Semantics:
        - ``create_all_initially=True`` → all devices (returns the full
          set of currently-known ids).
        - otherwise, ``enabled_devices`` list → that set.
        - neither present (shouldn't happen post-migration but guarded for
          safety) → all devices, same as ``create_all_initially``.
        """
        opts = self._options
        if opts.get(CONF_CREATE_ALL_INITIALLY):
            return set(self.devices.keys())
        raw = opts.get(CONF_ENABLED_DEVICES)
        if isinstance(raw, list):
            return {d for d in raw if isinstance(d, str)}
        # No explicit selection — fall back to all (greenfield safety net).
        return set(self.devices.keys())

    def is_enabled(self, device_id: str) -> bool:
        """Return True if ``device_id`` should be materialised as entities."""
        opts = self._options
        if opts.get(CONF_CREATE_ALL_INITIALLY):
            return True
        raw = opts.get(CONF_ENABLED_DEVICES)
        if isinstance(raw, list):
            return device_id in raw
        return True

    # ── Polling ───────────────────────────────────────────────────────

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch the full device snapshot from Shelly Cloud.

        Runs every ``update_interval`` seconds. A single HTTP request
        retrieves the state of every device the account can see.
        """
        # Order matters: ShellyCloudRateLimitError and ShellyCloudAuthError
        # are siblings under ShellyCloudError, so both specific branches must
        # precede the generic one.
        try:
            data = await self._api.get_all_status()
        except ShellyCloudAuthError as err:
            # Not every 401 is a dead key — see ``_auth_failure_outcome``. A
            # confirmed rejection surfaces as "repair me" at once; an
            # unexplained refusal is a failed poll until it persists. (#50)
            self._note_poll_not_rate_limited()
            raise self._auth_failure_outcome(err, time.monotonic()) from err
        except ShellyCloudRateLimitError as err:
            # Shelly signals its 1 req/s limit as HTTP 401 with ``max_req``
            # in the body — indistinguishable from a rejected key by status
            # code alone. Surface it as its own repair once sustained. (#6)
            self._note_rate_limited()
            raise UpdateFailed(f"Shelly Cloud poll failed: {err}") from err
        except ShellyCloudError as err:
            self._note_poll_not_rate_limited()
            raise UpdateFailed(f"Shelly Cloud poll failed: {err}") from err

        devices_status = data.get("devices_status") or {}
        if not isinstance(devices_status, dict):
            self._note_poll_not_rate_limited()
            raise UpdateFailed(
                f"Unexpected devices_status shape: {type(devices_status)}"
            )

        # Remember every id the account reported — the UNFILTERED answer,
        # whatever the user selected — so a later poll that cannot list the
        # account still knows what to ask for. In-memory merge plus at most a
        # delayed file write; never a request.
        self._merge_device_id_store(devices_status)

        new_devices: dict[str, dict[str, Any]] = {}
        now = time.monotonic()
        for device_id, status in devices_status.items():
            if not isinstance(status, dict):
                continue
            # Shelly Cloud puts metadata under ``_dev_info`` only for BLE
            # gateway-bridged devices (``gen == "GBLE"``); for Gen2/Gen3
            # Shelly devices the fields live at the top level of the status
            # (``code``, ``id``, ``cloud.connected``). Probe both.
            dev_info = status.get("_dev_info") if isinstance(status, dict) else None
            if not isinstance(dev_info, dict):
                dev_info = {}

            code = dev_info.get("code") or status.get("code") or ""

            if "online" in dev_info:
                online = bool(dev_info.get("online"))
            else:
                cloud = status.get("cloud")
                online = bool(cloud.get("connected")) if isinstance(cloud, dict) else False

            # A deep-sleep battery device is "not connected" by construction
            # between wakes, so its availability comes from whether it is
            # still checking in rather than from ``online``. (#13)
            sleeping, sleep_stale_at = self._evaluate_sleep_state(
                device_id, status, now
            )

            # Offline detection runs for every device, sleeping or not.
            self._record_checkin(device_id, status, now)

            new_devices[device_id] = {
                "status": status,
                "online": online,
                "sleeping": sleeping,
                "sleep_stale_at": sleep_stale_at,
                "device_code": code,
                # Seed with whatever we already resolved via the v2 name
                # lookup; stays None until that lookup succeeds.
                "name": self.device_names.get(device_id),
                # Seed cached virtual-component config (real names/units/
                # options); stays None until the v2 config fetch succeeds. (#9)
                "virtual_config": self.virtual_configs.get(device_id),
            }

        newly_seen = set(new_devices) - self._known_device_ids
        if newly_seen:
            _LOGGER.info("Cloud Control API: discovered %d new device(s)", len(newly_seen))
        self._known_device_ids = set(new_devices)

        # Forget check-in history for devices that have been absent from the
        # poll for longer than the longest window we would ever apply, so
        # ``_sleep_seen`` cannot grow without bound. Absence alone is not
        # enough: ``/device/all_status`` intermittently omits devices, and
        # dropping the history on every omission would restart the window on
        # each reappearance — a device that flaps in and out would then never
        # be able to go stale.
        for gone in set(self._sleep_seen) - set(new_devices):
            if now - self._sleep_seen[gone][1] > SLEEP_STALE_CAP_S:
                self._sleep_seen.pop(gone, None)

        # Mark devices missing from this poll. Absence alone is deliberately
        # NOT an outage: ``/device/all_status`` omits devices spontaneously
        # (see the pruning note above), so the record keeps ageing against its
        # own window and only trips once the device has actually been silent
        # for longer than it ever normally is. That is the debounce.
        for gone_id in set(self.checkins) - set(new_devices):
            self.checkins[gone_id].absent = True

        self.devices = new_devices

        # Fire SIGNAL_NEW_DEVICE only for devices the user has actually
        # enabled — if they've opted out of a device we still poll it (so
        # commands and data stay consistent) but we never materialise
        # entities for it.
        #
        # This runs AFTER ``self.devices`` has been replaced, and that order
        # matters: the platform builders read the device's status straight out
        # of ``coordinator.devices``. Dispatching first meant a device seen for
        # the very first time was looked up in the PREVIOUS snapshot, where it
        # does not exist — the builders then saw an empty status and created no
        # component entities, and the device never got a second chance because
        # ``_known_device_ids`` had already been updated.
        for device_id in newly_seen:
            if self.is_enabled(device_id):
                async_dispatcher_send(self.hass, SIGNAL_NEW_DEVICE, device_id)

        # Schedule a name lookup for any device we haven't resolved yet.
        # Sleeping devices are included: the lookup hits the account-wide v1
        # alias listing, which returns aliases regardless of whether a device
        # is currently connected — gating them out only meant battery sensors
        # never got their Shelly-app name. Devices already covered by a
        # completed lookup are excluded even when they came back nameless,
        # otherwise a device the user never renamed would re-trigger the
        # lookup on every single poll and burn the shared 1 req/s budget. (#13)
        unresolved = [
            did for did, info in new_devices.items()
            if did not in self.device_names
            and did not in self._names_attempted
            and (info.get("online") or info.get("sleeping"))
        ]
        if unresolved and not self._name_lookup_in_flight:
            self._name_lookup_in_flight = True
            self.hass.async_create_task(self._refresh_device_names(unresolved))

        # Schedule a one-time v2 config fetch for any ONLINE device whose
        # status carries at least one virtual component we haven't resolved
        # yet, so the read-only virtual entities can render real names, units
        # and enum options. Config changes rarely, so once a device is in
        # ``virtual_configs`` it is never re-fetched. (#9)
        needs_config = [
            did for did, info in new_devices.items()
            if did not in self.virtual_configs
            and info.get("online")
            and any(
                isinstance(k, str) and _VIRTUAL_COMPONENT_KEY_RE.match(k)
                for k in info.get("status", {})
            )
        ]
        if needs_config and not self._vcomp_config_in_flight:
            self._vcomp_config_in_flight = True
            self.hass.async_create_task(self._refresh_virtual_configs(needs_config))

        # The poll succeeded, so whatever the previous outcome was, it was
        # not a sustained rate limit.
        self._note_poll_not_rate_limited()
        self._note_auth_ok()
        # ``new_devices`` is the UNFILTERED answer — every id in
        # ``devices_status``, whatever the user selected — which is what the
        # server-move check has to compare against. It runs first, because
        # while its condition holds the per-device card stays out of the
        # way: one cause, one card.
        account_moved = self._evaluate_account_moved(set(new_devices))
        self._evaluate_missing_devices(
            set(new_devices), suppress=account_moved
        )
        # Reads ``self.devices``, so it must stay below the assignment above.
        self._evaluate_relay_faults(now)
        self._evaluate_device_health(now)

        return new_devices

    def _merge_device_id_store(self, devices_status: dict[str, Any]) -> None:
        """Feed the device-id inventory; it must never cost a poll."""
        store = getattr(self, "device_id_store", None)
        if store is None:
            return
        try:
            added = store.merge_poll(devices_status)
        except Exception:  # noqa: BLE001 — bookkeeping, not the poll's job
            _LOGGER.exception("Device-id inventory: merge failed; poll unaffected")
            return
        if added:
            _LOGGER.debug("Device-id inventory: %d new id(s) stored", added)

    # ── Repair-issue evaluation ───────────────────────────────────────

    def _auth_failure_outcome(
        self, err: ShellyCloudAuthError, now: float
    ) -> ConfigEntryAuthFailed | UpdateFailed:
        """Decide what one authentication refusal means, and record it.

        Returns the exception the poll should raise rather than raising it,
        so the rule can be read and tested without a coordinator loop around
        it. ``ConfigEntryAuthFailed`` stops the integration and demands a new
        key from the user; ``UpdateFailed`` is an ordinary failed poll that
        the next one can undo. (#50)
        """
        confirmed = getattr(err, "confirmed", True)
        if confirmed:
            self._ambiguous_auth_streak = 0
            self._ambiguous_auth_since = None
        else:
            if self._ambiguous_auth_since is None:
                self._ambiguous_auth_since = now
            self._ambiguous_auth_streak += 1

        self.last_auth_failure = {
            "status": getattr(err, "status", None),
            "confirmed": confirmed,
            "detail": getattr(err, "detail", None),
            "consecutive": 0 if confirmed else self._ambiguous_auth_streak,
        }

        if confirmed:
            _LOGGER.warning("Shelly Cloud named the Authorization cloud key as invalid")
            return ConfigEntryAuthFailed(str(err))

        sustained = (
            self._ambiguous_auth_streak >= AMBIGUOUS_AUTH_MIN_STREAK
            and (now - self._ambiguous_auth_since) >= AMBIGUOUS_AUTH_MIN_SECONDS
        )
        if not sustained:
            _LOGGER.debug(
                "Shelly Cloud refused the poll without naming a reason "
                "(%s), attempt %d — treating it as a failed poll",
                getattr(err, "status", "?"),
                self._ambiguous_auth_streak,
            )
            return UpdateFailed(f"Shelly Cloud poll failed: {err}")

        _LOGGER.warning(
            "Shelly Cloud has refused every poll for %.0f s over %d attempts "
            "without naming a reason; asking for the credentials to be checked",
            now - self._ambiguous_auth_since,
            self._ambiguous_auth_streak,
        )
        return ConfigEntryAuthFailed(str(err))

    def _note_auth_ok(self) -> None:
        """A poll got through: whatever the refusals were, they are over."""
        self._ambiguous_auth_streak = 0
        self._ambiguous_auth_since = None

    def _note_rate_limited(self) -> None:
        """Extend the consecutive rate-limit streak and re-evaluate."""
        now = time.monotonic()
        if self._rate_limit_since is None:
            self._rate_limit_since = now
        self._rate_limit_streak += 1
        active = rate_limit_verdict(
            self._rate_limit_streak, self._rate_limit_since, now
        )
        # Log on the transition into "reportable", never on the streak count
        # alone: at the 5 s default interval a streak of 5 is only ~30 s, so
        # logging there would warn that the limit "has persisted" a full 90 s
        # before the integration is willing to say so in the UI, and would
        # re-warn every time a flapping limit re-crossed the count.
        if active and not self._rate_limit_reported:
            _LOGGER.warning(
                "Shelly Cloud rate limit (HTTP 401 max_req) has persisted "
                "for %d consecutive polls over %.0f s; the credentials are "
                "still valid",
                self._rate_limit_streak,
                now - self._rate_limit_since,
            )
        self._rate_limit_reported = active
        async_manage_rate_limit_issue(self.hass, self._entry, active=active)

    def _note_poll_not_rate_limited(self) -> None:
        """Reset the rate-limit streak and clear the issue if raised.

        Clearing on ANY non-rate-limit outcome (success, auth failure,
        transport failure) is deliberate: the issue asserts a *pure
        sustained rate limit*, and a different failure type falsifies that
        claim.
        """
        self._rate_limit_streak = 0
        self._rate_limit_since = None
        if self._rate_limit_reported:
            _LOGGER.info("Shelly Cloud rate limit has cleared")
            self._rate_limit_reported = False
        async_manage_rate_limit_issue(self.hass, self._entry, active=False)

    def _explicit_enabled_ids(self) -> set[str]:
        """Return only the ids the user EXPLICITLY selected in options.

        Deliberately not ``enabled_ids``: that property falls back to
        ``set(self.devices.keys())`` in two branches (create_all_initially,
        and the greenfield no-selection path), which would make the
        difference against the seen set vacuous and silently disable this
        check.
        """
        raw = self._options.get(CONF_ENABLED_DEVICES)
        if isinstance(raw, list):
            return {d for d in raw if isinstance(d, str)}
        return set()

    def _evaluate_missing_devices(
        self, seen: set[str], *, suppress: bool = False
    ) -> None:
        """Track enabled device ids the cloud never reports back.

        Only reachable on a successful poll — the failure branches raise
        before this runs — so the streak counts successful polls.

        ``suppress`` is set while the server-move condition holds (#71).
        The bookkeeping still runs, but the card is neither raised nor
        touched: the account-wide card explains these ids already, and
        deleting a raised per-device card would discard the user's Ignore.
        """
        enabled = self._explicit_enabled_ids()
        missing = compute_missing_devices(
            enabled, seen, self.create_all_initially
        )
        now = time.monotonic()

        # A device that reported again drops its history entirely, so a
        # device that vanishes later serves a fresh 24 h.
        for did in list(self._missing_since):
            if did not in missing:
                self._missing_since.pop(did, None)
                self._missing_streak.pop(did, None)
        for did in missing:
            self._missing_streak[did] = self._missing_streak.get(did, 0) + 1
            self._missing_since.setdefault(did, now)

        # Only devices that have individually served both gates are named on
        # the card. A newly-vanished device therefore joins an existing card
        # 24 h later without disturbing the ids already on it.
        reportable = {
            did
            for did in missing
            if missing_devices_verdict(
                self._missing_streak.get(did, 0),
                self._missing_since.get(did),
                now,
                {did},
                enabled,
            )
        }
        # The mass-absence guard is judged on the REPORTABLE set, not on the
        # whole missing set. Judging it on ``missing`` would let a transient
        # fleet-wide outage RETRACT a card that individual ids had already
        # earned over 24 h — deleting the issue, which discards the user's
        # "Ignore", and re-creating it un-ignored once the outage passes.
        # That is precisely the delete-then-create loop this design exists to
        # avoid, arriving through a side door.
        #
        # Judging it on ``reportable`` loses nothing: a genuine account-side
        # wipe-out makes every id vanish at the same moment, so they all
        # clear their individual 24 h gates together and land in
        # ``reportable`` together, where the guard still catches them.
        active = bool(reportable) and not is_mass_absence(reportable, enabled)
        if suppress:
            return

        # Replacing an already-raised issue with new placeholders is an
        # in-place upsert; it preserves the user's "Ignore". Never delete
        # and re-create here.
        async_manage_missing_devices_issue(
            self.hass,
            self._entry,
            active=active,
            missing=reportable,
            names=self._display_names(reportable),
        )

    def _device_selection(self) -> set[str] | None:
        """Return the explicit device selection, ``None`` if there is none.

        Unlike ``_explicit_enabled_ids`` this keeps "no selection list" apart
        from "an empty selection": the first means every device is wanted,
        the second that none is.
        """
        raw = self._options.get(CONF_ENABLED_DEVICES)
        if isinstance(raw, list):
            return {d for d in raw if isinstance(d, str)}
        return None

    @property
    def account_moved_counts(self) -> tuple[int, int] | None:
        """``(missing, known)`` of the last poll while the condition holds.

        ``None`` when it does not hold, matured or not. Read by the
        token-server check (repair_issues): when a token stops naming another
        server, the card must neither be deleted while the count would raise
        it again (un-ignored) nor keep a stale server text — it gets the
        count text at once.
        """
        return getattr(self, "_moved_counts", None)

    @property
    def account_device_counts(self) -> tuple[int, int] | None:
        """``(reported, known)`` of this entry's devices at the last poll.

        ``known`` is what the server-move check expects (see
        ``account_known_ids``), ``reported`` how many of those the configured
        server answered with. ``None`` before the first successful poll.
        """
        return getattr(self, "_account_counts", None)

    @property
    def account_known_device_ids(self) -> frozenset[str]:
        """The device ids the server-move check expected at the last poll."""
        return getattr(self, "_account_known", frozenset())

    @property
    def token_reported_server(self) -> str | None:
        """The host the latest cloud-control token named, if not ours."""
        return getattr(self, "_token_reported_server", None)

    @callback
    def async_set_token_reported_server(self, host: str | None) -> None:
        """Record the latest token verdict and refresh the entities on change."""
        if host == self.token_reported_server:
            return
        self._token_reported_server = host
        self.async_update_listeners()

    @property
    def server_move_suspected(self) -> bool:
        """True while either server-move signal holds.

        The device-count verdict (matured, the same one that raises the
        card) or a token naming another server. Independent of the repair
        card, so ignoring the card does not silence it.
        """
        return bool(getattr(self, "_moved_reported", False)) or (
            self.token_reported_server is not None
        )

    def _registered_shelly_ids(self) -> set[str]:
        """Shelly ids of the enabled HA devices this entry owns.

        Read from the device registry on every successful poll: the registry
        is the one record of the fleet that the cloud cannot rewrite, and it
        survives a restart — after which the poll alone would take the stale
        remnant for the whole account.
        """
        return entry_shelly_ids(dr.async_get(self.hass), self._entry.entry_id)

    def _evaluate_account_moved(self, seen: set[str]) -> bool:
        """Notice when the cloud stops reporting most of this entry's devices.

        Shelly can move an account to another cloud server; the old one can
        then keep answering the poll with the same key, but with a stale
        remnant of the fleet. Nothing fails, so nothing else would say a
        word (#71). There is no documented way to ask which server an
        account lives on, so the symptom is detected instead: the devices
        Home Assistant has registered for this entry, measured against what
        the poll returns.

        Only reachable on a successful poll — every failure branch of
        ``_async_update_data`` raises before this runs — so the streak counts
        successful polls and a failed one neither extends nor ends it.

        Returns whether the absence condition holds on this poll, matured
        or not, so the per-device card can stand aside for it.
        """
        known = account_known_ids(
            self._registered_shelly_ids(),
            self._device_selection(),
            self.create_all_initially,
        )
        missing = known - seen
        now = time.monotonic()
        self._account_known = frozenset(known)
        self._account_counts = (len(known) - len(missing), len(known))

        condition = is_account_moved_absence(missing, known)
        self._moved_counts = (len(missing), len(known)) if condition else None
        if condition:
            if self._moved_since is None:
                self._moved_since = now
            self._moved_streak += 1
        else:
            self._moved_streak = 0
            self._moved_since = None

        active = account_moved_verdict(
            self._moved_streak, self._moved_since, now, missing, known
        )
        # Only the card and the log line name the server, and only when
        # there is something to say.
        server_uri = self._entry.data.get(CONF_SERVER_URI, "") if active else ""
        if active and not self._moved_reported:
            _LOGGER.warning(
                "Shelly Cloud (%s) has not reported %d of the %d devices "
                "registered for this entry for %.0f s although the poll "
                "succeeds; the account may have been moved to another "
                "cloud server",
                server_uri,
                len(missing),
                len(known),
                now - (self._moved_since or now),
            )
        elif not active and self._moved_reported:
            _LOGGER.info("Shelly Cloud reports this entry's devices again")
        self._moved_reported = active

        # Three outcomes, not two. Deleting is reserved for a poll on which
        # the condition is FALSE — the devices are back. A poll on which it
        # holds but has not served its hour yet must leave an existing card
        # alone: after every reload or restart the streak starts at zero, and
        # deleting there would discard the Ignore the issue registry keeps on
        # the issue itself, only to raise the card un-ignored an hour later.
        if active or not condition:
            async_manage_account_moved_issue(
                self.hass,
                self._entry,
                active=active,
                missing_count=len(missing),
                known_count=len(known),
                server_uri=server_uri,
            )
        return condition

    def _display_names(self, ids: set[str]) -> dict[str, str]:
        """Best-effort human labels for ``ids``, for the repair card.

        ``device_names`` only ever holds CLOUD ALIASES, and the cloud omits
        an alias for any device the user never renamed in the Shelly app —
        exactly the device most likely to be unrecognisable as a bare hex
        id. Fall back to whatever the HA device registry still knows, since
        the DeviceEntry outlives the device's disappearance from the poll.
        """
        labels: dict[str, str] = {}
        if not ids:
            # Nothing to label — the common case on every healthy poll. Skip
            # the registry lookup entirely rather than building a handle to
            # iterate zero ids.
            return labels
        dev_reg = dr.async_get(self.hass)
        for did in ids:
            if name := self.device_names.get(did):
                labels[did] = name
                continue
            device_entry = async_get_own_device(dev_reg, did, self._entry.entry_id)
            if device_entry is None:
                continue
            raw = device_entry.name_by_user or device_entry.name or ""
            # Registry rows are stored as "<label> (<device_id>)"; strip the
            # id so format_device_list does not print it twice.
            suffix = f" ({did})"
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)]
            if raw:
                labels[did] = raw
        return labels

    async def _refresh_device_names(self, ids: list[str]) -> None:
        """Fetch the Shelly-App aliases for ``ids`` and cache them.

        Runs as a background task after ``_async_update_data`` completes so
        it does not delay the coordinator's next tick. Waits
        ``_V2_NAME_LOOKUP_GAP_S`` to stay under the shared 1 req/s rate
        limit, then covers every missing id with a single request to the
        account-wide v1 alias listing. Failures are logged at debug level —
        a missing name is not worth bubbling up as an UpdateFailed.

        Every requested id is recorded in ``_names_attempted`` once the call
        comes back, including the ones the account has no alias for, so a
        never-renamed device is not looked up again on the next poll. A failed
        call records nothing and is therefore retried. (#13)
        """
        try:
            await asyncio.sleep(_V2_NAME_LOOKUP_GAP_S)
            records = await self._api.get_device_records()
        except ShellyCloudAuthError:
            _LOGGER.debug("Device name lookup rejected auth_key — skipping")
            return
        except ShellyCloudError as err:
            _LOGGER.debug("Device name lookup failed: %s", err)
            return
        finally:
            self._name_lookup_in_flight = False

        self._names_attempted.update(ids)

        wanted = set(ids)
        names = {
            did: record["name"].strip()
            for did, record in records.items()
            if did in wanted
            and isinstance(record, dict)
            and isinstance(record.get("name"), str)
            and record["name"].strip()
        }
        # The valve aliases ride in the same response and are resolved for
        # every gateway in this batch, whether or not the gateway itself has
        # an alias — the two are independent. (#48)
        aliases = resolve_blu_trv_aliases(
            {
                did: (self.devices.get(did, {}) or {}).get("status") or {}
                for did in ids
            },
            records,
        )
        if aliases:
            self.blu_trv_names.update(aliases)

        if not names:
            return

        self.device_names.update(names)
        for did, name in names.items():
            entry = self.devices.get(did)
            if entry is not None:
                entry["name"] = name
        _LOGGER.info(
            "Resolved %d device name(s) and %d BLU TRV alias(es) from the cloud "
            "alias list",
            len(names),
            sum(len(valves) for valves in aliases.values()),
        )

        # Push the resolved names into the HA device registry so existing
        # DeviceEntry rows (created at integration setup with a fallback
        # "Shelly <model> (<id>)" label) get renamed on the spot. HA only
        # reads ``DeviceInfo.name`` on the first registration; later changes
        # via ``device_info`` are ignored, so without this explicit update
        # the v2 names would never surface in the UI.
        #
        # ``async_update_device(name=…)`` only writes the technical ``name``
        # field, never ``name_by_user`` — so any user who renamed a device
        # in the HA UI keeps their override intact.
        dev_reg = dr.async_get(self.hass)
        updated_in_registry = 0
        for did, resolved in names.items():
            formatted = f"{resolved} ({did})"
            device_entry = async_get_own_device(
                dev_reg, did, self._entry.entry_id
            )
            if device_entry is None:
                # Entity creation hasn't happened yet (device not enabled
                # in options, or first poll still propagating). Name will
                # be picked up naturally when the entity registers.
                continue
            if device_entry.name == formatted:
                continue
            dev_reg.async_update_device(device_entry.id, name=formatted)
            updated_in_registry += 1
        if updated_in_registry:
            _LOGGER.info(
                "Updated %d device name(s) in HA device registry",
                updated_in_registry,
            )

        # Push updated device_info to platforms without waiting for next poll.
        self.async_update_listeners()

    async def _refresh_virtual_configs(self, ids: list[str]) -> None:
        """Fetch virtual-component config for ``ids`` via the v2 API and cache it.

        Mirrors :meth:`_refresh_device_names`: runs as a background task after
        ``_async_update_data`` completes, then batches every requested id into
        the v2 settings endpoint. The config carries the user-set name, the
        number unit and the enum options that the cloud status omits, so the
        read-only virtual entities can render them.

        Waits ``2 * _V2_NAME_LOOKUP_GAP_S`` before firing — double the
        name-lookup gap — so that on the first poll (when both this task and
        :meth:`_refresh_device_names` are scheduled together) the two v2/v1
        requests do not fire back-to-back and trip the shared 1 req/s budget
        (``401 max_req``). Staggering keeps both under the rate limit instead
        of relying on the request-retry backoff to mask the collision.

        Failures are logged at debug level — a missing config just means the
        entities keep their generic names, not worth an ``UpdateFailed``. Every
        requested id is recorded (with an empty map when it returned no
        virtual-component config) so a device is never re-fetched, exactly like
        cached names. (#9)
        """
        try:
            # Double the gap so this v2 lookup lands after the name lookup
            # rather than alongside it — see the rate-limit note above.
            await asyncio.sleep(2 * _V2_NAME_LOOKUP_GAP_S)
            configs = await self._api.get_device_configs(ids)
        except ShellyCloudAuthError:
            _LOGGER.debug("v2 virtual-component config lookup rejected auth_key — skipping")
            return
        except ShellyCloudError as err:
            _LOGGER.debug("v2 virtual-component config lookup failed: %s", err)
            return
        finally:
            self._vcomp_config_in_flight = False

        # Mark every requested id resolved so it is never re-fetched, seeding
        # an empty map for devices that returned no virtual-component config.
        for did in ids:
            self.virtual_configs.setdefault(did, {})
        if configs:
            self.virtual_configs.update(configs)
        for did in ids:
            entry = self.devices.get(did)
            if entry is not None:
                entry["virtual_config"] = self.virtual_configs.get(did)

        if configs:
            _LOGGER.info(
                "Resolved virtual-component config for %d device(s) via v2 API",
                len(configs),
            )

        # Re-render entities with the real names/units/options straight away.
        self.async_update_listeners()

    # ── Cloud control for owned devices (opt-in) ──────────────────────
    #
    # A second, undocumented channel that exists for exactly what the
    # documented one cannot do: writing a virtual component. It is bolted on
    # beside the poll, never into it — the poll stays the single source of
    # state, and every detector built on it keeps reading the same data it
    # was hardware-confirmed against.

    @property
    def cloud_control(self) -> bool:
        """Whether the user opted this entry into the cloud control channel."""
        return bool(self._options.get(CONF_CLOUD_CONTROL, CLOUD_CONTROL_DEFAULT))

    @property
    def cloud_control_connected(self) -> bool:
        """Whether the relay connection is currently open."""
        ws = self._cloud_ws
        return ws is not None and ws.connected

    def is_cloud_controllable(self, device_id: str) -> bool:
        """Whether this device may be given a cloud control entity.

        Three things have to hold at once, and the missing one is the answer
        to "why has my device no switch": the option is on (there is a
        transport), the relay answered for this device, and the answer was
        that it will route to it. Anything less than a definite ``OWNED`` is
        a no — including "we could not tell".
        """
        return (
            self._cloud_ws is not None
            and self.device_ownership.get(device_id) is DeviceOwnership.OWNED
        )

    @property
    def cloud_control_unclassified(self) -> frozenset[str]:
        """Devices the relay could not classify this session.

        Exposed as its own reading rather than folded into the verdict map,
        because it is the opposite of a verdict: it is the set that gets asked
        again. Diagnostics reports it separately for the same reason.
        """
        return frozenset(self._ownership_unresolved)

    def _writable_keys(self, device_id: str, pattern: re.Pattern) -> list[str]:
        """Component keys of one kind that the poll actually saw on a device.

        The dict check is the gate, not the key: the cloud omits and truncates
        components, and a key whose payload is not an object is a component we
        cannot read a value out of — so building a control for it would offer
        a command with no way to confirm it.
        """
        status = self.devices.get(device_id, {}).get("status") or {}
        return sorted(
            key
            for key, value in status.items()
            if pattern.match(key) and isinstance(value, dict)
        )

    def cloud_control_boolean_keys(self, device_id: str) -> list[str]:
        """Virtual boolean keys on a device that cloud control may write."""
        return self._writable_keys(device_id, VIRTUAL_BOOLEAN_KEY_RE)

    def cloud_control_number_keys(self, device_id: str) -> list[str]:
        """Virtual number keys on a device that cloud control may write."""
        return self._writable_keys(device_id, VIRTUAL_NUMBER_KEY_RE)

    def cloud_control_text_keys(self, device_id: str) -> list[str]:
        """Virtual text keys on a device that cloud control may write."""
        return self._writable_keys(device_id, VIRTUAL_TEXT_KEY_RE)

    def cloud_control_enum_keys(self, device_id: str) -> list[str]:
        """Virtual enum keys on a device that cloud control may write."""
        return self._writable_keys(device_id, VIRTUAL_ENUM_KEY_RE)

    def cloud_control_script_keys(self, device_id: str) -> list[str]:
        """Script keys on a device that cloud control may start and stop."""
        return self._writable_keys(device_id, SCRIPT_KEY_RE)

    def _control_candidates(self) -> list[str]:
        """Enabled devices worth spending an ownership probe on.

        The plan's wording is "once per enabled Gen2+ device"; this narrows
        it to the Gen2+ devices that actually carry a virtual boolean, which
        is the only component this slice can write. A device without one can
        never gain a control entity whatever the relay answers, so probing it
        would buy a diagnostics line for a relay round-trip — and on a
        64-device account that is 60-odd round-trips at every startup.
        Devices bridged over Bluetooth are out for a harder reason: they
        speak no RPC of their own at all.

        The list is derived live on every call, not captured at setup. The
        cloud omits devices from ``all_status`` routinely, so "not in the
        snapshot at setup" is not the same as "not on the account", and a
        device that turns up later must still be classified — which is what
        the re-probe loop uses this for.
        """
        candidates = []
        for device_id, info in self.devices.items():
            if not self.is_enabled(device_id):
                continue
            status = info.get("status") or {}
            if device_gen(status) == "GBLE" or not is_gen2_status(status):
                continue
            # Every component the relay can write, plus BLU TRVs. For all of
            # them the relay target is this device: for a valve that is the
            # gateway, never the valve's own BLE address, which the relay
            # refuses with ``WRONG_ID``. (#48)
            if any(
                BLUTRV_KEY_RE.match(key)
                or any(pattern.match(key) for pattern in _RELAY_WRITABLE_KEY_RES)
                for key in status
            ):
                candidates.append(device_id)
        return sorted(candidates)

    async def async_enable_cloud_control(self, ws: ShellyCloudWebSocket) -> None:
        """Connect the relay and classify the devices that could use it.

        Raises whatever :meth:`ShellyCloudWebSocket.connect` raises. The
        caller decides what a failure costs, and the answer there is: the
        control entities, never the poll.
        """
        await ws.connect()
        self._cloud_ws = ws
        await self._async_probe_ownership(self._control_candidates())
        self._async_schedule_ownership_reprobe()
        verdicts = list(self.device_ownership.values())
        _LOGGER.info(
            "Cloud control connected to %s: %d device(s) owned, %d not routable, "
            "%d unclassified",
            ws.host,
            verdicts.count(DeviceOwnership.OWNED),
            verdicts.count(DeviceOwnership.NOT_ROUTABLE),
            len(self._ownership_unresolved),
        )

    async def async_disable_cloud_control(self) -> None:
        """Close the relay and drop the session's verdicts.

        The verdicts go because they are exactly that — a statement about one
        session with one account. Carrying them across a reload would let a
        device keep a control entity built on an answer nobody asked for any
        more.
        """
        task, self._ownership_task = self._ownership_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        ws, self._cloud_ws = self._cloud_ws, None
        if ws is not None:
            await ws.disconnect()
        self.device_ownership.clear()
        self._ownership_unresolved.clear()

    async def _async_probe_ownership(self, device_ids: list[str]) -> set[str]:
        """Ask the relay about each id; record only the definite answers.

        Returns the ids that became owned in this pass, so a caller that ran
        after startup can tell the platforms there is something new to build.

        Ids with a standing verdict are skipped: the relay was asked once and
        answered definitely, and asking again every quarter of an hour would
        be traffic for an answer we hold.
        """
        ws = self._cloud_ws
        if ws is None:
            return set()

        newly_owned: set[str] = set()
        for index, device_id in enumerate(device_ids):
            if device_id in self.device_ownership:
                continue
            try:
                verdict = await ws.async_classify_ownership(device_id)
            except ShellyCloudWsAuthError:
                # The session is dead, which says nothing about any device.
                # The transport has already asked for re-authentication; the
                # rest of the list stays unresolved rather than being judged
                # on a failure that is not theirs.
                self._ownership_unresolved.update(device_ids[index:])
                _LOGGER.warning(
                    "Cloud control: the relay rejected the session while "
                    "classifying devices; %d left unclassified",
                    len(device_ids) - index,
                )
                break

            if verdict is DeviceOwnership.UNKNOWN:
                self._ownership_unresolved.add(device_id)
                continue
            self._ownership_unresolved.discard(device_id)
            self.device_ownership[device_id] = verdict
            if verdict is DeviceOwnership.OWNED:
                newly_owned.add(device_id)
        return newly_owned

    def _async_schedule_ownership_reprobe(self) -> None:
        """Start the classification loop that runs behind the initial pass.

        Registered on the config entry rather than on ``hass``, so Home
        Assistant cancels it when the entry unloads even if the teardown
        below never runs. A background task that outlives its entry is a
        loop asking a relay that belongs to a session nobody holds any more.
        """
        if self._ownership_task is not None:
            return
        self._ownership_task = self._entry.async_create_background_task(
            self.hass,
            self._async_ownership_reprobe_loop(),
            f"{DOMAIN} cloud control ownership re-probe",
        )

    def _unclassified_candidates(self) -> list[str]:
        """Candidates with no standing verdict — the loop's work list.

        Two kinds end up here, and the second is why this reads the live
        device list instead of a set frozen at setup:

        * a device the relay could not classify, and
        * a device that was not a candidate yet when setup ran. The cloud
          drops devices from ``/device/all_status`` on its own (that is the
          measured behaviour the offline detector exists for) and an account
          gains devices, so "the candidates at setup" is not a closed set.
          Without this, such a device would have no verdict, no switch and —
          worse — nothing in diagnostics saying so, until a reload.
        """
        return sorted(
            device_id
            for device_id in self._control_candidates()
            if device_id not in self.device_ownership
        )

    async def _async_ownership_reprobe_loop(self) -> None:
        """Keep asking about devices that have no verdict yet.

        An unclassified device is the one state that must not persist:
        usually the relay was down or busy when it was asked, and the honest
        repair is to ask again once it is back rather than let "we could not
        tell" quietly become "you do not own this".

        A tick with nothing to ask about costs one wake-up and no traffic, so
        the loop stays for the session rather than exiting when the account
        happens to be fully classified — a device that appears afterwards has
        to be picked up too, and the alternative is telling the user to
        restart Home Assistant.
        """
        try:
            while self._cloud_ws is not None:
                await asyncio.sleep(OWNERSHIP_REPROBE_INTERVAL_S)
                # Devices that left the account (or the user's selection) are
                # no longer candidates; ``_unclassified_candidates`` derives
                # from the live list, so they simply stop being asked about.
                self._ownership_unresolved.intersection_update(
                    d for d in self.devices if self.is_enabled(d)
                )
                ws = self._cloud_ws
                if ws is None or not ws.connected:
                    continue
                pending = self._unclassified_candidates()
                if not pending:
                    continue
                newly_owned = await self._async_probe_ownership(pending)
                for device_id in newly_owned:
                    # The same signal a rediscovered device fires. Every
                    # platform already dedupes against its own bookkeeping,
                    # so this builds the switch that could not be built at
                    # setup and touches nothing else.
                    async_dispatcher_send(self.hass, SIGNAL_NEW_DEVICE, device_id)
        except asyncio.CancelledError:
            raise
        finally:
            self._ownership_task = None

    def _component_id_for_write(
        self,
        device_id: str,
        component_key: str,
        pattern: re.Pattern,
        kind: str,
    ) -> tuple[ShellyCloudWebSocket, int]:
        """Return the open relay and the component id, or raise saying why.

        The three refusals a user can hit are separated on purpose, because
        each has a different fix: the option is off, the relay will not route
        to this device, or the entity was pointed at the wrong component.
        """
        ws = self._cloud_ws
        if ws is None:
            raise HomeAssistantError(
                "Cloud control is not connected for this Shelly account"
            )
        if not self.is_cloud_controllable(device_id):
            raise HomeAssistantError(
                f"Shelly Cloud will not route commands to device {device_id}"
            )
        match = pattern.match(component_key)
        if match is None:
            raise HomeAssistantError(f"{component_key} is not a {kind}")
        return ws, int(match.group(1))

    async def async_set_virtual_boolean(
        self, device_id: str, component_key: str, value: bool
    ) -> None:
        """Set a virtual boolean on an owned device, over the cloud relay.

        Never optimistic, and never quiet. The first consumer is an
        irrigation controller, where the realistic failure is *the zone did
        not switch*: a swallowed error there breaks a watering schedule and
        looks exactly like success. So every failure raises
        :class:`~homeassistant.exceptions.HomeAssistantError` (the transport's
        own errors already are one) and surfaces in the UI and in automation
        traces, and confirmation is asked of the poll rather than assumed.
        """
        ws, comp_id = self._component_id_for_write(
            device_id, component_key, VIRTUAL_BOOLEAN_KEY_RE,
            "virtual boolean component",
        )
        await ws.send_jrpc_request(
            device_id, "Boolean.Set", {"id": comp_id, "value": bool(value)}
        )
        # Ask for the state instead of asserting it. An optimistic write is
        # precisely what would hide a zone that accepted the command and did
        # not move; the poll is what can tell the difference.
        await self.async_request_refresh()

    async def async_set_virtual_number(
        self, device_id: str, component_key: str, value: float
    ) -> None:
        """Set a virtual number on an owned device, over the cloud relay.

        No range check here. A virtual number's ``min``/``max`` are optional
        and live in a v2 config that may not have arrived, so a check here
        would be a guess; the device checks for real and answers ``-103``
        (measured), which the relay turns into a raised error. The entity
        carries the range for the UI — this path carries the truth.
        """
        ws, comp_id = self._component_id_for_write(
            device_id, component_key, VIRTUAL_NUMBER_KEY_RE,
            "virtual number component",
        )
        await ws.send_jrpc_request(
            device_id, "Number.Set", {"id": comp_id, "value": float(value)}
        )
        await self.async_request_refresh()

    async def async_set_virtual_text(
        self, device_id: str, component_key: str, value: str
    ) -> None:
        """Set a virtual text on an owned device, over the cloud relay."""
        ws, comp_id = self._component_id_for_write(
            device_id, component_key, VIRTUAL_TEXT_KEY_RE,
            "virtual text component",
        )
        await ws.send_jrpc_request(
            device_id, "Text.Set", {"id": comp_id, "value": str(value)}
        )
        await self.async_request_refresh()

    async def async_set_virtual_enum(
        self, device_id: str, component_key: str, value: str
    ) -> None:
        """Set a virtual enum on an owned device, over the cloud relay.

        The option list is not validated here for the same reason the number
        range is not: the cached config can lag the device. An option the
        component does not know comes back as ``Invalid argument 'value': not
        in options!`` — a refusal that reaches the user, rather than a silent
        correction that does not.
        """
        ws, comp_id = self._component_id_for_write(
            device_id, component_key, VIRTUAL_ENUM_KEY_RE,
            "virtual enum component",
        )
        await ws.send_jrpc_request(
            device_id, "Enum.Set", {"id": comp_id, "value": str(value)}
        )
        await self.async_request_refresh()

    async def async_set_script_running(
        self, device_id: str, component_key: str, running: bool
    ) -> None:
        """Start or stop a script on an owned device, over the cloud relay.

        ``Script.Start`` / ``Script.Stop``, deliberately not
        ``Script.SetConfig``. Both work over the relay (measured), but
        ``enable`` is the autostart flag and the cloud status reports
        ``running`` — writing one field and reading another would leave the
        entity unable to confirm itself.
        """
        ws, comp_id = self._component_id_for_write(
            device_id, component_key, SCRIPT_KEY_RE, "script component",
        )
        await ws.send_jrpc_request(
            device_id,
            "Script.Start" if running else "Script.Stop",
            {"id": comp_id},
        )
        await self.async_request_refresh()

    async def async_set_blutrv_target(
        self, device_id: str, component_key: str, target_c: float
    ) -> None:
        """Set a BLU TRV target temperature through its BLU Gateway Gen3.

        Two things about this path are worth stating rather than inferring,
        because both were measured on real hardware and neither is
        documented:

        * The call goes to **the gateway**. A BLU TRV is a BLE device with no
          cloud identity of its own; addressing it directly gets the relay's
          ``WRONG_ID``, the same refusal a device you do not own produces.
        * The valve is named by its component id, and the inner ``id`` is the
          ``trv:0`` component *on the valve* — two different ids in one call.

        Loud on every failure and never optimistic, for the same reason as
        :meth:`async_set_virtual_boolean`: a swallowed error on a heating
        valve looks exactly like a room that simply has not warmed up yet.
        """
        ws = self._cloud_ws
        if ws is None:
            raise HomeAssistantError(
                "Cloud control is not connected for this Shelly account"
            )
        if not self.is_cloud_controllable(device_id):
            raise HomeAssistantError(
                f"Shelly Cloud will not route commands to gateway {device_id}"
            )
        match = BLUTRV_KEY_RE.match(component_key)
        if match is None:
            raise HomeAssistantError(
                f"{component_key} is not a Shelly BLU TRV component"
            )

        target = float(target_c)
        if not BLUTRV_MIN_TEMP_C <= target <= BLUTRV_MAX_TEMP_C:
            raise HomeAssistantError(
                f"A Shelly BLU TRV target must be between {BLUTRV_MIN_TEMP_C} "
                f"and {BLUTRV_MAX_TEMP_C} °C, not {target}"
            )

        await ws.send_jrpc_request(
            device_id,
            "BluTrv.Call",
            {
                "id": int(match.group(1)),
                "method": "TRV.SetTarget",
                "params": {"id": 0, "target_C": target},
            },
        )
        # As above: ask the poll what happened instead of asserting it.
        await self.async_request_refresh()

    async def async_calibrate_blutrv(
        self, device_id: str, component_key: str
    ) -> None:
        """Start a BLU TRV's stepper-motor calibration through its gateway.

        Same addressing as :meth:`async_set_blutrv_target`: ``BluTrv.Call``
        to the gateway, naming the valve by component id, wrapping the
        valve's own ``TRV.Calibrate`` on its ``trv:0``.

        Shelly documents that the call returns nothing useful — success or
        failure shows up later in the valve's status, as the
        ``not_calibrated`` error when it did not succeed — and that the run
        takes up to ten seconds, while the gateway notes a forwarded call may
        take up to a minute to answer. Hence the longer timeout, and hence
        nothing here claims the calibration worked: the problem sensor reads
        the outcome from the poll. (#58)
        """
        ws = self._cloud_ws
        if ws is None:
            raise HomeAssistantError(
                "Cloud control is not connected for this Shelly account"
            )
        if not self.is_cloud_controllable(device_id):
            raise HomeAssistantError(
                f"Shelly Cloud will not route commands to gateway {device_id}"
            )
        match = BLUTRV_KEY_RE.match(component_key)
        if match is None:
            raise HomeAssistantError(
                f"{component_key} is not a Shelly BLU TRV component"
            )

        try:
            await ws.send_jrpc_request(
                device_id,
                "BluTrv.Call",
                {
                    "id": int(match.group(1)),
                    "method": "TRV.Calibrate",
                    "params": {"id": 0},
                },
                timeout=BLUTRV_CALL_TIMEOUT_S,
            )
        except ShellyCloudWsCommandError as err:
            # Measured 2026-10-26 on a real valve: the gateway answered
            # JRPC_ERROR "Error: Timeout" after 17 s, and the valve reported
            # itself calibrated about a minute later. The gateway gives up
            # waiting on the radio link while the motor is still running, so
            # this one answer means "started, outcome unknown" — exactly what
            # the documented success says too. Every other refusal stays loud.
            if not _is_gateway_radio_timeout(err):
                raise
            _LOGGER.warning(
                "BLU TRV calibration for %s on %s was started, but the gateway "
                "stopped waiting for the valve's answer; the outcome follows "
                "in the valve's calibration status",
                component_key,
                device_id,
            )
        await self.async_request_refresh()

    # ── Command dispatch (compat shim for platform files) ─────────────

    async def send_command(
        self,
        device_id: str,
        cmd: str,
        channel: int = 0,
        action: Any = "toggle",
    ) -> dict[str, Any]:
        """Send a device command and return a response the platforms expect.

        This is a compatibility shim over :class:`ShellyCloudControl`. The
        pre-pivot platform code called ``send_command(cmd="relay", …)`` and
        expected a dict shaped like ``{"data": {"isok": bool}}``. We keep
        that contract so platform files do not all need to be rewritten
        during M1.

        Every failure raises, as :meth:`async_set_light` does: a failure that
        only reached the log looked exactly like a device that ignored the
        command. The platforms write their optimistic state only after this
        returns, so a raised command leaves the polled state in place.

        Every command goes through Shelly's v2 control API (``set/switch``,
        ``set/light``, ``set/cover``) for every device generation: the
        deprecated v1 control endpoints refuse the auth_key (measured
        2026-12-18, #79). v2 has no toggle, so a ``"toggle"`` is resolved
        here from the last polled state (:meth:`_resolve_turn`); no platform
        sends one today.

        Args:
            device_id: Shelly Cloud device id.
            cmd: One of ``"relay"``, ``"light"``, ``"roller"``.
            channel: Channel index on the device.
            action: For ``"relay"``: ``"on"`` / ``"off"`` / ``"toggle"``.
                For ``"light"``: either the same strings or a dict with
                keys like ``{"on": bool, "brightness": int}``.
                For ``"roller"``: ``"open"`` / ``"close"`` / ``"stop"`` or
                an int position 0..100.

        Returns:
            ``{"data": {…}}`` once Shelly accepted the command.

        Raises:
            HomeAssistantError: The command failed. On authentication
                grounds see :meth:`_command_auth_error`, which also starts
                the reauth flow when the refusal names the key; otherwise
                see :meth:`_command_failure_error`. An unknown ``cmd`` or an
                action the command cannot take raises too, before anything
                is sent.
        """
        # Built inside the handlers, raised outside them: raising in an
        # ``except`` block keeps the original error as ``__context__`` even
        # with ``from None``, and its text is remote input that may carry the
        # key. Home Assistant prints the whole chain with a traceback.
        failure: HomeAssistantError | None = None
        try:
            if cmd == "relay":
                turn = self._normalise_turn(action)
                if turn is None:
                    raise HomeAssistantError(
                        f"Invalid relay action {action!r} for {device_id}"
                    )
                data = await self._api.switch_set(
                    device_id,
                    on=self._resolve_turn(device_id, cmd, channel, turn),
                    channel=channel,
                )

            elif cmd == "light":
                turn, kwargs = self._light_kwargs(action)
                if turn is not None:
                    kwargs["on"] = self._resolve_turn(device_id, cmd, channel, turn)
                data = await self._api.light_set(
                    device_id, channel=channel, **kwargs
                )

            elif cmd == "roller":
                if isinstance(action, bool) or not isinstance(action, (int, str)):
                    raise HomeAssistantError(
                        f"Invalid roller action {action!r} for {device_id}"
                    )
                data = await self._api.cover_set(
                    device_id, position=action, channel=channel
                )

            else:
                raise HomeAssistantError(
                    f"Unknown command {cmd!r} for {device_id}"
                )

        except ValueError as err:
            # The client's own argument checks (``Invalid relay turn value``,
            # ``go_to_pos must be 0..100``, …): local text built from the
            # arguments, never from a response or the key. A body that is not
            # JSON does not land here — the client raises ShellyCloudError
            # for it.
            _LOGGER.warning(
                "Command %s for %s not sent: %s", cmd, device_id, err
            )
            failure = HomeAssistantError(
                f"Invalid {cmd} command for {device_id}: {err}"
            )
        except ShellyCloudAuthError as err:
            # Raised from a service call, ConfigEntryAuthFailed would only be
            # an error message: Home Assistant starts the reauth flow for it
            # only during setup or a coordinator update. The helper starts
            # it itself, and only when Shelly named the key. (#50)
            failure = self._command_auth_error(err, cmd, device_id)
        except ShellyCloudError as err:
            failure = self._command_failure_error(err, cmd, device_id)

        if failure is not None:
            raise failure from None

        # Schedule a *delayed* status refresh. An immediate poll races the
        # optimistic entity state — the cloud may not have propagated the new
        # state yet, so the poll would overwrite it and flicker the UI — and
        # it fires a request right after the command, straining the 1 req/s
        # budget (which Shelly enforces with a 401 rate-limit reply). Waiting
        # a beat lets the cloud reflect the change first. (#6)
        async def _delayed_refresh(_now: Any) -> None:
            await self.async_request_refresh()

        async_call_later(
            self.hass, POST_COMMAND_REFRESH_DELAY, _delayed_refresh
        )
        return {"data": data}

    async def async_set_light(
        self, device_id: str, channel: int, command: dict[str, Any]
    ) -> None:
        """Send a v2 ``set/light`` command to a Gen2+ colour light. (#66)

        Every failure here raises :class:`HomeAssistantError`, as in
        :meth:`send_command`, but unlike there the message includes Shelly's
        answer as the client reports it (masked by ``_refusal_detail``).
        This path has not
        been seen to work on a real Gen3 bulb yet; a refusal that only went
        to the log would look exactly like a bulb that ignored the command,
        and the user who has to confirm it needs to see Shelly's answer.

        Returning normally means Shelly answered 2xx; the entity then shows
        the expected state optimistically, and the delayed refresh below asks
        the poll what the bulb actually did.
        """
        try:
            await self._api.light_set(device_id, channel=channel, **command)
        except ValueError as err:
            # Only light_set's own range checks: a 2xx body that is not JSON
            # is success on this endpoint and never arrives here.
            raise HomeAssistantError(f"Invalid light command: {err}") from err
        except ShellyCloudAuthError as err:
            raise self._command_auth_error(err, "light", device_id) from None
        except ShellyCloudError as err:
            raise HomeAssistantError(
                f"Shelly Cloud did not accept the light command for "
                f"{device_id}: {err}"
            ) from err

        async def _delayed_refresh(_now: Any) -> None:
            await self.async_request_refresh()

        async_call_later(self.hass, POST_COMMAND_REFRESH_DELAY, _delayed_refresh)

    def _command_auth_error(
        self, err: ShellyCloudAuthError, command: str, device_id: str
    ) -> HomeAssistantError:
        """Turn a refused HTTP command into the error the user should see.

        One rule for every HTTP command path, the same one the poll follows
        (#50): only a refusal that names the key is proof that the key is
        dead, and only proof asks the user for a new one. An unexplained
        401/403 stays an ordinary failed command.

        ``ConfigEntryAuthFailed`` is deliberately not used. Raised from an
        entity service call it is just an error message — Home Assistant
        opens the reauth flow for it only during setup or a coordinator
        update — so the flow is started here, explicitly. Home Assistant
        starts no second reauth flow while one is open for the entry, so
        repeated refusals ask once.

        The message is built from the command, the device and the status
        only, never from ``err``: the refusal's text is remote input, and
        nothing on this path may carry the key into a log or the UI.
        """
        if err.confirmed:
            _LOGGER.warning(
                "Shelly Cloud named the Authorization cloud key as invalid "
                "while sending %s to %s; asking for a new key",
                command,
                device_id,
            )
            self._entry.async_start_reauth(self.hass)
            return HomeAssistantError(
                f"Shelly Cloud rejected the Authorization cloud key while "
                f"sending the {command} command to {device_id}; enter a new "
                f"key when Home Assistant asks for it"
            )
        status = err.status if isinstance(err.status, int) else "?"
        _LOGGER.warning(
            "Shelly Cloud refused %s for %s (HTTP %s) without naming a reason",
            command,
            device_id,
            status,
        )
        return HomeAssistantError(
            f"Shelly Cloud refused the {command} command for {device_id} "
            f"(HTTP {status}) without naming a reason"
        )

    @staticmethod
    def _command_failure_error(
        err: ShellyCloudError, command: str, device_id: str
    ) -> HomeAssistantError:
        """Turn a failed HTTP command (not an auth refusal) into a UI error.

        The UI message is built, like :meth:`_command_auth_error`, from the
        command, the device and the kind of failure only — never from
        ``str(err)``, whose wording is the client's to change. The log line
        adds what a bug report needs: the HTTP status when known and
        ``err.detail``, the client's capped, key-masked excerpt of Shelly's
        answer (``_refusal_detail``). It is a warning, not an error: Home
        Assistant reports the raised error itself as well.
        """
        code = getattr(err, "code", None)
        if isinstance(err, ShellyCloudRateLimitError):
            reason = (
                "Shelly Cloud's rate limit (1 request per second) was "
                "reached; try again in a few seconds"
            )
        elif isinstance(code, str) and code:
            # A v2 refusal names its reason; the client only lets a
            # code-shaped value through, so it can be shown as it is. (#79)
            reason = _V2_ERROR_REASONS.get(code, f"Shelly Cloud answered {code}")
        elif isinstance(err, ShellyCloudTransportError):
            reason = "Shelly Cloud could not be reached or answered with an error"
        else:
            reason = "Shelly Cloud reported an error"
        status = getattr(err, "status", None)
        _LOGGER.warning(
            "Command %s for %s failed (%s, HTTP %s): %s",
            command,
            device_id,
            type(err).__name__,
            status if isinstance(status, int) else "?",
            getattr(err, "detail", None) or "no answer text",
        )
        return HomeAssistantError(
            f"The {command} command for {device_id} failed: {reason}"
        )

    @staticmethod
    def _normalise_turn(action: Any) -> str | None:
        """Coerce various platform-supplied action shapes to a turn string."""
        if isinstance(action, str) and action in ("on", "off", "toggle"):
            return action
        if action is True:
            return "on"
        if action is False:
            return "off"
        return None

    def _current_output(self, device_id: str, cmd: str, channel: int) -> bool | None:
        """The last polled on/off state of a relay or light channel, if known.

        Gen2+: ``switch:<ch>.output`` / ``light:<ch>.output``; Gen1:
        ``relays[ch].ison`` / ``lights[ch].ison``. Anything that is not a
        real bool counts as unknown.
        """
        status = (self.devices.get(device_id) or {}).get("status") or {}
        if not isinstance(status, dict):
            return None
        gen2_key, gen1_key = (
            ("switch", "relays") if cmd == "relay" else ("light", "lights")
        )
        component = status.get(f"{gen2_key}:{channel}")
        if isinstance(component, dict):
            value = component.get("output")
            return value if isinstance(value, bool) else None
        channels = status.get(gen1_key)
        if isinstance(channels, list) and 0 <= channel < len(channels):
            entry = channels[channel]
            if isinstance(entry, dict):
                value = entry.get("ison")
                return value if isinstance(value, bool) else None
        return None

    def _resolve_turn(
        self, device_id: str, cmd: str, channel: int, turn: str
    ) -> bool:
        """``"on"``/``"off"`` as a bool; ``"toggle"`` from the polled state.

        Shelly's v2 ``set/switch`` / ``set/light`` take ``on: bool`` and have
        no toggle. A toggle is therefore resolved against the last poll; when
        that state is unknown it is refused rather than guessed. (#79)
        """
        if turn == "on":
            return True
        if turn == "off":
            return False
        current = self._current_output(device_id, cmd, channel)
        if current is None:
            raise HomeAssistantError(
                f"Cannot toggle {cmd} channel {channel} of {device_id}: its "
                f"current state is unknown"
            )
        return not current

    @classmethod
    def _light_kwargs(cls, action: Any) -> tuple[str | None, dict[str, Any]]:
        """Translate a platform-supplied light action for ``light_set``.

        Returns the turn (``"on"`` / ``"off"`` / ``"toggle"`` or ``None``)
        and the other ``set/light`` parameters. The fields keep their v1
        names and ranges where v2 has the same field — ``brightness`` and
        ``gain`` 0..100, ``red`` / ``green`` / ``blue`` / ``white`` 0..255.
        v1 ``temp`` becomes v2 ``temperature``, clamped to the documented
        2700..7000 K (every Gen1 white range — Bulb 3000..6500, Duo
        2700..6500 — lies inside it, so a valid Gen1 value passes as is). No
        ``mode`` is sent: a light keeps the mode it is in. (#79)
        """
        if isinstance(action, str):
            return cls._normalise_turn(action), {}
        if not isinstance(action, dict):
            return None, {}
        turn: str | None = None
        if "on" in action:
            turn = "on" if action["on"] else "off"
        elif "turn" in action:
            turn = cls._normalise_turn(action["turn"])
        kw: dict[str, Any] = {}
        for key in ("brightness", "gain", "white", "red", "green", "blue"):
            if key in action and action[key] is not None:
                kw[key] = action[key]
        temp = action.get("temperature", action.get("temp"))
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            kw["temperature"] = min(
                _V2_LIGHT_MAX_KELVIN, max(_V2_LIGHT_MIN_KELVIN, int(temp))
            )
        return turn, kw
