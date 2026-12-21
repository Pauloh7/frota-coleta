"""Task queue on Redis Streams, shared by every worker.

There are two lanes, each with its own stream and its own retries: `http` for the tasks plain HTTP
reads, `browser` for the ones a source names in `browser_kinds`. A worker serves the lanes it was
given (`FLEET_LANES`). So the workers with Chromium, heavy, scale apart from the others, and a worker
without it never gets a page that needs it.

- `fleet:tasks` (stream, group `fleet`), and `fleet:tasks:browser`: tasks ready to run. Each worker claims with
  XREADGROUP; a task only leaves the stream (XACK + XDEL) when it ends, done or dead.
  So XLEN is the real size of the work left, which an autoscaler can read.
- A worker renews the claim of the task it is running (`renew`). A task whose worker died
  stops being renewed and comes back through XAUTOCLAIM after `claim_timeout_ms`.
- `fleet:scheduled` (sorted set, score = when it may run), and `fleet:scheduled:browser`: tasks
  waiting for their next attempt. Any worker moves the due ones back to the stream, in one atomic script: a task
  is never lost nor duplicated on the way, whoever runs it and wherever it dies.
- `fleet:runs` (sorted set, score = when it was seeded or last requeued)
- Per run (see RUN_KEYS for all of them, including the ones state.py writes):
  - `fleet:run:{id}:seen`  tasks already published (the same URL is never published twice)
  - `fleet:run:{id}:open`  tasks not finished yet. A task leaves the set through SREM, which
                           can repeat without breaking the count if two copies of the same
                           task finish.
  - `fleet:run:{id}:dead`  task → reason and the task itself, for the ones we gave up on
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from .tasks import Task

GROUP = "fleet"
LANES = ("http", "browser")
STREAM = "fleet:tasks"  # of the http lane; streams() gives each lane's
SCHEDULED = "fleet:scheduled"
RUNS = "fleet:runs"

# Every key a run may have. Purging a run deletes them all at once: a verdict over half of
# them (the dead tasks gone, the items still there) could come out `ok` by mistake.
RUN_KEYS = (
    "seen",
    "open",
    "dead",
    "meta",
    "groups",
    "announced",
    "conflicts",
    "listed",
    "items",
    "checks_expected",
    "checks_read",
    "check_ids",
)

# KEYS: scheduled, stream. ARGV: now, batch.
RELEASE_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
for _, member in ipairs(due) do
  redis.call('ZREM', KEYS[1], member)
  redis.call('XADD', KEYS[2], '*', 'task', member)
end
return #due
"""

# KEYS: stream. ARGV: group, consumer, message id. JUSTID: a renewal is not a delivery.
RENEW_LUA = """
local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #entry == 0 or entry[1][2] ~= ARGV[2] then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""

# KEYS: stream. ARGV: group, consumer, message id, task json.
HAND_BACK_LUA = """
local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #entry == 0 or entry[1][2] ~= ARGV[2] then return 0 end
redis.call('XACK', KEYS[1], ARGV[1], ARGV[3])
redis.call('XDEL', KEYS[1], ARGV[3])
redis.call('XADD', KEYS[1], '*', 'task', ARGV[4])
return 1
"""

# KEYS: dead, open, stream. ARGV: task key, task json.
REQUEUE_LUA = """
if redis.call('HDEL', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('SADD', KEYS[2], ARGV[1])
redis.call('XADD', KEYS[3], '*', 'task', ARGV[2])
return 1
"""

# KEYS: runs, open, then every key of the run. ARGV: run.
PURGE_LUA = """
if redis.call('SCARD', KEYS[2]) > 0 then return 0 end
for i = 2, #KEYS do redis.call('DEL', KEYS[i]) end
redis.call('ZREM', KEYS[1], ARGV[1])
return 1
"""


def run_key(run: str, name: str) -> str:
    return f"fleet:run:{run}:{name}"


def stream(lane: str) -> str:
    return STREAM if lane == "http" else f"{STREAM}:{lane}"


def scheduled(lane: str) -> str:
    return SCHEDULED if lane == "http" else f"{SCHEDULED}:{lane}"


def lane_of(task: Task) -> str:
    """The lane of a task: `browser` if its source needs one for that kind, else `http`."""
    from .sources import SOURCES  # here: the sources import the fetchers, which need nothing of this

    source = SOURCES.get(task.source)
    return "browser" if source is not None and task.kind in source.browser_kinds else "http"


@dataclass
class Claim:
    message_id: str
    task: Task
    consumer: str
    deliveries: int = 1  # how many times a worker got this message, this one included
    lane: str = "http"

    @property
    def stream(self) -> str:
        return stream(self.lane)


def failure_class(reason: str) -> str:
    """ "Blocked (after 3 attempts): …" → "Blocked"."""
    return reason.split(":", 1)[0].split(" (", 1)[0]


class Queue:
    def __init__(self, redis: Redis, claim_timeout_ms: int = 30_000, lanes: tuple[str, ...] = LANES):
        unknown = set(lanes) - set(LANES)
        if unknown or not lanes:
            raise ValueError(f"lanes must be some of {LANES}, not {lanes}")
        self.r = redis
        self.claim_timeout_ms = claim_timeout_ms
        self.lanes = tuple(lanes)  # the ones this queue claims from; it publishes to any
        self._turn = 0
        self._release = redis.register_script(RELEASE_LUA)
        self._renew = redis.register_script(RENEW_LUA)
        self._hand_back = redis.register_script(HAND_BACK_LUA)
        self._requeue = redis.register_script(REQUEUE_LUA)
        self._purge = redis.register_script(PURGE_LUA)

    async def setup(self) -> None:
        for lane in LANES:
            try:
                await self.r.xgroup_create(stream(lane), GROUP, id="0", mkstream=True)
            except ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise

    async def publish(self, task: Task) -> bool:
        """Publishes the task, unless the same URL was already published in this run."""
        if not await self.r.sadd(run_key(task.run, "seen"), task.key()):
            return False
        async with self.r.pipeline(transaction=True) as p:
            p.sadd(run_key(task.run, "open"), task.key())
            p.xadd(stream(lane_of(task)), {"task": task.model_dump_json()})
            await p.execute()
        return True

    async def claim(self, consumer: str, block_ms: int = 1000) -> Claim | None:
        # First, a task left behind by a worker that died, in any of the lanes.
        for lane in self.lanes:
            _, recovered, _ = await self.r.xautoclaim(
                stream(lane), GROUP, consumer, min_idle_time=self.claim_timeout_ms, start_id="0-0", count=1
            )
            if recovered:
                msg_id, fields = recovered[0]
                entry = await self.r.xpending_range(stream(lane), GROUP, min=msg_id, max=msg_id, count=1)
                deliveries = entry[0]["times_delivered"] if entry else 1
                return Claim(msg_id, Task.model_validate_json(fields["task"]), consumer, deliveries, lane)
        # Then a new one. One stream per read, because COUNT applies to each stream of a read and
        # a worker takes one task at a time. Only the last waits, and the first changes every call,
        # so no lane waits for another to empty.
        self._turn = (self._turn + 1) % len(self.lanes)
        order = self.lanes[self._turn :] + self.lanes[: self._turn]
        for n, lane in enumerate(order):
            block = block_ms if n == len(order) - 1 else None
            reply = await self.r.xreadgroup(GROUP, consumer, {stream(lane): ">"}, count=1, block=block)
            if reply:
                msg_id, fields = reply[0][1][0]
                return Claim(msg_id, Task.model_validate_json(fields["task"]), consumer, lane=lane)
        return None

    async def renew(self, claim: Claim) -> bool:
        """Restarts the claim's timeout. False if the task is no longer this consumer's."""
        return bool(await self._renew(keys=[claim.stream], args=[GROUP, claim.consumer, claim.message_id]))

    async def hand_back(self, claim: Claim) -> bool:
        """Gives an unfinished task back at once, for a worker that is shutting down.

        It goes back as a new message: a clean shutdown says nothing against the task, so it
        counts neither as an attempt nor as a delivery.
        """
        args = [GROUP, claim.consumer, claim.message_id, claim.task.model_dump_json()]
        return bool(await self._hand_back(keys=[claim.stream], args=args))

    async def done(self, claim: Claim) -> None:
        t = claim.task
        async with self.r.pipeline(transaction=True) as p:
            p.srem(run_key(t.run, "open"), t.key())
            p.xack(claim.stream, GROUP, claim.message_id)
            p.xdel(claim.stream, claim.message_id)
            await p.execute()

    async def reschedule(self, claim: Claim, reason: str, wait_s: float, deferral: bool = False) -> None:
        current = claim.task
        count = {"deferrals": current.deferrals + 1} if deferral else {"attempts": current.attempts + 1}
        t = current.model_copy(update={**count, "last_error": reason})
        async with self.r.pipeline(transaction=True) as p:
            p.zadd(scheduled(claim.lane), {t.model_dump_json(): time.time() + wait_s})
            p.xack(claim.stream, GROUP, claim.message_id)
            p.xdel(claim.stream, claim.message_id)
            await p.execute()

    async def kill(self, claim: Claim, reason: str) -> None:
        t = claim.task
        record = {
            "kind": t.kind,
            "url": t.url,
            "reason": reason,
            "attempts": t.attempts + 1,
            "task": t.model_dump(),  # what requeue_dead publishes again
        }
        async with self.r.pipeline(transaction=True) as p:
            p.hset(run_key(t.run, "dead"), t.key(), json.dumps(record, ensure_ascii=False))
            p.srem(run_key(t.run, "open"), t.key())
            p.xack(claim.stream, GROUP, claim.message_id)
            p.xdel(claim.stream, claim.message_id)
            await p.execute()

    async def release_scheduled(self, batch: int = 200) -> int:
        """Moves back to their stream the tasks of this queue's lanes whose wait is over."""
        moved = 0
        for lane in self.lanes:
            moved += await self._release(keys=[scheduled(lane), stream(lane)], args=[time.time(), batch])
        return moved

    async def pending(self, lanes: tuple[str, ...] = LANES) -> int:
        """Tasks left in those lanes, across the fleet: in the stream (ready or claimed) and scheduled."""
        total = 0
        for lane in lanes:
            total += await self.r.xlen(stream(lane)) + await self.r.zcard(scheduled(lane))
        return total

    async def open_count(self, run: str) -> int:
        return await self.r.scard(run_key(run, "open"))

    async def dead(self, run: str) -> dict[str, dict]:
        raw = await self.r.hgetall(run_key(run, "dead"))
        return {k: json.loads(v) for k, v in raw.items()}

    async def requeue_dead(self, run: str, only: str | None = None) -> int:
        """Publishes the run's dead tasks again, with a clean count of attempts.

        For after the cause was fixed (a reader updated to the new layout, for example).
        `only` limits it to one failure class ("UnknownStructure").
        """
        count = 0
        for key, record in (await self.dead(run)).items():
            if only and failure_class(record["reason"]) != only:
                continue
            task = Task.model_validate(
                {**record["task"], "attempts": 0, "deferrals": 0, "last_error": record["reason"]}
            )
            keys = [run_key(run, "dead"), run_key(run, "open"), stream(lane_of(task))]
            count += await self._requeue(keys=keys, args=[key, task.model_dump_json()])
        if count:
            await self.r.zadd(RUNS, {run: time.time()})
        return count

    async def purge_runs(self, older_than_s: float) -> list[str]:
        """Deletes everything about the runs seeded (or requeued) before that, except unfinished ones."""
        purged = []
        for run in await self.r.zrangebyscore(RUNS, "-inf", time.time() - older_than_s):
            keys = [RUNS, run_key(run, "open"), *(run_key(run, name) for name in RUN_KEYS)]
            if await self._purge(keys=keys, args=[run]):
                purged.append(run)
        return purged
