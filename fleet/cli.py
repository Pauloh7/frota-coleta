"""Command line.

python -m fleet seed notices http://localhost:8001/notices      creates a run
python -m fleet seed sigpub --association amupe --day 2026-12-17
python -m fleet seed ncevp                                      open solicitations, North Carolina
python -m fleet seed crossref --from 2026-12-15 --until 2026-12-19  SciELO Brazil works, by day of indexing
python -m fleet worker [--until-empty]                          runs a worker
python -m fleet verify <run> [--out items.jsonl]
python -m fleet reread <run> [--only UnknownStructure]          reads again the pages the reader refused,
                                                                without asking the site
python -m fleet cases save <run> [--only UnknownStructure]      writes those pages to cases/, as test cases
python -m fleet cases check [--accept]                          what the readers read in the saved cases
python -m fleet bucket [--days 30]                              creates the S3 bucket those pages may go to
python -m fleet requeue-dead <run> [--only UnknownStructure]    tries the dead tasks again, on the site
python -m fleet migrate                                         creates or updates the tables
python -m fleet store [<run> ...]                               finished runs, Redis → database
python -m fleet seed-missing sigpub --association amupe --since 2026-12-01 [--limit 1]
                                                                days the database does not have
python -m fleet daily sigpub --association amupe --since 2026-12-01 [--limit 1] [--max-minutes 300]
                                                                all of the above, unattended: seeds
                                                                the missing days, collects, stores
python -m fleet history sigpub --association amupe --since 2026-12-01
                                                                the days collected, in Markdown
python -m fleet demo [--workers 4] [--faults '{"p_5xx": 0.1}']
                                                                everything in one process,
                                                                with in-memory Redis
                                                                (fakeredis) and the target
                                                                site in a thread
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import signal
import sys
import threading
import time
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from prometheus_client import start_http_server
from redis.asyncio import Redis
from sqlalchemy import Engine, create_engine

from . import archive, bucket, cases, daily, halfway, kept, page, state, storage, tracing
from .browser import Browser
from .config import Config
from .fetcher import HttpFetcher
from .proxies import ProxyPool
from .queue import Queue, run_key
from .sources import SOURCES
from .state import GOOD_STATUSES
from .worker import run

log = logging.getLogger("fleet.cli")

BRASILIA = timezone(timedelta(hours=-3))  # no daylight saving time since 2019


def _redis(config: Config) -> Redis:
    return Redis.from_url(config.redis_url, decode_responses=True)


def _engine(config: Config) -> Engine:
    if not config.database_url:
        sys.exit("FLEET_DATABASE_URL is not set")
    return create_engine(config.database_url)


def _fetcher(config: Config, proxies: ProxyPool | None = None) -> HttpFetcher:
    """One connection for each task at the same time: with fewer, the extra tasks only wait."""
    return HttpFetcher(config.timeout_s, proxies=proxies, connections=config.concurrency)


def _proxies(config: Config, redis: Redis) -> ProxyPool | None:
    if not config.proxies:
        return None
    pool = ProxyPool(redis, list(config.proxies), config.proxy_cooldown_s, config.max_proxy_cooldown_s)
    log.info("going out through %d proxies", len(pool.proxies))
    return pool


async def _purge(config: Config, queue: Queue) -> None:
    purged = await queue.purge_runs(config.run_ttl_s)
    if purged:
        log.info("purged %d finished runs older than %g days", len(purged), config.run_ttl_s / 86400)


async def _seed(config: Config, source: str, params: dict[str, str]) -> None:
    r = _redis(config)
    queue = Queue(r, config.claim_timeout_ms)
    await queue.setup()
    await _purge(config, queue)
    print(await state.create_run(r, queue, SOURCES[source], **params))
    await r.aclose()


async def _seed_missing(config: Config, source: str, since: date, until: date, limit: int, **params: str) -> int:
    r = _redis(config)
    queue = Queue(r)
    await queue.setup()
    await _purge(config, queue)
    seeded = await archive.seed_missing(r, _engine(config), source, since, until, limit, **params)
    for day, run_id in seeded:
        print(day, run_id)
    if not seeded:
        log.info("nothing to seed from %s to %s", since, until)
    await r.aclose()
    return 0


async def _store(config: Config, runs: list[str]) -> int:
    """Exit code 0 only if every run asked for is in the database with a good verdict."""
    r = _redis(config)
    stored, unfinished = await archive.store_runs(r, _engine(config), runs)
    for s in stored:
        detail = "already stored" if s.already else f"{s.items} items, {s.new_versions} new or changed"
        print(f"{s.run}: {s.status}, {detail}")
    for line in unfinished:
        print(f"{line}, not stored")
    await r.aclose()
    # Without naming runs, one still in progress is no failure: the next call stores it.
    return 1 if any(s.status not in GOOD_STATUSES for s in stored) or (runs and unfinished) else 0


def _changes(config: Config, source: str) -> str:
    """The changes between the last two `ok` runs, in Markdown."""
    c = storage.changes(_engine(config), source)
    if c.before is None:
        return f"Changes: a second `ok` run of {source} is needed to compare (last: {c.after or 'none'}).\n"

    def line(item: dict, extra: str = "") -> str:
        what = " · ".join(str(item[k]) for k in ("number", "title", "department", "opens_at") if item.get(k))
        return f"- {what or item['id']}{extra}"

    out = [f"Changes from run `{c.before}` to `{c.after}`, both `ok`.", ""]
    for title, rows in (
        (f"Opened ({len(c.opened)})", [line(i) for i in c.opened]),
        (f"No longer open ({len(c.gone)})", [line(i) for i in c.gone]),
        (f"Changed ({len(c.changed)})", [line(i, f": {', '.join(fields)}") for i, fields in c.changed]),
    ):
        out += [f"### {title}", "", *(rows or ["- none"]), ""]
    return "\n".join(out)


async def _worker(config: Config, until_empty: bool) -> None:
    if config.metrics_port:
        start_http_server(config.metrics_port)
    if tracing.setup():
        log.info("sending traces over OTLP")
    stop = asyncio.Event()
    with suppress(NotImplementedError):  # Windows has no signal handlers in the event loop
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    r = _redis(config)
    proxies = _proxies(config, r)
    fetcher = _fetcher(config, proxies)
    # Only where the browser lane is served: the light image has no Playwright at all.
    browser = Browser(config.browser_timeout_s, config.browser_sessions, proxies) if "browser" in config.lanes else None
    log.info("serving the lanes %s", ", ".join(config.lanes))
    try:
        await run(r, fetcher, config, until_empty=until_empty, stop=stop, browser=browser)
    finally:
        tracing.shutdown()
        if browser:
            await browser.close()
        await fetcher.close()
        await r.aclose()


def _collection(args: argparse.Namespace) -> dict[str, str]:
    """What, besides the day, says which collection of a source collected by day it is."""
    return {"association": args.association} if args.source == "sigpub" else {"prefix": args.prefix}


async def _daily(config: Config, args: argparse.Namespace, until: date) -> int:
    """Exit code 0 only if every day it took ended with a good verdict."""
    engine = _engine(config)
    storage.migrate(engine)
    if config.metrics_port:
        start_http_server(config.metrics_port)
    stop = asyncio.Event()
    with suppress(NotImplementedError):  # Windows has no signal handlers in the event loop
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    r = _redis(config)
    fetcher = _fetcher(config, _proxies(config, r))
    try:
        await _purge(config, Queue(r))
        back: list[str] = []
        if args.halfway:
            back = await halfway.load(r, args.halfway, keep_items=not args.verdicts_only)
        results = await daily.collect(
            r,
            engine,
            fetcher,
            config,
            args.source,
            args.since,
            until,
            limit=args.limit,
            max_tries=args.max_tries,
            max_minutes=args.max_minutes,
            keep_items=not args.verdicts_only,
            stop=stop,
            **_collection(args),
        )
        if args.halfway:
            over = {d.run for d in results if d.status != "running"}
            left = dict.fromkeys([*back, *(d.run for d in results)])  # one put back may not have had its turn
            await halfway.save(r, args.halfway, [x for x in left if x not in over], slim=args.verdicts_only)
    finally:
        await fetcher.close()
        await r.aclose()
    for d in results:
        print(f"{d.day}: {d.status}, {d.items} items in {d.seconds / 60:.0f} min ({d.run}) — {d.reason}")
    if not results:
        print(f"nothing to collect from {args.since} to {until}")
    return 0 if daily.all_good(results) else 1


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


async def _reread(config: Config, run_id: str, only: str | None) -> int:
    """Exit code 0 only if every kept page was read."""
    r = _redis(config)
    queue = Queue(r)
    await queue.setup()
    if not await r.exists(run_key(run_id, "meta")):
        print(f"run not found: {run_id}", file=sys.stderr)
        await r.aclose()
        return 1
    try:
        result = await kept.reread(r, queue, run_id, only)
    except bucket.BucketError as e:
        print(f"stopped, the bucket failed; what was read until then counts: {e}", file=sys.stderr)
        return 1
    finally:
        left = await queue.open_count(run_id)
        await r.aclose()
    print(f"{result.read} pages read, without asking the site")
    for cls, n in result.refused.most_common():
        print(f"{n} still not read: {cls}")
    if result.without_page:
        print(f"{result.without_page} dead tasks without a page: `requeue-dead` asks the site for them")
    if left:
        print(f"{left} tasks to do: run a worker")
    return 1 if result.refused else 0


async def _save_cases(config: Config, run_id: str, only: str | None, folder: Path) -> int:
    r = _redis(config)
    found = await r.exists(run_key(run_id, "meta"))
    try:
        saved = await cases.save(Queue(r), run_id, folder, only)
    except bucket.BucketError as e:
        print(f"stopped, the bucket failed; the pages saved until then are in {folder}: {e}", file=sys.stderr)
        return 1
    finally:
        await r.aclose()
    if not found:
        print(f"run not found: {run_id}", file=sys.stderr)
        return 1
    for path in saved.new:
        print(path)
    print(f"{len(saved.new)} pages saved, {len(saved.already)} already there")
    if saved.without_page:
        print(f"{saved.without_page} dead tasks without a page")
    if saved.new:
        print("They are as the site sent them and may name people: review them before they go anywhere public")
    return 0


def _check_cases(folder: Path, accept: bool) -> int:
    """Exit code 0 only if there are cases and every one is read as accepted."""
    checked = [cases.check(path, accept) for path in cases.find(folder)]
    for c in checked:
        print(f"{c.status}: {c.case.name} — {c.detail}")
    if not checked:
        print(f"no cases in {folder}", file=sys.stderr)
    return 0 if checked and all(c.status == "ok" for c in checked) else 1


def _bucket(config: Config, days: int) -> int:
    if not config.s3_bucket:
        sys.exit("FLEET_S3_BUCKET is not set")
    try:
        created = bucket.setup(config.s3_bucket, days)
    except bucket.BucketError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{config.s3_bucket}: {'created' if created else 'already there'}, each page goes after {days} days")
    return 0


def _start_target(faults_json: str, count: int) -> tuple[str, Any]:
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
    fetchers = [_fetcher(config) for _ in range(workers)]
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
        if isinstance(stream, io.TextIOWrapper):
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
    seed_sources.add_parser("ncevp", help="the open solicitations of North Carolina (evp.nc.gov)")
    cr = seed_sources.add_parser("crossref", help="works a DOI prefix had indexed each day (api.crossref.org)")
    cr.add_argument("--prefix", default="10.1590", help="DOI prefix (default 10.1590, SciELO Brazil)")
    cr.add_argument("--from", dest="start", required=True, help="YYYY-MM-DD, first day of indexing")
    cr.add_argument("--until", required=True, help="YYYY-MM-DD, last day (included)")
    w = sub.add_parser("worker", help="run a worker")
    w.add_argument("--until-empty", action="store_true", help="exit when the queue is empty")
    v = sub.add_parser("verify", help="print the run's verdict; exit code 0 only for ok/confirmed_empty")
    v.add_argument("run")
    v.add_argument("--out", type=Path, help="write the items as JSON lines")
    rr = sub.add_parser("reread", help="read again the pages the reader refused, once it is fixed, without the site")
    q = sub.add_parser("requeue-dead", help="publish the run's dead tasks again, once their cause is fixed")
    ca = sub.add_parser("cases", help="the pages the reader refused, as test cases").add_subparsers(
        dest="action", required=True
    )
    cs = ca.add_parser("save", help="write the refused pages of a run, before `reread` drops them")
    cc = ca.add_parser("check", help="read the saved cases; exit code 0 only if all are read as accepted")
    cc.add_argument("--accept", action="store_true", help="what is read now is right: expect it from now on")
    for p in (cs, cc):
        p.add_argument("--folder", type=Path, default=cases.FOLDER, help="default: cases, which is out of git")
    for p in (rr, q, cs):
        p.add_argument("run")
        p.add_argument("--only", metavar="CLASS", help="only this failure class, e.g. UnknownStructure")
    bu = sub.add_parser("bucket", help="create the S3 bucket for the refused pages, and the rule that empties it")
    bu.add_argument("--days", type=int, default=30, help="how long each page stays (default 30)")
    sub.add_parser("migrate", help="create or update the database tables")
    st = sub.add_parser("store", help="store finished runs in the database (all of them by default)")
    st.add_argument("run", nargs="*")
    sm = sub.add_parser("seed-missing", help="seed the days the database does not have, the most recent first")
    sm_sources = sm.add_subparsers(dest="source", required=True)
    ms = sm_sources.add_parser("sigpub", help="a SIGPub gazette (diariomunicipal.com.br)")
    ms.add_argument("--association", required=True, help="e.g. amupe")
    ms.add_argument("--since", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    ms.add_argument("--until", type=date.fromisoformat, help="YYYY-MM-DD (default: yesterday, in Brasília)")
    ms.add_argument("--limit", type=int, default=1, help="how many days at most (default 1: the site limits by volume)")
    da = sub.add_parser("daily", help="collect and store the missing days, unattended")
    hi = sub.add_parser("history", help="print the days collected, in Markdown")
    for command in (da, hi):
        command_sources = command.add_subparsers(dest="source", required=True)
        gazette = command_sources.add_parser("sigpub", help="a SIGPub gazette (diariomunicipal.com.br)")
        gazette.add_argument("--association", required=True, help="e.g. amupe")
        works = command_sources.add_parser("crossref", help="the works of a DOI prefix indexed on each day")
        works.add_argument("--prefix", default="10.1590", help="default: 10.1590, SciELO Brazil")
        for p in (gazette, works):
            p.add_argument("--since", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
            p.add_argument("--until", type=date.fromisoformat, help="YYYY-MM-DD (default: yesterday, in Brasília)")
            if command is da:
                p.add_argument("--limit", type=int, default=1, help="how many days at most (default 1)")
                p.add_argument(
                    "--max-tries",
                    type=int,
                    default=3,
                    help="give up on a day after this many bad runs of the same reader",
                )
                p.add_argument(
                    "--max-minutes", type=float, default=0, help="stop cleanly after this long (default: never)"
                )
                p.add_argument("--halfway", type=Path, help="keep here a day the time ran out on, and go on from it")
                p.add_argument("--verdicts-only", action="store_true", help="store the verdicts and not the items")
    ch = sub.add_parser("changes", help="what opened, left or changed between the last two ok runs, in Markdown")
    ch.add_argument("source", choices=sorted(SOURCES))
    pg = sub.add_parser("page", help="write the public page of results, from the database")
    pg.add_argument("--out", type=Path, default=Path("site"), help="the folder for it (default: site)")
    d = sub.add_parser("demo", help="run everything in one process against the target site")
    d.add_argument("--workers", type=int, default=4)
    d.add_argument("--faults", default="{}", help='JSON with the target site faults, e.g. {"p_5xx": 0.1}')
    d.add_argument("--count", type=int, default=1234, help="how many notices the target site has")
    args = ap.parse_args(argv)

    config = Config.from_env()
    if args.command == "seed":
        params = {
            "notices": lambda: {"url": args.url},
            "sigpub": lambda: {"association": args.association, "day": args.day},
            "ncevp": lambda: {"status": "open"},
            "crossref": lambda: {"prefix": args.prefix, "from": args.start, "until": args.until},
        }[args.source]()
        asyncio.run(_seed(config, args.source, params))
        return 0
    if args.command == "page":
        print(*page.build(_engine(config), args.out), sep="\n")
        return 0
    if args.command == "changes":
        print(_changes(config, args.source), end="")
        return 0
    if args.command == "worker":
        asyncio.run(_worker(config, args.until_empty))
        return 0
    if args.command == "verify":
        return asyncio.run(_verify(config, args.run, args.out))
    if args.command == "bucket":
        return _bucket(config, args.days)
    if args.command == "migrate":
        storage.migrate(_engine(config))
        return 0
    if args.command == "store":
        return asyncio.run(_store(config, args.run))
    if args.command in ("seed-missing", "daily", "history"):
        until = args.until or datetime.now(BRASILIA).date() - timedelta(days=1)
    if args.command == "daily":
        return asyncio.run(_daily(config, args, until))
    if args.command == "history":
        records = storage.history(_engine(config), args.source, **_collection(args))
        print(daily.history_page(records, args.since, until), end="")
        return 0
    if args.command == "seed-missing":
        seeding = _seed_missing(config, args.source, args.since, until, args.limit, association=args.association)
        return asyncio.run(seeding)
    if args.command == "reread":
        return asyncio.run(_reread(config, args.run, args.only))
    if args.command == "cases":
        if args.action == "check":
            return _check_cases(args.folder, args.accept)
        return asyncio.run(_save_cases(config, args.run, args.only, args.folder))
    if args.command == "requeue-dead":
        return asyncio.run(_requeue_dead(config, args.run, args.only))
    return asyncio.run(_demo(config, args.workers, args.faults, args.count))


if __name__ == "__main__":
    sys.exit(main())
