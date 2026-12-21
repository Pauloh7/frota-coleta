"""The unattended collection: the whole gazette chain, offline, for days around 17/12/2026."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from sqlalchemy import func, select

from fleet import cli, daily, state, storage
from fleet.fetcher import Response
from fleet.queue import Queue
from fleet.sources import SOURCES
from fleet.storage import Item, Record, Run

from .test_sigpub_end_to_end import ARCOVERDE, CONFIG, Gazette, no_waiting  # noqa: F401 (fixture)

D16, D17, D18 = date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18)


class Days:
    """The recorded gazette on 17/12 and, on the other days, the recorded "no articles" page.

    `down` lists the days whose listing of Arcoverde answers 503, and for how many requests.
    """

    def __init__(self, down: dict[str, int] | None = None):
        self.gazette = Gazette()
        self.down = down or {}
        self.asked: list[str] = []  # the day of each listing, in order

    async def fetch(self, url: str) -> Response:
        if "busca_avancada" not in url:
            return await self.gazette.fetch(url)
        day = next(d for d in ("2026-12-16", "2026-12-17", "2026-12-18") if f"dataInicio%5D={d}" in url)
        self.asked.append(day)
        if ARCOVERDE in url and self.down.get(day, 0) > 0:
            self.down[day] -= 1
            return Response(url, 503)
        if day != "2026-12-17":
            return Response(url, 200, self.gazette.empty)
        return await self.gazette.fetch(url)


async def collect(redis, engine, site, since=D16, until=D18, **options):
    work = daily.collect(redis, engine, site, CONFIG, "sigpub", since, until, association="amupe", **options)
    return await asyncio.wait_for(work, timeout=60)


def count(engine, table) -> int:
    with engine.connect() as c:
        return c.scalar(select(func.count()).select_from(table))


async def test_takes_the_missing_days_one_after_the_other_and_then_nothing(redis, engine):
    site = Days()
    results = await collect(redis, engine, site, limit=2)
    assert [(r.day, r.status, r.items) for r in results] == [
        ("2026-12-18", "confirmed_empty", 0),
        ("2026-12-17", "ok", 30),
    ]
    assert daily.all_good(results)
    # The first day was over before the second one started.
    assert site.asked == sorted(site.asked, reverse=True)
    assert count(engine, Item) == 30

    assert [r.day for r in await collect(redis, engine, site, limit=5)] == ["2026-12-16"]
    asked = len(site.asked)
    assert await collect(redis, engine, site, limit=5) == []
    assert len(site.asked) == asked


async def test_verdicts_only_leaves_no_item_behind_and_still_counts_the_day_as_done(redis, engine):
    [result] = await collect(redis, engine, Days(), D17, D17, keep_items=False)
    assert (result.status, result.items) == ("ok", 30)
    assert (count(engine, Run), count(engine, Item)) == (1, 0)
    assert await collect(redis, engine, Days(), D17, D17) == []
    [record] = storage.history(engine, "sigpub", association="amupe")
    assert (record.day, record.status, record.items) == ("2026-12-17", "ok", 30)
    assert storage.history(engine, "sigpub", association="other") == []


async def test_a_failure_that_passes_gets_another_round(redis, engine):
    # 3 attempts per task: the first round uses them up, the second finds the site back.
    [result] = await collect(redis, engine, Days({"2026-12-17": 3}), D17, D17)
    assert (result.status, result.items) == ("ok", 30)


async def test_a_bad_day_is_on_record_and_is_given_up_on_after_max_tries(redis, engine):
    site = Days({"2026-12-17": 10**6})
    for _ in range(2):
        [result] = await collect(redis, engine, site, D17, D17, max_tries=2)
        assert result.status == "suspect" and not daily.all_good([result])
    assert await collect(redis, engine, site, D17, D17, max_tries=2) == []
    records = storage.history(engine, "sigpub", association="amupe")
    assert [r.status for r in records] == ["suspect"] * 2
    assert count(engine, Item) == 0


async def test_out_of_time_it_stops_cleanly_and_the_next_call_goes_on(redis, engine, monkeypatch, caplog):
    monkeypatch.setattr(SOURCES["sigpub"], "min_interval_ms", 20)
    monkeypatch.setattr(daily, "PROGRESS_S", 0.2)
    caplog.set_level("INFO", "fleet.daily")
    site = Days()
    [result] = await collect(redis, engine, site, limit=5, max_minutes=1 / 60)
    assert (result.day, result.status) == ("2026-12-18", "running") and not daily.all_good([result])
    assert count(engine, Run) == 0
    assert 0 < len(site.asked) < 193
    assert f"{result.run}: 0 items read, " in caplog.text

    monkeypatch.setattr(SOURCES["sigpub"], "min_interval_ms", 0)
    [again] = await collect(redis, engine, site)
    assert (again.day, again.run, again.status) == ("2026-12-18", result.run, "confirmed_empty")
    assert len(site.asked) == 193  # nothing was asked twice


async def test_a_run_of_something_else_is_not_taken_up(redis, engine):
    queue = Queue(redis)
    await queue.setup()
    other = await state.create_run(redis, queue, SOURCES["sigpub"], association="other", day="2026-12-17")
    [result] = await collect(redis, engine, Days(), D17, D17)
    assert result.run != other and result.status == "ok"


async def test_the_source_sets_the_least_interval_whatever_the_configuration(redis, engine, monkeypatch):
    asked: list[int] = []

    async def wait_turn(_redis, _dom, min_ms):
        asked.append(min_ms)
        return 0.0

    monkeypatch.setattr("fleet.worker.wait_turn", wait_turn)
    monkeypatch.setattr(SOURCES["sigpub"], "min_interval_ms", 6000)
    monkeypatch.setattr("fleet.worker.record_ok", lambda *_: asyncio.sleep(0, 6000))
    await collect(redis, engine, Days(), D18, D18)
    assert CONFIG.domain_interval_ms == 1 and set(asked) == {6000}


def test_the_real_pace_of_the_gazette():
    from fleet.sources.sigpub import SigpubSource

    assert SigpubSource.min_interval_ms == 10_000


def test_history_page_says_what_is_missing():
    def record(day: str, status: str, items: int = 0, reason: str = "because") -> Record:
        return Record(day, "r", status, items, 77.4, reason)

    records = [
        record("2026-12-17", "incomplete", 12, "1 dead tasks"),
        record("2026-12-17", "ok", 1567),
        record("2026-12-18", "suspect", 40, "the check disagrees"),
        record("2026-12-19", "confirmed_empty"),
    ]
    page = daily.history_page(records, D16, date(2026, 12, 19)).splitlines()
    assert page[0] == ("**2 of 4 days proven complete, 1,567 items.** Bad runs: 2.")
    assert page[4:] == [
        "| 2026-12-19 | Sat | `confirmed_empty` | 0 | 77 | 1 | because |",
        "| 2026-12-18 | Fri | `suspect` |  | 77 | 1 | the check disagrees |",
        "| 2026-12-17 | Thu | `ok` | 1,567 | 77 | 2 | because |",
        "| 2026-12-16 | Wed | not collected | | | | |",
    ]


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("incomplete", 1), ("running", 1), (None, 0)])
def test_command_exit_code(tmp_path, monkeypatch, capsys, status, code):
    async def fake(*_, **options):
        assert options["association"] == "amupe" and options["keep_items"] is False and options["limit"] == 2
        return [daily.DayResult("2026-12-17", "r", status, "why", 1, 60)] if status else []

    monkeypatch.setattr(daily, "collect", fake)
    monkeypatch.setattr(cli, "_purge", lambda *_: asyncio.sleep(0))
    monkeypatch.setenv("FLEET_DATABASE_URL", f"sqlite:///{(tmp_path / 'f.db').as_posix()}")
    common = ["sigpub", "--association", "amupe", "--since", "2026-12-17", "--until", "2026-12-17"]
    assert cli.main(["daily", *common, "--limit", "2", "--verdicts-only"]) == code
    assert cli.main(["history", *common]) == 0
    assert "| 2026-12-17 | Thu | not collected |" in capsys.readouterr().out
