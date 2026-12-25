"""Task queue on Redis Streams, shared by every worker.

There are two lanes, each with its own stream and its own retries: `http` for the tasks plain HTTP
reads, `browser` for the ones a source names in `browser_kinds`. A worker serves the lanes it was
given (`FLEET_LANES`). So the workers with Chromium, heavy, scale apart from the others, and a worker
without it never gets a page that needs it.

- `fleet:tasks` (stream, group `fleet`), and `fleet:tasks:browser`: tasks ready to run or running. A task only
  leaves the stream (XACK + XDEL) when it ends, done or dead. So XLEN is the real size of the work
  left, which an autoscaler can read.
- `{stream}:site:{domain}` (list): the ids of the messages of that site nobody has claimed yet.
  `{stream}:sites` (sorted set, score = when to look at it again): the sites with any. A worker claims from
  the site that has been free the longest, and one whose turn is not now (see pacing.py) is passed over. So
  no slot holds a task just to wait, and a site on pause does not stop the others. This only chooses:
  the turn itself is still taken by the worker, before each request.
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
  - `fleet:run:{id}:pages` task → the page its reader refused, or its address in the bucket (kept.py).
                           `kept_bytes`, in `meta`, is their size here
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from .pacing import domain
from .tasks import Task

GROUP = "fleet"
LANES = ("http", "browser")
STREAM = "fleet:tasks"  # of the http lane; streams() gives each lane's
SCHEDULED = "fleet:scheduled"
RUNS = "fleet:runs"
NO_LIMIT = 2**53  # the largest whole number a Lua script tells from the next one
POLL_S = 0.05  # how long a claim waits, at most, before it looks for new tasks

# Every key a run may have. Purging a run deletes them all at once: a verdict over half of
# them (the dead tasks gone, the items still there) could come out `ok` by mistake.
RUN_KEYS = (
    "seen",
    "open",
    "dead",
    "pages",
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

# The only way into a stream: a message that is not in the list of its site would never be claimed.
# The time is Redis's, so the clocks of the workers do not matter.
ENQUEUE_LUA = """
local function now_ms()
  local t = redis.call('TIME')
  return t[1] * 1000 + math.floor(t[2] / 1000)
end
local function enqueue(stream, site, task)
  local id = redis.call('XADD', stream, '*', 'task', task, 'site', site)
  redis.call('RPUSH', stream .. ':site:' .. site, id)
  redis.call('ZADD', stream .. ':sites', 'NX', now_ms(), site)
end
"""

# KEYS: stream. ARGV: site, task json.
ADD_LUA = ENQUEUE_LUA + "enqueue(KEYS[1], ARGV[1], ARGV[2])"

# KEYS: seen, open, stream. ARGV: task key, site, task json.
PUBLISH_LUA = (
    ENQUEUE_LUA
    + """
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('SADD', KEYS[2], ARGV[1])
enqueue(KEYS[3], ARGV[2], ARGV[3])
return 1
"""
)

# KEYS: stream. ARGV: group, message id, site, task json. For a message an older version left there.
ADOPT_LUA = (
    ENQUEUE_LUA
    + """
if #redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1) > 0 then return 0 end
if redis.call('XDEL', KEYS[1], ARGV[2]) == 0 then return 0 end
enqueue(KEYS[1], ARGV[3], ARGV[4])
return 1
"""
)

# KEYS: stream. ARGV: group, consumer, gap in ms.
# Returns {0, message id, task json}, or {ms until a site is worth another look}, or {} with no site at all.
# Each step claims, or takes a site out, or moves it to the future: so it ends.
CLAIM_LUA = (
    ENQUEUE_LUA
    + """
local sites, now = KEYS[1] .. ':sites', now_ms()
while true do
  local first = redis.call('ZRANGE', sites, 0, 0, 'WITHSCORES')
  if #first == 0 then return {} end
  local site, at = first[1], tonumber(first[2])
  if at > now then return {at - now} end
  local list = KEYS[1] .. ':site:' .. site
  local busy = redis.call('PTTL', 'fleet:pace:' .. site)
  if busy > 0 then
    redis.call('ZADD', sites, now + busy, site)
  else
    local id = redis.call('LPOP', list)
    if redis.call('EXISTS', list) == 0 then
      redis.call('ZREM', sites, site)
    else
      -- Until this worker takes the turn, nobody else comes for it.
      redis.call('ZADD', sites, now + ARGV[3], site)
    end
    if id then
      redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, id, 'FORCE', 'JUSTID')
      local entry = redis.call('XRANGE', KEYS[1], id, id)
      if #entry > 0 then return {0, id, entry[1][2][2]} end
    end
  end
end
"""
)

# KEYS: scheduled, stream. ARGV: task json, site, task json, site... One that another worker moved is skipped.
RELEASE_LUA = (
    ENQUEUE_LUA
    + """
local moved = 0
for i = 1, #ARGV, 2 do
  if redis.call('ZREM', KEYS[1], ARGV[i]) == 1 then
    enqueue(KEYS[2], ARGV[i + 1], ARGV[i])
    moved = moved + 1
  end
end
return moved
"""
)

# KEYS: stream. ARGV: group, consumer, message id. JUSTID: a renewal is not a delivery.
RENEW_LUA = """
local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #entry == 0 or entry[1][2] ~= ARGV[2] then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""

# KEYS: stream. ARGV: group, consumer, message id, site, task json.
HAND_BACK_LUA = (
    ENQUEUE_LUA
    + """
local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #entry == 0 or entry[1][2] ~= ARGV[2] then return 0 end
redis.call('XACK', KEYS[1], ARGV[1], ARGV[3])
redis.call('XDEL', KEYS[1], ARGV[3])
enqueue(KEYS[1], ARGV[4], ARGV[5])
return 1
"""
)

# KEYS: dead, open, stream. ARGV: task key, site, task json.
REQUEUE_LUA = (
    ENQUEUE_LUA
    + """
if redis.call('HDEL', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('SADD', KEYS[2], ARGV[1])
enqueue(KEYS[3], ARGV[2], ARGV[3])
return 1
"""
)

# KEYS: pages, meta. ARGV: task key, page, most bytes the run may keep.
KEEP_PAGE_LUA = """
local before = redis.call('HSTRLEN', KEYS[1], ARGV[1])
local added = string.len(ARGV[2]) - before
local total = tonumber(redis.call('HGET', KEYS[2], 'kept_bytes') or '0') + added
if total > tonumber(ARGV[3]) then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('HINCRBY', KEYS[2], 'kept_bytes', added)
return 1
"""

DROP_PAGE_LUA = """
local function drop(pages, meta, key)
  local size = redis.call('HSTRLEN', pages, key)
  if size == 0 then return end
  redis.call('HDEL', pages, key)
  redis.call('HINCRBY', meta, 'kept_bytes', -size)
end
"""

# KEYS: pages, meta. ARGV: task key.
DONE_PAGE_LUA = DROP_PAGE_LUA + "drop(KEYS[1], KEYS[2], ARGV[1])"

# KEYS: dead, pages, meta. ARGV: task key, its record as it was read, the new record or "" for none.
# If somebody else changed the record meanwhile (it was requeued, and maybe died again), theirs stays.
SETTLE_LUA = (
    DROP_PAGE_LUA
    + """
if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
if ARGV[3] ~= '' then
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
else
  redis.call('HDEL', KEYS[1], ARGV[1])
  drop(KEYS[2], KEYS[3], ARGV[1])
end
return 1
"""
)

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


def _record_text(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False)


class Queue:
    def __init__(
        self, redis: Redis, claim_timeout_ms: int = 30_000, lanes: tuple[str, ...] = LANES, site_gap_ms: int = 0
    ):
        unknown = set(lanes) - set(LANES)
        if unknown or not lanes:
            raise ValueError(f"lanes must be some of {LANES}, not {lanes}")
        self.r = redis
        self.claim_timeout_ms = claim_timeout_ms
        self.lanes = tuple(lanes)  # the ones this queue claims from; it publishes to any
        # After a claim, its site is left alone for this long, for the worker to take the turn. A longer
        # interval than this is seen in the turn itself, once taken.
        self.site_gap_ms = site_gap_ms
        self._turn = 0
        self._add = redis.register_script(ADD_LUA)
        self._publish = redis.register_script(PUBLISH_LUA)
        self._adopt = redis.register_script(ADOPT_LUA)
        self._claim = redis.register_script(CLAIM_LUA)
        self._release = redis.register_script(RELEASE_LUA)
        self._renew = redis.register_script(RENEW_LUA)
        self._hand_back = redis.register_script(HAND_BACK_LUA)
        self._requeue = redis.register_script(REQUEUE_LUA)
        self._keep_page = redis.register_script(KEEP_PAGE_LUA)
        self._done_page = redis.register_script(DONE_PAGE_LUA)
        self._settle = redis.register_script(SETTLE_LUA)
        self._purge = redis.register_script(PURGE_LUA)

    async def setup(self) -> None:
        for lane in LANES:
            try:
                await self.r.xgroup_create(stream(lane), GROUP, id="0", mkstream=True)
            except ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise
            await self._adopt_old(stream(lane))

    async def _adopt_old(self, name: str) -> None:
        """Puts in the list of their site the tasks queued by a version that had no such list."""
        oldest: Any = await self.r.xrange(name, count=1)
        if not oldest or "site" in oldest[0][1]:
            return
        messages: Any = await self.r.xrange(name)
        for msg_id, fields in messages:
            if "site" not in fields:
                site = domain(Task.model_validate_json(fields["task"]).url)
                await self._adopt(keys=[name], args=[GROUP, msg_id, site, fields["task"]])

    async def add(self, task: Task, client: Redis | None = None) -> None:
        """Puts the task in its lane, without looking at its run. `client` can be a pipeline."""
        args = [domain(task.url), task.model_dump_json()]
        await self._add(keys=[stream(lane_of(task))], args=args, client=client)

    async def publish(self, task: Task) -> bool:
        """Publishes the task, unless the same URL was already published in this run."""
        keys = [run_key(task.run, "seen"), run_key(task.run, "open"), stream(lane_of(task))]
        return bool(await self._publish(keys=keys, args=[task.key(), domain(task.url), task.model_dump_json()]))

    async def claim(self, consumer: str, block_ms: int = 1000) -> Claim | None:
        """A task whose site can be asked now, waiting up to `block_ms` for one."""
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
        # Then a new one. The first lane changes every call, so none waits for another to empty.
        self._turn = (self._turn + 1) % len(self.lanes)
        order = self.lanes[self._turn :] + self.lanes[: self._turn]
        deadline = time.monotonic() + block_ms / 1000
        while True:
            pause = POLL_S
            for lane in order:
                reply = await self._claim(keys=[stream(lane)], args=[GROUP, consumer, self.site_gap_ms])
                if len(reply) == 3:
                    return Claim(reply[1], Task.model_validate_json(reply[2]), consumer, lane=lane)
                if reply:
                    pause = min(pause, reply[0] / 1000)
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            await asyncio.sleep(min(pause, left))

    async def renew(self, claim: Claim) -> bool:
        """Restarts the claim's timeout. False if the task is no longer this consumer's."""
        return bool(await self._renew(keys=[claim.stream], args=[GROUP, claim.consumer, claim.message_id]))

    async def hand_back(self, claim: Claim) -> bool:
        """Gives an unfinished task back at once, for a worker that is shutting down.

        It goes back as a new message: a clean shutdown says nothing against the task, so it
        counts neither as an attempt nor as a delivery.
        """
        task = claim.task
        args = [GROUP, claim.consumer, claim.message_id, domain(task.url), task.model_dump_json()]
        return bool(await self._hand_back(keys=[claim.stream], args=args))

    async def done(self, claim: Claim) -> None:
        t = claim.task
        async with self.r.pipeline(transaction=True) as p:
            # A page kept when the task died before being requeued is of no use any more.
            await self._done_page(keys=[run_key(t.run, "pages"), run_key(t.run, "meta")], args=[t.key()], client=p)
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
            p.hset(run_key(t.run, "dead"), t.key(), _record_text(record))
            p.srem(run_key(t.run, "open"), t.key())
            p.xack(claim.stream, GROUP, claim.message_id)
            p.xdel(claim.stream, claim.message_id)
            await p.execute()

    async def release_scheduled(self, batch: int = 200) -> int:
        """Moves back to their stream the tasks of this queue's lanes whose wait is over.

        Two workers may read the same batch: each task goes with one of them, and what is left goes
        in the next call, which every worker makes before each claim.
        """
        moved = 0
        for lane in self.lanes:
            due = await self.r.zrangebyscore(scheduled(lane), "-inf", time.time(), start=0, num=batch)
            if due:
                args = [arg for t in due for arg in (t, domain(Task.model_validate_json(t).url))]
                moved += await self._release(keys=[scheduled(lane), stream(lane)], args=args)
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
            count += await self._requeue(keys=keys, args=[key, domain(task.url), task.model_dump_json()])
        if count:
            await self.r.zadd(RUNS, {run: time.time()})
        return count

    async def keep_page(self, task: Task, page: str, max_bytes: int | None = None) -> bool:
        """Keeps the page a task is about to die with, or its address (kept.py).

        False if the run has no room left for it. An address takes none, so it comes without a limit.
        """
        keys = [run_key(task.run, "pages"), run_key(task.run, "meta")]
        return bool(
            await self._keep_page(keys=keys, args=[task.key(), page, NO_LIMIT if max_bytes is None else max_bytes])
        )

    async def kept_page(self, run: str, key: str) -> str | None:
        return await self.r.hget(run_key(run, "pages"), key)

    async def revive(self, run: str, key: str, record: dict[str, Any]) -> bool:
        """Takes out of the dead a task whose kept page was read. `record` is what `dead` gave."""
        if not await self._settle_dead(run, key, record, ""):
            return False
        await self.r.zadd(RUNS, {run: time.time()})
        return True

    async def still_dead(self, run: str, key: str, record: dict[str, Any], reason: str) -> bool:
        """The kept page was refused again: the task keeps it, with the reason of now."""
        return await self._settle_dead(run, key, record, _record_text({**record, "reason": reason}))

    async def _settle_dead(self, run: str, key: str, record: dict[str, Any], new: str) -> bool:
        keys = [run_key(run, name) for name in ("dead", "pages", "meta")]
        return bool(await self._settle(keys=keys, args=[key, _record_text(record), new]))

    async def purge_runs(self, older_than_s: float) -> list[str]:
        """Deletes everything about the runs seeded (or requeued) before that, except unfinished ones."""
        purged = []
        for run in await self.r.zrangebyscore(RUNS, "-inf", time.time() - older_than_s):
            keys = [RUNS, run_key(run, "open"), *(run_key(run, name) for name in RUN_KEYS)]
            if await self._purge(keys=keys, args=[run]):
                purged.append(run)
        return purged
