"""The pages a reader refuses are kept, and read again once it is fixed, without asking the site."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from fleet import cli, halfway, kept, state
from fleet.config import Config
from fleet.fetcher import Response
from fleet.queue import Queue, run_key
from fleet.sources import SOURCES, sigpub
from fleet.tasks import Task
from fleet.worker import run
from target_site.app import Faults

from . import test_end_to_end as site
from . import test_sigpub_end_to_end as gazette_test
from .conftest import target_site
from .test_sigpub import load
from .test_sigpub_end_to_end import Gazette, no_waiting  # noqa: F401 (fixture)

FEW = Config(**{**site.FAST.__dict__, "max_attempts": 2})


async def kept_bytes(redis, run_id: str) -> int:
    return int(await redis.hget(run_key(run_id, "meta"), "kept_bytes") or 0)


async def real_size(redis, run_id: str) -> int:
    return sum(len(p) for p in await redis.hvals(run_key(run_id, "pages")))


@pytest.fixture
def refuse():
    """The reader of the target site does not know these pages, until `undo` is called on what this gives."""
    patches = []

    def start(*endings: str, error: type[Exception] = sigpub.UnknownStructure) -> pytest.MonkeyPatch:
        read = SOURCES["notices"].read

        def old_reader(task, response):
            if task.url.endswith(endings):
                raise error("a label never seen before")
            return read(task, response)

        patches.append(pytest.MonkeyPatch())
        patches[-1].setattr(SOURCES["notices"], "read", old_reader)
        return patches[-1]

    yield start
    for patch in reversed(patches):
        patch.undo()


async def test_a_new_edition_label_is_read_from_the_pages_already_fetched(redis, monkeypatch):
    known = sigpub.RE_EDITION
    monkeypatch.setattr(sigpub, "RE_EDITION", re.compile(r"^(\d{3})$"))  # a reader that does not know "4246"
    gazette = Gazette()
    v = await gazette_test.collect(redis, gazette)
    assert v["status"] == "incomplete" and v["dead_by_reason"] == {"UnknownStructure": 2}, v
    assert v["dead_with_page"] == 2
    before = gazette.requests.copy()

    monkeypatch.setattr(sigpub, "RE_EDITION", known)  # the reader is fixed
    queue = Queue(redis)
    result = await kept.reread(redis, queue, v["run"], only="UnknownStructure")
    assert (result.read, dict(result.refused), result.without_page) == (2, {}, 0)
    assert gazette.requests == before  # nothing was asked
    assert (await state.verdict(redis, queue, v["run"]))["status"] == "running"  # the articles are still to be read

    await asyncio.wait_for(run(redis, gazette, gazette_test.CONFIG, until_empty=True), timeout=60)
    v = await state.verdict(redis, queue, v["run"])
    assert v["status"] == "ok" and v["detailed"] == 30, v
    # Over the whole run, the same requests as with a reader that knew the label from the start.
    assert gazette.requests == {"entities": 1, "listing": 194, "materia": 30, "download/edicao": 1}
    assert await redis.hlen(run_key(v["run"], "pages")) == 0 == await kept_bytes(redis, v["run"])


async def test_items_read_later_are_equal_to_the_source(redis, refuse):
    patch = refuse("/notices/7", "/notices/8")
    with target_site(45) as (base, app):
        v = await site.collect(redis, base)
        served = dict(app.state.counts)
        assert v["status"] == "incomplete" and v["dead_with_page"] == 2, v
        assert await kept_bytes(redis, v["run"]) == await real_size(redis, v["run"]) > 0
        patch.undo()
        queue = Queue(redis)
        assert (await kept.reread(redis, queue, v["run"])).read == 2
        assert dict(app.state.counts) == served
    assert (await state.verdict(redis, queue, v["run"]))["status"] == "ok"
    assert await state.items(redis, v["run"]) == site.expected(45)


async def test_a_page_still_refused_stays_dead_with_the_new_reason(redis, refuse):
    patch = refuse("/notices/7", "/notices/8")
    with target_site(20) as (base, _):
        v = await site.collect(redis, base)
    patch.undo()
    patch = refuse("/notices/7", error=KeyError)  # the fix has a bug of its own
    queue = Queue(redis)
    result = await kept.reread(redis, queue, v["run"])
    assert (result.read, dict(result.refused)) == (1, {"UnexpectedError": 1})
    v = await state.verdict(redis, queue, v["run"])
    assert v["status"] == "incomplete" and v["dead_by_reason"] == {"UnexpectedError": 1}, v
    assert v["dead_with_page"] == 1
    patch.undo()
    assert (await kept.reread(redis, queue, v["run"])).read == 1
    assert (await state.verdict(redis, queue, v["run"]))["status"] == "ok"


async def test_a_bug_in_our_reader_keeps_the_page_too(redis, refuse):
    patch = refuse("/notices/7", error=KeyError)
    with target_site(20) as (base, _):
        v = await site.collect(redis, base, config=FEW)
    patch.undo()
    assert v["dead_by_reason"] == {"UnexpectedError (after 2 attempts)": 1} and v["dead_with_page"] == 1, v
    assert (await kept.reread(redis, Queue(redis), v["run"])).read == 1


async def test_what_is_not_the_content_is_not_kept(redis):
    with target_site(20, Faults(p_block=1.0)) as (base, _):
        blocked = await site.collect(redis, base, config=FEW)
    assert blocked["dead_tasks"] == 1 and blocked["dead_with_page"] == 0, blocked

    async def ghost_notice(queue: Queue, run_id: str) -> None:
        await queue.publish(Task(run=run_id, kind="detail", url=f"{base}/notices/999999"))

    with target_site(20) as (base, _):
        missing = await site.collect(redis, base, before=ghost_notice)
    assert missing["dead_by_reason"] == {"Status404": 1} and missing["dead_with_page"] == 0, missing
    result = await kept.reread(redis, Queue(redis), missing["run"])
    assert (result.read, result.without_page) == (0, 1)
    assert (await state.verdict(redis, Queue(redis), missing["run"]))["status"] == "incomplete"


@pytest.mark.parametrize("megabytes", [0, 64])
async def test_the_setting_turns_it_off(redis, megabytes, refuse):
    patch = refuse("/notices/7")
    with target_site(20) as (base, _):
        v = await site.collect(redis, base, config=Config(**{**site.FAST.__dict__, "kept_pages_mb": megabytes}))
    patch.undo()
    assert (v["dead_tasks"], v["dead_with_page"]) == (1, 1 if megabytes else 0)


async def test_the_limit_of_a_run_counts_what_is_replaced_and_dropped(redis):
    queue = Queue(redis)
    await queue.setup()
    one, two = (Task(run="r1", kind="detail", url=f"https://example.test/{i}") for i in (1, 2))
    assert await queue.keep_page(one, "a" * 60, 100)
    assert not await queue.keep_page(two, "b" * 60, 100)  # no room
    assert await queue.keep_page(one, "c" * 90, 100)  # in the place of the first
    assert await queue.kept_page("r1", one.key()) == "c" * 90
    assert await kept_bytes(redis, "r1") == 90
    await queue.publish(one)
    await queue.done(await queue.claim("w"))
    assert await queue.kept_page("r1", one.key()) is None and await kept_bytes(redis, "r1") == 0
    assert await queue.keep_page(two, "b" * 60, 100)


async def test_requeued_meanwhile_the_newer_record_wins(redis):
    queue = Queue(redis)
    await queue.setup()
    await queue.publish(Task(run="r1", kind="detail", url="https://example.test/1"))
    await queue.kill(await queue.claim("w"), "UnknownStructure: x")
    [(key, record)] = (await queue.dead("r1")).items()
    await queue.requeue_dead("r1")
    assert not await queue.revive("r1", key, record) and not await queue.still_dead("r1", key, record, "x: y")
    assert await queue.dead("r1") == {} and await queue.open_count("r1") == 1
    await queue.kill(await queue.claim("w"), "Status404: gone")
    assert not await queue.revive("r1", key, record)
    assert [d["reason"] for d in (await queue.dead("r1")).values()] == ["Status404: gone"]


@pytest.mark.parametrize(
    "response",
    [
        Response("https://x.test/a", 200, "Edição 4246ª", "Edição 4246ª".encode(), {"content-type": "text/html"}),
        Response("https://x.test/b", 200, "Edição", "Edição".encode("cp1252")),  # another encoding
        Response("https://x.test/c", 200, "%PDF \ufffd", b"%PDF \xff"),
        Response("https://x.test/d", 200, "text alone \ud800", pages=["<p>1</p>", "<p>ção</p>"]),
        Response("https://x.test/e", 200),
    ],
    ids=["utf-8", "cp1252", "binary", "browser", "empty"],
)
def test_the_page_comes_back_as_it_was(response):
    assert kept.unpack(kept.pack(response)) == response


def test_a_recorded_page_comes_back_whole_and_small_and_without_cookies():
    html = load("search_1280884_2026-12-17_p2.html")  # the real page with an article of 4246a
    response = Response("https://x.test/", 200, html, html.encode(), {"set-cookie": "id=secret", "etag": "1"})
    packed = kept.pack(response)
    assert kept.unpack(packed).text == html and "4246a" in html
    assert len(packed) < len(html) / 2
    assert "secret" not in packed and kept.unpack(packed).headers == {"etag": "1"}


async def test_the_pages_stay_out_of_the_file_that_may_be_published(redis, monkeypatch, refuse):
    patch = refuse("/notices/7")
    with target_site(20) as (base, _):
        v = await site.collect(redis, base)
    patch.undo()
    monkeypatch.setattr(SOURCES["notices"], "slim", lambda data: data, raising=False)
    slim = await halfway.dump(redis, v["run"], slim=True)
    assert "pages" not in slim["keys"] and "kept_bytes" not in slim["keys"]["meta"]
    whole = await halfway.dump(redis, v["run"], slim=False)
    assert len(whole["keys"]["pages"]) == 1


def test_the_command(monkeypatch, capsys, refuse):
    import fakeredis

    server = fakeredis.FakeServer()

    def connect(_config=None):
        return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)

    monkeypatch.setattr(cli, "_redis", connect)
    patch = refuse("/notices/7")
    with target_site(20) as (base, _):
        v = asyncio.run(site.collect(connect(), base))
    assert cli.main(["reread", v["run"]]) == 1  # not fixed yet
    assert "0 pages read" in (out := capsys.readouterr().out) and "1 still not read: UnknownStructure" in out
    patch.undo()
    assert cli.main(["reread", v["run"], "--only", "Blocked"]) == 0
    assert "0 pages read" in capsys.readouterr().out
    assert cli.main(["reread", v["run"], "--only", "UnknownStructure"]) == 0
    assert "1 pages read, without asking the site" in capsys.readouterr().out
    assert cli.main(["verify", v["run"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert cli.main(["reread", "nothing"]) == 1
