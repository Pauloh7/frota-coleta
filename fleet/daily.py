"""Unattended collection: takes the days the database does not have, one after the other.

Made for a scheduler (cron, GitHub Actions). Each day goes from seeding to the database before
the next one starts, so running out of time costs the day in progress and not the ones before it:

1. a day a previous call left halfway in Redis is taken up again, if Redis kept it or
   `--halfway` brought it back (halfway.py);
2. then the most recent day without a good verdict in the database, up to `limit` days. A day
   that already ended badly `max_tries` times with this same reader is left for someone to look at;
3. dead tasks get one more round after everything else is done: by then a passing failure of
   the site is over, and one that was not passing dies again after a request or two;
4. the verdict goes to the database, good or bad.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date

from redis.asyncio import Redis
from sqlalchemy import Engine

from . import state, storage
from .config import Config
from .fetcher import Fetcher
from .queue import RUNS, Queue, run_key
from .sources import SOURCES, reader_version
from .state import GOOD_STATUSES
from .worker import run as run_worker

log = logging.getLogger("fleet.daily")

PROGRESS_S = 300.0  # a day takes over an hour: say now and then how much is left


@dataclass
class DayResult:
    day: str
    run: str
    status: str  # "running" = the time ran out before the end
    reason: str
    items: int
    seconds: float


async def _open_runs(redis: Redis, queue: Queue, source: str, params: dict[str, str]) -> dict[str, str]:
    """day → run, for the runs of this collection that still have tasks to do."""
    found = {}
    for run in await redis.zrange(RUNS, 0, -1):
        meta = await redis.hgetall(run_key(run, "meta"))
        if meta.get("source") != source or not await queue.open_count(run):
            continue
        run_params = json.loads(meta["params"])
        day = run_params.pop("day", None)
        if day and run_params == params:
            found[day] = run
    return found


def _next_day(
    engine: Engine, source: str, params: dict[str, str], since: date, until: date, max_tries: int, skip: set[str]
) -> str | None:
    done: set[str] = set()
    failures: Counter[str] = Counter()
    for r in storage.history(engine, source, **params):
        if r.good:
            done.add(r.day)
        elif r.reader == reader_version(source):  # a bad run of a reader since changed says nothing of this one
            failures[r.day] += 1
    for d in storage.days_back(until, since):
        day = d.isoformat()
        if day not in done and day not in skip and failures[day] < max_tries:
            return day
    return None


async def collect(
    redis: Redis,
    engine: Engine,
    fetcher: Fetcher,
    config: Config,
    source: str,
    since: date,
    until: date,
    *,
    limit: int = 1,
    max_tries: int = 3,
    max_minutes: float = 0,
    keep_items: bool = True,
    stop: asyncio.Event | None = None,
    **params: str,
) -> list[DayResult]:
    queue = Queue(redis, config.claim_timeout_ms)
    await queue.setup()
    stop = stop or asyncio.Event()
    # Stops like SIGTERM does: what is in progress is finished or handed back to the queue.
    timer = asyncio.get_running_loop().call_later(max_minutes * 60, stop.set) if max_minutes else None
    results: list[DayResult] = []

    async def report(run: str) -> None:
        while True:
            await asyncio.sleep(PROGRESS_S)
            read = await redis.hlen(run_key(run, "items"))
            log.info("%s: %d items read, %d tasks left", run, read, await queue.open_count(run))

    async def work(run: str) -> dict:
        reporting = asyncio.create_task(report(run))
        try:
            await run_worker(redis, fetcher, config, until_empty=True, stop=stop)
        finally:
            reporting.cancel()
            await asyncio.gather(reporting, return_exceptions=True)
        return await state.verdict(redis, queue, run, sample=None)

    try:
        halfway = await _open_runs(redis, queue, source, params)
        while not stop.is_set() and (halfway or len(results) < limit):
            if halfway:
                day = max(halfway)
                run = halfway.pop(day)
                log.info("%s: taking up run %s", day, run)
            else:
                tried = {r.day for r in results}
                next_day = await asyncio.to_thread(_next_day, engine, source, params, since, until, max_tries, tried)
                if next_day is None:
                    break
                day = next_day
                run = await state.create_run(redis, queue, SOURCES[source], **params, day=day)
                log.info("%s: run %s", day, run)
            start = time.monotonic()
            verdict = await work(run)
            if verdict["dead_tasks"] and not stop.is_set():
                log.info("%s: %d dead tasks, one more round", day, await queue.requeue_dead(run))
                verdict = await work(run)
            if verdict["status"] != "running":
                items = await state.items(redis, run)
                await asyncio.to_thread(storage.store_run, engine, verdict, items, keep_items=keep_items)
            seconds = time.monotonic() - start
            results.append(
                DayResult(day, run, verdict["status"], verdict["reason"], verdict["detailed"], round(seconds, 1))
            )
            log.info("%s: %s in %.0f s — %s", day, verdict["status"], seconds, verdict["reason"])
    finally:
        if timer:
            timer.cancel()
    return results


def all_good(results: list[DayResult]) -> bool:
    return all(r.status in GOOD_STATUSES for r in results)


def history_page(records: list[storage.Record], since: date, until: date) -> str:
    """The collection day by day, in Markdown. A day without a good verdict is said to be missing."""
    by_day: dict[str, list[storage.Record]] = {}
    for r in records:
        by_day.setdefault(r.day, []).append(r)
    rows, good_days, items, failed_runs = [], 0, 0, sum(not r.good for r in records)
    for d in storage.days_back(until, since):
        runs = by_day.get(d.isoformat(), [])
        # The good run, or the last one if none is good.
        best = next((r for r in runs if r.good), runs[-1] if runs else None)
        if best is None:
            rows.append(f"| {d} | {d:%a} | not collected | | | | |")
            continue
        good_days += best.good
        items += best.items if best.good else 0
        tries = len(runs)
        count = f"{best.items:,}" if best.good else ""
        rows.append(f"| {d} | {d:%a} | `{best.status}` | {count} | {best.minutes:.0f} | {tries} | {best.reason} |")
    total = (until - since).days + 1
    head = [
        f"**{good_days} of {total} days proven complete, {items:,} items.** Bad runs: {failed_runs}.",
        "",
        "| Day | | Verdict | Items | Minutes | Runs | Why |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    return "\n".join([*head, *rows]) + "\n"
