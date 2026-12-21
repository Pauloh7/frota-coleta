"""The whole fleet against the target site: queue, several workers, pacing, retries and verdict.

In the `ok` scenarios, every collected item is compared field by field with the data the site
generated. In the others, the verdict must never be `ok`.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from fleet import metrics, state
from fleet.config import Config
from fleet.fetcher import HttpFetcher
from fleet.queue import RUNS, Queue
from fleet.sources import SOURCES
from fleet.tasks import Task
from fleet.worker import run
from target_site.app import Faults, generate_notices

from .conftest import target_site

FAST = Config(
    domain_interval_ms=1,
    backoff_base_s=0.01,
    backoff_max_s=0.2,
    max_attempts=15,
    claim_timeout_ms=30_000,
    concurrency=4,
)


async def collect(redis, base: str, workers: int = 3, config: Config = FAST, before=None) -> dict:
    queue = Queue(redis, config.claim_timeout_ms)
    await queue.setup()
    run_id = await state.create_run(redis, queue, SOURCES["notices"], url=f"{base}/notices")
    if before:
        await before(queue, run_id)
    fetchers = [HttpFetcher(timeout_s=10) for _ in range(workers)]
    try:
        await asyncio.wait_for(
            asyncio.gather(*(run(redis, f, config, until_empty=True, name=f"w{i}") for i, f in enumerate(fetchers))),
            timeout=120,
        )
    finally:
        for f in fetchers:
            await f.close()
    v = await state.verdict(redis, queue, run_id)
    v["items"] = await state.items(redis, run_id)
    return v


def expected(count: int) -> list[dict]:
    return sorted(
        ({**n, "amount": f"{Decimal(n['amount']):.2f}"} for n in generate_notices(count, seed=7)),
        key=lambda n: int(n["id"]),
    )


async def test_without_faults_collects_everything_equal_to_the_source(redis):
    with target_site(130) as (base, _):
        v = await collect(redis, base)
    assert v["status"] == "ok", v
    assert v["items"] == expected(130)


async def test_transient_faults_end_ok_and_equal_to_the_source(redis):
    faults = Faults(rate_limit_rps=300, p_5xx=0.2, p_truncate=0.3, p_block=0.1)
    with target_site(130, faults) as (base, app):
        v = await collect(redis, base)
        counts = dict(app.state.counts)
    assert v["status"] == "ok", v
    assert v["items"] == expected(130)
    # The faults really happened: the test did not pass by luck of having none.
    assert counts.get("503", 0) > 0 and counts.get("block", 0) > 0
    assert counts.get("listing_truncated", 0) > 0


async def test_site_limit_without_retry_after_ends_ok_without_using_attempts(redis, caplog):
    # Like the Apache at diariomunicipal.com.br on 20/12/2026: 429 without Retry-After, and a
    # client that goes over the limit is banned for a while. All workers share one IP (127.0.0.1).
    faults = Faults(rate_limit_rps=40, retry_after=False, penalty_s=0.3)
    config = Config(**{**FAST.__dict__, "max_attempts": 2, "pause_429_s": 0.2, "max_pause_429_s": 1.0})
    with target_site(130, faults) as (base, app):
        v = await collect(redis, base, config=config)
        counts = dict(app.state.counts)
    assert v["status"] == "ok", v
    assert v["items"] == expected(130)
    assert counts.get("429", 0) > 0  # the limit was really hit
    assert sum("429 from" in r.getMessage() for r in caplog.records) == counts["429"]
    # The pacing learned: each time the site refuses, the 12 requests in flight (3 workers × 4)
    # come back with 429, but the fleet stops and slows down instead of insisting during the ban.
    # In the first real run (fixed 1 s pause) there were 956 refusals for 486 good responses.
    # Measured here on 21/12/2026, for 137 good ones: 35 to 70 refusals, and about 400 when the
    # fleet just waits a fixed 20 ms and insists.
    assert counts["429"] < counts["listing"] + counts["detail"], counts


async def test_changed_layout_never_ends_ok(redis):
    with target_site(130, Faults(layout_v2_from=3)) as (base, _):
        v = await collect(redis, base)
    assert v["status"] == "incomplete", v
    assert v["listed"] == 40 and v["announced_total"] == 130
    assert v["dead_by_reason"] == {"UnknownStructure": 5}


async def test_permanent_block_is_an_error(redis):
    config = Config(**{**FAST.__dict__, "max_attempts": 3})
    with target_site(130, Faults(p_block=1.0)) as (base, _):
        v = await collect(redis, base, config=config)
    assert v["status"] == "error", v
    assert v["dead_by_reason"] == {"Blocked (after 3 attempts)": 1}


async def test_empty_site_with_the_message_is_confirmed_empty(redis):
    with target_site(0) as (base, _):
        v = await collect(redis, base)
    assert v["status"] == "confirmed_empty", v


async def test_task_stuck_on_a_dead_worker_is_recovered(redis):
    config = Config(**{**FAST.__dict__, "claim_timeout_ms": 300})

    async def worker_that_dies(queue: Queue, run_id: str) -> None:
        # Claims the first page and "dies" without acknowledging it.
        assert await queue.claim("dead", block_ms=10)

    with target_site(130) as (base, _):
        v = await collect(redis, base, config=config, before=worker_that_dies)
    assert v["status"] == "ok", v
    assert v["items"] == expected(130)


async def test_listed_notice_returning_404_prevents_ok(redis):
    async def ghost_notice(queue: Queue, run_id: str) -> None:
        await queue.publish(Task(run=run_id, kind="detail", url=f"{base}/notices/999999"))

    with target_site(130) as (base, _):
        v = await collect(redis, base, before=ghost_notice)
    assert v["status"] == "incomplete", v
    assert v["dead_by_reason"] == {"Status404": 1}


async def test_reading_longer_than_the_claim_timeout_happens_once(redis, monkeypatch):
    # The PDF of the real run: 42 s of parsing against a 30 s timeout, so it was downloaded twice.
    source, read = SOURCES["notices"], SOURCES["notices"].read
    listings = []

    def slow_read(task, response):
        if task.kind == "listing":
            listings.append(task.url)
            end = time.perf_counter() + 3  # busy, like a parser, and not asleep
            while time.perf_counter() < end:
                pass
        return read(task, response)

    monkeypatch.setattr(source, "read", slow_read)
    # Not shorter: the busy thread holds the GIL, and a loaded machine may delay a renewal by 1 s.
    config = Config(**{**FAST.__dict__, "claim_timeout_ms": 1500})
    with target_site(20) as (base, _):
        v = await collect(redis, base, config=config)
    assert v["status"] == "ok", v
    assert len(listings) == 1


async def test_bug_in_our_code_ends_as_a_dead_task_with_the_exception(redis, monkeypatch):
    source, read = SOURCES["notices"], SOURCES["notices"].read

    def buggy_read(task, response):
        if task.url.endswith("/notices/7"):
            raise KeyError("amount")
        return read(task, response)

    monkeypatch.setattr(source, "read", buggy_read)
    config = Config(**{**FAST.__dict__, "max_attempts": 3})
    with target_site(20) as (base, _):
        v = await collect(redis, base, config=config)
    assert v["status"] == "incomplete", v
    assert v["dead_by_reason"] == {"UnexpectedError (after 3 attempts)": 1}


async def test_task_that_kills_every_worker_is_given_up_on(redis):
    config = Config(**{**FAST.__dict__, "claim_timeout_ms": 500, "max_deliveries": 3})

    async def three_deaths(queue: Queue, run_id: str) -> None:
        for i in range(3):
            assert await queue.claim(f"dead-{i}", block_ms=10)
            await asyncio.sleep(0.6)

    with target_site(20) as (base, app):
        v = await collect(redis, base, config=config, before=three_deaths)
    assert v["status"] == "error", v
    assert v["dead_by_reason"] == {"Undeliverable (after 3 deliveries)": 1}
    assert not app.state.counts  # it was not even tried a fourth time


async def test_dead_tasks_requeued_after_the_fix_complete_the_run(redis):
    with target_site(130, Faults(layout_v2_from=3)) as (base, app):
        v = await collect(redis, base)
        assert v["status"] == "incomplete" and v["dead_tasks"] == 5, v
        app.state.faults.layout_v2_from = None  # "the reader was fixed"
        queue = Queue(redis, FAST.claim_timeout_ms)
        assert await queue.requeue_dead(v["run"], only="UnknownStructure") == 5
        assert (await state.verdict(redis, queue, v["run"]))["status"] == "running"
        fetcher = HttpFetcher(timeout_s=10)
        await asyncio.wait_for(run(redis, fetcher, FAST, until_empty=True), timeout=60)
        await fetcher.close()
    assert (await state.verdict(redis, queue, v["run"]))["status"] == "ok"
    assert await state.items(redis, v["run"]) == expected(130)


async def test_purge_leaves_nothing_of_old_runs_and_spares_the_others(redis):
    # A run with dead tasks and checks fills every kind of key.
    with target_site(130, Faults(layout_v2_from=3)) as (base, _):
        old = (await collect(redis, base))["run"]
        recent = (await collect(redis, base))["run"]
    queue = Queue(redis)
    unfinished = await state.create_run(redis, queue, SOURCES["notices"], url="http://target/notices")
    week = 7 * 24 * 3600
    for r in (old, unfinished):
        await redis.zadd(RUNS, {r: time.time() - week - 1})
    before = {k async for k in redis.scan_iter(f"fleet:run:{recent}:*")}
    assert await queue.purge_runs(week) == [old]
    assert [k async for k in redis.scan_iter(f"fleet:run:{old}:*")] == []
    assert {k async for k in redis.scan_iter(f"fleet:run:{recent}:*")} == before
    assert (await state.verdict(redis, queue, unfinished))["status"] == "running"
    assert await redis.zscore(RUNS, old) is None


class StuckFetcher:
    """Never answers, like a site that hangs or a domain on a long pause."""

    def __init__(self):
        self.asked = asyncio.Event()

    async def fetch(self, url):
        self.asked.set()
        await asyncio.Event().wait()


async def test_shutdown_hands_back_what_does_not_finish_in_time(redis):
    config = Config(**{**FAST.__dict__, "shutdown_grace_s": 0.1})
    with target_site(130) as (base, _):

        async def worker_shut_down_halfway(queue: Queue, run_id: str) -> None:
            stop, fetcher = asyncio.Event(), StuckFetcher()
            worker = asyncio.create_task(run(redis, fetcher, config, stop=stop, name="leaving"))
            await fetcher.asked.wait()
            stop.set()
            await asyncio.wait_for(worker, timeout=5)
            # Back at once, not after the 30 s of the claim timeout, and with a clean record.
            again = await queue.claim("next", block_ms=10)
            assert (again.deliveries, again.task.attempts) == (1, 0)
            assert await queue.hand_back(again)

        v = await collect(redis, base, config=config, before=worker_shut_down_halfway)
    assert v["status"] == "ok", v
    assert v["items"] == expected(130)


async def test_shutdown_lets_the_task_in_progress_finish(redis, monkeypatch):
    source, read = SOURCES["notices"], SOURCES["notices"].read
    stop = asyncio.Event()
    running = asyncio.get_running_loop()

    def read_and_stop(task, response):
        running.call_soon_threadsafe(stop.set)
        time.sleep(0.3)
        return read(task, response)

    monkeypatch.setattr(source, "read", read_and_stop)
    queue = Queue(redis)
    await queue.setup()
    with target_site(20) as (base, app):
        run_id = await state.create_run(redis, queue, source, url=f"{base}/notices")
        fetcher = HttpFetcher(timeout_s=10)
        await asyncio.wait_for(run(redis, fetcher, FAST, stop=stop), timeout=10)
        await fetcher.close()
    v = await state.verdict(redis, queue, run_id)
    assert app.state.counts == {"listing": 1}  # it took nothing new
    assert (v["listed"], v["open_tasks"]) == (20, 20)  # and the listing it had was recorded


async def test_the_pending_metric_follows_the_queue_while_the_workers_are_busy(redis, monkeypatch):
    # The dashboard showed 1 during a whole run with thousands of tasks left (21/12/2026): only
    # an idle worker set the number.
    monkeypatch.setattr("fleet.worker.PENDING_S", 0.02)
    seen: list[float] = []

    async def watch():
        while True:
            seen.append(metrics.PENDING._value.get())
            await asyncio.sleep(0.01)

    with target_site(130) as (base, _):
        watching = asyncio.create_task(watch())
        v = await collect(redis, base)
        watching.cancel()
    assert v["status"] == "ok", v
    assert max(seen) > 50
    assert metrics.PENDING._value.get() == 0
