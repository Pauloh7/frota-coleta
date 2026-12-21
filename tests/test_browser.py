"""The browser, for real: headless Chromium walking a stand-in for the North Carolina portal.

Needs `playwright install --only-shell chromium`.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from fleet import state
from fleet.browser import Browser
from fleet.config import Config
from fleet.fetcher import HttpFetcher
from fleet.queue import Queue
from fleet.sources import SOURCES
from fleet.worker import run

from .conftest import serve
from .fake_evp import Trouble, create_portal, solicitations

CONFIG = Config(
    domain_interval_ms=1, backoff_base_s=0.01, backoff_max_s=0.05, max_attempts=3, pause_429_s=0.05, concurrency=4
)
TIMEOUT_S = 8


async def collect(redis, monkeypatch, app, timeout_s: float = TIMEOUT_S, min_interval_ms: int = 0) -> dict:
    source = SOURCES["ncevp"]
    queue = Queue(redis)
    await queue.setup()
    browser, fetcher = Browser(timeout_s), HttpFetcher(timeout_s=10)
    with serve(app) as base:
        monkeypatch.setattr(source, "base", base)
        monkeypatch.setattr(source, "min_interval_ms", min_interval_ms)
        run_id = await state.create_run(redis, queue, source, status="open")
        try:
            await asyncio.wait_for(run(redis, fetcher, CONFIG, until_empty=True, browser=browser), timeout=60)
        finally:
            await browser.close()
            await fetcher.close()
    v = await state.verdict(redis, queue, run_id)
    v["items"] = await state.items(redis, run_id)
    return v


async def test_walks_every_page_and_ends_ok(redis, monkeypatch):
    app = create_portal(23)
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert v["checks"] == {"expected": 1, "read": 1, "ids": 23}
    assert [(i["id"], i["number"], i["title"]) for i in v["items"]] == [
        (c["id"], c["number"], c["title"]) for c in solicitations(23)
    ]
    # Each page once, in one session, and the details without the browser.
    tokens = app.state.requests.pop("token")
    # 23 attachment lists, the 20th in two pages; a token per session, or one per slot when they race.
    assert app.state.requests == {
        "page": 1, "grid 1": 1, "grid 2": 1, "grid 3": 1, "export": 1, "detail": 23, "notes": 24
    }  # fmt: skip
    assert 1 <= tokens <= CONFIG.concurrency
    by_id = {i["id"]: i for i in v["items"]}
    cards = solicitations(23)
    assert [len(by_id[c["id"]]["attachments"]) for c in cards] == [17 if n == 19 else n % 4 for n in range(23)]
    assert by_id[cards[3]["id"]]["attachments"][2]["file"] == "Addendum 3 NC-0004.pdf"
    assert all("HeadlessChrome" in a for a in app.state.agents)  # it says what it is
    assert not any("HeadlessChrome" in a for a in app.state.detail_agents)


async def test_a_single_page_ends_ok(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_portal(4))
    assert v["status"] == "ok" and v["detailed"] == 4, v


@pytest.mark.parametrize("what", ["page", "grid 1", "grid 3", "export"])
async def test_a_429_anywhere_in_the_session_pauses_the_fleet_and_costs_no_attempt(redis, monkeypatch, what):
    # More refusals than attempts: they only fit because a 429 does not use one up.
    app = create_portal(23, Trouble(refuse={what: [429] * CONFIG.max_attempts}))
    start = time.perf_counter()
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert app.state.requests[what] == CONFIG.max_attempts + 1
    assert time.perf_counter() - start < TIMEOUT_S * 2  # three refusals, and none waited for the timeout of its step
    assert int(await redis.get(next(iter(await redis.keys("fleet:pace:*:floor"))))) > 0


async def test_a_site_that_refuses_the_browser_is_left_alone(redis, monkeypatch):
    app = create_portal(23, Trouble(refuse={"page": [403] * 9}))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "error" and v["dead_by_reason"] == {"Status403": 1}, v
    assert app.state.requests == {"page": 1}


async def test_an_error_of_the_site_is_tried_again(redis, monkeypatch):
    app = create_portal(23, Trouble(refuse={"grid 2": [503]}))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert app.state.requests["page"] == 2


async def test_rows_that_move_during_the_walk_make_it_start_over(redis, monkeypatch):
    app = create_portal(23, Trouble(moved_once=True))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok" and app.state.requests["page"] == 2, v


@pytest.mark.parametrize("page", [1, 2, 3])
async def test_a_lost_row_never_ends_ok(redis, monkeypatch, page):
    v = await collect(redis, monkeypatch, create_portal(23, Trouble(lose_row_on=page)))
    assert v["status"] == "error" and v["dead_by_reason"] == {"IncompletePage (after 3 attempts)": 1}, v


async def test_an_export_with_fewer_rows_is_suspect(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_portal(23, Trouble(export_without=1)))
    assert v["status"] == "suspect" and len(v["in_listing_not_in_check"]) == 1, v


async def test_what_never_shows_up_is_named_in_the_reason(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_portal(23, Trouble(never_counts=True)), timeout_s=1)
    assert v["status"] == "error" and v["dead_by_reason"] == {"IncompletePage (after 3 attempts)": 1}, v
    dead = await Queue(redis).dead(v["run"])
    assert "page 1 of the listing: not on the page after 1 s" in next(iter(dead.values()))["reason"]


async def test_a_page_with_another_layout_is_not_taken_for_a_network_error(redis, monkeypatch):
    v = await collect(redis, monkeypatch, create_portal(4, Trouble(two_buttons=True)))
    assert v["dead_by_reason"] == {"IncompletePage (after 3 attempts)": 1}, v


async def test_a_site_that_is_down_is_a_network_error():
    browser = Browser(timeout_s=5)
    task = SOURCES["ncevp"].seed("r1", status="open")[0].model_copy(update={"url": "http://127.0.0.1:9/"})
    try:
        response = await browser.browse(SOURCES["ncevp"], task, lambda: asyncio.sleep(0))
    finally:
        await browser.close()
    assert response.status is None and "net::ERR" in response.network_error


async def test_every_step_of_the_browser_waits_for_its_turn(redis, monkeypatch):
    start = time.perf_counter()
    v = await collect(redis, monkeypatch, create_portal(23), min_interval_ms=100)
    # 28 requests: the page, two clicks, the export and 23 details, plus none for free.
    assert v["status"] == "ok" and time.perf_counter() - start >= 26 * 0.1, v


async def test_without_a_browser_the_task_dies_with_the_reason(redis, monkeypatch):
    source, queue = SOURCES["ncevp"], Queue(redis)
    await queue.setup()
    run_id = await state.create_run(redis, queue, source, status="open")
    fetcher = HttpFetcher()
    await asyncio.wait_for(run(redis, fetcher, CONFIG, until_empty=True), timeout=20)
    await fetcher.close()
    assert (await state.verdict(redis, queue, run_id))["dead_by_reason"] == {"NoBrowser": 1}


async def test_light_and_browser_workers_each_take_only_their_lane(redis, monkeypatch):
    source = SOURCES["ncevp"]
    app = create_portal(23)
    queue = Queue(redis)
    await queue.setup()
    light_config = Config(**{**CONFIG.__dict__, "lanes": ("http",)})
    browser_config = Config(**{**CONFIG.__dict__, "lanes": ("browser",), "concurrency": 1})
    browser, fetchers = Browser(TIMEOUT_S), [HttpFetcher(timeout_s=10), HttpFetcher(timeout_s=10)]
    with serve(app) as base:
        monkeypatch.setattr(source, "base", base)
        monkeypatch.setattr(source, "min_interval_ms", 0)
        run_id = await state.create_run(redis, queue, source, status="open")
        try:
            # The light one, without a browser, must not die of the listing: it is not its lane.
            light = run(redis, fetchers[0], light_config, until_empty=False, name="light")
            heavy = run(redis, fetchers[1], browser_config, until_empty=True, browser=browser, name="heavy")
            light_task = asyncio.create_task(light)
            await asyncio.wait_for(heavy, timeout=60)
            while await queue.open_count(run_id):
                await asyncio.sleep(0.05)
            light_task.cancel()
            await asyncio.gather(light_task, return_exceptions=True)
        finally:
            await browser.close()
            for f in fetchers:
                await f.close()
    v = await state.verdict(redis, queue, run_id)
    assert v["status"] == "ok" and v["detailed"] == 23, v
    assert app.state.requests["page"] == 1


async def test_an_attachment_missing_from_the_list_is_not_taken_for_none(redis, monkeypatch):
    cards = solicitations(23)
    v = await collect(redis, monkeypatch, create_portal(23, Trouble(notes_lose=cards[2]["id"])))
    assert v["status"] == "incomplete" and v["missing_detail"] == [cards[2]["id"]], v
    assert v["dead_by_reason"] == {"IncompletePage (after 3 attempts)": 1}


async def test_an_attachment_of_another_solicitation_kills_the_detail(redis, monkeypatch):
    cards = solicitations(23)
    v = await collect(redis, monkeypatch, create_portal(23, Trouble(notes_of_other=cards[5]["id"])))
    assert v["status"] == "incomplete" and v["dead_by_reason"] == {"Inconsistent": 1}, v


async def test_a_token_that_stops_working_is_asked_for_again(redis, monkeypatch):
    app = create_portal(23, Trouble(token_posts=5))
    v = await collect(redis, monkeypatch, app)
    assert v["status"] == "ok", v
    assert app.state.requests["token"] >= 5  # 24 lists, 5 each
