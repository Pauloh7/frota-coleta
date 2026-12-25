"""A day left halfway, in a file, for a scheduler that starts with an empty Redis each time.

`daily` stops cleanly when its time runs out, and goes on from there if Redis kept the run. On GitHub
Actions it does not, so `daily --halfway FILE` writes what the run had and the next call puts it back:
no page is asked twice.

With `--verdicts-only` the file is `slim`, because it goes to a public branch: the items are reduced to
their ids, and each task to what the source says it needs to be read (`Source.slim`). Error messages,
which may quote a page, are reduced to their class. The pages kept for `fleet reread` stay out.

The file is all or nothing. Every open task must be in it, or saving fails: a run with an open task
that is nowhere would never end. One that cannot be read is ignored, and the day starts over.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from redis.asyncio import Redis

from .queue import LANES, RUN_KEYS, RUNS, Queue, failure_class, run_key, scheduled, stream
from .sources import SOURCES
from .tasks import Task

log = logging.getLogger("fleet.halfway")

VERSION = 1


def _slim_task(task: Task) -> Task:
    slim = getattr(SOURCES[task.source], "slim", None)
    if slim is None:
        raise ValueError(f"source {task.source} does not say what its tasks can do without")
    error = failure_class(task.last_error) if task.last_error else None
    return task.model_copy(update={"data": slim(task.data), "last_error": error, "parent": None})


async def _tasks(redis: Redis, run: str) -> dict[str, Task]:
    """The run's tasks in the queue, by key: ready, claimed or waiting for another attempt."""
    raw: list[str] = []
    for lane in LANES:
        raw += [fields["task"] for _, fields in await redis.xrange(stream(lane)) or []]
        raw += await redis.zrange(scheduled(lane), 0, -1)
    tasks = [Task.model_validate_json(t) for t in raw]
    return {t.key(): t for t in tasks if t.run == run}


async def dump(redis: Redis, run: str, *, slim: bool) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    for name in RUN_KEYS:
        kind = await redis.type(run_key(run, name))
        if kind == "set":
            keys[name] = sorted(await redis.smembers(run_key(run, name)))
        elif kind == "hash":
            keys[name] = await redis.hgetall(run_key(run, name))
    tasks = await _tasks(redis, run)
    if set(tasks) != set(keys.get("open", [])):
        raise RuntimeError(f"run {run}: the open tasks and the queue do not match, not saving it halfway")
    if slim:
        keys.pop("pages", None)
        keys.get("meta", {}).pop("kept_bytes", None)
        keys["items"] = {i: json.dumps({"id": i}) for i in keys.get("items", {})}
        tasks = {k: _slim_task(t) for k, t in tasks.items()}
        for key, raw in keys.get("dead", {}).items():
            record = json.loads(raw)
            record["reason"] = failure_class(record["reason"])
            record["task"] = _slim_task(Task.model_validate(record["task"])).model_dump()
            keys["dead"][key] = json.dumps(record, ensure_ascii=False)
    return {
        "version": VERSION,
        "run": run,
        "slim": slim,
        "seeded": await redis.zscore(RUNS, run),
        "keys": {name: value for name, value in keys.items() if value},
        "tasks": [t.model_dump() for t in tasks.values()],
    }


async def save(redis: Redis, path: Path, runs: list[str], *, slim: bool) -> None:
    """Writes these unfinished runs, or removes the file if there is none."""
    if not runs:
        path.unlink(missing_ok=True)
        return
    text = json.dumps([await dump(redis, run, slim=slim) for run in runs], ensure_ascii=False, indent=1)
    path.write_text(text + "\n", encoding="utf-8", newline="\n")
    log.info("%d run(s) left halfway in %s", len(runs), path)


async def load(redis: Redis, path: Path, *, keep_items: bool) -> list[str]:
    """Puts the runs of the file back in Redis and in the queue. Returns the ones it put back."""
    if not path.exists():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        parsed = [(e, [Task.model_validate(t) for t in e["tasks"]]) for e in entries]
        for entry, tasks in parsed:
            if entry["version"] != VERSION:
                raise ValueError(f"version {entry['version']}, not {VERSION}")
            if {t.key() for t in tasks} != set(entry["keys"]["open"]) or not entry["keys"]["meta"]:
                raise ValueError("its tasks are not the open ones")
            if unknown := set(entry["keys"]) - set(RUN_KEYS):
                raise ValueError(f"unknown keys {sorted(unknown)}")
    except (ValueError, KeyError, TypeError) as e:
        log.warning("%s cannot be used, the day starts over: %s", path, e)
        return []
    queue = Queue(redis)
    await queue.setup()
    back = []
    for entry, tasks in parsed:
        run = entry["run"]
        if entry["slim"] and keep_items:
            log.warning("run %s was saved without its items, and they are wanted now: the day starts over", run)
            continue
        if await redis.exists(run_key(run, "meta")):
            continue  # this Redis kept it
        async with redis.pipeline(transaction=True) as p:
            for name, value in entry["keys"].items():
                if isinstance(value, dict):
                    p.hset(run_key(run, name), mapping=value)
                else:
                    p.sadd(run_key(run, name), *value)
            for task in tasks:
                await queue.add(task, p)
            p.zadd(RUNS, {run: entry["seeded"]})
            await p.execute()
        log.info("run %s is back, with %d tasks left", run, len(tasks))
        back.append(run)
    return back
