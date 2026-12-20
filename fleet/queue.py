"""Task queue on Redis Streams, shared by every worker.

- `fleet:tasks` (stream, group `fleet`): tasks ready to run. Each worker claims with
  XREADGROUP; a task only leaves the stream (XACK + XDEL) when it ends, done or dead.
  So XLEN is the real size of the work left, which an autoscaler can read.
- A task claimed by a worker that died comes back through XAUTOCLAIM after
  `claim_timeout_ms`.
- `fleet:scheduled` (sorted set, score = when it may run): tasks waiting for their next
  attempt. One worker at a time (lock `fleet:clock`) moves them back to the stream.
- Per run:
  - `fleet:run:{id}:seen`  tasks already published (the same URL is never published twice)
  - `fleet:run:{id}:open`  tasks not finished yet. A task leaves the set through SREM, which
                           can repeat without breaking the count if two copies of the same
                           task finish.
  - `fleet:run:{id}:dead`  task → reason, for the ones we gave up on
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from .tasks import Task

STREAM = "fleet:tasks"
GROUP = "fleet"
SCHEDULED = "fleet:scheduled"
CLOCK = "fleet:clock"


def run_key(run: str, name: str) -> str:
    return f"fleet:run:{run}:{name}"


@dataclass
class Claim:
    message_id: str
    task: Task


class Queue:
    def __init__(self, redis: Redis, claim_timeout_ms: int = 30_000):
        self.r = redis
        self.claim_timeout_ms = claim_timeout_ms

    async def setup(self) -> None:
        try:
            await self.r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def publish(self, task: Task) -> bool:
        """Publishes the task, unless the same URL was already published in this run."""
        if not await self.r.sadd(run_key(task.run, "seen"), task.key()):
            return False
        async with self.r.pipeline(transaction=True) as p:
            p.sadd(run_key(task.run, "open"), task.key())
            p.xadd(STREAM, {"task": task.model_dump_json()})
            await p.execute()
        return True

    async def claim(self, consumer: str, block_ms: int = 1000) -> Claim | None:
        # First, a task left behind by a worker that died.
        _, recovered, _ = await self.r.xautoclaim(
            STREAM, GROUP, consumer, min_idle_time=self.claim_timeout_ms, start_id="0-0", count=1
        )
        if recovered:
            msg_id, fields = recovered[0]
            return Claim(msg_id, Task.model_validate_json(fields["task"]))
        reply = await self.r.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=1, block=block_ms)
        if not reply:
            return None
        msg_id, fields = reply[0][1][0]
        return Claim(msg_id, Task.model_validate_json(fields["task"]))

    async def done(self, claim: Claim) -> None:
        t = claim.task
        async with self.r.pipeline(transaction=True) as p:
            p.srem(run_key(t.run, "open"), t.key())
            p.xack(STREAM, GROUP, claim.message_id)
            p.xdel(STREAM, claim.message_id)
            await p.execute()

    async def reschedule(self, claim: Claim, reason: str, wait_s: float, deferral: bool = False) -> None:
        current = claim.task
        count = {"deferrals": current.deferrals + 1} if deferral else {"attempts": current.attempts + 1}
        t = current.model_copy(update={**count, "last_error": reason})
        async with self.r.pipeline(transaction=True) as p:
            p.zadd(SCHEDULED, {t.model_dump_json(): time.time() + wait_s})
            p.xack(STREAM, GROUP, claim.message_id)
            p.xdel(STREAM, claim.message_id)
            await p.execute()

    async def kill(self, claim: Claim, reason: str) -> None:
        t = claim.task
        record = {"kind": t.kind, "url": t.url, "reason": reason, "attempts": t.attempts + 1}
        async with self.r.pipeline(transaction=True) as p:
            p.hset(run_key(t.run, "dead"), t.key(), json.dumps(record, ensure_ascii=False))
            p.srem(run_key(t.run, "open"), t.key())
            p.xack(STREAM, GROUP, claim.message_id)
            p.xdel(STREAM, claim.message_id)
            await p.execute()

    async def release_scheduled(self, batch: int = 200) -> int:
        """Moves back to the stream the tasks whose wait is over. One worker at a time does it."""
        if not await self.r.set(CLOCK, "1", nx=True, px=5000):
            return 0
        try:
            due = await self.r.zrangebyscore(SCHEDULED, 0, time.time(), start=0, num=batch)
            for member in due:
                async with self.r.pipeline(transaction=True) as p:
                    p.zrem(SCHEDULED, member)
                    p.xadd(STREAM, {"task": member})
                    await p.execute()
            return len(due)
        finally:
            await self.r.delete(CLOCK)

    async def pending(self) -> int:
        """Tasks left across the whole fleet: in the stream (ready or claimed) and scheduled."""
        return await self.r.xlen(STREAM) + await self.r.zcard(SCHEDULED)

    async def open_count(self, run: str) -> int:
        return await self.r.scard(run_key(run, "open"))

    async def dead(self, run: str) -> dict[str, dict]:
        raw = await self.r.hgetall(run_key(run, "dead"))
        return {k: json.loads(v) for k, v in raw.items()}
