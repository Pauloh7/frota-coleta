# scraping-fleet

[![CI](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml)
[![Daily collection](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml/badge.svg)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml)

**English** · [Português](README.pt-BR.md)

Distributed scraping that proves it got everything. Several workers share a Redis Streams
queue and a per-domain pace that holds for the whole fleet. They retry what is transient
and give up on what is not. Every run ends with a verdict that only says `ok` when
independent counts agree.

It runs against two sources:
- the **Official Gazette of the Municipalities of Pernambuco, Brazil** (SIGPub platform,
  published by AMUPE): every article of one day, from 193 entities, checked against the
  PDF editions of that day;
- a **local target site**, where the faults a real site only has once in a while can be
  switched on at will.

Scaling a scraper tends to make silent failure worse: with 20 workers, a truncated page or
a new layout gets lost among thousands of successful requests. Here a page only becomes
data if it was read in full, and whatever was not is recorded with its reason.

## How it works

```
                 ┌─────────────── Redis ───────────────┐
 seed ──▶        │ fleet:tasks (stream, group fleet)   │ ◀── XREADGROUP / XAUTOCLAIM
                 │ fleet:scheduled (zset: next try)    │
                 │ fleet:pace:{domain} (SET NX PX)     │
                 │ fleet:run:{id}:*  (state)           │
                 └─────────────────────────────────────┘
                        ▲          ▲          ▲
                     worker     worker     worker  ── /metrics ──▶ Prometheus ──▶ Grafana
                        │          │          │
                        └──────────┴──────────┴──▶ site (curl_cffi, Chrome TLS fingerprint)
```

- **Queue** ([`fleet/queue.py`](fleet/queue.py)): a task only leaves the stream
  (`XACK` + `XDEL`) when it ends, done or dead. So `XLEN` is the work really left, and it is
  the number an autoscaler can read. A worker renews the claim of the task it is running,
  so a slow task keeps its owner; the task of a worker that died goes to another one
  through `XAUTOCLAIM` after the claim timeout. What must happen in one step (moving a due
  retry back to the stream, renewing only a claim still held, requeueing, purging) is a
  Lua script.
- **Retries** ([`fleet/worker.py`](fleet/worker.py)): network errors, 5xx, incomplete
  pages and block pages come back with exponential backoff and jitter, up to
  `FLEET_MAX_ATTEMPTS`. An unknown layout, a page that contradicts itself and a 404 for
  something the listing itself showed die at once: trying again does not fix them, and
  someone needs to look. A 429 is the site's problem, not the task's: the task is deferred
  without using up an attempt, up to `FLEET_MAX_DEFERRALS`. An exception in our own code
  counts as an attempt and ends as a dead task with the exception as its reason. A task that
  takes down every worker that picks it up is given up on after `FLEET_MAX_DELIVERIES`.
- **Shutdown**: on SIGTERM a worker takes nothing new, has `FLEET_SHUTDOWN_GRACE_S` to finish
  what it is doing, and hands the rest back to the queue at once, without using up an
  attempt. So removing workers does not cost work.
- **Pacing** ([`fleet/pacing.py`](fleet/pacing.py)): before each request the worker must
  take the key `fleet:pace:{domain}` with `SET NX PX`. Only one worker gets it per interval,
  across the whole fleet. The interval adapts by itself (AIMD):
  - it doubles on the first 429 of a streak and drops 2% on each good response;
  - it never goes below a floor, 1.5 times the interval at which the last 429 came;
  - what was learned is only forgotten after one hour without requests;
  - the burst of 429s from requests already in flight counts once.

  With `Retry-After`, the whole fleet waits that long. Without it, the pause starts at
  `FLEET_PAUSE_429_S` (30 s by default) and doubles on each 429 in a row. See below for why.
- **Sources** ([`fleet/sources/`](fleet/sources/)): each source says how to seed a run and
  how to read each kind of task. Reading returns the new tasks, the totals the page
  announced per group, the ids listed, the items and, when there is one, an independent
  check.
- **Target site reader** ([`fleet/sources/notices.py`](fleet/sources/notices.py)):
  - The listing says "Showing 41–60 of 1,234". If fewer rows come, it is `IncompletePage`, never a page with 19 notices.
  - Rows are read with or without `<tbody>`.
  - A missing structure is `UnknownStructure`, never "zero notices".
  - The block page and the "no notices" message are only recognized by the element and the whole text, and only when the result structure is not on the page.
  - An empty field, an impossible date and an amount out of format are errors.
- **Verdict** ([`fleet/state.py`](fleet/state.py)):

| Status | When |
|---|---|
| `ok` | in each group, announced total = distinct ids listed; details read = listed; if the source has an independent check, its ids = the listed ids; no dead task |
| `confirmed_empty` | the site said, with its exact message, that there is nothing |
| `incomplete` | the counts do not match or some task died (the verdict lists which and why) |
| `suspect` | the site announced different totals for the same group, or the independent check has ids the listing does not have (or the other way round) |
| `error` | the first page was never read |
| `running` | there are still open tasks |

## Real source: the Official Gazette of the Municipalities of Pernambuco

[`fleet/sources/sigpub.py`](fleet/sources/sigpub.py) collects every article of one day
from the AMUPE gazette (<https://www.diariomunicipal.com.br/amupe/>), published on the
SIGPub platform. On 20/12/2026 the site's `robots.txt` had only an empty `Disallow:`, with
no restriction. The site is in Portuguese, so the strings the reader matches (the search
summary, the empty-result message, the labels) are in Portuguese too.

```
python -m fleet seed sigpub --association amupe --day 2026-12-17
```

Tasks, in the order one publishes the next:

1. **`entities`**: the search page, whose filter lists the entities (193 on 20/12/2026:
   municipalities, city councils, consortia, AMUPE itself).
2. **`listing`**: the search for each entity on that day, page by page. The search
   announces the total ("Mostrando 1 a 25 de 27 matérias.", i.e. "Showing 1 to 25 of 27
   articles."), and the page must carry exactly the announced range. Each card must have
   an 8-hex-digit code equal to the one in its link, the requested date, the requested
   entity and an edition in a known format. An entity with no article only counts as zero
   with the site's exact message, and with no list on the page.
3. **`article`**: the page of each article. Its verification footer must repeat the code,
   the date and the edition, and the body cannot be empty.
4. **`edition`**: the PDF of each edition some article cited, once per edition. The
   identifier codes in the PDF are the independent check.

The verdict is only `ok` if three things match the PDF:
- the sum of the totals the search announced per entity;
- the codes read on the listings;
- the codes of the articles downloaded.

An article that is in the PDF and did not show up in any search, for example from an
entity missing from the filter, makes the run `suspect`. The same goes the other way round.

### The site limits by volume, and answers 429 without a delay

In the first run (20/12/2026, 16:31 Brasília time), the fleet made up to 2 requests per
second, with 12 in flight. The site's Apache started answering 429, without
`Retry-After`. The code at the time paused 1 s in that case and asked again. Result: 956
responses with 429 for 486 good ones, and a ban that lasted about 30 minutes after the
fleet stopped, even with one request every 5 minutes. Hence the pacing rules above:
- a 429 without a delay pauses the whole fleet, and the pause doubles on each 429 in a row
  (in the real run it started at 60 s, with `FLEET_PAUSE_429_S=60`);
- only the first 429 of a streak changes the pace: the following ones come at any speed
  while the ban lasts;
- the floor keeps the fleet from speeding up to the same limit again;
- a 429 does not use up an attempt.

The second run made 0.65 requests per second, measured over its first minute. It got its
first 429 before 10 minutes, with at most 283 good responses up to then, and the ban came
back. Hence the hypothesis of a limit on volume over a longer window, rather than per
second. It was not verified: the site does not publish its rule.

One request every 6 s still got 429s on both days collected: 17/12/2026 (row "Pace" of the
[table below](#measured-on-20122026)) and 18/12/2026, whose last one came 58 minutes after the start,
by the [readings of the pace in Redis](examples/pace_amupe_2026-12-18.md). In the same readings the
floor learned from the 429s is gone one hour later, with the run still going: `record_ok` renewed it
only when the value changed. Now every answer renews it, and the least interval for this site is 10 s.
A whole day at 10 s: not verified yet.

## The target site

[`target_site/app.py`](target_site/app.py) is a fictitious notice board generated from a
seed. The faults a real site only has once in a while can be switched on there, to prove
in a repeatable way that the fleet catches each of them, without pushing anyone's site:

| Fault | What the site does |
|---|---|
| `rate_limit_rps` | above this many requests per second, per client, answers 429 with `Retry-After` |
| `retry_after` | `false`: the 429 comes without `Retry-After` |
| `penalty_s` | a client over the limit gets 429 on everything for this long |
| `p_5xx` | answers 503 |
| `p_truncate` | the listing loses its last row, and the range still says they are all there |
| `p_block` | answers 200 with a "confirm you are not a robot" page |
| `layout_v2_from` | from this page on, the listing uses different HTML classes |
| `latency_ms` | fixed delay |

Faults are switched at runtime: `PUT /_faults` with the JSON. `GET /_state` says how many
responses of each kind the site served, to compare with what the fleet counted.

## Running it

**In a single process, without Docker** (in-memory Redis with fakeredis, target site in a thread):

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
.venv/Scripts/python -m pytest
```

**A real fleet** (Redis, target site, 3 workers in separate processes, Prometheus and Grafana):

```
docker compose up -d --build
curl -X PUT localhost:8001/_faults -H "content-type: application/json" -d '{"p_5xx": 0.05, "p_truncate": 0.2}'
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <run> --out items.jsonl
```

Use `--no-deps` with `run`. Without it, compose recreates the target site as a dependency
and the faults set with `PUT` are lost. The dashboard is at <http://localhost:3001/d/fleet>
and Prometheus at <http://localhost:9090>. To change the number of workers:
`WORKERS=6 docker compose up -d`.

`fleet verify` exits with code 0 only for `ok` and `confirmed_empty`, so it can gate a pipeline.

When a run ends `incomplete` and the cause is fixed (a reader updated to the new layout, for
example), only the dead tasks run again, and the verdict is computed over the whole run:

```
docker compose run --rm --no-deps worker python -m fleet requeue-dead <run> --only UnknownStructure
```

Seeding a run deletes from Redis the finished ones seeded or requeued more than 7 days ago
(`FLEET_RUN_TTL_S`), so store them in the database (below) or export them with `verify --out`.

## Finished runs in a database

Redis holds the runs in progress. [`fleet/storage.py`](fleet/storage.py) keeps the finished
ones in MySQL, with SQLAlchemy and Alembic migrations:

```
docker compose run --rm --no-deps worker python -m fleet migrate
docker compose run --rm --no-deps worker python -m fleet store
```

- **`store`** takes every finished run in Redis, or the ones named. The verdict of a run is
  always stored; its items, only if the verdict is good and their number matches it. So half
  a day never gets mixed with the rest, and the bad run is still on record. A run fixed with
  `requeue-dead` can be stored again.
- **`runs`, `items`, `run_items`**: `items` has one row per version of an item. Collecting it
  again adds a row only if its content changed, and `run_items` says which versions each run
  saw, so any past run can be rebuilt as it was.
- **`seed-missing`** makes the collection incremental. It seeds only the days of a range that
  the database does not have with a good verdict and that have no run in Redis, the most
  recent first, one day per call unless `--limit` says otherwise. A day confirmed without
  a gazette counts as done.

```
python -m fleet seed-missing sigpub --association amupe --since 2026-12-01
```

The 567 articles of 17/12/2026 (2.3 million characters of text) were stored in MySQL 8.4 in
0.5 s and read back identical (21/12/2026). A copy of that run with one article changed added
one row to `items`. The entities with the most articles that day:

```sql
SELECT items.data->>'$.entity' AS entity, COUNT(*) AS articles
FROM run_items
JOIN items ON items.id = run_items.item_id
WHERE run_items.run_id = '20261220T202624Z-5623'
GROUP BY entity
ORDER BY articles DESC, entity
LIMIT 5;
```

| entity | articles |
|---|---|
| Município de Goiana | 31 |
| Município de Igarassu | 31 |
| Município de Garanhuns | 27 |
| Município de Itaíba | 22 |
| Município de Carpina | 20 |

## Collected every day

The [Daily collection](.github/workflows/daily.yml) workflow collects the gazette of the day before
on GitHub Actions, and one more day while some are missing. The
[`data` branch](https://github.com/Pauloh7/scraping-fleet/tree/data) shows the result day by day,
bad runs included.

```
python -m fleet daily sigpub --association amupe --since 2026-12-17 --limit 2 --max-minutes 300
python -m fleet history sigpub --association amupe --since 2026-12-17
```

- **One day at a time** ([`fleet/daily.py`](fleet/daily.py)): each one goes from seeding to the
  database before the next starts. Running out of time costs the day in progress, not the ones
  before it.
- **Dead tasks get one more round** at the end of the day, when a passing failure of the site is
  over. One that was not passing dies again after a request or a few.
- **A bad day is tried again** by the next calls, up to `--max-tries` runs (3). After that it stays
  on the page as not proven, for someone to look at. The workflow is red when a day it took does
  not end with a good verdict.
- **The pace belongs to the source**: at most one request every 10 s to this site, whatever the
  worker that gets the task was configured with.
- **Only the verdicts are kept there** (`--verdicts-only`). The articles are public, but they name
  people: 39 of the 567 of 17/12/2026 carry a full CPF, the Brazilian tax id. Run it with your own
  database to keep them.

Measured on 21/12/2026, on Windows, with `daily` started by hand: the gazette of 18/12/2026 in 149
minutes, starting at one request every 6 s. Verdict `ok`, with announced = listed = detailed = 606,
equal to the 606 codes in the PDFs of the day's 2 editions, no dead task and no article stored. The
verdict, the times and the row counts of the database are in
[`examples/verdict_amupe_2026-12-18.json`](examples/verdict_amupe_2026-12-18.json). A whole
collection on GitHub Actions: not verified yet, the workflow only runs once it is on `main`.

## On Kubernetes, scaling with the queue

[`k8s/`](k8s/) runs the fleet with [KEDA](https://keda.sh) deciding how many workers there
are: none without work, one for every 50 tasks left, 8 at most. With Docker, `kubectl` and
[kind](https://kind.sigs.k8s.io):

```
kind create cluster
docker build -t scraping-fleet:local . && kind load docker-image scraping-fleet:local
kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
kubectl -n keda wait --for=condition=Available deployment --all --timeout=180s
kubectl apply -k k8s
k8s/smoke.sh
```

[`k8s/smoke.sh`](k8s/smoke.sh) seeds a run with zero workers and requires more than one at
some point, an `ok` verdict, and zero again at the end. [`k8s/fleet.sh`](k8s/fleet.sh) runs
any fleet command inside the cluster: `k8s/fleet.sh verify <run>`.

Two things the scaling depends on:
- **Two triggers, not one.** `XLEN` counts the tasks waiting and in progress, but not the
  retries waiting for their time, which are in `fleet:scheduled`. Only a worker moves them
  back. Scaling by `XLEN` alone, a run whose last tasks are all waiting (a 429 with a long
  pause, for example) goes to zero workers and never finishes. A second trigger counts them.
- **More workers do not go faster than the site allows.** The pace is per domain, for the
  whole fleet. They help when the time goes into waiting for slow responses or into reading,
  not when the pace is the limit, as on the AMUPE gazette.

Measured on 21/12/2026 on a one-node k3s 1.34.1 in Docker (Windows 11), KEDA 2.21.2: 1,234
notices, 500 ms per response, 4 tasks at a time per worker, and faults
`{"p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03}`. Every run that finished was `ok` with
1,234 of 1,234.

| | |
|---|---|
| From 0 to 8 workers (1 at 2 s, 5 at 18 s, 8 at 33 s) | 52 s, and back to zero 25 s later |
| The same with `maxReplicaCount: 1` | 189 s |
| 6 worker pods deleted during the run | `ok`; the site served each of the 1,234 details once |
| Only a retry due in 45 s left, both triggers | the worker waited for it and the run finished, in 93 s |
| The same with the `XLEN` trigger alone | zero workers; the retry was still waiting at 100 s, when the test stopped |

## Measured on 20/12/2026

Windows 11, Docker Desktop 29.7.2, Python 3.12. These runs used commit
[`c76b4ea`](https://github.com/Pauloh7/scraping-fleet/commit/c76b4ea), before the code was
translated to English; the class, status and field names below are the current ones.

**AMUPE gazette, day 17/12/2026** (run `20261220T202624Z-5623`, from 17:26 to 19:37
Brasília time; 3 workers in separate processes, one request at a time each, Redis in Docker):

| | |
|---|---|
| Verdict | `ok`: 193 entities, announced = listed = detailed = 567, equal to the 567 codes in the PDFs of the day's 2 editions (4246 with 562, and the extraordinary 4246a with 5) |
| Tasks done | 766: 1 search page, 196 listings, 567 articles, 2 PDFs; none dead |
| Entities with articles that day | 126 of 193; the other 67 answered with the exact "no articles" message |
| Pace | 6 s between requests in the final resume (62 min), with at least 2 responses with 429 near the end, which the fleet absorbed by pausing. Before that, the run was stopped twice because the site blocked it, and resumed from the same point, without starting over |

Check outside the fleet, against PDFs downloaded separately before the run: the 567 codes
in `items.jsonl` are exactly those of the PDF of edition 4246 plus those of the
extraordinary one; each item's edition is the PDF it is in; the title of each of the 567
articles appears in the PDF of its edition; no empty field.
The full verdict is in [`examples/verdict_amupe_2026-12-17.json`](examples/verdict_amupe_2026-12-17.json)
(field names converted to the current ones; the values are the recorded ones).

The first attempt on the same day (run `20261220T193143Z-6cc0`, aborted) showed why the
verdict exists. Four listings had articles with edition `4246a extraordinária`, a format
the reader did not know yet. The four died with `UnknownStructure` instead of turning into
entities with fewer articles. With a dead task, the verdict would have been `incomplete`.

**Fleet on compose** (16:14 Brasília time):
- 3 workers, 8 concurrent tasks each, 10 ms interval per domain.
- Site with 1,234 notices and faults `{"rate_limit_rps": 80, "p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03}`.

| | |
|---|---|
| Verdict | `ok`: announced = listed = detailed = 1,234, no dead task |
| Duration | about 12 s (measured by polling Redis every 2 s) |
| What the site served (`/_state`) | 62 complete listings, 22 truncated listings, 43 block pages, 66 responses with 503, 1,234 details |
| What Prometheus counted, over the session's two runs | 2,657 responses with 200 and 66 with 5xx; 22 `IncompletePage` and 43 `Blocked`, the same numbers as the site |

No 429 in that test. Each worker has its own IP on the compose network and stayed below
the limit of 80 per second per IP. The 429 showed up in `demo`, where all workers share
one IP: 4 workers, 400 notices and
`{"rate_limit_rps": 150, "p_5xx": 0.1, "p_truncate": 0.3, "p_block": 0.05}`.
The site gave 37 responses with 429, 39 with 503, 17 block pages and 13 truncated
listings, and the verdict was `ok` with 400 of 400. The domain pause after a 429 has its
own test in [`tests/test_queue.py`](tests/test_queue.py).

**Changed layout** (`demo`, 4 workers, 400 notices, `{"layout_v2_from": 15}`):
- Verdict `incomplete`: 400 announced, 280 listed and detailed.
- 6 dead tasks, pages 15 to 20, with `UnknownStructure: listing: 0 .list tables, expected 1`.

## Tests

`pytest -n 4`: 137 tests, about 20 s (21/12/2026). They use an in-memory Redis. With
`TEST_REDIS_URL`, the queue and end-to-end ones run against a real server, whose database is
**erased** before each test. [CI](.github/workflows/ci.yml) does both, and also starts the
fleet on compose with faults switched on and on a kind cluster with KEDA, and requires an
`ok` verdict in both.

- **Target site reader** ([`tests/test_notices.py`](tests/test_notices.py)): the HTML the
  site itself generates, and mutations of it. First, middle and last row removed; `td`
  turned into `th`; with and without `<tbody>`; table class changed; summary missing;
  broken link; totals that contradict each other; a loose "no notices" phrase and block
  form on a page with results; each detail field empty and missing; amount and date out of
  format. No mutation comes out as a page read with fewer notices.
- **Queue and pacing** ([`tests/test_queue.py`](tests/test_queue.py)): the same URL is not
  published twice; a rescheduled task only comes back after its wait; a dead worker's task
  goes to another; a renewed claim does not, and renewing never steals a task back;
  workers releasing retries at the same time do not duplicate them; a requeued task comes
  back whole, with a clean count; finishing the same task twice does not break the count;
  pacing holds across workers; a 429 pauses the domain; 429s in a row lengthen the pause without
  changing the pace; a burst of 429s counts once; the learned floor, kept while there are requests; without 429s, the
  interval returns to the minimum.
- **SIGPub** ([`tests/test_sigpub.py`](tests/test_sigpub.py)): real pages of the AMUPE
  gazette, downloaded on 20/12/2026 (search, one day's listing, a two-page listing, an
  empty search, articles, the whole extraordinary PDF and 4 pages of the regular one), and
  mutations of them: first, middle and last card removed; a card with another class; empty
  code; another day; another entity; summary missing; empty message with other wording and
  loose on a page with results; article body and footer missing; edition, day and code
  that do not match; unknown edition labels.
- **SIGPub, the whole chain** ([`tests/test_sigpub_end_to_end.py`](tests/test_sigpub_end_to_end.py)):
  the fleet collects one day offline from the recorded search pages: 193 entities, 30
  articles and the edition. The article pages and the PDF are derived from what was
  recorded, as the file explains. It ends `ok` with one request per page. A code only in the
  PDF, or missing from it, is `suspect`. A card missing on page 2, a 404 on page 2, an entity
  that is down and an empty message with other wording never end `ok`.
- **Database** ([`tests/test_storage.py`](tests/test_storage.py)), on SQLite here and on MySQL
  with `TEST_DATABASE_URL`, whose fleet tables are **dropped**: the migrations create exactly
  the models; a collected run comes back identical, and storing it again adds nothing; a
  changed item gets a new version and the old run keeps its own; a wrong count and a failure
  halfway leave nothing behind; four stores at the same time all succeed; an incomplete run
  has no items until it is fixed; only the missing days are seeded.
- **Daily collection** ([`tests/test_daily.py`](tests/test_daily.py)), offline: only the missing
  days, one after the other; a passing failure gets another round; a bad day is on record and is
  given up on; out of time, it stops cleanly and the next call asks for nothing twice; no item is
  left behind with `--verdicts-only`; the page says which days are missing.
- **End to end** ([`tests/test_end_to_end.py`](tests/test_end_to_end.py)): three workers
  against the target site.
  - Without faults and with transient faults: `ok`, and each item is compared field by
    field with the data the site generated. The test also checks that the faults really
    happened.
  - Changed layout: `incomplete`.
  - Permanent block: `error`.
  - Empty site: `confirmed_empty`.
  - A worker that dies holding the first page: `ok`, because the page is recovered.
  - A listed notice that returns 404: `incomplete`.
  - A site that answers 429 without `Retry-After` and bans whoever goes over the limit,
    with all workers on the same IP: `ok` with `max_attempts` 2, and fewer 429s than
    good responses.
  - Reading that takes longer than the claim timeout: `ok`, and the page is read once.
  - A bug in our code and a task that kills every worker: dead tasks, with their reasons.
  - Changed layout, then fixed: `requeue-dead` turns `incomplete` into `ok`.
  - A worker told to stop finishes what it can, takes nothing new and hands back the rest.
  - Purging deletes every key of an old run and spares recent and unfinished ones.

## Next steps

1. **A browser only when needed:** a Playwright pool for the pages plain HTTP cannot read
   (a JavaScript challenge on the target site), with the reason for each escalation in the
   metrics.
2. **OpenTelemetry:** one trace per task, from claim to completion.
3. **Other SIGPub associations:** the same source serves other states (`--association`),
   but the edition labels and messages were only checked on AMUPE.

## Known limitations

- If Redis goes away, the workers exit with the error and are restarted by compose or
  Kubernetes until it is back. The run goes on from where it was only if Redis kept its data:
  on Kubernetes it writes to a volume; on compose, only what its container saved.
- A finished run not stored within 7 days is deleted from Redis by the next seed. `daily` stores
  each day by itself; runs seeded by hand need `store`.
- The daily workflow starts with an empty Redis, so a day interrupted by the time limit starts over.
  With a Redis that lasts, `daily` goes on from where it stopped.
- The Kubernetes manifests have no database, and no Prometheus nor Grafana: the pods expose `/metrics` and
  carry the usual scrape annotations, but nothing there reads them.
- Reading the PDF of the 467-page edition takes about 42 s. The claim is renewed meanwhile
  (checked on 21/12/2026 with a 6 s timeout: read once, 562 codes), but the edition is only
  checked after that.
- SIGPub: an edition is only reached through one of its articles. An edition of the day
  none of whose articles shows up in the search is never downloaded nor checked.
- SIGPub: the accepted edition labels are the ones seen on 20/12/2026 (`4246` and
  `4246a extraordinária`). Any other format kills the listing with `UnknownStructure`, on
  purpose.

## License

MIT.
