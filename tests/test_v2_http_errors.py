"""A refused v2 command must not carry the auth_key into a log line.

The v2 command endpoints (``set/cover``, and ``set/light`` since #66) take the
key in the query string, as Shelly documents them. ``aiohttp``'s
``ClientResponseError`` renders the full request URL — query string included —
in its ``str()``, and the client used to interpolate that error into its own
exception message, which the coordinator then logs. So any HTTP 400 on a cover
command wrote the key into ``home-assistant.log``.

The fake below behaves like aiohttp where it matters: ``raise_for_status()``
raises the real ``ClientResponseError`` built from the real URL with the key
in its query string. That is what makes the test fail on the old code rather
than pass by construction.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import ClientConnectionError, ClientResponseError, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudControl,
    ShellyCloudTransportError,
)

FAKE_KEY = "FAKE-AUTH-KEY-not-a-real-credential-0066"  # noqa: S105
SERVER = "https://shelly-42-eu.shelly.cloud"
REFUSAL = '{"error":"BAD_REQUEST","data":{"messages":["channel out of range"]}}'


class _Response:
    def __init__(self, url: URL, status: int, body: str) -> None:
        self.status = status
        self._url = url
        self._body = body

    async def text(self) -> str:
        return self._body

    async def json(self, content_type: Any = None) -> Any:
        import json

        return json.loads(self._body)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            info = RequestInfo(
                self._url, "POST", CIMultiDictProxy(CIMultiDict()), self._url
            )
            raise ClientResponseError(info, (), status=self.status, message="Bad")

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


class _Session:
    def __init__(self, status: int, body: str, *, fail: bool = False) -> None:
        self._status = status
        self._body = body
        self._fail = fail

    def post(self, url: str, *, params: dict | None = None, **_: Any) -> _Response:
        full = URL(url).with_query(params or {})
        if self._fail:
            # A transport failure whose text names the URL, as aiohttp's do.
            raise ClientConnectionError(f"Cannot connect to {full}")
        return _Response(full, self._status, self._body)


def _cover(session: _Session) -> None:
    api = ShellyCloudControl(session, SERVER, FAKE_KEY)  # type: ignore[arg-type]
    asyncio.run(api.roller_control("abc", direction="open", gen2=True))


def test_a_refused_cover_command_does_not_put_the_key_in_the_error() -> None:
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        _cover(_Session(400, REFUSAL))

    message = str(excinfo.value)
    assert FAKE_KEY not in message
    # What a bug report needs is still there.
    assert "400" in message
    assert "/v2/devices/api/set/cover" in message
    assert "channel out of range" in message


def test_a_refusal_that_echoes_the_key_is_redacted() -> None:
    """Shelly's body is remote text; if it ever echoes the key, cut it."""
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        _cover(_Session(400, f'{{"error":"bad key {FAKE_KEY}"}}'))
    assert FAKE_KEY not in str(excinfo.value)


def test_a_transport_failure_does_not_put_the_key_in_the_error() -> None:
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        _cover(_Session(200, "{}", fail=True))
    assert FAKE_KEY not in str(excinfo.value)
    assert "ClientConnectionError" in str(excinfo.value)


def test_a_successful_answer_is_still_returned() -> None:
    """Negative control: only the error path changed."""
    api = ShellyCloudControl(_Session(200, '{"ok":1}'), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    assert asyncio.run(api.roller_control("abc", direction="open", gen2=True)) == {"ok": 1}
