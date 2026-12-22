"""Between Redis, where runs happen, and the database, where the finished ones stay."""

from __future__ import annotations

import asyncio
import json
from datetime import date

from redis.asyncio import Redis
from sqlalchemy import Engine

from . import state, storage
from .queue import RUNS, Queue, run_key
from .sources import SOURCES


async def store_runs(redis: Redis, engine: Engine, runs: list[str]) -> tuple[list[storage.Stored], list[str]]:
    """Stores the given runs, or every one in Redis. Returns what was stored and what could not be yet."""
    queue = Queue(redis)
    stored, unfinished = [], []
    for run in runs or await redis.zrange(RUNS, 0, -1):
        verdict = await state.verdict(redis, queue, run, sample=None)
        if verdict["status"] in ("running", "not_found"):
            unfinished.append(f"{run}: {verdict['status']}")
            continue
        items = await state.items(redis, run)
        stored.append(await asyncio.to_thread(storage.store_run, engine, verdict, items))
    return stored, unfinished


async def seed_missing(
    redis: Redis, engine: Engine, source: str, since: date, until: date, limit: int, **params: str
) -> list[tuple[str, str]]:
    """Seeds a run for each day of the range without one, the most recent first, up to `limit`.

    A day has one if the database has it with a good verdict, or if a run of it is still in
    Redis, whatever its state: running, waiting to be stored, or with dead tasks to requeue.
    Returns (day, run) pairs.
    """
    taken = await asyncio.to_thread(storage.good_runs, engine, source)
    for run in await redis.zrange(RUNS, 0, -1):
        meta = await redis.hgetall(run_key(run, "meta"))
        if meta.get("source") == source:
            taken.append(json.loads(meta["params"]))
    seeded: list[tuple[str, str]] = []
    queue = Queue(redis)
    for day in storage.days_back(until, since):
        if len(seeded) == limit:
            break
        wanted = {**params, "day": day.isoformat()}
        if wanted not in taken:
            seeded.append((wanted["day"], await state.create_run(redis, queue, SOURCES[source], **wanted)))
    return seeded
