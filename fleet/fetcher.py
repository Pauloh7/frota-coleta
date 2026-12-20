"""HTTP downloads with curl_cffi (TLS/HTTP2 fingerprint of a Chrome browser)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from curl_cffi import CurlHttpVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException


@dataclass
class Response:
    url: str
    status: int | None  # None = network failure, no response
    text: str = ""
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    network_error: str | None = None


class Fetcher(Protocol):
    async def fetch(self, url: str) -> Response: ...


class HttpFetcher:
    def __init__(self, timeout_s: float = 20.0, impersonate: str = "chrome"):
        self.session = AsyncSession(impersonate=impersonate, timeout=timeout_s)

    async def fetch(self, url: str) -> Response:
        extra = {}
        if url.startswith("http://"):
            # Without TLS there is no ALPN, and curl would try HTTP/2 through Upgrade: h2c,
            # which servers like uvicorn refuse. Over https, HTTP/2 comes through ALPN.
            extra["http_version"] = CurlHttpVersion.V1_1
        try:
            r = await self.session.get(url, allow_redirects=True, **extra)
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
        await self.session.close()
