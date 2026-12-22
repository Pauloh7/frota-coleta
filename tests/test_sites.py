"""Which site a worker claims from: the queue holds back what could not be asked now."""

from __future__ import annotations

import asyncio
import random
import time
from collections import Counter

import pytest

from fleet.config import Config
from fleet.fetcher import Response
from fleet.pacing import domain, pause_domain, wait_turn
from fleet.queue import GROUP, STREAM, Queue
from fleet.sources import SOURCES
from fleet.sources.base import ReadResult
from fleet.tasks import Task
from fleet.worker import run


def task(site: str, n: int = 1) -> Task:
    return Task(run="r1", kind="detail", url=f"http://{site}/notices/{n}")


async def new_queue(redis, *tasks: Task, gap_ms: int = 0, claim_ms: int = 30_000) -> Queue:
    queue = Queue(redis, claim_ms, site_gap_ms=gap_ms)
    await queue.setup()
    for t in tasks:
        await queue.publish(t)
    return queue


async def claimed_site(queue: Queue, block_ms: int = 1) -> str | None:
    claim = await queue.claim("c", block_ms=block_ms)
    return domain(claim.task.url) if claim else None


async def every_task_is_in_one_place(redis) -> None:
    """Claimed, or in the list of its site, never both or neither; and a site is known while it has a list."""
    messages = {i: domain(Task.model_validate_json(f["task"]).url) for i, f in await redis.xrange(STREAM)}
    claimed = [e["message_id"] for e in await redis.xpending_range(STREAM, GROUP, "-", "+", 1000)]
    waiting = {k.split(":site:")[1]: await redis.lrange(k, 0, -1) for k in await redis.keys(f"{STREAM}:site:*")}
    assert sorted(claimed + [i for ids in waiting.values() for i in ids]) == sorted(messages)
    assert all(messages[i] == site for site, ids in waiting.items() for i in ids)
    assert set(await redis.zrange(f"{STREAM}:sites", 0, -1)) == set(waiting)


async def test_a_site_whose_turn_is_not_now_is_passed_over(redis):
    queue = await new_queue(redis, task("a"), task("b"))
    await wait_turn(redis, "a", 300)  # someone has just asked it
    assert [await claimed_site(queue) for _ in range(2)] == ["b", None]
    assert await queue.pending() == 2  # it is still work left, for the autoscaler
    start = time.perf_counter()
    assert await claimed_site(queue, block_ms=5000) == "a"  # and comes as soon as the turn does
    assert time.perf_counter() - start < 1


async def test_a_claimed_site_is_left_alone_until_its_turn_is_taken(redis):
    queue = await new_queue(redis, *(task(site, n) for site in "ab" for n in range(2)), gap_ms=200)
    assert [await claimed_site(queue) for _ in range(3)] == ["a", "b", None]
    assert await claimed_site(queue, block_ms=1000) == "a"


async def test_sites_take_turns_whatever_the_size_of_their_queue(redis):
    queue = await new_queue(redis, *(task("big", n) for n in range(50)), gap_ms=1)
    await queue.publish(task("small"))
    first = [await claimed_site(queue, block_ms=100) for _ in range(3)]
    assert "small" in first


async def test_tasks_of_a_site_come_in_order(redis):
    queue = await new_queue(redis, *(task("a", n) for n in range(5)))
    urls = [(await queue.claim("c", block_ms=1)).task.url for _ in range(5)]
    assert urls == [task("a", n).url for n in range(5)]


async def test_many_workers_never_get_the_same_task(redis):
    await new_queue(redis, *(task(f"s{n % 7}", n) for n in range(60)))

    async def worker(name: str) -> list[str]:
        queue, got = Queue(redis), []
        while claim := await queue.claim(name, block_ms=1):
            got.append(claim.task.url)
            assert claim.deliveries == 1
        return got

    got = await asyncio.gather(*(worker(f"w{n}") for n in range(6)))
    assert Counter(url for urls in got for url in urls) == Counter(task(f"s{n % 7}", n).url for n in range(60))


@pytest.mark.parametrize("seed", range(5))
async def test_whatever_happens_every_task_stays_in_one_place(redis, seed):
    rng = random.Random(seed)
    queue = await new_queue(redis)
    held, published, done = [], 0, 0
    for _ in range(150):
        action = rng.choice(["publish", "claim", "claim", "done", "retry", "hand_back", "kill", "requeue", "release"])
        if action == "publish":
            published += await queue.publish(task(f"s{rng.randrange(4)}", rng.randrange(10**6)))
        elif action == "claim":
            if claim := await queue.claim("c", block_ms=0):
                held.append(claim)
        elif action == "requeue":
            await queue.requeue_dead("r1")
        elif action == "release":
            await queue.release_scheduled()
        elif held:
            claim = held.pop(rng.randrange(len(held)))
            if action == "done":
                await queue.done(claim)
                done += 1
            elif action == "retry":
                await queue.reschedule(claim, "Server5xx: status 503", wait_s=0)
            elif action == "hand_back":
                assert await queue.hand_back(claim)
            else:
                await queue.kill(claim, "UnknownStructure: x")
        await every_task_is_in_one_place(redis)
    for claim in held:
        await queue.hand_back(claim)
    await queue.requeue_dead("r1")
    await queue.release_scheduled()
    while claim := await queue.claim("c", block_ms=0):
        await queue.done(claim)
        done += 1
    assert published and done == published and await queue.pending() == 0 == await queue.open_count("r1")


async def test_tasks_queued_by_a_version_without_lists_are_not_forgotten(redis):
    queue = await new_queue(redis, claim_ms=50)
    old = [task("a", 1), task("a", 2), task("b", 3)]
    for t in old:
        await redis.xadd(STREAM, {"task": t.model_dump_json()})
    await redis.xreadgroup(GROUP, "old worker", {STREAM: ">"}, count=1)  # that one is being worked on
    await asyncio.gather(*(Queue(redis).setup() for _ in range(4)))  # workers of this version, starting together
    assert await queue.pending() == 3
    got = [await queue.claim("new", block_ms=1) for _ in range(3)]
    assert {c.task.url for c in got if c} == {old[1].url, old[2].url} and got[2] is None
    await asyncio.sleep(0.1)  # the old worker died: its task comes back as any other
    assert await queue.claim("new", block_ms=1)


class Instant:
    """Answers at once, and remembers what was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def fetch(self, url: str) -> Response:
        self.asked.append(domain(url))
        return Response(url, 200)


async def test_a_site_on_pause_does_not_stop_the_others(redis, monkeypatch):
    monkeypatch.setattr(SOURCES["notices"], "read", lambda _t, _r: ReadResult())
    banned = [task("banned", n) for n in range(20)]
    queue = await new_queue(redis, *banned, *(task("fine", n) for n in range(10)))
    await pause_domain(redis, "banned", 60)
    fetcher, stop = Instant(), asyncio.Event()
    working = asyncio.create_task(run(redis, fetcher, Config(concurrency=4, domain_interval_ms=1), stop=stop))
    async with asyncio.timeout(10):
        while await queue.pending() > len(banned):
            await asyncio.sleep(0.01)
    stop.set()
    await working
    assert fetcher.asked == ["fine"] * 10
    assert await redis.xpending(STREAM, GROUP) == {"pending": 0, "min": None, "max": None, "consumers": []}
    await every_task_is_in_one_place(redis)


async def test_a_worker_holds_one_task_per_turn_of_the_site(redis, monkeypatch):
    monkeypatch.setattr(SOURCES["notices"], "read", lambda _t, _r: ReadResult())
    await new_queue(redis, *(task("a", n) for n in range(4)))
    held = []

    class Site(Instant):
        async def fetch(self, url: str) -> Response:
            held.append((await redis.xpending(STREAM, GROUP))["pending"])
            return await super().fetch(url)

    await run(redis, Site(), Config(concurrency=4, domain_interval_ms=300), until_empty=True)
    assert held == [1] * 4


async def test_idle_slots_look_for_work_one_at_a_time_and_leave_together(redis, monkeypatch):
    looking, most, real = 0, 0, Queue.claim

    async def claim(self, consumer, block_ms=1000):
        nonlocal looking, most
        looking += 1
        most = max(most, looking)
        try:
            return await real(self, consumer, block_ms)
        finally:
            looking -= 1

    monkeypatch.setattr(Queue, "claim", claim)
    start = time.perf_counter()
    await run(redis, Instant(), Config(concurrency=30), until_empty=True)
    assert most == 1
    assert time.perf_counter() - start < 2  # not one wait of 0.2 s for each slot
