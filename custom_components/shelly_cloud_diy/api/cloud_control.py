"""Shelly Cloud Control API HTTP client.

Thin async wrapper around the documented Cloud Control API endpoints:

- ``POST /device/all_status``      — snapshot of every device on the account
- ``POST /device/status``          — snapshot of a single device
- ``POST /interface/device/list``  — device names / account inventory
- ``POST /v2/devices/api/get``     — v2 JSON endpoint for device metadata
  (settings, names); auth_key goes in the JSON body, NOT as Bearer header.
- ``POST /v2/devices/api/set/switch`` — relays and plugs, every generation
- ``POST /v2/devices/api/set/cover``  — rollers and covers, every generation
- ``POST /v2/devices/api/set/light``  — lights, every generation

Every device command goes through the three v2 ``set/*`` endpoints. Shelly
marks the v1 "Communication" API (``/device/relay/control``,
``/device/light/control``, ``/device/relay/roller/control``) as deprecated,
and (measured 2026-12-18) its control endpoints refuse the auth_key with
HTTP 401 ``invalid_header`` / ``invalid_token`` (#79). The v1 *read*
endpoints above still answer and are kept as they are.

The v1 calls authenticate via the form parameter ``auth_key`` (obtained from
the Shelly Smart Control app under *Settings → Access and permissions*). The
v2 metadata call takes the same ``auth_key`` as a JSON body field, the v2
commands as a query parameter, where Shelly's v2 docs put it. The
per-account server URI is passed into the client at construction time (also
shown on the same screen in the app).

Shelly documents a rate limit of **1 request per second per account**; callers
are responsible for respecting that budget. v1 and v2 share that budget. See
``docs/ROADMAP.md`` for the integration's overall rate-limit strategy.

Credential handling — canonical statement
-----------------------------------------
**This module is the only place in the integration that touches the user's
auth_key.** That is a deliberate property, not an accident: it makes the claim
"here is everywhere your credential goes" checkable with a single ``grep``
rather than a matter of trust. ``docs/AUTH_KEY.md`` is written for users and
points here; if you change anything in this section, change that file too.

Rules this module keeps, each one user-visible:

1. **One destination.** Every request goes to ``self._base_url``, built once in
   ``_normalise_base_url`` from the server URI the user entered at setup. There
   is no hard-coded fallback host and no second destination for the key.
2. **No implicit attachment.** The helpers (``_post`` / ``_post_json``) do not
   silently add credentials for their callers. ``_post`` attaches the key
   because every v1 endpoint requires it; ``_post_json`` attaches nothing, so
   each v2 caller passes it explicitly and stays visible to ``grep``. Keep it
   that way — an auto-attaching helper would make the audit trail incomplete.
3. **Never logged.** No log record may carry the key or any structure holding
   it. Log *that* a key was rejected, never the value; log URLs only where the
   key is not in the query string.
4. **Never in diagnostics.** ``diagnostics.py`` deliberately does not read
   ``entry.data``. Diagnostics downloads get attached to public bug reports.

Every site that transmits the key is marked ``# CREDENTIAL:`` below, so the
five transmissions can be enumerated by reading, not by inference.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus

import aiohttp

if TYPE_CHECKING:
    from aiohttp import ClientSession


@dataclass(frozen=True)
class AccountInventory:
    """The alias-independent device inventory of one Shelly account.

    ``ids`` are the RAW keys of ``data.devices`` (unfolded — transport-faithful,
    so a caller can fold them itself). Unlike :meth:`ShellyCloudControl.get_device_names`,
    which omits devices that were never renamed in the app, this carries EVERY
    device id the account lists — the only trustworthy basis for deciding that a
    device is no longer in the account.
    """

    ids: frozenset[str]
    raw_count: int
    isok: bool
    well_formed: bool

_LOGGER = logging.getLogger(__name__)

# Conservative default; callers typically override per-request.
_DEFAULT_TIMEOUT_S = 10

# Backoff before retrying a rate-limited request. Shelly's 1 req/s limiter
# keeps the window open while rejected requests keep arriving; ~1.5 s reliably
# clears a single trip in testing (1.2 s was borderline). (#6)
_RATE_LIMIT_BACKOFF_S = 1.5

# How much of a refusal body is kept for diagnostics. Enough for Shelly's
# ``errors`` object, far short of a page of HTML from a proxy. (#50)
_MAX_REFUSAL_DETAIL_LEN = 256

# Virtual-component status/config keys look like ``number:200`` / ``boolean:201``.
# Only these are kept from the v2 ``settings`` block; switch/sys/etc. are
# dropped so the cached config stays small. (#9)
#
# ``script:<id>`` is kept as of #48, and it is free: the whole ``settings``
# object is fetched either way, and this filter decides only what is cached.
# What it buys is the script's own name (measured: the v2 settings entry is
# ``{"id": 1, "name": "…", "enable": false}``) instead of "Script 1".
#
# ``presencezone:<id>`` is kept as of #74 for the zone's ``name`` (a
# documented PresenceZone config field; not yet measured in a v2 ``settings``
# response — a zone without it keeps its generic name).
_VIRTUAL_COMPONENT_KEY_RE = re.compile(
    r"^(number|enum|text|boolean|script|presencezone):\d+$"
)

# Irrigation controllers (FRANKEVER FK-06X and friends) expose their zones as
# virtual booleans, but the zone name the user typed lives in the device's
# ``service:<n>`` block rather than in the component's own ``name`` field —
# the same quirk the native HA Shelly integration works around. Keep that
# block so the zone entities can resolve a real name; it rides along in the
# ``settings`` object we already request, so it costs no extra call. (#20)
_SERVICE_KEY_RE = re.compile(r"^service:\d+$")

# Max device ids per v2 ``/devices/api/get`` request. Shelly caps the batch;
# 10 is conservative and keeps each request light. (#9)
_V2_CONFIG_BATCH = 10


def _json_or_none(text: str) -> Any:
    """Parse a command endpoint's body if it is JSON, else ``None``."""
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


# The v2 control endpoints answer a refusal with ``{"error": "<CODE>", "data":
# {"messages": [...]}}``; the documented codes are upper-case identifiers
# (``DEVICE_OFFLINE``, ``INSTANCE_NOT_FOUND``, ``UNEXPECTED_SUBSERVICE_ERROR``,
# …). Only a value of exactly that shape is taken as a code: it is the one
# piece of a remote answer that reaches the UI unmasked, so free text, or
# anything that could be a credential, must not pass. (#79)
_V2_ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")


def _v2_error_code(text: str) -> str | None:
    """The ``error`` code of a v2 refusal body, or ``None``."""
    parsed = _json_or_none(text)
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("error")
    if isinstance(code, str) and _V2_ERROR_CODE_RE.fullmatch(code):
        return code
    return None


class ShellyCloudError(Exception):
    """Base class for all Cloud-Control-API errors raised by this client.

    ``status`` is the HTTP status when one is known. ``detail`` is a capped,
    key-masked excerpt of Shelly's answer (see
    :meth:`ShellyCloudControl._refusal_detail`) when the client has one; it
    is the only piece of a remote answer an error may carry, so a consumer
    can log it as it is.

    ``code`` is the error code of a v2 command refusal (``DEVICE_OFFLINE``,
    ``DEVICE_NOT_FOUND``, …), taken from the ``error`` field of Shelly's
    answer only when it has the shape of such a code (see
    :func:`_v2_error_code`), so it can be shown in the UI as it is.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        detail: str | None = None,
        code: str | None = None,
    ) -> None:
        """Store the status, the masked excerpt and the error code, when known."""
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.code = code


class ShellyCloudAuthError(ShellyCloudError):
    """Shelly Cloud refused the request on authentication grounds.

    ``confirmed`` is the part that matters, and it is deliberately not the
    default. Shelly answers **HTTP 401 for at least three different
    situations** — a rejected key, its own 1 req/s rate limit, and refusals
    it does not explain — so the status code alone proves nothing about the
    credential. Only ``confirmed=True`` means Shelly actually named the key
    (``invalid_auth_key``); anything else is "refused, reason unknown", and
    the caller must not turn that into "your key is dead" on its own. (#50)

    ``status`` and ``detail`` carry what the refusal said, for diagnostics.
    ``detail`` is capped and redacted — it is remote text heading for a file
    the user will attach to a bug report.
    """

    def __init__(
        self,
        message: str,
        *,
        confirmed: bool = False,
        status: int | None = None,
        detail: str | None = None,
    ) -> None:
        """Store what was actually known about the refusal."""
        super().__init__(message, status=status, detail=detail)
        self.confirmed = confirmed


class ShellyCloudRateLimitError(ShellyCloudError):
    """The 1 req/s rate limit was exceeded (HTTP 429, or HTTP 401 ``max_req``)."""


class ShellyCloudTransportError(ShellyCloudError):
    """Network-level failure (DNS, TLS, timeout, connection reset, …)."""


class ShellyCloudControl:
    """HTTP client for the Shelly Cloud Control API (auth_key flavour).

    The client keeps no long-lived state of its own; it wraps the aiohttp
    session and hands back parsed JSON responses. It is safe to share one
    instance across a whole Home Assistant config entry.
    """

    def __init__(
        self,
        session: ClientSession,
        server_uri: str,
        auth_key: str,
        *,
        request_timeout_s: int = _DEFAULT_TIMEOUT_S,
    ) -> None:
        """Initialise the client.

        Args:
            session: aiohttp client session (use ``async_get_clientsession``).
            server_uri: Per-account server hostname, e.g. ``shelly-42-eu.shelly.cloud``
                (with or without ``https://`` prefix — normalised internally).
            auth_key: The ``auth_key`` string from the Shelly App.
            request_timeout_s: Per-request timeout. Default 10 s.
        """
        self._session = session
        # CREDENTIAL (stored, not sent): the only copy this integration keeps.
        # It lives on the instance and is never written anywhere else — not to
        # a log, not to disk, not into diagnostics. See the module docstring.
        self._auth_key = auth_key
        self._base_url = self._normalise_base_url(server_uri)
        self._timeout = aiohttp.ClientTimeout(total=request_timeout_s)

    @staticmethod
    def _normalise_base_url(server_uri: str) -> str:
        """Turn ``shelly-42-eu.shelly.cloud`` / ``https://…/`` into a clean base."""
        raw = server_uri.strip()
        if not raw:
            raise ValueError("server_uri must not be empty")
        if not raw.startswith(("http://", "https://")):
            raw = "https://" + raw
        return raw.rstrip("/")

    @property
    def server_uri(self) -> str:
        """Return the normalised base URL (without trailing slash)."""
        return self._base_url

    # ── Core request plumbing ───────────────────────────────────────────

    @staticmethod
    def _names_the_key(text: str) -> bool:
        """True if Shelly's body blames the credential itself.

        The only evidence this client accepts for "the stored key is
        invalid". Shelly spells it ``invalid_auth_key`` in the ``errors``
        object; everything else that arrives with a 401 is unexplained. (#50)
        """
        return "invalid_auth_key" in text.lower()

    def _refusal_detail(self, text: str) -> str:
        """A short, key-free excerpt of a refusal, for diagnostics. (#50)

        Two things are done to it and both are necessary. The key is
        redacted because a server is free to echo what it was sent, and this
        string ends up in a diagnostics download the user attaches to a
        public issue. The result is capped because the rest of a refusal
        body is of no diagnostic value and an uncapped one is a way to put
        arbitrary remote text into a file.
        """
        excerpt = " ".join(text.split())
        if self._auth_key:
            # The plain key and the forms a server would echo it in after
            # reading it out of a query string: percent-encoded (``/`` and
            # ``=`` become ``%2F`` / ``%3D``) and form-encoded (``+`` becomes
            # ``%2B``, a space ``+``). Longest first, so no form is left half
            # replaced by a shorter one that is a prefix of it. Matched
            # without regard to case, because percent-escapes may come back
            # as ``%2f``; over-redacting a look-alike costs nothing.
            # ``quote`` also with its default ``safe="/"``, the form a query
            # string keeps ``/`` in.
            plain_forms = {
                self._auth_key,
                quote(self._auth_key, safe=""),
                quote(self._auth_key),
                quote_plus(self._auth_key),
            }
            # Each of them JSON-escaped as well: a raw error body written by
            # PHP's ``json_encode`` (its default) turns ``/`` into ``\/``.
            # Other escapes (``\u…``, a server's own encodings) are not
            # covered — what is covered is listed here, nothing more.
            forms = plain_forms | {f.replace("/", "\\/") for f in plain_forms}
            for form in sorted(forms, key=len, reverse=True):
                excerpt = re.sub(
                    re.escape(form), "<redacted>", excerpt, flags=re.IGNORECASE
                )
        return excerpt[:_MAX_REFUSAL_DETAIL_LEN]

    @staticmethod
    def _is_rate_limit_body(text: str) -> bool:
        """True if a response body is Shelly's rate-limit signal.

        Shelly Cloud reports rate limiting as **HTTP 401** with a body like
        ``{"isok": false, "errors": {"max_req": "Request limit reached!"}}``
        — NOT the conventional HTTP 429. Without this check a burst of calls
        (e.g. dimming a light, which also triggers a follow-up status refresh)
        is mis-reported as an auth failure. (#6)
        """
        lowered = text.lower()
        return "max_req" in lowered or "request limit" in lowered

    async def _post(self, path: str, extra: dict[str, Any] | None = None) -> dict:
        """POST a form request and return the parsed JSON body.

        Retries once on HTTP 429 — or on the HTTP 401 ``max_req`` rate-limit
        body Shelly actually uses — after a short backoff, so a parallel consumer
        of the auth_key (e.g. the Shelly mobile app) briefly sharing the
        1 req/s budget does not stall the coordinator. Any further rate-limit
        surfaces as :class:`ShellyCloudRateLimitError` so the caller can
        back off properly.
        """
        url = f"{self._base_url}{path}"
        # CREDENTIAL (sent 1/5): form field on every v1 endpoint. Destination is
        # ``self._base_url`` — i.e. the server URI the user entered, nothing
        # else. ``payload`` must never reach a log record. (docs/AUTH_KEY.md)
        payload = {"auth_key": self._auth_key}
        if extra:
            payload.update({k: str(v) for k, v in extra.items() if v is not None})

        data: dict | None = None
        # Built inside the handler, raised outside it, as in ``_post_json``:
        # raising in the ``except`` keeps the aiohttp error as ``__context__``,
        # and neither its text nor a decoder's belongs in a log line.
        failure: ShellyCloudError | None = None
        for attempt in range(2):
            try:
                async with self._session.post(
                    url, data=payload, timeout=self._timeout
                ) as response:
                    if response.status == 401 or response.status == 403:
                        # Shelly returns 401 for BOTH a bad auth_key and a
                        # rate-limit hit; only the body tells them apart. (#6)
                        body_text = await response.text(errors="replace")
                        if self._is_rate_limit_body(body_text):
                            if attempt == 0:
                                await asyncio.sleep(_RATE_LIMIT_BACKOFF_S)
                                continue
                            raise ShellyCloudRateLimitError(
                                "Rate limit exceeded (1 req/s)"
                            )
                        confirmed = self._names_the_key(body_text)
                        raise ShellyCloudAuthError(
                            f"Shelly Cloud refused the request "
                            f"({response.status}"
                            + (", auth_key named" if confirmed else ", reason unstated")
                            + ")",
                            confirmed=confirmed,
                            status=response.status,
                            detail=self._refusal_detail(body_text),
                        )
                    if response.status == 429:
                        if attempt == 0:
                            await asyncio.sleep(_RATE_LIMIT_BACKOFF_S)
                            continue
                        raise ShellyCloudRateLimitError(
                            "Rate limit exceeded (1 req/s)"
                        )
                    if response.status >= 400:
                        # Status and a masked excerpt of Shelly's answer, as
                        # in ``_post_json`` — not ``raise_for_status()``,
                        # whose text is aiohttp's and names the URL.
                        detail = self._refusal_detail(await response.text(errors="replace"))
                        raise ShellyCloudTransportError(
                            f"Shelly Cloud answered HTTP {response.status} on "
                            f"{path}: {detail}",
                            status=response.status,
                            detail=detail,
                        )
                    try:
                        data = await response.json(content_type=None)
                    except ValueError:
                        # Not JSON (a proxy's HTML page, a truncated body,
                        # bytes that are not UTF-8 — UnicodeDecodeError is a
                        # ValueError too, hence ``errors="replace"`` below):
                        # an answer from the cloud side, not a bad argument —
                        # so a ShellyCloudError, never the decoder's
                        # ValueError, which callers read as "invalid input".
                        detail = self._refusal_detail(await response.text(errors="replace"))
                        failure = ShellyCloudError(
                            f"Shelly Cloud answered with something that is "
                            f"not JSON on {path}: {detail}",
                            status=response.status,
                            detail=detail,
                        )
                    break
            except asyncio.TimeoutError:
                failure = ShellyCloudTransportError(f"Timeout calling {path}")
                break
            except aiohttp.ClientError as err:
                # Type only, never ``err``: its text is aiohttp's and can name
                # the request URL (same rule as ``_post_json``).
                failure = ShellyCloudTransportError(
                    f"HTTP error calling {path} ({type(err).__name__})"
                )
                break

        if failure is not None:
            raise failure from None

        # Shelly wraps every response in {"isok": bool, "data": …, "errors": …}
        if not isinstance(data, dict):
            raise ShellyCloudError(f"Unexpected response shape from {path}: {type(data)}")
        if data.get("isok") is False:
            # Shelly returned a structured error. Common causes: invalid auth_key
            # (isok=false + errors field) vs. unknown device (isok=false + data=null).
            errors = data.get("errors")
            # NOT a credential site: this matches Shelly's error *text*, it
            # never touches the key itself. Called out because the audit grep
            # in docs/AUTH_KEY.md returns this line too, and a reader should
            # not have to wonder about it. The raised message carries
            # Shelly's own wording only through ``_refusal_detail``, masked
            # and capped: it travels on into UpdateFailed, reauth and
            # warnings, and a server is free to echo the key it was sent.
            detail = self._refusal_detail(str(errors or data))
            if errors and self._names_the_key(str(errors)):
                raise ShellyCloudAuthError(
                    f"Auth rejected: {detail}",
                    confirmed=True,
                    status=200,
                    detail=detail,
                )
            raise ShellyCloudError(
                f"Shelly Cloud API error on {path}: {detail}",
                status=200,
                detail=detail,
            )

        return data

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        params: dict[str, Any] | None = None,
        *,
        command: bool = False,
    ) -> Any:
        """POST a JSON request and return the parsed JSON body.

        ``command=True`` is for the v2 control endpoints, where Shelly
        documents success as "HTTP 200" and nothing about the body: any 2xx
        is then success, and a body that is empty or not JSON returns
        ``None`` instead of raising.

        Used by v2 endpoints, which take a JSON body and return a JSON array
        or object directly — not the v1 ``{"isok": …, "data": …}`` envelope.
        Some v2 endpoints expect ``auth_key`` in the query string rather than
        the body; pass it via ``params`` in that case.

        Retries once on HTTP 429 (or the HTTP 401 ``max_req`` body) after a
        short backoff (same pattern as
        :meth:`_post`); any further 429 surfaces as
        :class:`ShellyCloudRateLimitError`.
        """
        url = f"{self._base_url}{path}"

        data: Any = None
        # Built inside the handler, raised outside it. Raising in the
        # ``except`` would chain the aiohttp error as ``__context__`` (and
        # ``from err`` as ``__cause__``), and both a timeout's and a client
        # error's text carry the request URL — which on the v2 command
        # endpoints holds the auth_key. Home Assistant prints the whole chain
        # whenever it logs the error with a traceback.
        failure: ShellyCloudError | None = None
        for attempt in range(2):
            try:
                async with self._session.post(
                    url, json=payload, params=params, timeout=self._timeout
                ) as response:
                    if response.status in (401, 403):
                        # 401 doubles as Shelly's rate-limit signal. (#6)
                        body_text = await response.text(errors="replace")
                        if self._is_rate_limit_body(body_text):
                            if attempt == 0:
                                await asyncio.sleep(_RATE_LIMIT_BACKOFF_S)
                                continue
                            raise ShellyCloudRateLimitError(
                                "Rate limit exceeded (1 req/s)"
                            )
                        confirmed = self._names_the_key(body_text)
                        raise ShellyCloudAuthError(
                            f"Shelly Cloud refused the request "
                            f"({response.status}"
                            + (", auth_key named" if confirmed else ", reason unstated")
                            + ")",
                            confirmed=confirmed,
                            status=response.status,
                            detail=self._refusal_detail(body_text),
                        )
                    if response.status == 429:
                        if attempt == 0:
                            await asyncio.sleep(_RATE_LIMIT_BACKOFF_S)
                            continue
                        raise ShellyCloudRateLimitError(
                            "Rate limit exceeded (1 req/s)"
                        )
                    if response.status >= 400:
                        # Not ``raise_for_status()``: its error embeds the full
                        # request URL, and the v2 command endpoints carry the
                        # key in the query string — so the old path put the
                        # auth_key into every log line and exception message of
                        # a refused cover command. Path, status and a key-free
                        # excerpt of Shelly's own answer are what a report needs.
                        body_text = await response.text(errors="replace")
                        detail = self._refusal_detail(body_text)
                        # The v2 error code, if the answer carries one, so
                        # the UI can say why ("device offline"). Only a
                        # code-shaped value that masking leaves untouched.
                        code = _v2_error_code(body_text)
                        if code is not None and self._refusal_detail(code) != code:
                            code = None
                        raise ShellyCloudTransportError(
                            f"Shelly Cloud answered HTTP {response.status}"
                            + (f" ({code})" if code else "")
                            + f" on {path}: {detail}",
                            status=response.status,
                            detail=detail,
                            code=code,
                        )
                    if command:
                        data = _json_or_none(await response.text(errors="replace"))
                    else:
                        try:
                            data = await response.json(content_type=None)
                        except ValueError:
                            # Not JSON or not UTF-8 (UnicodeDecodeError is a
                            # ValueError): a cloud answer, reported like the
                            # v1 path — the background lookups catch only
                            # ShellyCloudError.
                            detail = self._refusal_detail(
                                await response.text(errors="replace")
                            )
                            failure = ShellyCloudError(
                                f"Shelly Cloud answered with something that "
                                f"is not JSON on {path}: {detail}",
                                status=response.status,
                                detail=detail,
                            )
                    break
            except asyncio.TimeoutError:
                # aiohttp's own timeouts name the URL ("Connection timeout to
                # host <url>"), so not even the type of this one is kept.
                failure = ShellyCloudTransportError(f"Timeout calling {path}")
                break
            except aiohttp.ClientError as err:
                # NEVER interpolate ``err`` here, for the same reason as in
                # api/oauth.py: a ClientResponseError's text includes the
                # request URL, which on this path can hold the auth_key.
                failure = ShellyCloudTransportError(
                    f"HTTP error calling {path} ({type(err).__name__})"
                )
                break

        if failure is not None:
            raise failure from None
        return data

    # ── Status endpoints ────────────────────────────────────────────────

    async def get_all_status(self) -> dict[str, Any]:
        """Fetch status for every device visible to the account.

        Returns the ``data`` sub-object verbatim, i.e. a dict shaped like::

            {
                "devices_status": { "<device_id>": {...}, ... },
                "pending_notifications": { ... },
            }

        Each device dict contains either RPC-flavour keys (``switch:0``,
        ``light:0``, ``temperature:0``, …) for Gen2/Gen3 devices, Gen1 legacy
        keys (``relays``, ``meters``, …) for older devices, or BLE sensor keys
        (``humidity:0``, ``pressure:0``, …) for Shelly BLU / gateway-bridged
        devices. The ``_dev_info`` sub-dict always carries ``id``, ``code``,
        ``gen`` (``"G1"``, ``"G2"``, ``"GBLE"``), and ``online``.
        """
        body = await self._post("/device/all_status")
        return body.get("data", {})

    async def get_device_status(self, device_id: str) -> dict[str, Any]:
        """Fetch status for a single device.

        Returns the ``data`` sub-object. Mainly useful for on-demand refresh
        after a command; normal periodic polling goes through
        :meth:`get_all_status`.
        """
        body = await self._post("/device/status", {"id": device_id})
        return body.get("data", {})

    async def get_device_names(self, ids: list[str] | None = None) -> dict[str, str]:
        """Look up the Shelly-App cloud-alias for every device on the account.

        POSTs to the v1 ``/interface/device/list`` endpoint (form-encoded,
        same 1 req/s budget as the other v1 endpoints). The response shape
        is::

            {"isok": true, "data": {"devices": {
                "<device_id>": {"id": "<device_id>", "name": "<alias>", …},
                …
            }}}

        This returns the **cloud-side alias** that appears in the Shelly
        mobile app — which is what users actually set when they rename a
        device — rather than the device-local `settings.sys.device.name`
        that only gets written when the rename is pushed down to the
        firmware. Those two names are often different; the cloud alias is
        the correct one to show in Home Assistant.

        One request covers every device on the account — no batching, no
        per-id payloads, no BLE filtering (BLE gateway-bridged devices
        are included in the response with their own aliases).

        Args:
            ids: Optional id filter. If provided, the response is trimmed
                to those ids. Defaults to "every device on the account".

        Returns:
            ``{device_id: alias}`` for devices where a non-empty alias was
            found. Devices with no alias (never renamed in the app) are
            omitted silently.
        """
        devices_block = await self.get_device_records()
        wanted: set[str] | None = set(ids) if ids else None
        names: dict[str, str] = {}
        for did, record in devices_block.items():
            if not isinstance(did, str) or not isinstance(record, dict):
                continue
            if wanted is not None and did not in wanted:
                continue
            name = record.get("name")
            if isinstance(name, str) and name.strip():
                names[did] = name.strip()
        return names

    async def get_device_records(self) -> dict[str, Any]:
        """Return the account's raw ``/interface/device/list`` device map.

        Same single request as :meth:`get_device_names` and the same 1 req/s
        budget — this is the unfiltered ``data.devices`` object, because the
        listing carries more than aliases for whole devices. A BLU TRV behind
        a gateway has a **child record** of its own in here, with the valve's
        BLE address and the name the user typed in the app, and that record
        belongs to no device id the poll knows about. Filtering to the
        requested ids, as the alias lookup does, would throw it away. (#48)

        Returns:
            ``{record_id: record}``, empty if the response is not shaped as
            expected. Never raises for a malformed payload.
        """
        body = await self._post("/interface/device/list")
        data = body.get("data")
        if not isinstance(data, dict):
            return {}
        devices_block = data.get("devices")
        return devices_block if isinstance(devices_block, dict) else {}

    async def get_account_inventory(self) -> AccountInventory:
        """Fetch the alias-independent device inventory of the account.

        POSTs to the same v1 ``/interface/device/list`` endpoint as
        :meth:`get_device_names` (form-encoded, shares the 1 req/s budget), but
        returns EVERY device id in ``data.devices`` — renamed or not — rather
        than only the aliased subset. This is the authoritative membership set:
        a device id absent from it is genuinely no longer on the account, which
        is exactly the judgement :func:`services.orphans` must make before it
        can ever detach a device. Using the alias map instead would silently
        omit never-renamed devices and risk deleting a live one.

        The response shape is::

            {"isok": true, "data": {"devices": {
                "<device_id>": {"id": "<device_id>", "name": "<alias>", …},
                …
            }}}

        Never raises for a structurally-odd payload — it degrades to an
        ``isok`` / ``well_formed`` verdict the caller uses to decide whether the
        inventory is trustworthy enough to act on (see ``orphans_core.assess_trust``).

        Returns:
            An :class:`AccountInventory` with the RAW (unfolded) ids, their
            count, the transport ``isok`` flag, and whether the device map was
            present and non-empty.
        """
        body = await self._post("/interface/device/list")
        data = body.get("data")
        devices = data.get("devices") if isinstance(data, dict) else None
        well_formed = isinstance(devices, dict) and len(devices) > 0
        ids = (
            frozenset(k for k in devices if isinstance(k, str))
            if well_formed
            else frozenset()
        )
        return AccountInventory(
            ids=ids,
            raw_count=len(ids),
            isok=(body.get("isok") is not False),
            well_formed=well_formed,
        )

    async def get_device_configs(
        self, ids: list[str]
    ) -> dict[str, dict[str, dict]]:
        """Fetch per-virtual-component config for ``ids`` via the v2 API.

        POSTs to ``/v2/devices/api/get`` with a JSON body of
        ``{"auth_key": …, "ids": [...], "select": ["settings"]}`` — the
        auth_key rides in the BODY for this v2 endpoint, not as a Bearer
        header or query param. The response is a JSON ARRAY of
        ``{"id": <device_id>, "settings": {<component_key>: <config>, …}}``.

        For virtual components the ``settings`` entries are keyed exactly
        like the status keys (``number:200``, ``boolean:201``, …) and carry
        the config the cloud status omits: the user-set ``name``, the number
        ``meta.ui.unit``, and the enum ``options`` / ``meta.ui.titles``.

        Only virtual-component keys, ``script:<n>`` and the ``service:<n>``
        block are kept; every other settings key (``switch:0``, ``sys``, …) is
        dropped to keep the cached config small. ``service:<n>`` earns its
        place because irrigation controllers store their per-zone names there
        rather than on the zone components themselves. (#20)
        ids are batched into chunks of
        ``_V2_CONFIG_BATCH`` with a pause between chunks to respect the
        shared 1 req/s budget.

        Args:
            ids: Device ids to fetch config for.

        Returns:
            ``{device_id: {component_key: config_dict}}`` for every device
            that returned at least one virtual-component or ``service``
            config. Devices with neither are omitted.

        Raises:
            ShellyCloudAuthError: auth_key rejected.
            ShellyCloudError: transport / rate-limit / protocol failure.
        """
        result: dict[str, dict[str, dict]] = {}
        if not ids:
            return result

        for offset in range(0, len(ids), _V2_CONFIG_BATCH):
            chunk = ids[offset:offset + _V2_CONFIG_BATCH]
            if offset:
                # Space successive requests out under the 1 req/s limit.
                await asyncio.sleep(_RATE_LIMIT_BACKOFF_S)
            # CREDENTIAL (sent 2/5): JSON body field. The v2 API takes the key
            # in the body, not as a Bearer header. Passed explicitly here
            # rather than injected by ``_post_json`` so that every transmission
            # stays greppable. (docs/AUTH_KEY.md)
            payload = {
                "auth_key": self._auth_key,
                "ids": chunk,
                "select": ["settings"],
            }
            data = await self._post_json("/v2/devices/api/get", payload)
            if not isinstance(data, list):
                continue
            for record in data:
                if not isinstance(record, dict):
                    continue
                did = record.get("id")
                if not isinstance(did, str):
                    continue
                settings = record.get("settings")
                if not isinstance(settings, dict):
                    continue
                comp_configs: dict[str, dict] = {}
                for key, cfg in settings.items():
                    if (
                        isinstance(key, str)
                        and (
                            _VIRTUAL_COMPONENT_KEY_RE.match(key)
                            or _SERVICE_KEY_RE.match(key)
                        )
                        and isinstance(cfg, dict)
                    ):
                        comp_configs[key] = cfg
                if comp_configs:
                    result[did] = comp_configs

        return result

    # ── Command endpoints ──────────────────────────────────────────────

    async def switch_set(
        self,
        device_id: str,
        *,
        on: bool,
        channel: int = 0,
    ) -> dict[str, Any]:
        """Switch a relay / plug channel through the v2 ``set/switch`` endpoint.

        Documented "for all types and generations of relays and plugs", with
        the body ``{id, channel, on}``; success is HTTP 200 (any 2xx is taken
        as success, see :meth:`_post_json`). v2 has no toggle: a caller that
        wants one has to resolve it to ``on`` itself. (#79)

        Args:
            device_id: Shelly device id.
            on: ``True`` to switch on, ``False`` to switch off.
            channel: Relay index. Defaults to 0 (the primary channel).
        """
        if not isinstance(on, bool):
            raise ValueError(f"Invalid switch state: {on!r}")
        # CREDENTIAL (sent 3/5): query parameter, as for every v2 command
        # (see ``cover_set`` for the wart and its mitigations, and
        # docs/AUTH_KEY.md). A refusal is reported by _post_json without the
        # URL, so the key does not reach a log line through an error either.
        data = await self._post_json(
            "/v2/devices/api/set/switch",
            {"id": device_id, "channel": channel, "on": on},
            params={"auth_key": self._auth_key},
            command=True,
        )
        return data if isinstance(data, dict) else {}

    async def light_set(
        self,
        device_id: str,
        *,
        channel: int = 0,
        on: bool | None = None,
        mode: str | None = None,
        brightness: int | None = None,
        temperature: int | None = None,
        red: int | None = None,
        green: int | None = None,
        blue: int | None = None,
        white: int | None = None,
        gain: int | None = None,
    ) -> dict[str, Any]:
        """Control a light through the documented v2 ``set/light`` endpoint.

        Documented "for all types and generations of lights", and the one
        light command this client has: the Gen2+ colour light components
        (``rgb`` / ``rgbw`` / ``cct`` / ``rgbcct``, since #66) and, since
        #79, every other light too (Gen1 ``lights[]``, Gen2+ ``light:N``),
        which used to go through the deprecated v1 ``/device/light/control``.
        ``mode`` is only ever sent by the colour-light entity for ``rgbcct``;
        the others leave the device in the mode it is in. Parameters and ranges as in
        the Cloud Control API v2 docs (Communication v2.0-beta, "Light"):
        ``mode`` is ``color`` or ``white``; ``brightness`` (0..100) and
        ``temperature`` (2700..7000 K) belong to white mode; ``red`` /
        ``green`` / ``blue`` / ``white`` (0..255) and ``gain`` (0..100) to
        colour mode. Only the parameters that are not ``None`` are sent.

        The docs do not say how the cloud maps these onto a Gen3 bulb's
        ``rgbcct`` component; that mapping is what #66 has to confirm.
        """
        if mode is not None and mode not in ("color", "white"):
            raise ValueError(f"Invalid light mode: {mode!r}")
        for name, value, high in (
            ("brightness", brightness, 100),
            ("gain", gain, 100),
            ("red", red, 255),
            ("green", green, 255),
            ("blue", blue, 255),
            ("white", white, 255),
        ):
            if value is not None and not 0 <= value <= high:
                raise ValueError(f"{name} must be 0..{high}")
        if temperature is not None and not 2700 <= temperature <= 7000:
            raise ValueError("temperature must be 2700..7000")

        command: dict[str, Any] = {
            key: value
            for key, value in (
                ("on", on),
                ("mode", mode),
                ("brightness", brightness),
                ("temperature", temperature),
                ("red", red),
                ("green", green),
                ("blue", blue),
                ("white", white),
                ("gain", gain),
            )
            if value is not None
        }
        if not command:
            # The docs make ``on`` required when nothing else is given; an
            # empty command is a caller bug, not something to send.
            raise ValueError("light_set needs at least one parameter")

        # CREDENTIAL (sent 4/5): query parameter, because that is where the
        # v2 docs place it for every control endpoint. Same wart, same
        # mitigations and same residual as the cover command below; see
        # docs/AUTH_KEY.md. A refusal is reported by _post_json without the
        # URL, so the key does not reach a log line through an error either.
        data = await self._post_json(
            "/v2/devices/api/set/light",
            {"id": device_id, "channel": channel, **command},
            params={"auth_key": self._auth_key},
            command=True,
        )
        return data if isinstance(data, dict) else {}

    async def cover_set(
        self,
        device_id: str,
        *,
        position: str | int,
        channel: int = 0,
    ) -> dict[str, Any]:
        """Drive a roller / cover channel through the v2 ``set/cover`` endpoint.

        Documented "for all types and generations of rollers and covers".
        ``position`` carries either the direction (``"open"``, ``"close"``,
        ``"stop"``) or a target position 0..100, and ``channel`` really
        selects the cover — the deprecated v1 roller endpoint had no working
        per-channel selector on multi-cover Gen2 devices (e.g. Shelly Pro
        Dual Cover PM). Since #79 the Gen1 rollers use this endpoint too.
        """
        if isinstance(position, bool) or not isinstance(position, (str, int)):
            raise ValueError(f"Invalid cover position: {position!r}")
        if isinstance(position, str) and position not in ("open", "close", "stop"):
            raise ValueError(f"Invalid cover direction: {position!r}")
        if isinstance(position, int) and not 0 <= position <= 100:
            raise ValueError("cover position must be 0..100")

        # CREDENTIAL (sent 5/5) — and the wart it shares with ``switch_set``
        # and ``light_set``, documented in docs/AUTH_KEY.md: the key rides in
        # the QUERY STRING here, not the body. The recipient is Shelly, who
        # issued it, and the connection is HTTPS, so this is not disclosure
        # to a third party — but URLs are typically logged more liberally and
        # kept longer than bodies, on their servers.
        #
        # Measured 2026-08-11 against the live API: the endpoint accepts the
        # key in the BODY too. No key -> 401 invalid_token; key in the body,
        # bogus device id -> 400 no_permissions, i.e. authentication passed
        # and only authorisation failed. So the query string is NOT required
        # and this could move into the body.
        #
        # Not moved yet on purpose: nobody here owns cover hardware, so the
        # full command path cannot be confirmed end to end, and changing
        # working control code on inference alone to win a logging nuance on
        # someone else's servers is a bad trade. Needs one confirmation from
        # a user with a cover Shelly, then this becomes a two-line change.
        data = await self._post_json(
            "/v2/devices/api/set/cover",
            {"id": device_id, "channel": channel, "position": position},
            params={"auth_key": self._auth_key},
            command=True,
        )
        return data if isinstance(data, dict) else {}

    # ── Validation ─────────────────────────────────────────────────────

    async def validate(self) -> int:
        """Cheap connectivity + credential check.

        Hits ``/device/all_status`` once and returns the number of devices
        seen. Raises :class:`ShellyCloudAuthError` if the key is rejected,
        :class:`ShellyCloudTransportError` on network issues.
        """
        data = await self.get_all_status()
        devices = data.get("devices_status", {})
        count = len(devices) if isinstance(devices, dict) else 0
        _LOGGER.debug("Cloud Control API validate: %d devices visible", count)
        return count
