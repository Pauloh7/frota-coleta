"""A day interrupted and taken up again with an empty Redis, as on GitHub Actions. Offline."""

from __future__ import annotations

import asyncio
import json

import fakeredis
import pytest
from sqlalchemy import delete, select

from fleet import cli, halfway, state
from fleet.queue import RUN_KEYS, STREAM, Queue, run_key
from fleet.sources import SOURCES
from fleet.storage import Item, Run, RunItem

from .test_daily import D17, Days, collect
from .test_sigpub_end_to_end import no_waiting  # noqa: F401 (fixture)


def empty_redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def forget(engine) -> None:
    """Empties the database, so the day counts as missing again."""
    with engine.begin() as c:
        for table in (RunItem, Item, Run):
            c.execute(delete(table))


class StopsAfter(Days):
    """Asks the fleet to stop once it has answered this many requests."""

    def __init__(self, requests: int, down: dict[str, int] | None = None):
        super().__init__(down)
        self.left, self.stop = requests, asyncio.Event()
        self.urls: list[str] = []

    async def fetch(self, url: str):
        self.urls.append(url)
        self.left -= 1
        if self.left == 0:
            self.stop.set()
        return await super().fetch(url)


async def interrupted(redis, engine, requests: int, down=None, **options) -> tuple[StopsAfter, str]:
    site = StopsAfter(requests, down)
    [result] = await collect(redis, engine, site, D17, D17, stop=site.stop, keep_items=False, **options)
    assert result.status == "running"
    return site, result.run


@pytest.mark.parametrize("requests", [2, 100, 200, 215])
async def test_goes_on_in_an_empty_redis_without_asking_twice(redis, engine, tmp_path, requests):
    whole = StopsAfter(10**6)
    [reference] = await collect(empty_redis(), engine, whole, D17, D17, keep_items=False)
    assert reference.status == "ok"
    forget(engine)

    path = tmp_path / "halfway.json"
    site, run = await interrupted(redis, engine, requests)
    await halfway.save(redis, path, [run], slim=True)

    other = empty_redis()
    assert await halfway.load(other, path, keep_items=False) == [run]
    rest = StopsAfter(10**6)
    [result] = await collect(other, engine, rest, D17, D17, keep_items=False)
    assert (result.run, result.status, result.items, result.reason) == (run, "ok", 30, reference.reason)
    asked = site.urls + rest.urls
    assert len(asked) == len(set(asked)) == len(whole.urls)
    await halfway.save(other, path, [], slim=True)
    assert not path.exists()


async def test_the_file_has_no_text_nor_title_of_an_article(redis, engine, tmp_path):
    [_] = await collect(empty_redis(), engine, Days(), D17, D17)
    with engine.connect() as c:
        items = c.scalars(select(Item.data)).all()
    forget(engine)
    titles = {i["title"] for i in items}
    assert len(items) == 30 and titles and all(titles)

    for requests in (200, 215):  # with article tasks still open, and with some articles read
        r = empty_redis()
        _, run = await interrupted(r, engine, requests)
        full, slim = tmp_path / "full.json", tmp_path / "slim.json"
        await halfway.save(r, full, [run], slim=False)
        await halfway.save(r, slim, [run], slim=True)

        def text(path):
            return json.dumps(json.loads(path.read_text(encoding="utf-8")), ensure_ascii=False)

        assert any(t in text(full) for t in titles)  # it was there to leave out
        assert not [t for t in titles if t in text(slim)]
        assert '"text"' not in text(slim) and "issuing_body" not in text(slim)


async def test_attempts_and_dead_tasks_come_back(redis, engine, tmp_path):
    queue = Queue(redis)
    await queue.setup()
    run = await state.create_run(redis, queue, SOURCES["sigpub"], association="amupe", day="2026-12-17")
    claim = await queue.claim("w")
    article = claim.task.model_copy(
        update={
            "kind": "article",
            "url": "https://example.test/a",
            "data": {
                "association": "amupe",
                "day": "2026-12-17",
                "card": {"code": "X", "edition": "1", "title": "ANA"},
            },
        }
    )
    await queue.publish(article)
    await queue.reschedule(claim, "HTTP 503: ANA", 60)
    await queue.kill(await queue.claim("w"), "UnknownStructure: ANA")
    path = tmp_path / "h.json"
    await halfway.save(redis, path, [run], slim=True)
    assert "ANA" not in path.read_text(encoding="utf-8")

    other = empty_redis()
    await halfway.load(other, path, keep_items=False)
    again = (await Queue(other).claim("w")).task
    assert (again.attempts, again.last_error) == (1, "HTTP 503")
    [dead] = (await Queue(other).dead(run)).values()
    assert (dead["reason"], dead["task"]["data"]["card"]) == ("UnknownStructure", {"code": "X", "edition": "1"})


async def test_an_open_task_that_is_nowhere_is_not_saved(redis, engine, tmp_path):
    _, run = await interrupted(redis, engine, 100)
    [message, *_] = await redis.xrange(STREAM, count=1)
    await redis.xdel(STREAM, message[0])
    with pytest.raises(RuntimeError, match="do not match"):
        await halfway.save(redis, tmp_path / "h.json", [run], slim=True)
    assert not (tmp_path / "h.json").exists()


@pytest.mark.parametrize("damage", ["cut", "task_lost", "no_open", "version", "unknown_key", "no_meta"])
async def test_a_damaged_file_is_ignored_and_the_day_starts_over(redis, engine, tmp_path, damage, caplog):
    path = tmp_path / "h.json"
    _, run = await interrupted(redis, engine, 100)
    await halfway.save(redis, path, [run], slim=True)
    text = path.read_text(encoding="utf-8")
    [entry] = json.loads(text)
    if damage == "task_lost":
        entry["tasks"].pop()
    elif damage == "no_open":
        del entry["keys"]["open"]
    elif damage == "version":
        entry["version"] = 0
    elif damage == "unknown_key":
        entry["keys"]["else"] = ["x"]
    elif damage == "no_meta":
        entry["keys"]["meta"] = {}
    path.write_text(text[: len(text) // 2] if damage == "cut" else json.dumps([entry]), encoding="utf-8")

    other = empty_redis()
    assert await halfway.load(other, path, keep_items=False) == []
    assert "starts over" in caplog.text
    assert not await other.exists(*(run_key(run, k) for k in RUN_KEYS))
    [result] = await collect(other, engine, Days(), D17, D17, keep_items=False)
    assert result.status == "ok" and result.run != run


async def test_a_slim_file_is_not_used_when_the_items_are_wanted(redis, engine, tmp_path):
    path = tmp_path / "h.json"
    _, run = await interrupted(redis, engine, 215)
    await halfway.save(redis, path, [run], slim=True)
    assert await halfway.load(empty_redis(), path, keep_items=True) == []


async def test_a_run_redis_kept_is_not_put_back_twice(redis, engine, tmp_path):
    path = tmp_path / "h.json"
    _, run = await interrupted(redis, engine, 100)
    await halfway.save(redis, path, [run], slim=True)
    before = await redis.xlen(STREAM)
    assert await halfway.load(redis, path, keep_items=False) == []
    assert await redis.xlen(STREAM) == before


def test_the_command_writes_the_file_goes_on_and_removes_it(tmp_path, monkeypatch, capsys):
    """Two calls of `daily`, each with its own empty Redis, as two runs of the workflow."""
    path, sites = tmp_path / "halfway.json", [StopsAfter(100), StopsAfter(10**6)]
    real = cli.daily.collect

    async def with_site(redis, engine, _fetcher, config, *args, **options):
        site = sites.pop(0)
        options["stop"] = site.stop
        return await real(redis, engine, site, config, *args, **options)

    monkeypatch.setattr(cli.daily, "collect", with_site)
    monkeypatch.setattr(cli, "_redis", lambda _config: empty_redis())
    monkeypatch.setattr(SOURCES["sigpub"], "min_interval_ms", 0)
    monkeypatch.setenv("FLEET_DOMAIN_INTERVAL_MS", "1")
    monkeypatch.setenv("FLEET_DATABASE_URL", f"sqlite:///{(tmp_path / 'f.db').as_posix()}")
    days = ["--since", "2026-12-17", "--until", "2026-12-17"]
    command = ["daily", "sigpub", "--association", "amupe", *days, "--verdicts-only", "--halfway", str(path)]
    assert cli.main(command) == 1
    assert path.exists() and "2026-12-17: running" in capsys.readouterr().out
    assert cli.main(command) == 0
    assert not path.exists() and "2026-12-17: ok, 30 items" in capsys.readouterr().out
