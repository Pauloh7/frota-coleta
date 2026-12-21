"""HTTP downloads with curl_cffi (TLS/HTTP2 fingerprint of a Chrome browser)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

from curl_cffi import CurlHttpVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from . import metrics
from .proxies import Proxy, ProxyPool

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


class Fetcher(Protocol):
    async def fetch(self, url: str) -> Response: ...


async def report_proxy(pool: ProxyPool, proxy: Proxy, response: Response) -> Response:
    """Tells the pool how the proxy did. A 407 is the proxy's answer, not the site's."""
    if response.status == 407:
        response = Response(url=response.url, status=None, network_error="the proxy refused the credentials (407)")
    if response.status is None:
        pause = await pool.failed(proxy)
        response.network_error = proxy.scrub(f"through {proxy.name}: {response.network_error}")
        log.warning("proxy %s failed, not used for %.0f s", proxy.name, pause)
    else:
        await pool.ok(proxy)
    metrics.PROXY_REQUESTS.labels(proxy.name, "failed" if response.status is None else "ok").inc()
    return response


class HttpFetcher:
    def __init__(self, timeout_s: float = 20.0, impersonate: str = "chrome", proxies: ProxyPool | None = None):
        self.timeout_s = timeout_s
        self.impersonate = impersonate
        self.proxies = proxies
        # One session per way out, so cookies given to one address never show up at another.
        self.sessions: dict[str, AsyncSession] = {}

    def _session(self, proxy: Proxy | None) -> AsyncSession:
        name = proxy.name if proxy else ""
        if name not in self.sessions:
            self.sessions[name] = AsyncSession(
                impersonate=self.impersonate, timeout=self.timeout_s, proxy=proxy.url if proxy else None
            )
        return self.sessions[name]

    async def fetch(self, url: str) -> Response:
        if self.proxies is None:
            return await self._get(self._session(None), url)
        proxy = await self.proxies.pick()
        return await report_proxy(self.proxies, proxy, await self._get(self._session(proxy), url))

    async def _get(self, session: AsyncSession, url: str) -> Response:
        extra = {}
        if url.startswith("http://"):
            # Without TLS there is no ALPN, and curl would try HTTP/2 through Upgrade: h2c,
            # which servers like uvicorn refuse. Over https, HTTP/2 comes through ALPN.
            extra["http_version"] = CurlHttpVersion.V1_1
        try:
            r = await session.get(url, allow_redirects=True, **extra)
        except RequestException as e:
            return Response(url=url, status=None, network_error=f"{type(e).__name__}: {e}")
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
