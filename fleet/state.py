"""What the run has collected so far, kept in Redis, and the completeness verdict.

A run only ends as `ok` when:
- every expected group got an announced total, and no group got two different totals;
- in each group, the distinct ids read on the listings = the announced total;
- the details read = the listed ids (same set);
- if the source has an independent check (the PDF edition), every expected check was read
  and the set of ids it carries = the set of listed ids;
- no task died.

Keys per run (`fleet:run:{id}:...`): `meta`, `groups` (set), `announced` (hash group →
total), `conflicts` (set), `listed` (hash id → group), `items` (hash id → json),
`checks_expected`, `checks_read` and `check_ids` (sets). A new one must go into
`queue.RUN_KEYS`, or purging the run leaves it behind.
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from datetime import UTC, datetime

from redis.asyncio import Redis

from .queue import RUNS, Queue, run_key
from .sources import reader_version
from .sources.base import ReadResult, Source

GOOD_STATUSES = ("ok", "confirmed_empty")


async def create_run(redis: Redis, queue: Queue, source: Source, **params: str) -> str:
    now = datetime.now(UTC)
    run = f"{now:%Y%m%dT%H%M%SZ}-{secrets.token_hex(2)}"
    await redis.hset(
        run_key(run, "meta"),
        mapping={
            "source": source.name,
            "params": json.dumps(params, ensure_ascii=False),
            "created_at": now.isoformat(timespec="seconds"),
        },
    )
    await redis.zadd(RUNS, {run: now.timestamp()})
    for task in source.seed(run, **params):
        await queue.publish(task)
    return run


async def record(redis: Redis, run: str, result: ReadResult) -> None:
    def k(name: str) -> str:
        return run_key(run, name)

    for group, total in result.announced.items():
        await redis.hsetnx(k("announced"), group, total)
        stored = await redis.hget(k("announced"), group)
        if int(stored) != total:
            await redis.sadd(k("conflicts"), f"{group}: {stored} and {total}")
    async with redis.pipeline(transaction=True) as p:
        if result.expected_groups:
            p.sadd(k("groups"), *result.expected_groups)
        if result.listed:
            p.hset(k("listed"), mapping=result.listed)
        if result.items:
            p.hset(k("items"), mapping={i["id"]: json.dumps(i, ensure_ascii=False) for i in result.items})
        if result.expected_checks:
            p.sadd(k("checks_expected"), *result.expected_checks)
        if result.check_ids:
            p.sadd(k("check_ids"), *result.check_ids)
        if result.checks_read:
            p.sadd(k("checks_read"), *result.checks_read)
        await p.execute()


async def items(redis: Redis, run: str) -> list[dict]:
    raw = await redis.hgetall(run_key(run, "items"))
    return sorted((json.loads(v) for v in raw.values()), key=lambda i: (len(i["id"]), i["id"]))


def _by_id(values) -> list[str]:
    return sorted(values, key=lambda v: (len(v), v))


async def verdict(redis: Redis, queue: Queue, run: str, sample: int | None = 30) -> dict:
    """The lists of ids that do not match have up to `sample` of them. None, for the database, is all."""

    def k(name: str) -> str:
        return run_key(run, name)

    meta = await redis.hgetall(k("meta"))
    if not meta:
        return {"run": run, "status": "not_found"}
    open_tasks = await queue.open_count(run)
    dead = await queue.dead(run)
    pages = set(await redis.hkeys(k("pages")))
    groups = await redis.smembers(k("groups"))
    announced = {g: int(t) for g, t in (await redis.hgetall(k("announced"))).items()}
    conflicts = await redis.smembers(k("conflicts"))
    listed = await redis.hgetall(k("listed"))
    detailed = set(await redis.hkeys(k("items")))
    checks_expected = await redis.smembers(k("checks_expected"))
    checks_read = await redis.smembers(k("checks_read"))
    check_ids = await redis.smembers(k("check_ids"))

    per_group = Counter(listed.values())
    unannounced = groups - announced.keys()
    mismatched = {g: (announced[g], per_group.get(g, 0)) for g in announced if announced[g] != per_group.get(g, 0)}
    ids = set(listed)
    total = sum(announced.values())

    problems: list[str] = []
    if unannounced:
        problems.append(f"{len(unannounced)} groups without an announced total")
    if mismatched:
        problems.append(f"{len(mismatched)} groups where listed differs from announced")
    if detailed != ids:
        problems.append(
            f"{len(ids - detailed)} listed without detail, {len(detailed - ids)} details not in the listing"
        )
    if dead:
        problems.append(f"{len(dead)} dead tasks")
    if checks_expected - checks_read:
        problems.append(f"{len(checks_expected - checks_read)} checks not read")

    if open_tasks:
        status, reason = "running", f"{open_tasks} tasks still open"
    elif not groups and not announced:
        status, reason = "error", "no group was read (the first page was not read)"
    elif conflicts:
        status, reason = "suspect", f"the site announced different totals for the same group: {sorted(conflicts)[:5]}"
    elif checks_expected and checks_expected <= checks_read and check_ids != ids:
        status = "suspect"
        reason = (
            f"the independent check has {len(check_ids - ids)} ids the listing does not have "
            f"and lacks {len(ids - check_ids)} the listing has"
        )
    elif problems:
        status, reason = "incomplete", "; ".join(problems)
    elif total == 0:
        status, reason = "confirmed_empty", "every group announced zero, with the site's exact message"
    else:
        parts = [f"announced = listed = detailed = {total} in {len(announced)} groups"]
        if checks_expected:
            parts.append(f"equal to the {len(check_ids)} ids of {len(checks_read)} independent checks")
        status, reason = "ok", ", ".join(parts)

    return {
        "run": run,
        "status": status,
        "reason": reason,
        "source": meta["source"],
        "reader": reader_version(meta["source"]),
        "params": json.loads(meta["params"]),
        "created_at": meta["created_at"],
        "groups": len(groups),
        "announced_total": total,
        "listed": len(ids),
        "detailed": len(detailed),
        "groups_without_total": _by_id(unannounced)[:sample],
        "mismatched_groups": dict(sorted(mismatched.items())[:sample]),
        "missing_detail": _by_id(ids - detailed)[:sample],
        "details_not_listed": _by_id(detailed - ids)[:sample],
        "checks": {"expected": len(checks_expected), "read": len(checks_read), "ids": len(check_ids)},
        "in_check_not_in_listing": _by_id(check_ids - ids)[:sample],
        "in_listing_not_in_check": _by_id(ids - check_ids)[:sample] if checks_expected else [],
        "open_tasks": open_tasks,
        "dead_tasks": len(dead),
        "dead_by_reason": _count_reasons(dead),
        "dead_with_page": len(pages & dead.keys()),  # `fleet reread` can read them without the site
    }


def _count_reasons(dead: dict[str, dict]) -> dict[str, int]:
    counts = Counter(d["reason"].split(":", 1)[0] for d in dead.values())
    return dict(counts.most_common())
