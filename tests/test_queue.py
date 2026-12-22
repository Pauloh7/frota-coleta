from __future__ import annotations

import asyncio
import time

import pytest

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


async def test_renewed_claim_does_not_go_to_another_worker(redis):
    queue = await new_queue(redis, claim_ms=150)
    await queue.publish(task())
    claim = await queue.claim("slow", block_ms=10)
    for _ in range(4):  # 240 ms in total, more than the timeout
        await asyncio.sleep(0.06)
        assert await queue.renew(claim)
        assert await queue.claim("other", block_ms=1) is None


async def test_renewing_does_not_steal_the_task_back(redis):
    queue = await new_queue(redis, claim_ms=50)
    await queue.publish(task())
    frozen = await queue.claim("frozen", block_ms=10)
    await asyncio.sleep(0.1)
    current = await queue.claim("alive", block_ms=10)
    assert not await queue.renew(frozen)
    assert await queue.renew(current)
    await queue.done(current)
    assert not await queue.renew(current)  # finished: nobody holds it any more


async def test_deliveries_count_workers_and_not_renewals(redis):
    queue = await new_queue(redis, claim_ms=50)
    await queue.publish(task())
    claim = await queue.claim("c1", block_ms=10)
    assert claim.deliveries == 1
    for n in (2, 3):
        await queue.renew(claim)
        await asyncio.sleep(0.1)
        claim = await queue.claim(f"c{n}", block_ms=10)
        assert claim.deliveries == n


async def test_workers_releasing_at_the_same_time_do_not_duplicate_tasks(redis):
    queue = await new_queue(redis)
    for i in range(50):
        await queue.publish(task(f"http://target/notices/{i}"))
        await queue.reschedule(await queue.claim("c1", block_ms=10), "Server5xx: status 503", wait_s=0)
    released = 0
    while moved := sum(await asyncio.gather(*(queue.release_scheduled(batch=20) for _ in range(8)))):
        released += moved
    assert released == 50
    assert await redis.xlen("fleet:tasks") == 50 and await redis.zcard("fleet:scheduled") == 0


async def dead_task(queue, url: str, reason: str) -> None:
    await queue.publish(Task(run="r1", kind="detail", url=url, data={"key": url, "n": 1}, attempts=4))
    await queue.kill(await queue.claim("c1", block_ms=10), reason)


async def test_requeued_task_comes_back_whole_with_a_clean_count(redis):
    queue = await new_queue(redis)
    await dead_task(queue, "u1", "Server5xx (after 5 attempts): status 503")
    assert await queue.requeue_dead("r1") == 1
    assert await queue.requeue_dead("r1") == 0  # it is not dead any more
    assert await queue.dead("r1") == {} and await queue.open_count("r1") == 1
    back = (await queue.claim("c1", block_ms=10)).task
    assert (back.url, back.data, back.attempts, back.deferrals) == ("u1", {"key": "u1", "n": 1}, 0, 0)
    assert back.last_error == "Server5xx (after 5 attempts): status 503"


async def test_requeue_only_one_failure_class(redis):
    queue = await new_queue(redis)
    await dead_task(queue, "u1", "Blocked (after 5 attempts): not a robot")
    await dead_task(queue, "u2", "UnknownStructure: 0 tables")
    assert await queue.requeue_dead("r1", only="Unknown") == 0  # the whole name, not a prefix
    assert await queue.requeue_dead("r1", only="Blocked") == 1
    assert [d["url"] for d in (await queue.dead("r1")).values()] == ["u2"]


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


async def test_the_learned_pace_lasts_while_there_are_requests(redis):
    args = {"min_ms": 100, "max_interval_ms": 10_000, "base_s": 30, "max_s": 900}
    learned = ("fleet:pace:target:interval", "fleet:pace:target:floor")
    await record_429(redis, "target", None, **args)
    for _ in range(100):
        await record_ok(redis, "target", 100)
    assert await current_interval(redis, "target", 100) == 150  # at the floor: nothing left to change

    async def almost_expired():
        for key in learned:
            await redis.expire(key, 5)

    async def renewed():
        return all([await redis.ttl(key) > 3000 for key in learned])

    await almost_expired()
    await record_ok(redis, "target", 100)
    assert await renewed()
    # A long ban, with only refusals, does not make the fleet forget the pace either.
    await redis.set("fleet:pace:target:streak429", 3)
    await redis.delete("fleet:pace:target:brake")
    await almost_expired()
    await record_429(redis, "target", None, **args)
    assert await renewed()


# Lanes


def browser_task(url: str = "https://evp.nc.gov/solicitations/?status=0") -> Task:
    return Task(run="r1", source="ncevp", kind="listing", url=url)


async def test_a_task_that_needs_a_browser_goes_to_its_lane(redis):
    queue = await new_queue(redis)
    http = Queue(redis, lanes=("http",))
    browser = Queue(redis, lanes=("browser",))
    await queue.publish(browser_task())
    await queue.publish(Task(run="r1", source="ncevp", kind="detail", url="https://evp.nc.gov/d/1"))
    assert await queue.pending(("browser",)) == 1 and await queue.pending(("http",)) == 1
    first = await http.claim("light", block_ms=10)
    assert first.task.kind == "detail" and await http.claim("light", block_ms=10) is None
    claim = await browser.claim("heavy", block_ms=10)
    assert claim.task.kind == "listing" and claim.lane == "browser"


async def test_a_browser_task_stays_in_its_lane_when_retried_requeued_or_handed_back(redis):
    queue = await new_queue(redis)
    http, browser = Queue(redis, lanes=("http",)), Queue(redis, lanes=("browser",))
    await queue.publish(browser_task())
    await browser.reschedule(await browser.claim("b", block_ms=10), "IncompletePage: x", wait_s=0)
    assert await http.release_scheduled() == 0  # not its lane
    assert await browser.release_scheduled() == 1
    claim = await browser.claim("b", block_ms=10)
    assert await browser.hand_back(claim)
    claim = await browser.claim("b", block_ms=10)
    await browser.kill(claim, "IncompletePage (after 5 attempts): x")
    assert await http.requeue_dead("r1") == 1
    assert await http.claim("light", block_ms=10) is None
    assert (await browser.claim("b", block_ms=10)).task.attempts == 0


async def test_a_dead_browser_worker_task_is_recovered_by_another_browser_worker(redis):
    queue = await new_queue(redis, claim_ms=50)
    browser = Queue(redis, claim_timeout_ms=50, lanes=("browser",))
    await queue.publish(browser_task())
    assert await browser.claim("dead", block_ms=10)
    await asyncio.sleep(0.1)
    assert await Queue(redis, claim_timeout_ms=50, lanes=("http",)).claim("light", block_ms=10) is None
    recovered = await browser.claim("alive", block_ms=10)
    assert recovered.lane == "browser" and recovered.deliveries == 2


async def test_both_lanes_are_served_without_one_waiting_for_the_other(redis):
    queue = await new_queue(redis)
    for i in range(3):
        await queue.publish(browser_task(f"https://evp.nc.gov/l/{i}"))
        await queue.publish(Task(run="r1", source="ncevp", kind="detail", url=f"https://evp.nc.gov/d/{i}"))
    lanes = [(await queue.claim("both", block_ms=10)).lane for _ in range(6)]
    assert sorted(lanes) == ["browser"] * 3 + ["http"] * 3
    assert lanes[:2] in (["http", "browser"], ["browser", "http"])  # it alternates


def test_an_unknown_lane_is_refused(redis):
    with pytest.raises(ValueError):
        Queue(redis, lanes=("gpu",))
