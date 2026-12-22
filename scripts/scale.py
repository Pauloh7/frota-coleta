"""How much faster the fleet gets with more workers, against the local target site only.

    python scripts/scale.py --sites 32 --workers 1 2 4 8 --notices 40 --out scale.json

Each round starts from an empty Redis, with the workers already up and idle. The clock runs from
the first run seeded to the last task done, and a round only counts if every verdict is `ok`.
`--notices` is per site and per worker, so that every round lasts about as long.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

from redis.asyncio import Redis
from redis.exceptions import RedisError

from fleet import metrics, state
from fleet.queue import Queue
from fleet.sources import SOURCES
from target_site.app import PAGE_SIZE

COMPOSE = ["docker", "compose", "-f", str(Path(__file__).parents[1] / "infra" / "scale.yml")]


def compose(*args: str, **env: str) -> str:
    return subprocess.run(
        [*COMPOSE, *args], check=True, capture_output=True, text=True, env={**os.environ, **env}
    ).stdout


def cpu_seconds() -> dict[str, float]:
    """CPU used so far by each container."""
    used = {}
    for name in compose("ps", "--format", "{{.Name}}").split():
        out = subprocess.run(
            ["docker", "exec", name, "cat", "/sys/fs/cgroup/cpu.stat"], check=True, capture_output=True, text=True
        ).stdout
        used[name] = int(out.split()[1]) / 1e6
    return used


def slot_seconds(workers: int) -> dict[str, float]:
    """How long the slots of the workers waited for the turn of a site, and for its answers."""
    names = [n for n in compose("ps", "--format", "{{.Name}}").split() if "-worker-" in n]
    assert len(names) == workers
    total = {"turn": 0.0, "answer": 0.0}
    read = "import urllib.request as u; print(u.urlopen('http://127.0.0.1:9100/metrics').read().decode())"
    for name in names:
        text = subprocess.run(
            ["docker", "exec", name, "python", "-c", read], check=True, capture_output=True, text=True
        ).stdout
        for key, metric in (("turn", metrics.PACING_WAIT), ("answer", metrics.LATENCY)):
            prefix = metric.describe()[0].name + "_sum{"
            total[key] += sum(float(line.rsplit(" ", 1)[1]) for line in text.splitlines() if line.startswith(prefix))
    return total


async def measure(workers: int, slots: int, sites: int, notices: int) -> dict:
    count = notices * workers
    env = {"WORKERS": str(workers), "SLOTS": str(slots), "TARGET_COUNT": str(count)}
    compose("up", "-d", "--force-recreate", "--remove-orphans", **env)
    redis = Redis.from_url("redis://127.0.0.1:6390/0", decode_responses=True)
    queue = Queue(redis)
    try:
        while True:  # every worker is connected, looking for work
            try:
                await queue.setup()
                hosts = {c["addr"].rsplit(":", 1)[0] for c in await redis.client_list() if c["cmd"] != "client|list"}
                if len(hosts) >= workers:
                    break
            except RedisError as e:  # still starting
                print("waiting:", type(e).__name__)
            await asyncio.sleep(0.5)
        await asyncio.sleep(3)
        before = cpu_seconds()
        start = time.perf_counter()
        runs = [
            await state.create_run(redis, queue, SOURCES["notices"], url=f"http://site{n:02d}:8001/notices")
            for n in range(1, sites + 1)
        ]
        while await queue.pending():
            await asyncio.sleep(0.05)
        seconds = time.perf_counter() - start
        after = cpu_seconds()
        waited = slot_seconds(workers)
        verdicts = [await state.verdict(redis, queue, run) for run in runs]
    finally:
        await redis.aclose()
    bad = [v["reason"] for v in verdicts if v["status"] != "ok" or v["detailed"] != count]
    if bad:
        raise SystemExit(f"{workers} workers: {len(bad)} runs not ok, the first: {bad[0]}")
    requests = sites * (count + -(-count // PAGE_SIZE))
    cpu: dict[str, float] = {}
    for name, used in after.items():
        service = name.split("-")[-2]
        cpu[service] = round(cpu.get(service, 0) + (used - before[name]) / seconds, 2)
    return {
        "workers": workers,
        "slots_per_worker": slots,
        "sites": sites,
        "items": sites * count,
        "requests": requests,
        "seconds": round(seconds, 1),
        "requests_per_second": round(requests / seconds, 1),
        "slot_time_waiting_for_a_turn": round(waited["turn"] / (seconds * workers * slots), 2),
        "slot_time_waiting_for_an_answer": round(waited["answer"] / (seconds * workers * slots), 2),
        "cores_used": cpu,
    }


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 8])
    p.add_argument("--slots", type=int, default=8, help="tasks at the same time in each worker")
    p.add_argument("--sites", type=int, default=32, help="up to 32")
    p.add_argument("--notices", type=int, default=40, help="per site and per worker")
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    rounds = []
    try:
        for workers in args.workers:
            rounds.append(await measure(workers, args.slots, args.sites, args.notices))
            print(json.dumps(rounds[-1]), flush=True)
    finally:
        compose("down", "--volumes")
    if args.out:
        args.out.write_text(json.dumps(rounds, indent=2) + "\n", encoding="utf-8", newline="\n")


asyncio.run(main())
