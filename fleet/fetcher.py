"""HTTP downloads with curl_cffi (TLS/HTTP2 fingerprint of a Chrome browser)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from curl_cffi import CurlHttpVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from . import metrics
from .proxies import Proxy, ProxyPool, blame_curl

log = logging.getLogger("fleet.fetcher")


@dataclass
class Response:
    url: str
    status: int | None  # None = network failure, no response
    text: str = ""
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    network_error: str | None = None
    # Only from a browser session (browser.py): the pages it walked through, as rendered.
    pages: list[str] = field(default_factory=list)
    # For a network failure through a proxy: whose it was, "proxy", "site" or None (cannot tell).
    blame: str | None = None


class Fetcher(Protocol):
    async def fetch(self, url: str, headers: dict[str, str] | None = None) -> Response: ...


async def report_proxy(pool: ProxyPool, proxy: Proxy, response: Response) -> Response:
    """Tells the pool how the proxy did. A 407 is the proxy's answer, not the site's."""
    if response.status == 407:
        response = Response(
            url=response.url, status=None, network_error="the proxy refused the credentials (407)", blame="proxy"
        )
    if response.status is not None:
        await pool.ok(proxy)
        result = "ok"
    else:
        response.network_error = proxy.scrub(f"through {proxy.name}: {response.network_error}")
        if response.blame == "proxy":
            pause = await pool.failed(proxy)
            log.warning("proxy %s failed, not used for %.0f s", proxy.name, pause)
            result = "failed"
        else:  # the site, or nobody can tell: the proxy is neither put aside nor cleared
            result = "site failed" if response.blame == "site" else "unknown"
    metrics.PROXY_REQUESTS.labels(proxy.name, result).inc()
    return response


class HttpFetcher:
    def __init__(
        self,
        timeout_s: float = 20.0,
        impersonate: str = "chrome",
        proxies: ProxyPool | None = None,
        connections: int = 10,
    ):
        self.timeout_s = timeout_s
        # curl_cffi opens 10 at most unless told otherwise, and the other requests wait without a word.
        self.connections = connections
        self.impersonate = impersonate
        self.proxies = proxies
        # One session per way out, so cookies given to one address never show up at another.
        self.sessions: dict[str, AsyncSession] = {}
        # What a source keeps for a session (a form's token): it is only good with that session's cookies.
        self.memos: dict[str, dict[str, Any]] = {}

    def _session(self, proxy: Proxy | None, plain: bool = False) -> AsyncSession:
        """A request with its own headers (an API, see crossref.py) goes out as plain curl: a
        browser's TLS and client hints under another User-Agent would be a disguise."""
        name = ("plain:" if plain else "") + (proxy.name if proxy else "")
        if name not in self.sessions:
            self.sessions[name] = AsyncSession(
                impersonate=None if plain else self.impersonate,
                timeout=self.timeout_s,
                max_clients=self.connections,
                proxy=proxy.url if proxy else None,
            )
        return self.sessions[name]

    async def fetch(self, url: str, headers: dict[str, str] | None = None) -> Response:
        if self.proxies is None:
            return await self._request(self._session(None, bool(headers)), "GET", url, headers=headers)
        proxy = await self.proxies.pick()
        session = self._session(proxy, bool(headers))
        return await report_proxy(self.proxies, proxy, await self._request(session, "GET", url, proxy, headers))

    async def sticky(self) -> StickySession:
        """Several requests through one way out: a form's token and the request it guards."""
        return StickySession(self, await self.proxies.pick() if self.proxies else None)

    async def _request(
        self,
        session: AsyncSession,
        method: Literal["GET", "POST"],
        url: str,
        proxy: Proxy | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> Response:
        extra: dict = {"headers": headers} if headers else {}
        if json is not None:
            extra["json"] = json
        if url.startswith("http://"):
            # Without TLS there is no ALPN, and curl would try HTTP/2 through Upgrade: h2c,
            # which servers like uvicorn refuse. Over https, HTTP/2 comes through ALPN.
            extra["http_version"] = CurlHttpVersion.V1_1
        try:
            r = await session.request(method, url, allow_redirects=True, **extra)
        except RequestException as e:
            blame = blame_curl(getattr(e, "code", None), str(e)) if proxy else None
            return Response(url=url, status=None, network_error=f"{type(e).__name__}: {e}", blame=blame)
        return Response(
            url=url,
            status=r.status_code,
            text=r.text,
            content=r.content,
            headers={k.lower(): v for k, v in r.headers.items()},
        )

    async def close(self) -> None:
        for session in self.sessions.values():
            await session.close()


class StickySession:
    """Requests that must share cookies, through the same proxy. Each reports to the pool like `fetch`."""

    def __init__(self, fetcher: HttpFetcher, proxy: Proxy | None):
        self.fetcher, self.proxy = fetcher, proxy
        self.memo = fetcher.memos.setdefault(proxy.name if proxy else "", {})

    async def get(self, url: str, headers: dict[str, str] | None = None) -> Response:
        return await self._send("GET", url, headers)

    async def post_json(self, url: str, body: Any, headers: dict[str, str] | None = None) -> Response:
        return await self._send("POST", url, headers, body)

    async def _send(
        self, method: Literal["GET", "POST"], url: str, headers: dict[str, str] | None, body: Any = None
    ) -> Response:
        f = self.fetcher
        response = await f._request(f._session(self.proxy), method, url, self.proxy, headers, body)
        if self.proxy is not None and f.proxies is not None:
            response = await report_proxy(f.proxies, self.proxy, response)
        return response
