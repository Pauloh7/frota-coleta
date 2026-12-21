"""Command line.

python -m fleet seed notices http://localhost:8001/notices      creates a run
python -m fleet seed sigpub --association amupe --day 2026-12-17
python -m fleet worker [--until-empty]                          runs a worker
python -m fleet verify <run> [--out items.jsonl]
python -m fleet requeue-dead <run> [--only UnknownStructure]    tries the dead tasks again
python -m fleet demo [--workers 4] [--faults '{"p_5xx": 0.1}']
                                                                everything in one process,
                                                                with in-memory Redis
                                                                (fakeredis) and the target
                                                                site in a thread
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from prometheus_client import start_http_server
from redis.asyncio import Redis

from . import state
from .config import Config
from .fetcher import HttpFetcher
from .queue import Queue, run_key
from .sources import SOURCES
from .worker import run

log = logging.getLogger("fleet.cli")

GOOD_STATUSES = ("ok", "confirmed_empty")


def _redis(config: Config) -> Redis:
    return Redis.from_url(config.redis_url, decode_responses=True)


async def _seed(config: Config, source: str, params: dict[str, str]) -> None:
    r = _redis(config)
    queue = Queue(r, config.claim_timeout_ms)
    await queue.setup()
    purged = await queue.purge_runs(config.run_ttl_s)
    if purged:
        log.info("purged %d finished runs older than %g days", len(purged), config.run_ttl_s / 86400)
    print(await state.create_run(r, queue, SOURCES[source], **params))
    await r.aclose()


async def _worker(config: Config, until_empty: bool) -> None:
    if config.metrics_port:
        start_http_server(config.metrics_port)
    stop = asyncio.Event()
    with suppress(NotImplementedError):  # Windows has no signal handlers in the event loop
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    r = _redis(config)
    fetcher = HttpFetcher(config.timeout_s)
    try:
        await run(r, fetcher, config, until_empty=until_empty, stop=stop)
    finally:
        await fetcher.close()
        await r.aclose()


async def _verify(config: Config, run_id: str, out: Path | None) -> int:
    r = _redis(config)
    v = await state.verdict(r, Queue(r), run_id)
    if out:
        with out.open("w", encoding="utf-8", newline="\n") as f:
            for item in await state.items(r, run_id):
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    await r.aclose()
    print(json.dumps(v, ensure_ascii=False, indent=2))
    return 0 if v["status"] in GOOD_STATUSES else 1


async def _requeue_dead(config: Config, run_id: str, only: str | None) -> int:
    r = _redis(config)
    queue = Queue(r)
    await queue.setup()
    if not await r.exists(run_key(run_id, "meta")):
        print(f"run not found: {run_id}", file=sys.stderr)
        await r.aclose()
        return 1
    print(f"{await queue.requeue_dead(run_id, only)} tasks requeued")
    await r.aclose()
    return 0


def _start_target(faults_json: str, count: int) -> tuple[str, object]:
    import uvicorn

    from target_site.app import Faults, create_app

    app = create_app(count=count, faults=Faults.model_validate_json(faults_json))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", app


async def _demo(config: Config, workers: int, faults: str, count: int) -> int:
    import fakeredis

    base, app = _start_target(faults, count)
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    queue = Queue(r, config.claim_timeout_ms)
    await queue.setup()
    run_id = await state.create_run(r, queue, SOURCES["notices"], url=f"{base}/notices")
    start = time.perf_counter()
    fetchers = [HttpFetcher(config.timeout_s) for _ in range(workers)]
    await asyncio.gather(*(run(r, f, config, until_empty=True, name=f"demo-{i}") for i, f in enumerate(fetchers)))
    duration = time.perf_counter() - start
    for f in fetchers:
        await f.close()
    v = await state.verdict(r, queue, run_id)
    v["duration_s"] = round(duration, 1)
    v["site_responses"] = dict(app.state.counts)
    print(json.dumps(v, ensure_ascii=False, indent=2))
    return 0 if v["status"] in GOOD_STATUSES else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(prog="fleet")
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("seed", help="create a run and publish its first tasks")
    seed_sources = s.add_subparsers(dest="source", required=True)
    seed_sources.add_parser("notices", help="the local target site").add_argument("url")
    sp = seed_sources.add_parser("sigpub", help="a SIGPub gazette (diariomunicipal.com.br)")
    sp.add_argument("--association", required=True, help="e.g. amupe")
    sp.add_argument("--day", required=True, help="YYYY-MM-DD")
    w = sub.add_parser("worker", help="run a worker")
    w.add_argument("--until-empty", action="store_true", help="exit when the queue is empty")
    v = sub.add_parser("verify", help="print the run's verdict; exit code 0 only for ok/confirmed_empty")
    v.add_argument("run")
    v.add_argument("--out", type=Path, help="write the items as JSON lines")
    q = sub.add_parser("requeue-dead", help="publish the run's dead tasks again, once their cause is fixed")
    q.add_argument("run")
    q.add_argument("--only", metavar="CLASS", help="only this failure class, e.g. UnknownStructure")
    d = sub.add_parser("demo", help="run everything in one process against the target site")
    d.add_argument("--workers", type=int, default=4)
    d.add_argument("--faults", default="{}", help='JSON with the target site faults, e.g. {"p_5xx": 0.1}')
    d.add_argument("--count", type=int, default=1234, help="how many notices the target site has")
    args = ap.parse_args(argv)

    config = Config.from_env()
    if args.command == "seed":
        params = {"url": args.url} if args.source == "notices" else {"association": args.association, "day": args.day}
        asyncio.run(_seed(config, args.source, params))
        return 0
    if args.command == "worker":
        asyncio.run(_worker(config, args.until_empty))
        return 0
    if args.command == "verify":
        return asyncio.run(_verify(config, args.run, args.out))
    if args.command == "requeue-dead":
        return asyncio.run(_requeue_dead(config, args.run, args.only))
    return asyncio.run(_demo(config, args.workers, args.faults, args.count))


if __name__ == "__main__":
    sys.exit(main())
