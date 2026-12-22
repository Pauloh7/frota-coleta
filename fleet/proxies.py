"""The proxies the fleet leaves through, when `FLEET_PROXIES` names any.

Every request takes one at random among the healthy ones. One that fails is left alone for a
while, longer each time in a row, and the whole fleet knows (`fleet:proxy:{name}:down` in
Redis). With all of them down the request waits (`NoProxy`): it never goes out directly, which
would show the address the proxies are there to keep out of it.

They do not make the fleet faster. The pace is per site, whatever the way out (pacing.py), so
ten proxies ask for as many pages per minute as none. Getting around a site's limit by
multiplying addresses is not what they are for.

Credentials stay in this process. In Redis, metrics and logs a proxy is `host:port#abc123`,
where the last part tells apart the users of the same gateway.

A failure is only charged to the proxy when the error says it was the proxy (`blame_curl`,
`blame_chromium`): it could not be reached, or refused the credentials (407). When the proxy
answers that it could not reach the site (a CONNECT refused with 502, say), the site failed and the
proxy stays. A timeout is charged to neither: a proxy that does not answer and a site that does not
answer behind it look the same from here. The task is tried again, likely through another proxy.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from redis.asyncio import Redis

STREAK_TTL_S = 3600
SCHEMES = ("http", "https", "socks5", "socks5h")


# What curl says when it could not use the proxy (the codes of libcurl-errors).
CURL_PROXY_CODES = {5, 97}  # could not resolve the proxy; the proxy handshake failed
CHROMIUM_PROXY_ERRORS = (
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_PROXY_AUTH",
    "ERR_PROXY_CERTIFICATE_INVALID",
    "ERR_NO_SUPPORTED_PROXIES",
    "ERR_MANDATORY_PROXY_CONFIGURATION_FAILED",
)


def blame_curl(code: int | None, message: str) -> str | None:
    """Whose failure a curl error through a proxy was: "proxy", "site" or None (cannot tell)."""
    tunnel = re.search(r"CONNECT tunnel failed, response (\d+)", message)
    if tunnel:
        return "proxy" if tunnel.group(1) == "407" else "site"
    if code in CURL_PROXY_CODES or (code == 7 and " over proxy " in message):
        return "proxy"  # with a proxy, curl connects to it, never to the site
    if code == 28:
        return None
    return "site"


def blame_chromium(message: str) -> str | None:
    if any(name in message for name in CHROMIUM_PROXY_ERRORS):
        return "proxy"
    if "ERR_TUNNEL_CONNECTION_FAILED" in message:
        return "site"  # the proxy answered the CONNECT with an error: it could not reach the site
    if "ERR_TIMED_OUT" in message or "Timeout" in message:
        return None
    return "site"


class NoProxy(Exception):
    """Every proxy is down. `retry_in_s` is when the first one may be tried again."""

    def __init__(self, count: int, retry_in_s: float):
        super().__init__(f"all {count} proxies are down, the first one is back in {retry_in_s:.0f} s")
        self.retry_in_s = retry_in_s


@dataclass(frozen=True)
class Proxy:
    url: str = field(repr=False)
    server: str  # without the credentials
    name: str  # the only thing about it that leaves the process
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)

    @classmethod
    def parse(cls, url: str) -> Proxy:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            host = port = None
        if not host or not port or parts.scheme not in SCHEMES:
            # Without the value: it may carry a password, and this ends up in a log.
            raise ValueError(f"a proxy must be {'|'.join(SCHEMES)}://[user:password@]host:port")
        user = unquote(parts.username) if parts.username else None
        password = unquote(parts.password) if parts.password else None
        name = f"{host}:{port}" + (f"#{hashlib.sha256(user.encode()).hexdigest()[:6]}" if user else "")
        return cls(url, f"{parts.scheme}://{host}:{port}", name, user, password)

    def for_browser(self) -> dict[str, str]:
        """As Playwright takes it. Chromium knows no socks5h, and resolves names at the proxy anyway."""
        options = {"server": self.server.replace("socks5h://", "socks5://")}
        if self.username is not None:
            if self.server.startswith("socks5"):
                raise ValueError(f"proxy {self.name}: Chromium takes no SOCKS5 proxy with a password")
            options |= {"username": self.username, "password": self.password or ""}
        return options

    def scrub(self, text: str) -> str:
        """An error message without the credentials, in case the library repeated the address."""
        for secret in (self.url, self.password, self.username):
            if secret:
                text = text.replace(secret, "***")
        return text


class ProxyPool:
    def __init__(self, redis: Redis, urls: list[str], cooldown_s: float = 30.0, max_cooldown_s: float = 900.0):
        self.r = redis
        self.proxies = list({p.name: p for p in map(Proxy.parse, urls)}.values())
        self.cooldown_s = cooldown_s
        self.max_cooldown_s = max_cooldown_s

    @staticmethod
    def _key(proxy: Proxy, suffix: str) -> str:
        return f"fleet:proxy:{proxy.name}:{suffix}"

    async def pick(self) -> Proxy:
        async with self.r.pipeline(transaction=False) as p:
            for proxy in self.proxies:
                p.pttl(self._key(proxy, "down"))
            left_ms = await p.execute()
        healthy = [proxy for proxy, ms in zip(self.proxies, left_ms, strict=True) if ms <= 0]
        if not healthy:
            raise NoProxy(len(self.proxies), min(left_ms) / 1000)
        return random.choice(healthy)

    async def ok(self, proxy: Proxy) -> None:
        await self.r.delete(self._key(proxy, "streak"))

    async def failed(self, proxy: Proxy) -> float:
        """Leaves the proxy alone for a while. Returns for how many seconds."""
        streak = await self.r.incr(self._key(proxy, "streak"))
        await self.r.expire(self._key(proxy, "streak"), STREAK_TTL_S)
        pause = min(self.max_cooldown_s, self.cooldown_s * 2 ** (streak - 1))
        await self.r.set(self._key(proxy, "down"), "1", px=max(1, int(pause * 1000)))
        return pause
