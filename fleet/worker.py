"""Worker: claims a task, downloads it, reads it, publishes the next tasks and decides the outcome.

Outcomes of a task:
- done: the page was read in full;
- retried: a failure that may pass (network, 5xx, incomplete page, block page), with
  exponential backoff and jitter, up to `max_attempts`;
- deferred: the site asked us to slow down (429), and the whole fleet pauses the domain and
  doubles the interval (see pacing.py); or every proxy is down (see proxies.py). The task
  comes back later without using up an attempt, up to `max_deferrals`;
- dead: a failure that trying again does not fix (unknown layout, a page that contradicts
  itself, a 404 for something the listing showed), or attempts used up. It is recorded with
  its reason and prevents an `ok` verdict. If its page came and the reader refused it, the page is
  kept (kept.py) and `fleet reread` reads it again; `fleet requeue-dead` asks the site again;
- lost: this worker stopped renewing the claim (it froze, or Redis was out of reach) and
  another one took the task. The new owner decides the outcome.

An exception in our own code counts as an attempt, so a bug ends up as a dead task with the
exception as its reason. A task that takes the worker process down with it never gets that
far: it dies after `max_deliveries`.

Shutdown (SIGTERM, when an autoscaler removes the worker): it claims nothing new, has
`shutdown_grace_s` to finish what it is doing, and hands the rest back to the queue.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import cast

from opentelemetry.trace import Status, StatusCode, get_current_span
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import kept, metrics, state, tracing
from .browser import Browser
from .config import Config
from .fetcher import Fetcher, HttpFetcher, Response
from .pacing import current_interval, domain, record_429, record_ok, wait_turn
from .proxies import NoProxy
from .queue import Claim, Queue
from .sources import SOURCES
from .sources.base import Blocked, BrowserSource, ReadError, SessionSource, Source
from .tasks import Task

log = logging.getLogger("fleet.worker")

PENDING_S = 5  # between readings of the queue size for the metrics


class Failure(Exception):
    def __init__(
        self,
        cls: str,
        detail: str,
        transient: bool,
        min_wait_s: float = 0.0,
        deferral: bool = False,
        page: Response | None = None,
    ):
        super().__init__(f"{cls}: {detail}")
        self.cls = cls
        self.detail = detail
        self.transient = transient
        self.min_wait_s = min_wait_s
        self.deferral = deferral  # the site's failure (429) or the proxies', not the task's
        self.page = page  # what the reader refused, to be read again once it is fixed


def _retry_after(response: Response) -> float | None:
    """Seconds from Retry-After, or None if the site did not send it (or sent an HTTP date)."""
    value = response.headers.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _classify_status(response: Response) -> str:
    if response.status is None:
        return "network"
    if response.status == 200:
        return "ok"
    if response.status == 429:
        return "429"
    if 500 <= response.status <= 599:
        return "5xx"
    if response.status == 404:
        return "404"
    return "other"


class Worker:
    def __init__(self, redis: Redis, queue: Queue, fetcher: Fetcher, config: Config, browser: Browser | None = None):
        self.r = redis
        self.queue = queue
        self.fetcher = fetcher
        self.browser = browser
        self.config = config
        self.in_progress: set[asyncio.Task[str]] = set()
        # One slot at a time looks for work: with none ready, all of them would ask Redis at once.
        self.claiming = asyncio.Lock()
        self.drained = False  # nothing left in the lanes, for `until_empty`

    def _backoff(self, attempts: int) -> float:
        base = min(self.config.backoff_max_s, self.config.backoff_base_s * 2**attempts)
        return base * (0.5 + random.random())

    async def _fetch(self, t: Task, source: Source) -> Response:
        """The page of the task, over plain HTTP or in the browser, or the failure to get it."""
        dom = domain(t.url)
        min_ms = max(self.config.domain_interval_ms, source.min_interval_ms)
        turns = 0

        async def turn() -> None:
            nonlocal turns
            with tracing.tracer().start_as_current_span(
                "wait for the turn", attributes={"server.address": dom}
            ) as span:
                waited = await wait_turn(self.r, dom, min_ms)
                span.set_attribute("fleet.waited_s", round(waited, 3))
            metrics.PACING_WAIT.labels(dom).observe(waited)
            turns += 1

        try:
            if t.kind in source.browser_kinds:
                if self.browser is None:
                    raise Failure("NoBrowser", f"{t.source}/{t.kind} needs one", transient=False)
                with tracing.tracer().start_as_current_span("browser session") as span:
                    response = await self.browser.browse(cast("BrowserSource", source), t, turn)
                    span.set_attribute("fleet.turns", turns)
            elif t.kind in getattr(source, "session_kinds", frozenset()):
                # A few requests that share cookies (a page, its form's token, the request it guards).
                with tracing.tracer().start_as_current_span("http session") as span:
                    http = await cast("HttpFetcher", self.fetcher).sticky()
                    response = await cast("SessionSource", source).exchange(t, http, turn)
                    span.set_attribute("fleet.turns", turns)
            else:
                await turn()
                start = time.perf_counter()
                with tracing.tracer().start_as_current_span("GET", attributes={"url.full": t.url}) as span:
                    headers = source.headers() if hasattr(source, "headers") else None
                    response = await (self.fetcher.fetch(t.url, headers) if headers else self.fetcher.fetch(t.url))
                    if response.status is not None:
                        span.set_attribute("http.response.status_code", response.status)
                metrics.LATENCY.labels(dom).observe(time.perf_counter() - start)
        except NoProxy as e:
            raise Failure("NoProxy", str(e), transient=True, min_wait_s=e.retry_in_s, deferral=True) from e
        # In a browser session only the last turn can have been refused: the refusal ends it.
        metrics.REQUESTS.labels(dom, "ok").inc(max(0, turns - 1))
        return await self._settle(response, dom, min_ms)

    async def _settle(self, response: Response, dom: str, min_ms: int) -> Response:
        """Learns the pace from the answer, and turns a bad one into the failure it is."""
        c = self.config
        result = _classify_status(response)
        metrics.REQUESTS.labels(dom, result).inc()

        if result == "ok":
            metrics.INTERVAL.labels(dom).set(await record_ok(self.r, dom, min_ms) / 1000)
            return response
        if result == "network":
            raise Failure("Network", response.network_error or "no response", transient=True)
        if result == "429":
            given = _retry_after(response)
            pause = await record_429(self.r, dom, given, min_ms, c.max_interval_ms, c.pause_429_s, c.max_pause_429_s)
            interval = await current_interval(self.r, dom, min_ms) / 1000
            metrics.INTERVAL.labels(dom).set(interval)
            log.warning("429 from %s: pausing %.0f s, then one request every %.1f s", dom, pause, interval)
            origin = "Retry-After" if given is not None else "no Retry-After, pause"
            raise Failure("RateLimit429", f"{origin} {pause:g}s", transient=True, min_wait_s=pause, deferral=True)
        if result == "5xx":
            raise Failure("Server5xx", f"status {response.status}", transient=True)
        # A 404 for a URL that came from the listing itself does not prove the item does not
        # exist: the site contradicts itself and someone needs to look.
        raise Failure(f"Status{response.status}", f"status {response.status} at {response.url}", transient=False)

    async def _execute(self, t: Task) -> None:
        source = SOURCES.get(t.source)
        if source is None:
            raise Failure("UnknownSource", t.source, transient=False)
        page: Response | None = None
        try:
            page = response = await self._fetch(t, source)
            # Reading can be heavy (a PDF of hundreds of pages): in a thread, so the loop keeps going.
            with tracing.tracer().start_as_current_span("read"):
                result = await asyncio.to_thread(source.read, t, response)
        except ReadError as e:
            metrics.READ_ERRORS.labels(t.kind, type(e).__name__).inc()
            if isinstance(e, Blocked):
                page = None  # the site's verification page: no reader will find the content there
            raise Failure(type(e).__name__, e.reason, transient=e.transient, page=page) from e
        except (Failure, RedisError):
            raise
        except Exception as e:
            log.exception("unexpected error at %s", t.url)
            raise Failure("UnexpectedError", f"{type(e).__name__}: {e}", transient=True, page=page) from e
        # Store what was read before publishing the next tasks: if the worker dies halfway, the
        # task comes back and repeats both (storing by id and publishing with dedupe duplicate nothing).
        with tracing.tracer().start_as_current_span("record") as span:
            span.set_attributes(tracing.attributes(items=len(result.items), new_tasks=len(result.new_tasks)))
            await state.record(self.r, t.run, result)
            parent = tracing.traceparent()
            for new in result.new_tasks:
                await self.queue.publish(new.model_copy(update={"parent": parent}))

    @asynccontextmanager
    async def _renewing(self, claim: Claim) -> AsyncIterator[None]:
        """Keeps the claim alive while the task runs, however long it takes."""

        async def beat() -> None:
            while True:
                await asyncio.sleep(self.queue.claim_timeout_ms / 3000)
                try:
                    if not await self.queue.renew(claim):
                        return
                except RedisError as e:
                    log.warning("could not renew the claim of %s: %s", claim.task.url, e)

        beating = asyncio.create_task(beat())
        try:
            yield
        finally:
            beating.cancel()
            with suppress(asyncio.CancelledError):
                await beating

    async def process(self, claim: Claim) -> str:
        t = claim.task
        span_attributes = tracing.attributes(
            run=t.run, source=t.source, kind=t.kind, lane=claim.lane, attempt=t.attempts + 1, delivery=claim.deliveries
        )
        with tracing.tracer().start_as_current_span(
            f"{t.source} {t.kind}", links=tracing.links(t.parent), attributes={**span_attributes, "url.full": t.url}
        ) as span:
            async with self._renewing(claim):
                outcome = await self._process(claim)
            span.set_attribute("fleet.outcome", outcome)
        metrics.TASKS.labels(t.kind, outcome).inc()
        return outcome

    @staticmethod
    def _trace_failure(f: Failure, outcome: str) -> None:
        span = get_current_span()
        span.set_attributes({"fleet.failure": f.cls, "fleet.failure_detail": f.detail[:500]})
        if outcome == "dead":
            span.set_status(Status(StatusCode.ERROR, str(f)[:500]))
        else:
            span.add_event(outcome, {"fleet.failure": f.cls})

    async def _kill(self, claim: Claim, reason: str) -> str:
        await self.queue.kill(claim, reason)
        log.warning("dead task: %s %s — %s", claim.task.kind, claim.task.url, reason)
        return "dead"

    async def _keep(self, t: Task, page: Response) -> None:
        limit = self.config.kept_pages_mb * 1024 * 1024
        if limit and not await self.queue.keep_page(t, await asyncio.to_thread(kept.pack, page), limit):
            log.warning("page not kept, the run already has %d MB of them: %s", self.config.kept_pages_mb, t.url)

    async def _process(self, claim: Claim) -> str:
        t = claim.task
        if claim.deliveries > self.config.max_deliveries:
            n = claim.deliveries - 1
            return await self._kill(claim, f"Undeliverable (after {n} deliveries): no worker survived it")
        f: Failure | None = None
        try:
            await self._execute(t)
        except Failure as e:
            f = e
        except RedisError:
            raise  # not the task's fault: it stays claimed and comes back after the timeout
        except Exception as e:
            log.exception("unexpected error at %s", t.url)
            f = Failure("UnexpectedError", f"{type(e).__name__}: {e}", transient=True)

        if not await self.queue.renew(claim):
            log.warning("lost the claim of %s to another worker", t.url)
            return "lost"
        if f:
            if f.deferral and t.deferrals + 1 < self.config.max_deferrals:
                outcome = "deferred"
            elif f.transient and not f.deferral and t.attempts + 1 < self.config.max_attempts:
                outcome = "retried"
            else:
                outcome = "dead"
            self._trace_failure(f, outcome)
            if outcome == "deferred":
                # Comes back after the domain's pause, spread out so they do not all return at once.
                wait = f.min_wait_s * (1 + random.random())
                await self.queue.reschedule(claim, str(f), wait, deferral=True)
                return outcome
            if outcome == "retried":
                await self.queue.reschedule(claim, str(f), max(f.min_wait_s, self._backoff(t.attempts)))
                return outcome
            if not f.transient:
                reason = str(f)
            elif f.deferral:
                reason = f"{f.cls} (after {t.deferrals + 1} deferrals): {f.detail}"
            else:
                reason = f"{f.cls} (after {t.attempts + 1} attempts): {f.detail}"
            if f.page:
                await self._keep(t, f.page)
            return await self._kill(claim, reason)
        await self.queue.done(claim)
        return "done"

    async def report_pending(self) -> None:
        """An idle worker reads the queue size anyway; a busy one would never tell it."""
        while True:
            with suppress(RedisError):
                metrics.PENDING.set(await self.queue.pending())
            await asyncio.sleep(PENDING_S)

    async def loop(self, consumer: str, until_empty: bool, stop: asyncio.Event) -> None:
        while not stop.is_set():
            async with self.claiming:
                if stop.is_set() or self.drained:
                    return
                await self.queue.release_scheduled()
                claim = await self.queue.claim(consumer, block_ms=200)
                if claim is None:
                    metrics.PENDING.set(await self.queue.pending())
                    # Its own lanes: a worker without a browser does not wait for the browser's tasks.
                    self.drained = until_empty and await self.queue.pending(self.queue.lanes) == 0
                    continue
            if stop.is_set():  # it arrived while this loop was already leaving
                await self.queue.hand_back(claim)
                return
            work = asyncio.create_task(self.process(claim))
            self.in_progress.add(work)
            try:
                await work
            except asyncio.CancelledError:
                await self.queue.hand_back(claim)
                raise
            except RedisError:
                # The outcome could not be recorded: the task stays claimed and a worker recovers
                # it after the claim timeout. It neither turns into a success nor disappears.
                log.exception("Redis error at %s", claim.task.url)
            finally:
                self.in_progress.discard(work)


async def run(
    redis: Redis,
    fetcher: Fetcher,
    config: Config,
    until_empty: bool = False,
    stop: asyncio.Event | None = None,
    name: str | None = None,
    browser: Browser | None = None,
) -> None:
    queue = Queue(redis, config.claim_timeout_ms, config.lanes, config.domain_interval_ms)
    await queue.setup()
    worker = Worker(redis, queue, fetcher, config, browser)
    stop = stop or asyncio.Event()
    base = name or f"{socket.gethostname()}-{os.getpid()}"
    loops = [asyncio.create_task(worker.loop(f"{base}-{i}", until_empty, stop)) for i in range(config.concurrency)]

    async def cancel_late() -> None:
        # Only the work, never a loop waiting on the queue: Redis could still deliver a task to
        # it after the cancellation, and nobody would know.
        await stop.wait()
        await asyncio.sleep(config.shutdown_grace_s)
        for work in list(worker.in_progress):
            work.cancel()

    stopper = asyncio.create_task(cancel_late())
    reporter = asyncio.create_task(worker.report_pending())
    try:
        finished, _ = await asyncio.wait(loops, return_when=asyncio.FIRST_EXCEPTION)
        for task in finished:
            if not task.cancelled():
                task.result()  # raises what broke the loop, if anything did
    finally:
        for task in (stopper, reporter, *loops):
            task.cancel()
        await asyncio.gather(stopper, reporter, *loops, return_exceptions=True)
