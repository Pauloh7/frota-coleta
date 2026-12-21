"""Finished runs in the database. SQLite by default, MySQL with TEST_DATABASE_URL (as in CI)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import func, select

from fleet import archive, state, storage
from fleet.fetcher import HttpFetcher
from fleet.queue import RUNS, Queue
from fleet.sources import SOURCES
from fleet.storage import Item, Run, RunItem, run_items, store_run
from fleet.worker import run
from target_site.app import Faults

from .conftest import target_site
from .test_end_to_end import FAST, collect, expected


def verdict(run_id: str, detailed: int, status: str = "ok", **params) -> dict:
    return {
        "run": run_id,
        "status": status,
        "source": "sigpub",
        "params": params or {"association": "amupe", "day": "2026-12-17"},
        "created_at": "2026-12-20T20:26:24+00:00",
        "detailed": detailed,
    }


def item(external_id: str, **data) -> dict:
    return {"id": external_id, "title": "Portaria nº 1", **data}


def count(engine, table) -> int:
    with engine.connect() as c:
        return c.scalar(select(func.count()).select_from(table))


def test_migrations_create_exactly_the_models(engine):
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), storage.Base.metadata) == []
    storage.migrate(engine)  # again: nothing to do


async def test_collected_run_is_stored_whole_and_only_once(redis, engine):
    with target_site(130) as (base, _):
        run_id = (await collect(redis, base))["run"]
        again = (await collect(redis, base))["run"]
    stored, unfinished = await archive.store_runs(redis, engine, [run_id])
    assert not unfinished
    assert [(s.status, s.items, s.new_versions, s.already) for s in stored] == [("ok", 130, 130, False)]
    assert run_items(engine, run_id) == expected(130)

    # Without naming runs: the one already there is skipped, and the second collection of the
    # same site, with nothing changed, adds no item.
    stored, _ = await archive.store_runs(redis, engine, [])
    assert {s.run: (s.items, s.new_versions, s.already) for s in stored} == {
        run_id: (130, 0, True),
        again: (130, 0, False),
    }
    assert run_items(engine, again) == expected(130)
    assert (count(engine, Run), count(engine, Item), count(engine, RunItem)) == (2, 130, 260)


def test_changed_item_gets_a_new_version_and_the_old_run_keeps_its_own(engine):
    first = [item("A1", text="old"), item("B2", text="same")]
    second = [item("A1", text="new"), item("B2", text="same"), item("C3", text="added")]
    store_run(engine, verdict("r1", 2), first)
    assert store_run(engine, verdict("r2", 3), second).new_versions == 2
    assert run_items(engine, "r1") == first
    assert run_items(engine, "r2") == second
    assert count(engine, Item) == 4


def test_ids_that_differ_only_in_case_and_any_text_survive(engine):
    items = [item("ab", text="ação — 😀 \u2028 'x' %s"), item("aB", text=""), item("AB", text="x" * 300_000)]
    store_run(engine, verdict("r1", 3), items)
    assert run_items(engine, "r1") == sorted(items, key=lambda i: i["id"])


def test_more_items_than_one_batch(engine):
    items = [item(f"{n:08X}", n=n) for n in range(storage.BATCH * 2 + 1)]
    assert store_run(engine, verdict("r1", len(items)), items).new_versions == len(items)
    assert run_items(engine, "r1") == items


def test_count_different_from_the_verdict_stores_nothing(engine):
    with pytest.raises(ValueError, match="the verdict says 3"):
        store_run(engine, verdict("r1", 3), [item("A1"), item("B2")])
    assert count(engine, Run) == 0


def test_failure_halfway_leaves_nothing_behind(engine, monkeypatch):
    real, calls = storage._version_ids, []

    def fails_on_the_second_batch(*args):
        calls.append(1)
        if len(calls) == 3:  # two calls for the first batch, which is written by then
            raise RuntimeError("the connection is gone")
        return real(*args)

    monkeypatch.setattr(storage, "_version_ids", fails_on_the_second_batch)
    items = [item(f"{n:08X}") for n in range(storage.BATCH + 1)]
    with pytest.raises(RuntimeError):
        store_run(engine, verdict("r1", len(items)), items)
    assert (count(engine, Run), count(engine, Item), count(engine, RunItem)) == (0, 0, 0)


def test_stores_at_the_same_time_all_succeed_and_repeat_nothing(engine):
    # Two runs that saw the same items, each stored by two processes at once.
    items = [item(f"{n:08X}") for n in range(300)]
    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(store_run, engine, verdict(f"r{n % 2}", 300), items) for n in range(4)]
        stored = [f.result() for f in futures]
    assert sorted((s.run, s.already) for s in stored) == [("r0", False), ("r0", True), ("r1", False), ("r1", True)]
    assert sum(s.new_versions for s in stored) == 300
    assert (count(engine, Run), count(engine, Item), count(engine, RunItem)) == (2, 300, 600)


@pytest.mark.parametrize("status", ["running", "not_found"])
def test_unfinished_run_is_refused(engine, status):
    with pytest.raises(ValueError, match="only a finished run"):
        store_run(engine, verdict("r1", 0, status), [])


async def test_incomplete_run_leaves_its_verdict_and_no_items_until_it_is_fixed(redis, engine):
    with target_site(130, Faults(layout_v2_from=3)) as (base, app):
        run_id = (await collect(redis, base))["run"]
        stored, _ = await archive.store_runs(redis, engine, [])
        assert [(s.status, s.items) for s in stored] == [("incomplete", 0)]
        assert (count(engine, Run), count(engine, Item)) == (1, 0)

        app.state.faults.layout_v2_from = None
        queue = Queue(redis)
        await queue.requeue_dead(run_id)
        assert await archive.store_runs(redis, engine, [run_id]) == ([], [f"{run_id}: running"])
        fetcher = HttpFetcher(timeout_s=10)
        await asyncio.wait_for(run(redis, fetcher, FAST, until_empty=True), timeout=60)
        await fetcher.close()
    stored, _ = await archive.store_runs(redis, engine, [run_id])
    assert [(s.status, s.items, s.already) for s in stored] == [("ok", 130, False)]
    assert run_items(engine, run_id) == expected(130)
    with engine.connect() as c:
        assert c.execute(select(Run.status, Run.item_count)).all() == [("ok", 130)]


async def seed(redis, engine, limit=10, association="amupe"):
    days = (date(2026, 12, 14), date(2026, 12, 18))
    seeded = await archive.seed_missing(redis, engine, "sigpub", *days, limit, association=association)
    return [day[-2:] for day, _ in seeded]


async def test_only_the_missing_days_are_seeded_most_recent_first(redis, engine):
    await Queue(redis).setup()
    store_run(engine, verdict("r1", 1, association="amupe", day="2026-12-17"), [item("A1")])
    store_run(engine, verdict("r2", 0, "confirmed_empty", association="amupe", day="2026-12-15"), [])
    store_run(engine, verdict("r3", 1, "incomplete", association="amupe", day="2026-12-16"), [])
    store_run(engine, verdict("r4", 1, association="other", day="2026-12-18"), [item("A1")])
    # 17 is stored and 15 is a day confirmed without gazette. 16 is stored but incomplete, and
    # 18 belongs to another association.
    assert await seed(redis, engine, limit=2) == ["18", "16"]
    assert await seed(redis, engine) == ["14"]  # 18 and 16 are now running, in Redis
    assert await seed(redis, engine) == []
    assert await redis.zcard(RUNS) == 3
    assert await seed(redis, engine, association="other") == ["17", "16", "15", "14"]


async def test_seeded_day_has_the_same_parameters_as_a_manual_seed(redis, engine):
    queue = Queue(redis)
    await queue.setup()
    await state.create_run(redis, queue, SOURCES["sigpub"], association="amupe", day="2026-12-18")
    assert await seed(redis, engine, limit=1) == ["17"]
