"""The Crossref source: the recorded day, read in full, and every way a walk can go wrong."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import date

import pytest
from fastapi import FastAPI, Request

from fleet import archive, daily, state, storage
from fleet import page as results_page
from fleet.config import Config
from fleet.fetcher import HttpFetcher, Response
from fleet.queue import Queue
from fleet.sources import SOURCES
from fleet.sources.base import IncompletePage, Inconsistent, UnknownStructure
from fleet.sources.crossref import days, page_url, read_facet, read_item
from fleet.worker import run

from .conftest import serve
from .fake_crossref import RECORDED, Trouble, create_api

CONFIG = Config(redis_url="", domain_interval_ms=1, backoff_base_s=0.01, backoff_max_s=0.05, concurrency=3)
SOURCE = SOURCES["crossref"]
ROWS = 100  # the API pages by 1000; smaller here so a day takes 13 pages


async def collect(redis, monkeypatch, app, start="2026-12-17", until="2026-12-17") -> dict:
    queue = Queue(redis)
    await queue.setup()
    fetcher = HttpFetcher(timeout_s=10)
    with serve(app) as base:
        monkeypatch.setattr(SOURCE, "base", base)
        monkeypatch.setattr(SOURCE, "rows", ROWS)
        monkeypatch.setattr(SOURCE, "min_interval_ms", 0)
        run_id = await state.create_run(redis, queue, SOURCE, prefix="10.1590", **{"from": start, "until": until})
        try:
            await asyncio.wait_for(run(redis, fetcher, CONFIG, until_empty=True), timeout=60)
        finally:
            await fetcher.close()
    v = await state.verdict(redis, queue, run_id)
    v["items"] = await state.items(redis, run_id)
    return v


async def test_the_recorded_day_is_read_in_full(redis, monkeypatch):
    app = create_api()
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert v["announced_total"] == v["listed"] == v["detailed"] == 1239 == RECORDED["total-results"]
    assert v["groups"] == 2  # journal-article 1236, posted-content 3: the facet of the recorded day
    assert sorted(i["id"] for i in v["items"]) == sorted(w["DOI"].lower() for w in RECORDED["items"])
    assert app.state.requests["all"] == 13  # 12 full pages and a short one; nothing after the short one
    assert sum("facet" in q for q in app.state.seen) == 1  # asked once, with the first page


async def test_days_walk_side_by_side_and_an_empty_day_is_confirmed(redis, monkeypatch):
    works = RECORDED["items"]
    app = create_api({"2026-12-17": works[:250], "2026-12-18": [], "2026-12-19": works[250:300]})
    v = await collect(redis, monkeypatch, app, "2026-12-17", "2026-12-19")
    assert v["status"] == "ok", v
    assert v["listed"] == 300 and v["groups"] == 1 + 1 + 1  # the empty day is a group announced as 0
    empty = await collect(redis, monkeypatch, create_api({"2026-12-18": []}), "2026-12-18", "2026-12-18")
    assert empty["status"] == "confirmed_empty", empty


async def test_daily_takes_the_missing_days_and_a_run_of_several_days_is_not_one(redis, engine, monkeypatch):
    works = RECORDED["items"]
    app = create_api({"2026-12-17": works[:250], "2026-12-18": works[250:300]})
    await collect(redis, monkeypatch, app, "2026-12-17", "2026-12-18")  # by hand, both days in one run
    assert len((await archive.store_runs(redis, engine, []))[0]) == 1
    fetcher = HttpFetcher(timeout_s=10)
    with serve(app) as base:
        monkeypatch.setattr(SOURCE, "base", base)
        days = date(2026, 12, 17), date(2026, 12, 18)
        for expected in ([("2026-12-18", "ok", 50), ("2026-12-17", "ok", 250)], []):
            results = await daily.collect(
                redis, engine, fetcher, CONFIG, "crossref", *days, limit=3, keep_items=False, prefix="10.1590"
            )
            assert [(r.day, r.status, r.items) for r in results] == expected
    await fetcher.close()
    # Both may be created in the same second, so their order says nothing.
    assert sorted(r.day for r in storage.history(engine, "crossref", prefix="10.1590")) == ["2026-12-17", "2026-12-18"]
    assert [(d.day, d.read) for d in results_page.days(engine, "crossref")] == [("2026-12-18", 50), ("2026-12-17", 250)]


@pytest.mark.parametrize("where", [0, 640, 1238])  # the first, one in the middle, the last
async def test_a_work_the_walk_skipped_is_missing_from_the_verdict(redis, monkeypatch, where):
    v = await collect(redis, monkeypatch, create_api(trouble=Trouble(skip={where})))
    assert v["status"] == "incomplete", v
    assert v["dead_by_reason"] == {"IncompletePage (after 5 attempts)": 1} and v["listed"] < 1239


# The first page, one in the middle, the last; the last work alone, half a page, the whole page.
@pytest.mark.parametrize("request_n", [1, 7, 13])
@pytest.mark.parametrize("lacking", [1, 20, 39])
async def test_a_page_that_lacks_works_is_asked_again(redis, monkeypatch, request_n, lacking):
    app = create_api(trouble=Trouble(short={request_n: lacking}))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok" and v["listed"] == v["detailed"] == 1239, v
    assert app.state.requests["all"] == 14  # that page twice, the others once


async def test_an_api_that_always_gives_less_never_ends_ok(redis, monkeypatch):
    app = create_api({"2026-12-17": RECORDED["items"][:50]}, Trouble(always_short=True))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "error" and v["dead_by_reason"] == {"IncompletePage (after 5 attempts)": 1}, v
    assert app.state.requests["all"] == 5


async def test_an_empty_first_page_of_a_day_with_works_is_not_an_empty_day(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_api({"2026-12-17": RECORDED["items"][:1]}, Trouble(always_short=True)))
    assert v["status"] == "error", v


async def test_a_day_that_fills_its_last_page_ends_with_an_empty_one(redis, monkeypatch):
    app = create_api({"2026-12-17": RECORDED["items"][:200]})
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok" and v["listed"] == 200 and app.state.requests["all"] == 3, v


async def test_a_work_the_walk_gave_twice_does_not_count_twice(redis, monkeypatch):
    # One work never comes and another comes twice, on the last page: 1239 works in the pages, 1238 DOIs.
    v = await collect(redis, monkeypatch, create_api(trouble=Trouble(skip={5}, repeat={1120})))
    assert v["status"] == "incomplete" and v["dead_tasks"] == 0, v
    assert v["listed"] == 1238


async def test_a_total_that_changes_halfway_kills_the_walk(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_api(trouble=Trouble(total_after_first=1240)))
    assert v["status"] == "incomplete" and v["dead_by_reason"] == {"Inconsistent": 1}, v


async def test_a_facet_that_does_not_add_up_is_refused(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_api(trouble=Trouble(facet_off=1)))
    assert v["status"] == "error" and v["dead_tasks"] == 1, v


async def test_a_429_and_a_cut_answer_are_tried_again(redis, monkeypatch):
    app = create_api(trouble=Trouble(page_429=3, cut_page=6))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert app.state.requests["all"] == 15


@pytest.mark.parametrize("trouble", [Trouble(no_cursor=True), Trouble(as_html=True)])
async def test_an_answer_that_is_not_a_page_of_works_is_an_error(redis, monkeypatch, trouble):
    v = await collect(redis, monkeypatch, create_api(trouble=trouble))
    assert v["status"] in ("error", "incomplete") and v["dead_tasks"] == 1, v
    assert v["status"] != "ok"


async def test_the_api_is_asked_as_a_program_not_as_a_browser(monkeypatch):
    seen = {}
    app = FastAPI()

    @app.get("/h")
    async def h(request: Request):
        seen.update(request.headers)
        return {}

    monkeypatch.setenv("FLEET_CONTACT", "someone@example.org")
    fetcher = HttpFetcher(timeout_s=5)
    with serve(app) as base:
        response = await fetcher.fetch(f"{base}/h", SOURCE.headers())
    await fetcher.close()
    assert response.status == 200, response.network_error
    assert "sec-ch-ua" not in seen  # no browser's client hints either
    assert seen["user-agent"] == "fleet/1.0 (Crossref client; mailto:someone@example.org)"
    assert "mailto=someone%40example.org" in page_url("https://x", "10.1590", "2026-12-17", "*", facet=True)


# The reader alone, on the recorded works


def page(items, total=None, facet=None, rows=1000, **message) -> Response:
    body = {"items": items, "items-per-page": rows, "total-results": len(items) if total is None else total}
    if facet is not None:
        body["facets"] = {"type-name": {"values": facet}}
    body.update(message)
    text = json.dumps({"status": "ok", "message-type": "work-list", "message": body})
    return Response(url="https://api.crossref.org/x", status=200, text=text)


def first_task():
    return SOURCE.seed("r", **{"from": "2026-12-17", "until": "2026-12-17"})[0]


def test_a_record_keeps_what_the_work_says():
    doi, type_id, record = read_item(RECORDED["items"][0], "2026-12-17")
    assert (doi, type_id) == ("10.1590/s0001-37652000000400019", "journal-article")
    assert record["journal"] == "Anais da Academia Brasileira de Ciências" and record["issued"] == "2000-12"


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.pop("DOI"),
        lambda w: w.update(DOI="  "),
        lambda w: w.update(type="preprint"),  # not one of GET /types
        lambda w: w.pop("type"),
    ],
)
def test_a_work_without_doi_or_known_type_is_not_skipped(change):
    works = copy.deepcopy(RECORDED["items"][:3])
    change(works[1])
    with pytest.raises(UnknownStructure):
        SOURCE.read(first_task(), page(works, facet={"Journal Article": 3}))


def test_the_facet_must_add_up_to_the_total():
    with pytest.raises(Inconsistent):
        read_facet({"facets": {"type-name": {"values": {"Journal Article": 2}}}, "total-results": 3})
    with pytest.raises(UnknownStructure):
        read_facet({"facets": {"type-name": {"values": {"Preprint": 3}}}, "total-results": 3})
    with pytest.raises(UnknownStructure):
        read_facet({"total-results": 3})


def test_a_type_the_first_page_did_not_count_is_refused():
    task = first_task().model_copy(update={"data": {**first_task().data, "total": 3, "types": {"dataset": 3}}})
    with pytest.raises(Inconsistent, match="did not count"):
        SOURCE.read(task, page(RECORDED["items"][:3]))


def test_a_total_that_changes_halfway_is_inconsistent():
    task = first_task().model_copy(
        update={"data": {**first_task().data, "total": 1239, "types": {"journal-article": 1236}}}
    )
    with pytest.raises(Inconsistent, match="went from 1239 to 1240"):
        SOURCE.read(task, page(RECORDED["items"][:3], total=1240))


def test_a_full_page_goes_on_and_a_short_one_ends():
    full = SOURCE.read(
        first_task(), page(RECORDED["items"][:1000], total=1239, facet=RECORDED["facet"], **{"next-cursor": "abc"})
    )
    (next_task,) = full.new_tasks
    assert "cursor=abc" in next_task.url and "facet" not in next_task.url
    assert next_task.data["total"] == 1239 and full.announced == {
        "2026-12-17 journal-article": 1236,
        "2026-12-17 posted-content": 3,
    }
    short = SOURCE.read(next_task, page(RECORDED["items"][1000:], total=1239, **{"next-cursor": "def"}))
    assert short.new_tasks == [] and not short.announced and len(short.listed) == 239


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('{"status": "ok", "message-type": "work-list", "message": {"items": [', IncompletePage),
        ('{"status": "failed", "message-type": "validation-failure", "message": []}', UnknownStructure),
        ('{"status": "ok", "message-type": "work-list", "message": {"items": []}}', UnknownStructure),
        ("<html>Maintenance</html>", IncompletePage),
    ],
)
def test_an_answer_that_is_not_a_page_is_an_error(text, error):
    with pytest.raises(error):
        SOURCE.read(first_task(), Response(url="x", status=200, text=text))


def test_days_are_a_closed_range():
    assert days("2026-12-30", "2027-01-02") == ["2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"]
    with pytest.raises(ValueError):
        days("2026-12-02", "2026-12-01")


def test_dois_are_compared_without_case():
    work = {**RECORDED["items"][0], "DOI": "10.1590/S0001-37652000000400019"}
    assert read_item(work, "2026-12-17")[0] == "10.1590/s0001-37652000000400019"
