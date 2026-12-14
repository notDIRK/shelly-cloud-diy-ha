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
SERVER = "shelly-42-eu.shelly.cloud"
DEVICE = "aabbccddeeff"


class _Resp:
    """Shaped like aiohttp's response where ``_post`` reads it."""

    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def json(self, content_type: Any = None) -> Any:
        return json.loads(self._body)  # JSONDecodeError on garbage, as aiohttp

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
        for form in KEY_FORMS:
            for text in texts:
                assert form.lower() not in text.lower(), (type(link), text)
    for form in KEY_FORMS:
        assert form.lower() not in log.lower()


def _isok_false(errors: Any) -> str:
    return json.dumps({"isok": False, "errors": errors})


# ── The client, at the source ─────────────────────────────────────────


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_an_isok_false_answer_is_masked(form) -> None:
    api = _client(body=_isok_false({"wrong_channel": f"echo {form.upper()}"}))
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.relay_control(DEVICE, "on"))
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
        asyncio.run(api.relay_control(DEVICE, "on"))
    _assert_key_free(excinfo.value)


def test_a_long_answer_is_capped() -> None:
    api = _client(body=_isok_false({"noise": "x" * 5000}))
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.relay_control(DEVICE, "on"))
    assert len(str(excinfo.value)) < 600


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_a_non_json_answer_is_a_cloud_error(form) -> None:
    api = _client(body=f"<html>proxy error for {form}</html>")
    with pytest.raises(ShellyCloudError) as excinfo:
        asyncio.run(api.roller_control(DEVICE, direction="stop"))
    err = excinfo.value
    assert not isinstance(err, ValueError)
    _assert_key_free(err)


@pytest.mark.parametrize("form", KEY_FORMS, ids=FORM_IDS)
def test_an_http_error_carries_status_and_a_masked_excerpt(form) -> None:
    api = _client(status=500, body=f'{{"error":"INTERNAL","echo":"{form}"}}')
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.relay_control(DEVICE, "on"))
    err = excinfo.value
    assert err.status == 500
    assert "INTERNAL" in (err.detail or "")
    _assert_key_free(err)


def test_aiohttp_error_text_is_not_kept() -> None:
    api = _client(raises=aiohttp.ClientConnectionError(f"cannot connect {FAKE_KEY}"))
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.relay_control(DEVICE, "on"))
    assert excinfo.value.__cause__ is None
    _assert_key_free(excinfo.value)


def test_a_good_answer_is_unchanged() -> None:
    """Negative control: only the failure paths changed."""
    api = _client(body=json.dumps({"isok": True, "data": {"ok": 1}}))
    assert asyncio.run(api.relay_control(DEVICE, "on")) == {"ok": 1}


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
    caplog.set_level(logging.DEBUG)
    coord = _commander(_client(body=f"<html>{FAKE_KEY}</html>"))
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
        asyncio.run(coord.send_command(DEVICE, "roller", 1, 40, gen2=True))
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
