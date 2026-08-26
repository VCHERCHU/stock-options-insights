"""Outbound HTTP that keeps its User-Agent.

Both upstreams this app depends on - Yahoo for prices, Nasdaq for the earnings
calendar - reject requests that arrive without a browser User-Agent. Yahoo answers
429 Too Many Requests.

On Cloudflare Workers, httpx runs on top of the platform's fetch, and fetch treats
`User-Agent` as a forbidden header: it is silently dropped. Measured against a
header echo from inside a Worker, an httpx request sent with a User-Agent arrives
as:

    host, accept-encoding, accept, x-forwarded-proto        <- no user-agent

so every price lookup failed with 429 while the identical request from a normal
Python process succeeded. The Workers-native fetch does preserve it, and the same
Yahoo call then returns 200.

Custom non-forbidden headers are unaffected either way - `x-api-key`,
`anthropic-version` and `content-type` all arrive intact - which is why the
Anthropic SDK needs none of this and keeps using httpx directly.

So: use the platform fetch when running on Workers, httpx everywhere else.
"""

from __future__ import annotations

import json as _json
from urllib.parse import urlencode

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DEFAULT_HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}

_workers_fetch = None
_probed = False


class FetchError(RuntimeError):
    """Transport-level failure: the request never produced a response."""


class Response:
    """The small slice of a response this app actually uses."""

    __slots__ = ("status_code", "text")

    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        return _json.loads(self.text)


def _platform_fetch():
    """The Workers fetch, or None when not running on Workers."""
    global _workers_fetch, _probed
    if not _probed:
        _probed = True
        try:
            from workers import fetch as wfetch  # type: ignore

            _workers_fetch = wfetch
        except Exception:
            _workers_fetch = None
    return _workers_fetch


def _with_params(url: str, params) -> str:
    if not params:
        return url
    return f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"


async def get(url: str, params=None, headers=None, timeout: float = 25.0) -> Response:
    """GET a URL, preserving the User-Agent on every runtime."""
    merged = dict(DEFAULT_HEADERS)
    if headers:
        merged.update(headers)
    full_url = _with_params(url, params)

    wfetch = _platform_fetch()
    if wfetch is not None:
        try:
            response = await wfetch(full_url, headers=merged)
            return Response(int(response.status), await response.text())
        except Exception as exc:  # network, DNS, abort
            raise FetchError(str(exc)) from exc

    import httpx

    try:
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=True, headers=merged
        ) as client:
            response = await client.get(full_url)
        return Response(response.status_code, response.text)
    except httpx.HTTPError as exc:
        raise FetchError(str(exc)) from exc


async def post_json(url: str, body, headers=None, timeout: float = 120.0) -> Response:
    """POST a JSON body. Used for the Anthropic Messages API.

    Deliberately does not send the browser User-Agent that `get` defaults to -
    that exists only to satisfy Yahoo and Nasdaq, and misrepresenting the client
    to an API we authenticate against would be wrong.
    """
    merged = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        merged.update(headers)
    payload = _json.dumps(body)

    wfetch = _platform_fetch()
    if wfetch is not None:
        try:
            response = await wfetch(url, method="POST", body=payload, headers=merged)
            return Response(int(response.status), await response.text())
        except Exception as exc:
            raise FetchError(str(exc)) from exc

    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.post(url, content=payload, headers=merged)
        return Response(response.status_code, response.text)
    except httpx.HTTPError as exc:
        raise FetchError(str(exc)) from exc
