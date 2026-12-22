"""A real browser (Playwright, Chromium), only for the pages plain HTTP cannot read.

A source names the kinds of task that need it in `browser_kinds` and says, in `browse`, what
to do on the page: open it, click through it, download. It returns one `Response`, read by
`read` like any other, so the browser changes how a page is reached and nothing about how it
is trusted.

- Every step that makes the site work (open, click, download) waits for the domain's turn, the
  same one plain HTTP waits for.
- A refusal of the site during the session, on the page or on what its scripts ask for, ends
  it with that status, at once and not when the step times out: a 429 pauses the fleet here
  too, and is not mistaken for a layout that changed.
- What does not show up in time is an `IncompletePage`, tried again and then recorded as such.
- The browser says what it is: the User-Agent of headless Chromium is left as it comes. A site
  that refuses it is a site this does not read.

Chromium only starts with the first task that needs it. Each session has its own context, so
its cookies die with it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import metrics
from .fetcher import Response, report_proxy
from .proxies import Proxy, ProxyPool, blame_chromium
from .sources.base import IncompletePage
from .tasks import Task

if TYPE_CHECKING:
    from playwright.async_api import Page
    from playwright.async_api import Response as PageResponse

    from .sources.base import BrowserSource

Turn = Callable[[], Awaitable[None]]


class Refused(Exception):
    def __init__(self, status: int, headers: dict[str, str]):
        super().__init__(f"status {status}")
        self.status = status
        self.headers = headers


def _first_line(e: Exception) -> str:
    return str(e).strip().split("\n", 1)[0]


class PacedPage:
    """What a source may do on a page. Nothing here reaches the site without waiting for its turn."""

    def __init__(self, page: Page, turn: Turn, timeout_s: float):
        self._page = page
        self._turn = turn
        self._timeout_ms = timeout_s * 1000
        self._refusal: Refused | None = None
        self._refused = asyncio.Event()
        self._host = ""
        page.on("response", self._watch)

    def _watch(self, response: PageResponse) -> None:
        """Only what carries data counts: an icon missing from the site refuses nothing."""
        if response.status < 400 or response.request.resource_type not in ("document", "xhr", "fetch"):
            return
        if urlsplit(response.url).netloc == self._host and self._refusal is None:
            self._refusal = Refused(response.status, dict(response.headers))
            self._refused.set()

    def _check(self) -> None:
        if self._refusal:
            raise self._refusal

    async def open(self, url: str) -> None:
        self._host = urlsplit(url).netloc
        await self._turn()
        await self._page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        self._check()

    async def click(self, selector: str) -> None:
        self._check()
        await self._turn()
        await self._step(f"{selector!r} to click", self._page.locator(selector).click(timeout=self._timeout_ms))

    async def wait(self, what: str, js: str, arg: Any = None) -> None:
        """Waits until the function `js` returns true on the page. `what` names it in the error."""
        await self._step(what, self._page.wait_for_function(js, arg=arg, timeout=self._timeout_ms))

    async def html(self) -> str:
        content = await self._page.content()
        self._check()
        return content

    async def download(self, selector: str) -> bytes:
        """Clicks and returns the file the site sends back."""
        self._check()
        await self._turn()

        async def file() -> bytes:
            async with self._page.expect_download(timeout=self._timeout_ms) as waiting:
                await self._page.locator(selector).click(timeout=self._timeout_ms)
            path = await (await waiting.value).path()
            return await asyncio.to_thread(Path(path).read_bytes)

        return await self._step(f"the file of {selector!r}", file())

    async def _step(self, what: str, doing: Awaitable[Any]) -> Any:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        # The refusal explains whatever failed after it, so it comes first, and nothing waits for
        # what a refused request will not bring.
        step = asyncio.ensure_future(doing)
        refused = asyncio.ensure_future(self._refused.wait())
        try:
            await asyncio.wait((step, refused), return_when=asyncio.FIRST_COMPLETED)
            self._check()
            result = await step
        except PlaywrightTimeout as e:
            self._check()
            raise IncompletePage(f"{what}: not on the page after {self._timeout_ms / 1000:g} s") from e
        except PlaywrightError as e:
            self._check()
            if "net::" in str(e) or self._page.is_closed():
                raise
            raise IncompletePage(f"{what}: {_first_line(e)}") from e  # the page is not the one we know
        finally:
            for waiting in (step, refused):
                waiting.cancel()
            await asyncio.gather(step, refused, return_exceptions=True)
        self._check()
        return result


class Browser:
    def __init__(self, timeout_s: float = 30.0, sessions: int = 1, proxies: ProxyPool | None = None):
        self.timeout_s = timeout_s
        self.proxies = proxies
        self._slots = asyncio.Semaphore(sessions)  # each session is a few hundred MB of Chromium
        self._starting = asyncio.Lock()
        self._playwright: Any = None
        self._chromium: Any = None

    async def _started(self) -> Any:
        async with self._starting:
            if self._chromium is None or not self._chromium.is_connected():
                from playwright.async_api import async_playwright  # imported here: most tasks never need it

                if self._playwright is None:
                    self._playwright = await async_playwright().start()
                self._chromium = await self._playwright.chromium.launch()
            return self._chromium

    async def browse(self, source: BrowserSource, task: Task, turn: Turn) -> Response:
        async with self._slots:
            proxy = await self.proxies.pick() if self.proxies else None
            start = time.perf_counter()
            try:
                response = await self._session(source, task, turn, proxy)
            finally:
                metrics.BROWSER_SESSION.labels(source.name).observe(time.perf_counter() - start)
        return await report_proxy(self.proxies, proxy, response) if self.proxies and proxy else response

    async def _session(self, source: BrowserSource, task: Task, turn: Turn, proxy: Proxy | None) -> Response:
        from playwright.async_api import Error as PlaywrightError

        options: dict[str, Any] = dict(source.browser_options)
        if proxy:
            options["proxy"] = proxy.for_browser()
        try:
            context = await (await self._started()).new_context(**options)
            try:
                page = PacedPage(await context.new_page(), turn, self.timeout_s)
                return await source.browse(task, page)
            finally:
                await context.close()
        except Refused as e:
            return Response(url=task.url, status=e.status, headers=e.headers)
        except PlaywrightError as e:  # the network, or Chromium itself went away
            blame = blame_chromium(str(e)) if proxy else None
            return Response(
                url=task.url, status=None, network_error=f"{type(e).__name__}: {_first_line(e)}", blame=blame
            )

    async def close(self) -> None:
        if self._chromium is not None:
            await self._chromium.close()
        if self._playwright is not None:
            await self._playwright.stop()
