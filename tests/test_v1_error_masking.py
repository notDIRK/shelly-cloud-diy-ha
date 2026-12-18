"""Shelly's v1 answers reach exception text only with the key masked.

The v1 endpoints (``_post``) send the key as a form field. When Shelly
answers ``isok: false``, the client used to put that answer verbatim into
the exception text — ``Auth rejected: {errors}`` and ``API error on {path}:
{errors or data}`` — and that text travels on into ``UpdateFailed``,
``ConfigEntryAuthFailed``, warnings in the orphan check and the config flow.
Whether Shelly ever echoes the key back is unknown; a server is free to. So
the answer is masked at the source, the way ``_refusal_detail`` already
masks the v2 and 401 answers: plain, percent-encoded and form-encoded, any
case, capped.

Two more holes on the same path, closed alongside:

* a v1 answer that is not JSON raised a bare ``JSONDecodeError`` — a
  ``ValueError`` — which ``send_command`` then took for an invalid argument
  ("Invalid roller command"), and which nothing logged;
* an HTTP error status went through ``raise_for_status()``, whose text is
  aiohttp's, not Shelly's; it now carries the status and a masked excerpt,
  like ``_post_json`` has since v0.18.5, and aiohttp's own error text is not
  kept in the message or the chain.
"""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, quote_plus

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.shelly_cloud_diy import coordinator as coordinator_module
from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudAuthError,
    ShellyCloudControl,
    ShellyCloudError,
    ShellyCloudTransportError,
)
from custom_components.shelly_cloud_diy.coordinator import ShellyCloudCoordinator

FAKE_KEY = "FAKE/Key+not=a real credential-0v1m"  # noqa: S105
KEY_FORMS = (FAKE_KEY, quote(FAKE_KEY, safe=""), quote_plus(FAKE_KEY))
FORM_IDS = ["plain", "percent", "plus"]
# JSON-escaped ``/`` (PHP's json_encode default) and ``quote`` with its
# default ``safe="/"``. The fake key contains ``/`` so every one differs.
ESCAPED_FORMS = (
    FAKE_KEY.replace("/", "\\/"),
    quote(FAKE_KEY),
    quote(FAKE_KEY).replace("/", "\\/"),
)
ESCAPED_IDS = ["json-escaped", "quote-default", "quote-default-json-escaped"]
assert "/" in FAKE_KEY and len(set(KEY_FORMS + ESCAPED_FORMS)) == 6
ALL_FORMS = KEY_FORMS + ESCAPED_FORMS
SERVER = "shelly-42-eu.shelly.cloud"
DEVICE = "aabbccddeeff"


class _Resp:
    """Shaped like aiohttp's response where ``_post`` reads it."""

    def __init__(self, status: int, body: str | bytes) -> None:
        self.status = status
        self._raw = body.encode() if isinstance(body, str) else body

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        return self._raw.decode(encoding or "utf-8", errors)

    async def json(self, content_type: Any = None) -> Any:
        # Strict decode, then parse — as aiohttp: UnicodeDecodeError on bytes
        # that are not UTF-8, JSONDecodeError on garbage. Both are ValueError.
        return json.loads(self._raw.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                SimpleNamespace(real_url=f"https://{SERVER}/x"),  # type: ignore[arg-type]
                (),
                status=self.status,
                message="Server Error",
            )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


def _client(status: int = 200, body: str = "{}", raises: Exception | None = None):
    def post(*_: Any, **__: Any):
        if raises is not None:
            raise raises
        return _Resp(status, body)

    return ShellyCloudControl(SimpleNamespace(post=post), SERVER, FAKE_KEY)  # type: ignore[arg-type]


def _chain(err: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    todo: list[BaseException | None] = [err]
    while todo:
        current = todo.pop()
        if current is None or any(current is s for s in seen):
            continue
        seen.append(current)
        todo += [current.__cause__, current.__context__]
    return seen


def _assert_key_free(err: BaseException, log: str = "") -> None:
    for link in _chain(err):
        texts = [str(link), repr(link), str(getattr(link, "detail", ""))]
        for form in ALL_FORMS:
            for text in texts:
                assert form.lower() not in text.lower(), (type(link), text)
    for form in ALL_FORMS:
        assert form.lower() not in log.lower()


def _isok_false(errors: Any) -> str:
    return json.dumps({"isok": False, "errors": errors})


# ── The client, at the source ─────────────────────────────────────────


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_an_isok_false_answer_is_masked(form) -> None:
    api = _client(body=_isok_false({"wrong_channel": f"echo {form.upper()}"}))
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    err = excinfo.value
    assert not isinstance(err, ShellyCloudAuthError)
    _assert_key_free(err)
    # Still useful: Shelly's error code survives, the key does not.
    assert "wrong_channel" in str(err) and "<redacted>" in str(err)


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_an_isok_false_auth_answer_is_masked(form) -> None:
    api = _client(body=_isok_false({"invalid_auth_key": f"bad {form}"}))
    with pytest.raises(ShellyCloudAuthError) as excinfo:
        asyncio.run(api.get_all_status())
    assert excinfo.value.confirmed is True
    _assert_key_free(excinfo.value)
    assert "invalid_auth_key" in str(excinfo.value)


def test_an_isok_false_answer_without_errors_is_masked_too() -> None:
    """``errors or data``: the whole answer is the text when errors is empty."""
    api = _client(body=json.dumps({"isok": False, "data": {"echo": FAKE_KEY}}))
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    _assert_key_free(excinfo.value)


def test_a_long_answer_is_capped() -> None:
    api = _client(body=_isok_false({"noise": "x" * 5000}))
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    assert len(str(excinfo.value)) < 600


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_a_non_json_answer_is_a_cloud_error(form) -> None:
    api = _client(body=f"<html>proxy error for {form}</html>")
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    err = excinfo.value
    assert not isinstance(err, ValueError)
    _assert_key_free(err)


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_an_http_error_carries_status_and_a_masked_excerpt(form) -> None:
    api = _client(status=500, body=f'{{"error":"INTERNAL","echo":"{form}"}}')
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    err = excinfo.value
    assert err.status == 500
    assert "INTERNAL" in (err.detail or "")
    _assert_key_free(err)


def test_aiohttp_error_text_is_not_kept() -> None:
    api = _client(raises=aiohttp.ClientConnectionError(f"cannot connect {FAKE_KEY}"))
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    assert excinfo.value.__cause__ is None
    _assert_key_free(excinfo.value)


def test_a_good_answer_is_unchanged() -> None:
    """Negative control: only the failure paths changed."""
    api = _client(body=json.dumps({"isok": True, "data": {"ok": 1}}))
    assert asyncio.run(api.get_device_status(DEVICE)) == {"ok": 1}


# ── The poll: UpdateFailed / ConfigEntryAuthFailed ────────────────────


def _poller(api: Any, monkeypatch) -> ShellyCloudCoordinator:
    coord = ShellyCloudCoordinator.__new__(ShellyCloudCoordinator)
    coord.hass = None
    coord._entry = SimpleNamespace(entry_id="entry-test", title="t")
    coord._api = api
    coord._rate_limit_streak = 0
    coord._rate_limit_since = None
    coord._rate_limit_reported = False
    coord._ambiguous_auth_streak = 0
    coord._ambiguous_auth_since = None
    monkeypatch.setattr(
        coordinator_module,
        "async_manage_rate_limit_issue",
        lambda hass, entry, *, active: None,
    )
    return coord


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (lambda k: _isok_false({"server_busy": f"echo {k}"}), UpdateFailed),
        (lambda k: _isok_false({"invalid_auth_key": f"bad {k}"}), ConfigEntryAuthFailed),
        (lambda k: f"<html>{k}</html>", UpdateFailed),
    ],
    ids=["isok-false", "auth-named", "not-json"],
)
def test_a_failed_poll_carries_no_key(monkeypatch, caplog, form, body, expected) -> None:
    caplog.set_level(logging.DEBUG)
    coord = _poller(_client(body=body(form)), monkeypatch)
    with pytest.raises(expected) as excinfo:
        asyncio.run(coord._async_update_data())
    _assert_key_free(excinfo.value, caplog.text)


# ── The command path: reported as a cloud error, with a useful log ────


@pytest.fixture
def no_refresh(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_module, "async_call_later", lambda *a: None)


def _commander(api: Any) -> ShellyCloudCoordinator:
    coord = object.__new__(ShellyCloudCoordinator)
    coord._api = api
    coord.hass = SimpleNamespace()
    coord._entry = SimpleNamespace(async_start_reauth=lambda hass: None)
    return coord


def test_a_non_json_command_answer_is_a_cloud_error_not_an_invalid_command(
    no_refresh, caplog
) -> None:
    # Since #79 commands go to v2, where any 2xx is success; a proxy's HTML
    # page arrives with an error status.
    caplog.set_level(logging.DEBUG)
    coord = _commander(_client(status=502, body=f"<html>{FAKE_KEY}</html>"))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coord.send_command(DEVICE, "roller", 0, "stop"))
    assert "invalid" not in str(excinfo.value).lower()
    assert "Shelly Cloud" in str(excinfo.value)
    assert any(DEVICE in r.getMessage() for r in caplog.records)
    _assert_key_free(excinfo.value, caplog.text)


def test_a_refused_v2_cover_command_logs_status_and_shellys_code(
    no_refresh, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    body = json.dumps({"error": "BAD_REQUEST", "echo": FAKE_KEY})
    coord = _commander(_client(status=400, body=body))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coord.send_command(DEVICE, "roller", 1, 40))
    detail_lines = [
        r.getMessage() for r in caplog.records
        if DEVICE in r.getMessage() and r.levelno <= logging.WARNING
    ]
    assert any("400" in m and "BAD_REQUEST" in m for m in detail_lines), caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    _assert_key_free(excinfo.value, caplog.text)


def test_an_argument_the_client_refuses_is_logged(no_refresh, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    coord = _commander(_client())
    with pytest.raises(HomeAssistantError, match="(?i)invalid"):
        asyncio.run(coord.send_command(DEVICE, "roller", 0, 150))
    assert any(DEVICE in r.getMessage() for r in caplog.records)


# ── Escaped echoes (JSON ``\\/``, ``quote`` with ``safe="/"``) ──────────


@pytest.mark.parametrize("form", ESCAPED_FORMS, ids=ESCAPED_IDS)
def test_an_escaped_echo_in_an_http_500_body_is_masked(form) -> None:
    # The body as a PHP server writes it: the escape is in the raw text.
    api = _client(status=500, body='{"error":"INTERNAL","echo":"' + form + '"}')
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.get_device_status(DEVICE))
    _assert_key_free(excinfo.value)
    assert "<redacted>" in (excinfo.value.detail or "")


@pytest.mark.parametrize("form", ESCAPED_FORMS, ids=ESCAPED_IDS)
@pytest.mark.parametrize("status", [401, 403])
def test_an_escaped_echo_in_a_refusal_stays_out_of_the_diagnostics(
    monkeypatch, caplog, status, form
) -> None:
    """401/403 ``detail`` becomes ``last_auth_failure`` in the diagnostics."""
    caplog.set_level(logging.DEBUG)
    body = '{"isok":false,"errors":{"invalid_token":"' + form + '"}}'
    coord = _poller(_client(status=status, body=body), monkeypatch)
    with pytest.raises(UpdateFailed) as excinfo:
        asyncio.run(coord._async_update_data())
    _assert_key_free(excinfo.value, caplog.text)
    detail = coord.last_auth_failure["detail"]
    assert "<redacted>" in detail
    for f in ALL_FORMS:
        assert f.lower() not in detail.lower()


@pytest.mark.parametrize("form", ESCAPED_FORMS, ids=ESCAPED_IDS)
def test_an_escaped_echo_in_a_v2_refusal_stays_out_of_the_warning(
    no_refresh, caplog, form
) -> None:
    caplog.set_level(logging.DEBUG)
    body = '{"error":"BAD_REQUEST","echo":"' + form + '"}'
    coord = _commander(_client(status=400, body=body))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coord.send_command(DEVICE, "roller", 1, 40))
    assert "<redacted>" in caplog.text
    _assert_key_free(excinfo.value, caplog.text)


# ── A body that is not UTF-8 ──────────────────────────────────────────

NOT_UTF8 = b"\xff\xfe<html>gateway error</html>"


def test_a_non_utf8_command_answer_is_a_cloud_error(no_refresh, caplog) -> None:
    coord = _commander(_client(status=502, body=NOT_UTF8))
    with pytest.raises(HomeAssistantError) as excinfo:
        asyncio.run(coord.send_command(DEVICE, "roller", 0, "stop"))
    assert "invalid" not in str(excinfo.value).lower()
    assert "Shelly Cloud" in str(excinfo.value)


def test_a_non_utf8_poll_answer_is_a_failed_poll(monkeypatch) -> None:
    coord = _poller(_client(body=NOT_UTF8), monkeypatch)
    with pytest.raises(UpdateFailed):
        asyncio.run(coord._async_update_data())


@pytest.mark.parametrize("status", [401, 500])
def test_a_non_utf8_error_body_is_still_reported(monkeypatch, status) -> None:
    coord = _poller(_client(status=status, body=NOT_UTF8), monkeypatch)
    with pytest.raises(UpdateFailed):
        asyncio.run(coord._async_update_data())


def test_a_non_utf8_2xx_on_a_v2_command_is_success(no_refresh) -> None:
    """v2 commands: any 2xx is success, whatever the body (documented)."""
    coord = _commander(_client(status=200, body=NOT_UTF8))
    assert asyncio.run(coord.send_command(DEVICE, "roller", 1, 40)) == {
        "data": {}
    }


# ── v2 metadata answers (``_post_json`` without ``command``) ──────────


@pytest.mark.parametrize(
    "body",
    [f"<html>{FAKE_KEY}</html>", NOT_UTF8],
    ids=["not-json", "not-utf8"],
)
def test_a_bad_v2_metadata_answer_is_a_cloud_error(body) -> None:
    """Callers of the background lookups catch ShellyCloudError only."""
    api = _client(status=200, body=body)
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.get_device_configs([DEVICE]))
    err = excinfo.value
    assert not isinstance(err, ValueError)
    assert err.status == 200
    _assert_key_free(err)
