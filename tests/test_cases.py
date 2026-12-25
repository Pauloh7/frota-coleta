"""Pages a reader refused become test cases (fleet/cases.py), and the saved cases are checked here."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from fleet import cases, cli, kept, state
from fleet.fetcher import Response
from fleet.queue import Queue
from fleet.sources import SOURCES, sigpub
from fleet.sources.base import ReadResult
from fleet.tasks import Task

from . import test_end_to_end as site
from . import test_sigpub_end_to_end as gazette_test
from .conftest import target_site
from .test_kept import refuse  # noqa: F401 (fixture)
from .test_sigpub_end_to_end import Gazette, no_waiting  # noqa: F401 (fixture)

ROOT = Path(__file__).parent.parent
SAVED = [*cases.find(ROOT / "tests" / "data" / "cases"), *cases.find(ROOT / cases.FOLDER)]


@pytest.mark.parametrize("path", SAVED, ids=lambda p: p.name)
def test_the_saved_cases_are_read_as_accepted(path):
    checked = cases.check(path)
    assert checked.status == "ok", checked.detail


async def test_a_refused_gazette_page_stays_as_a_test_of_the_fix(redis, monkeypatch, tmp_path):
    known = sigpub.RE_EDITION
    old = re.compile(r"^(\d{3})$")  # a reader that does not know "4246"
    monkeypatch.setattr(sigpub, "RE_EDITION", old)
    v = await gazette_test.collect(redis, Gazette())
    queue = Queue(redis)
    saved = await cases.save(queue, v["run"], tmp_path, only="UnknownStructure")
    assert len(saved.new) == 2 == len(cases.find(tmp_path)) and saved.without_page == 0
    assert (await state.verdict(redis, queue, v["run"]))["dead_with_page"] == 2  # still there for `reread`
    assert [cases.check(p).status for p in saved.new] == ["refused"] * 2
    assert [cases.check(p, accept=True).status for p in saved.new] == ["refused"] * 2  # a refusal is never accepted
    assert not list(tmp_path.glob("*/expected.json"))

    monkeypatch.setattr(sigpub, "RE_EDITION", known)  # the reader is fixed
    assert [cases.check(p).status for p in saved.new] == ["new"] * 2
    assert [cases.check(p, accept=True).status for p in saved.new] == ["ok"] * 2
    assert (await kept.reread(redis, queue, v["run"])).read == 2
    assert (await state.verdict(redis, queue, v["run"]))["dead_with_page"] == 0  # gone from Redis
    assert [cases.check(p).status for p in saved.new] == ["ok"] * 2  # and still tested

    monkeypatch.setattr(sigpub, "RE_EDITION", old)  # the fix is undone
    assert [cases.check(p).status for p in saved.new] == ["refused"] * 2


async def one_case(redis, refuse, folder: Path) -> tuple[Path, str]:  # noqa: F811
    patch = refuse("/notices/7")
    with target_site(20) as (base, _):
        v = await site.collect(redis, base)
    patch.undo()
    [path] = (await cases.save(Queue(redis), v["run"], folder)).new
    return path, v["run"]


async def test_a_field_read_differently_is_noticed(redis, refuse, tmp_path, monkeypatch):  # noqa: F811
    path, _ = await one_case(redis, refuse, tmp_path)
    assert cases.check(path, accept=True).status == "ok"
    read = SOURCES["notices"].read

    def wrong(task, response):
        result = read(task, response)
        result.items[0]["title"] = ""
        return result

    monkeypatch.setattr(SOURCES["notices"], "read", wrong)
    checked = cases.check(path)
    assert (checked.status, checked.detail) == ("changed", "reads something else in: items")


async def test_a_reader_that_reads_nothing_cannot_be_accepted(redis, refuse, tmp_path, monkeypatch):  # noqa: F811
    path, _ = await one_case(redis, refuse, tmp_path)
    monkeypatch.setattr(SOURCES["notices"], "read", lambda task, response: ReadResult())
    checked = cases.check(path, accept=True)
    assert checked.status == "refused" and "reads nothing" in checked.detail
    assert not (path / "expected.json").exists()


async def test_saving_again_keeps_what_was_edited(redis, refuse, tmp_path):  # noqa: F811
    path, run = await one_case(redis, refuse, tmp_path)
    page = path / "page.html"
    page.write_text("anonymized", "utf-8")
    again = await cases.save(Queue(redis), run, tmp_path)
    assert (again.new, again.already) == ([], [path]) and page.read_text("utf-8") == "anonymized"


async def test_a_save_cut_short_is_not_a_case(redis, refuse, tmp_path):  # noqa: F811
    path, run = await one_case(redis, refuse, tmp_path)
    part = path.rename(path.with_name(f".{path.name}.part"))
    (part / "page.html").unlink()
    assert cases.find(tmp_path) == []
    assert (await cases.save(Queue(redis), run, tmp_path)).new == [path]
    assert not part.exists() and cases.check(path).status == "new"


def test_a_broken_case_is_said_and_the_others_are_checked(tmp_path):
    cases.write(
        tmp_path / "a", Task(run="r", kind="detail", url="https://x.test/"), Response("https://x.test/", 200), ""
    )
    (tmp_path / "a" / "page.html").unlink()
    assert cases.check(tmp_path / "a").detail.startswith("UnexpectedError: FileNotFoundError")


@pytest.mark.parametrize(
    ("response", "body"),
    [
        (Response("https://x.test/a", 200, "Edição\r\n", "Edição\r\n".encode(), {"etag": "1"}), "page.html"),
        (Response("https://x.test/b", 200, "Edição", "Edição".encode("cp1252")), "page.html"),
        (Response("https://x.test/c", 200, "%PDF \ufffd", b"%PDF \xff"), "page.pdf"),
        (Response("https://x.test/d", 200, "text alone \ud800", pages=["<p>1</p>\r\n", "<p>ção</p>"]), "page.html"),
        (Response("https://x.test/e", 200, '{"a": 1}', b'{"a": 1}'), "page.json"),
        (Response("https://x.test/f", 200), "page.html"),
    ],
    ids=["utf-8", "cp1252", "binary", "browser", "json", "empty"],
)
def test_the_page_comes_back_as_it_was(response, body, tmp_path):
    sent = Task(
        run="r1", kind="detail", url=response.url, data={"group": "é"}, attempts=3, last_error="x", parent="00-a"
    )
    cases.write(tmp_path / "case", sent, response, "UnknownStructure: x")
    task, loaded = cases.load(tmp_path / "case")
    assert loaded == response and (tmp_path / "case" / body).read_bytes() == response.content
    assert task == Task(run=cases.RUN, kind="detail", url=response.url, data={"group": "é"})


def test_the_commands(monkeypatch, capsys, refuse, tmp_path):  # noqa: F811
    import fakeredis

    server = fakeredis.FakeServer()

    def connect(_config=None):
        return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)

    monkeypatch.setattr(cli, "_redis", connect)
    folder = ["--folder", str(tmp_path / "cases")]
    assert cli.main(["cases", "check", *folder]) == 1  # nothing was tested
    assert cli.main(["cases", "save", "nothing", *folder]) == 1
    patch = refuse("/notices/7")
    with target_site(20) as (base, _):
        v = asyncio.run(site.collect(connect(), base))
    capsys.readouterr()
    assert cli.main(["cases", "save", v["run"], "--only", "Blocked", *folder]) == 0
    assert "0 pages saved" in (out := capsys.readouterr().out) and "review them" not in out
    assert cli.main(["cases", "save", v["run"], *folder]) == 0
    assert "1 pages saved" in (out := capsys.readouterr().out) and "review them" in out
    assert cli.main(["cases", "check", *folder]) == 1  # not fixed yet
    assert "refused: notices-detail-" in capsys.readouterr().out
    patch.undo()
    assert cli.main(["cases", "check", *folder]) == 1  # read, and nobody said it is right
    assert "1 items; compare with the page" in capsys.readouterr().out
    assert cli.main(["cases", "check", "--accept", *folder]) == 0
    assert cli.main(["cases", "check", *folder]) == 0
    [expected] = tmp_path.glob("cases/*/expected.json")
    assert json.loads(expected.read_text("utf-8"))["items"][0]["id"] == "7"
