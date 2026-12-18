"""A refused v2 command must not carry the auth_key into a log line.

The v2 command endpoints (``set/cover``, ``set/light`` since #66 and
``set/switch`` since #79) take the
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
from aiohttp import (
    ClientConnectionError,
    ClientResponseError,
    ConnectionTimeoutError,
    InvalidURL,
    RequestInfo,
    TooManyRedirects,
)
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.shelly_cloud_diy.api.cloud_control import (
    ShellyCloudControl,
    ShellyCloudError,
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

    async def text(self, encoding: Any = None, errors: str = "strict") -> str:  # aiohttp signature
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
    def __init__(
        self, status: int, body: str, *, fail: bool = False, raises: Any = None
    ) -> None:
        self._status = status
        self._body = body
        self._fail = fail
        self._raises = raises

    def post(self, url: str, *, params: dict | None = None, **_: Any) -> _Response:
        full = URL(url).with_query(params or {})
        if self._raises is not None:
            raise self._raises(full)
        if self._fail:
            # A transport failure whose text names the URL, as aiohttp's do.
            raise ClientConnectionError(f"Cannot connect to {full}")
        return _Response(full, self._status, self._body)


def _cover(session: _Session) -> None:
    api = ShellyCloudControl(session, SERVER, FAKE_KEY)  # type: ignore[arg-type]
    asyncio.run(api.cover_set("abc", position="open"))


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
    assert asyncio.run(api.cover_set("abc", position="open")) == {"ok": 1}


# ── The exception chain, not just the message (review of #66) ─────────


def _chain(err: BaseException) -> list[BaseException]:
    """Every exception reachable through ``__cause__`` / ``__context__``."""
    seen: list[BaseException] = []
    todo = [err]
    while todo:
        current = todo.pop()
        if current is None or any(current is s for s in seen):
            continue
        seen.append(current)
        todo += [current.__cause__, current.__context__]
    return seen


def _redirects(url: URL) -> Exception:
    info = RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url)
    return TooManyRedirects(info, (), status=302, message="redirects")


@pytest.mark.parametrize(
    "raises",
    [
        # aiohttp's own wording for a connect timeout names the URL.
        lambda url: ConnectionTimeoutError(f"Connection timeout to host {url}"),
        _redirects,
        lambda url: InvalidURL(url),
        lambda url: ClientConnectionError(f"Cannot connect to {url}"),
    ],
    ids=["timeout", "redirects", "invalid-url", "connection"],
)
def test_no_exception_in_the_chain_carries_the_key(raises: Any) -> None:
    api = ShellyCloudControl(
        _Session(200, "{}", raises=raises), SERVER, FAKE_KEY  # type: ignore[arg-type]
    )
    with pytest.raises(ShellyCloudTransportError) as excinfo:
        asyncio.run(api.light_set("abc", on=True))

    err = excinfo.value
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    for link in _chain(err):
        assert FAKE_KEY not in str(link) and FAKE_KEY not in repr(link), type(link)


@pytest.mark.parametrize(
    "echo",
    [
        "{key}",
        "{quoted}",
        "{plus}",
        "{quoted_lower}",
    ],
)
def test_url_encoded_echoes_of_the_key_are_redacted(echo: str) -> None:
    """A key with ``+``, ``/`` and ``=`` changes shape when URL-encoded."""
    from urllib.parse import quote, quote_plus

    key = "Ab+cD/eF==gh i"  # noqa: S105 - fake
    rendered = echo.format(
        key=key,
        quoted=quote(key, safe=""),
        plus=quote_plus(key),
        quoted_lower=quote(key, safe="").lower(),
    )
    assert rendered != key or echo == "{key}"
    api = ShellyCloudControl(None, SERVER, key)  # type: ignore[arg-type]
    detail = api._refusal_detail(f'{{"error":"bad","echo":"{rendered}"}}')  # noqa: SLF001
    assert "<redacted>" in detail
    for form in (key, quote(key, safe=""), quote_plus(key)):
        assert form.lower() not in detail.lower()


# ── What counts as success on a command endpoint ─────────────────────


@pytest.mark.parametrize(
    ("body", "expected"),
    [("", {}), ("OK", {}), ('{"isok": true}', {"isok": True}), ("null", {})],
    ids=["empty", "plain-text", "json", "json-null"],
)
@pytest.mark.parametrize("endpoint", ["light", "cover", "switch"])
def test_any_2xx_is_success_whatever_the_body(endpoint: str, body: str, expected: Any) -> None:
    api = ShellyCloudControl(_Session(200, body), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    if endpoint == "light":
        result = asyncio.run(api.light_set("abc", on=True))
    elif endpoint == "switch":
        result = asyncio.run(api.switch_set("abc", on=True))
    else:
        result = asyncio.run(api.cover_set("abc", position="open"))
    assert result == expected


def test_a_204_is_success_too() -> None:
    api = ShellyCloudControl(_Session(204, ""), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    assert asyncio.run(api.light_set("abc", on=False)) == {}


def test_a_400_on_set_light_is_still_a_refusal() -> None:
    """Negative control: only the status changed from the plain-text case."""
    api = ShellyCloudControl(_Session(400, "OK"), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    with pytest.raises(ShellyCloudTransportError, match="HTTP 400"):
        asyncio.run(api.light_set("abc", on=True))


def test_a_metadata_read_still_insists_on_json() -> None:
    """A non-JSON body on a read is still an error — a ShellyCloudError, the
    one type the background lookups catch, not the decoder's ValueError."""
    api = ShellyCloudControl(_Session(200, "OK"), SERVER, FAKE_KEY)  # type: ignore[arg-type]
    with pytest.raises(ShellyCloudError):
        asyncio.run(api._post_json("/v2/devices/api/get", {}))  # noqa: SLF001
