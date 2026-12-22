"""Leaving through proxies: real ones, small, on this machine."""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest

from fleet import state
from fleet.browser import Browser
from fleet.config import Config
from fleet.fetcher import HttpFetcher
from fleet.proxies import NoProxy, Proxy, ProxyPool, blame_chromium, blame_curl
from fleet.queue import Queue
from fleet.sources import SOURCES
from fleet.worker import run

from .conftest import serve, target_site
from .fake_evp import create_portal

USER, PASSWORD = "acme-user", "s3cret-pass"
FAST = Config(
    domain_interval_ms=1, backoff_base_s=0.01, backoff_max_s=0.05, max_attempts=5, pause_429_s=0.05, concurrency=4
)
DEAD = f"http://{USER}:{PASSWORD}@127.0.0.1:9"  # nobody listens there


class ForwardProxy:
    """Forwards plain HTTP (one request per connection) and asks for a password."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.url = ""

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            method, target, _ = head[0].split(" ")
            headers = dict(h.split(": ", 1) for h in head[1:] if h)
            lower = {k.lower(): v for k, v in headers.items()}
            expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            if lower.get("proxy-authorization") != expected:
                writer.write(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=x\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return
            body = await reader.readexactly(int(lower.get("content-length", 0)))
            parts = urlsplit(target)
            path = parts.path + (f"?{parts.query}" if parts.query else "")
            self.paths.append(path)
            kept = [f"{k}: {v}" for k, v in headers.items() if not k.lower().startswith(("proxy-", "connection"))]
            try:
                up_reader, up_writer = await asyncio.open_connection(parts.hostname, parts.port)
            except OSError:  # as a real proxy does when it cannot reach the site
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            request = "\r\n".join([f"{method} {path} HTTP/1.1", *kept, "Connection: close", "", ""])
            up_writer.write(request.encode("latin-1") + body)
            writer.write(await up_reader.read())
            up_writer.close()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the browser opens connections it does not use
        finally:
            writer.close()


@asynccontextmanager
async def forward_proxies(count: int):
    proxies, servers = [], []
    for _ in range(count):
        proxy = ForwardProxy()
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        proxy.url = f"http://{USER}:{PASSWORD}@127.0.0.1:{server.sockets[0].getsockname()[1]}"
        proxies.append(proxy)
        servers.append(server)
    try:
        yield proxies
    finally:
        for server in servers:
            server.close()


async def collect(redis, pool: ProxyPool, base: str, config: Config = FAST) -> dict:
    queue = Queue(redis)
    await queue.setup()
    run_id = await state.create_run(redis, queue, SOURCES["notices"], url=f"{base}/notices")
    fetcher = HttpFetcher(timeout_s=10, proxies=pool)
    try:
        await asyncio.wait_for(run(redis, fetcher, config, until_empty=True), timeout=60)
    finally:
        await fetcher.close()
    return await state.verdict(redis, queue, run_id)


async def test_every_request_leaves_through_a_proxy(redis):
    async with forward_proxies(2) as proxies:
        with target_site(60) as (base, app):
            v = await collect(redis, ProxyPool(redis, [p.url for p in proxies]), base)
        assert v["status"] == "ok", v
        assert len(proxies[0].paths) + len(proxies[1].paths) == sum(app.state.counts.values()) > 60
        assert all(p.paths for p in proxies)


async def test_a_dead_proxy_is_put_aside_and_the_run_ends_ok(redis, caplog):
    caplog.set_level(logging.DEBUG)
    async with forward_proxies(1) as (alive,):
        pool = ProxyPool(redis, [DEAD, alive.url])
        with target_site(60) as (base, _):
            v = await collect(redis, pool, base)
    assert v["status"] == "ok", v
    dead = next(p for p in pool.proxies if p.name.startswith("127.0.0.1:9#"))
    assert await redis.pttl(f"fleet:proxy:{dead.name}:down") > 0
    assert {(await pool.pick()).name for _ in range(30)} == {p.name for p in pool.proxies if p is not dead}
    assert f"proxy {dead.name} failed" in caplog.text


async def test_with_every_proxy_down_nothing_goes_out_directly(redis):
    config = Config(**{**FAST.__dict__, "max_deferrals": 2})
    pool = ProxyPool(redis, [DEAD], cooldown_s=0.2, max_cooldown_s=0.2)
    with target_site(60) as (base, app):
        v = await collect(redis, pool, base, config)
    assert v["status"] == "error" and not app.state.counts, v


async def test_a_wrong_password_is_the_proxys_failure_not_the_sites(redis):
    async with forward_proxies(1) as (proxy,):
        fetcher = HttpFetcher(timeout_s=5, proxies=ProxyPool(redis, [proxy.url.replace(PASSWORD, "wr0ng-pass")]))
        response = await fetcher.fetch("http://127.0.0.1:9/")
        assert response.status is None and "407" in response.network_error
        with pytest.raises(NoProxy):
            await fetcher.fetch("http://127.0.0.1:9/")
        await fetcher.close()


async def test_more_proxies_do_not_ask_for_more_pages_per_minute(redis):
    config = Config(**{**FAST.__dict__, "domain_interval_ms": 50, "concurrency": 8})
    async with forward_proxies(4) as proxies:
        with target_site(20) as (base, app):
            start = time.perf_counter()
            v = await collect(redis, ProxyPool(redis, [p.url for p in proxies]), base, config)
            took = time.perf_counter() - start
    assert v["status"] == "ok", v
    assert took >= (sum(app.state.counts.values()) - 1) * 0.05


async def test_the_browser_leaves_through_the_proxy_too(redis, monkeypatch):
    source = SOURCES["ncevp"]
    app = create_portal(23)
    async with forward_proxies(1) as (proxy,):
        pool = ProxyPool(redis, [proxy.url])
        browser = Browser(timeout_s=10, proxies=pool)
        with serve(app) as base:
            monkeypatch.setattr(source, "base", base)
            task = source.seed("r1", status="open")[0]
            try:
                response = await browser.browse(source, task, lambda: asyncio.sleep(0))
            finally:
                await browser.close()
    assert response.status == 200, response.network_error
    assert len(source.read(task, response).listed) == 23
    seen = [p for p in proxy.paths if p.startswith(("/solicitations", "/_services"))]
    assert len(seen) == sum(app.state.requests.values()) + 1  # the file itself is not counted there


async def test_the_browser_with_a_dead_proxy_reaches_nothing(redis, monkeypatch):
    app = create_portal(4)
    browser = Browser(timeout_s=10, proxies=ProxyPool(redis, [DEAD]))
    with serve(app) as base:
        monkeypatch.setattr(SOURCES["ncevp"], "base", base)
        task = SOURCES["ncevp"].seed("r1", status="open")[0]
        try:
            response = await browser.browse(SOURCES["ncevp"], task, lambda: asyncio.sleep(0))
            assert response.status is None and "PROXY" in response.network_error
            with pytest.raises(NoProxy):
                await browser.browse(SOURCES["ncevp"], task, lambda: asyncio.sleep(0))
        finally:
            await browser.close()
    assert not app.state.requests


async def test_credentials_never_leave_the_process(redis, caplog):
    caplog.set_level(logging.DEBUG)
    config = Config(**{**FAST.__dict__, "max_deferrals": 1, "proxies": (DEAD,)})
    pool = ProxyPool(redis, [DEAD], cooldown_s=0.05, max_cooldown_s=0.05)
    with target_site(20) as (base, _):
        v = await collect(redis, pool, base, config)
    stored = []
    for key in await redis.keys("*"):
        kind = await redis.type(key)
        read = {
            "string": redis.get,
            "hash": redis.hgetall,
            "set": redis.smembers,
            "zset": lambda k: redis.zrange(k, 0, -1),
            "stream": redis.xrange,
        }[kind]
        stored.append((key, await read(key)))
    everything = "\n".join(map(str, (v, stored, config, pool.proxies, caplog.text)))
    assert "127.0.0.1:9#" in everything  # the proxy is named
    assert USER not in everything and PASSWORD not in everything


async def test_the_pause_doubles_up_to_the_ceiling_and_a_success_resets_it(redis):
    pool = ProxyPool(redis, [DEAD], cooldown_s=10, max_cooldown_s=35)
    proxy = pool.proxies[0]
    assert [await pool.failed(proxy) for _ in range(4)] == [10, 20, 35, 35]
    with pytest.raises(NoProxy) as e:
        await pool.pick()
    assert 30 < e.value.retry_in_s <= 35
    await pool.ok(proxy)
    assert await pool.failed(proxy) == 10


@pytest.mark.parametrize("url", ["host:8080", "http://u:p4ss@host", "ftp://u:p4ss@host:21", "http://u:p4ss@host:port"])
def test_a_malformed_proxy_is_refused_without_repeating_it(url):
    with pytest.raises(ValueError) as e:
        Proxy.parse(url)
    assert "p4ss" not in str(e.value)


def test_what_chromium_gets():
    assert Proxy.parse("socks5h://host:1080").for_browser() == {"server": "socks5://host:1080"}
    proxy = Proxy.parse("http://us%40er:p%3Ass@host:8080")
    assert proxy.for_browser() == {"server": "http://host:8080", "username": "us@er", "password": "p:ss"}
    with pytest.raises(ValueError, match="SOCKS5"):
        Proxy.parse("socks5://u:p4ss@host:1080").for_browser()


# Whose failure it was


async def refusing_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """A proxy that cannot reach any site: CONNECT answered with 502."""
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    await writer.drain()
    writer.close()


async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await asyncio.sleep(30)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def is_down(redis, pool: ProxyPool) -> bool:
    return await redis.pttl(f"fleet:proxy:{pool.proxies[0].name}:down") > 0


async def test_a_site_that_is_down_does_not_put_the_proxy_aside(redis):
    async with forward_proxies(1) as (proxy,):
        pool = ProxyPool(redis, [proxy.url])
        fetcher = HttpFetcher(timeout_s=5, proxies=pool)
        response = await fetcher.fetch("http://127.0.0.1:9/notices")  # nobody listens there
        await fetcher.close()
    assert response.status == 502  # the proxy's answer, which the worker handles as a 5xx of the site
    assert not await is_down(redis, pool)


@pytest.mark.parametrize(("handler", "blame"), [(refusing_connect, "site"), (silent, None)])
async def test_over_https_only_an_error_of_the_proxy_puts_it_aside(redis, handler, blame):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    pool = ProxyPool(redis, [f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"])
    fetcher = HttpFetcher(timeout_s=2, proxies=pool)
    try:
        response = await fetcher.fetch("https://example.invalid/")
    finally:
        await fetcher.close()
        server.close()
    assert response.status is None and response.blame == blame, response.network_error
    assert not await is_down(redis, pool)
    assert await pool.pick()  # still there for the next request


async def test_the_browser_does_not_blame_the_proxy_for_the_site(redis, monkeypatch):
    async with forward_proxies(1) as (proxy,):
        pool = ProxyPool(redis, [proxy.url])
        browser = Browser(timeout_s=5, proxies=pool)
        monkeypatch.setattr(SOURCES["ncevp"], "base", f"http://127.0.0.1:{free_port()}")  # Chromium refuses :9
        task = SOURCES["ncevp"].seed("r1", status="open")[0]
        try:
            response = await browser.browse(SOURCES["ncevp"], task, lambda: asyncio.sleep(0))
        finally:
            await browser.close()
    assert response.status == 502
    assert not await is_down(redis, pool)


# The messages are the ones curl_cffi 0.13 and Chromium 149 gave on 21/12/2026.
CURL = [
    (7, "curl: (7) Failed to connect to example.com:443 over proxy 127.0.0.1 after 17 ms: Could not connect", "proxy"),
    (5, "curl: (5) Could not resolve proxy: no-such-proxy.invalid (Domain name not found)", "proxy"),
    (7, "curl: (7) CONNECT tunnel failed, response 502.", "site"),
    (56, "curl: (56) CONNECT tunnel failed, response 407", "proxy"),
    (28, "curl: (28) Connection timed out after 3008 milliseconds.", None),
    (35, "curl: (35) TLS connect error", "site"),
]
CHROMIUM = [
    ("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://example.com/", "proxy"),
    ("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://example.com/", "site"),
    ("Page.goto: Timeout 4000ms exceeded.", None),
    ("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://example.com/", "site"),
]


@pytest.mark.parametrize(("code", "message", "blame"), CURL)
def test_whose_failure_a_curl_error_is(code, message, blame):
    assert blame_curl(code, message) == blame


@pytest.mark.parametrize(("message", "blame"), CHROMIUM)
def test_whose_failure_a_chromium_error_is(message, blame):
    assert blame_chromium(message) == blame
