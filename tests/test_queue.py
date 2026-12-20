from __future__ import annotations

import asyncio
import time

from fleet.pacing import current_interval, pause_domain, record_429, record_ok, wait_turn
from fleet.queue import Queue
from fleet.tasks import Task


def task(url="http://target/notices/1", kind="detail"):
    return Task(run="r1", kind=kind, url=url)


async def new_queue(redis, claim_ms=30_000):
    queue = Queue(redis, claim_ms)
    await queue.setup()
    await queue.setup()  # idempotent
    return queue


async def test_publish_does_not_repeat_the_same_url(redis):
    queue = await new_queue(redis)
    assert await queue.publish(task())
    assert not await queue.publish(task())
    assert await queue.pending() == 1
    assert await queue.open_count("r1") == 1


async def test_done_removes_from_stream_and_open_set(redis):
    queue = await new_queue(redis)
    await queue.publish(task())
    claim = await queue.claim("c1", block_ms=10)
    assert claim and claim.task.url.endswith("/1")
    assert await queue.pending() == 1  # a claimed task still counts as pending
    await queue.done(claim)
    assert await queue.pending() == 0
    assert await queue.open_count("r1") == 0


async def test_rescheduled_task_only_returns_after_the_wait(redis):
    queue = await new_queue(redis)
    await queue.publish(task())
    claim = await queue.claim("c1", block_ms=10)
    await queue.reschedule(claim, "Server5xx: status 503", wait_s=0.3)
    assert await queue.open_count("r1") == 1
    assert await queue.pending() == 1
    await queue.release_scheduled()
    assert await queue.claim("c1", block_ms=10) is None
    await asyncio.sleep(0.35)
    assert await queue.release_scheduled() == 1
    again = await queue.claim("c1", block_ms=10)
    assert again.task.attempts == 1
    assert again.task.last_error.startswith("Server5xx")


async def test_dead_task_is_recorded_with_its_reason(redis):
    queue = await new_queue(redis)
    await queue.publish(task())
    claim = await queue.claim("c1", block_ms=10)
    await queue.kill(claim, "UnknownStructure: the table is gone")
    assert await queue.pending() == 0
    assert await queue.open_count("r1") == 0
    dead = await queue.dead("r1")
    assert next(iter(dead.values()))["reason"] == "UnknownStructure: the table is gone"


async def test_task_of_a_dead_worker_goes_to_another(redis):
    queue = await new_queue(redis, claim_ms=50)
    await queue.publish(task())
    assert await queue.claim("dead", block_ms=10)  # claims and never acknowledges
    assert await queue.claim("alive", block_ms=10) is None  # still within the timeout
    await asyncio.sleep(0.1)
    recovered = await queue.claim("alive", block_ms=10)
    assert recovered and recovered.task.url.endswith("/1")


async def test_finishing_twice_does_not_break_the_count(redis):
    queue = await new_queue(redis, claim_ms=50)
    await queue.publish(task())
    await queue.publish(task("http://target/notices/2"))
    slow = await queue.claim("slow", block_ms=10)
    await asyncio.sleep(0.1)
    copy = await queue.claim("fast", block_ms=10)
    assert copy.message_id == slow.message_id
    await queue.done(copy)
    await queue.done(slow)
    assert await queue.open_count("r1") == 1  # the other task is still open


async def test_domain_pacing_applies_to_everyone(redis):
    start = time.perf_counter()
    await wait_turn(redis, "target", 200)
    await wait_turn(redis, "target", 200)
    assert time.perf_counter() - start >= 0.18
    start = time.perf_counter()
    await wait_turn(redis, "other", 200)  # another domain does not wait
    assert time.perf_counter() - start < 0.1


async def test_429_pauses_the_domain(redis):
    await pause_domain(redis, "target", 0.3)
    start = time.perf_counter()
    await wait_turn(redis, "target", 1)
    assert time.perf_counter() - start >= 0.25


async def test_429s_in_a_row_without_retry_after_double_the_pause_and_change_the_pace_once(redis):
    args = {"min_ms": 100, "max_interval_ms": 1000, "base_s": 30, "max_s": 100}
    pauses = []
    for _ in range(4):
        pauses.append(await record_429(redis, "target", None, **args))
        await redis.delete("fleet:pace:target:brake")  # the pause is over and the site refused again
    assert pauses == [30, 60, 100, 100]
    # A site that is still banning refuses at any pace: only the first 429 doubles the interval.
    assert await current_interval(redis, "target", 100) == 200
    assert int(await redis.get("fleet:pace:target:floor")) == 150
    assert await redis.pttl("fleet:pace:target") > 90_000  # the whole fleet is paused


async def test_429_with_retry_after_uses_the_sites_delay(redis):
    pause = await record_429(redis, "target", 7, min_ms=100, max_interval_ms=1000, base_s=30, max_s=100)
    assert pause == 7


async def test_ok_response_resets_the_streak_and_eases_the_interval(redis):
    args = {"min_ms": 100, "max_interval_ms": 10_000, "base_s": 30, "max_s": 900}
    for _ in range(2):  # two 429s, each one after a good response
        await record_429(redis, "target", None, **args)
        await redis.delete("fleet:pace:target:brake", "fleet:pace:target:streak429")
    assert await current_interval(redis, "target", 100) == 400
    assert await record_ok(redis, "target", 100) == 392
    assert await record_429(redis, "target", None, **args) == 30  # streak reset: back to the base pause
    for _ in range(200):
        await record_ok(redis, "target", 100)
    # It does not go back to the minimum: it stops at the floor, 1.5 times the interval of the last 429 (392).
    assert await current_interval(redis, "target", 100) == 588


async def test_without_429_the_interval_returns_to_the_minimum(redis):
    await redis.set("fleet:pace:target:interval", 400)
    for _ in range(200):
        await record_ok(redis, "target", 100)
    assert await current_interval(redis, "target", 100) == 100


async def test_a_burst_of_429s_counts_once(redis):
    args = {"min_ms": 100, "max_interval_ms": 10_000, "base_s": 30, "max_s": 900}
    pauses = [await record_429(redis, "target", None, **args) for _ in range(12)]  # 12 requests in flight
    assert pauses[0] == 30 and all(0 < p <= 30 for p in pauses[1:])
    assert await current_interval(redis, "target", 100) == 200  # doubled once, not 12 times
