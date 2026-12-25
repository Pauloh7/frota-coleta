[← README](../README.md)

# Running it

**In a single process, without Docker** (in-memory Redis with fakeredis, target site in a thread):

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
.venv/Scripts/playwright install --only-shell chromium
.venv/Scripts/python -m pytest
```

Only the tests with a browser and the [North Carolina source](ncevp.md) need Chromium. Playwright is
the optional extra `[browser]` (`pip install ".[browser]"`); `[dev]` brings it.

**Two images** from one [`Dockerfile`](../Dockerfile), sizes of 21/12/2026:

| Image | Build | Size | Serves |
|---|---|---:|---|
| light (the default) | `docker build .` | 323 MB | `FLEET_LANES=http`: every task over plain HTTP |
| browser | `docker build --target browser .` | 1.15 GB | `FLEET_LANES=browser`: the tasks that need Chromium |

A worker can serve both lanes (`FLEET_LANES=http,browser`), which is what `python -m fleet worker`
does outside Docker.

**A real fleet** (Redis, target site, 3 light workers and one with a browser, in separate processes,
an S3 server, Prometheus, Grafana and Jaeger):

```
docker compose up -d --build
curl -X PUT localhost:8001/_faults -H "content-type: application/json" -d '{"p_5xx": 0.05, "p_truncate": 0.2}'
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <run> --out items.jsonl
```

Use `--no-deps` with `run`. Without it, compose recreates the target site as a dependency
and the faults set with `PUT` are lost. The dashboard is at <http://localhost:3001/d/fleet>
and Prometheus at <http://localhost:9090>, with its alerts at <http://localhost:9090/alerts>. Each
task's trace is in Jaeger, at <http://localhost:16686>. To change the number of workers:
`WORKERS=6 BROWSER_WORKERS=0 docker compose up -d`.

Checked on 21/12/2026: a run of 1,234 notices on compose ended `ok` and left 1,296 traces in Jaeger, one
per task (62 listings and 1,234 details), each with its wait, request, reading and recording. Prometheus
was scraping the 4 workers, the browser one included, and had the 5 alert rules loaded.

`fleet verify` exits with code 0 only for `ok` and `confirmed_empty`, so it can gate a pipeline.

When a run ends `incomplete` and the cause is fixed, only the dead tasks run again, and the verdict is
computed over the whole run. There are two commands:

```
docker compose run --rm --no-deps worker python -m fleet reread <run>
docker compose run --rm --no-deps worker python -m fleet requeue-dead <run>
```

- **`reread`** is for a page that came and the reader refused (a new layout, a new label). The page was kept,
  so the fixed reader reads it without asking the site again. What it finds next, such as the articles of a
  listing, goes to the queue as usual. A page still refused stays dead, with its new reason. `verify` says how many
  there are (`dead_with_page`).
- **`requeue-dead`** asks the site again. It is for the rest: a 404, a block, the network.

Both take `--only UnknownStructure`, or any other failure class. Each run keeps up to 64 MB of pages, compressed
(`FLEET_KEPT_PAGES_MB`; 0 keeps none). The listings recorded from the gazette take 24 to 30 KB each. The fix has to be in the
image that runs `reread`.

With `FLEET_S3_BUCKET`, those pages go to that bucket and Redis only has their addresses, so the 64 MB no longer limit how
many are kept. Compose sets it, with a [SeaweedFS](https://github.com/seaweedfs/seaweedfs) that speaks the API of S3 and
local keys. For AWS, leave `AWS_ENDPOINT_URL_S3` out and give the credentials in any of the ways boto3 reads them, then:

```
python -m fleet bucket --days 30   # creates the bucket if there is none, and the rule that deletes each page after 30 days
```

Run it before the workers. It leaves the other rules of the bucket as they are. Pages may name people: keep the bucket
private, which is how AWS creates one. Whoever runs `reread` or `cases save` needs access to it too; from the checkout, with
Compose, that is `AWS_ENDPOINT_URL_S3=http://127.0.0.1:8333` and the keys in `docker-compose.yml`.

`reread` proves the fix once and drops the page (in a bucket the file stays until its days are over, but nothing leads to it). To keep the page as a test, save it **before** `reread`. This runs from the
checkout, with the Redis of Compose:

```
python -m fleet cases save <run> --only UnknownStructure   # one folder for each page, in cases/
python -m fleet cases check                                # after the fix: what the reader reads in each page
python -m fleet cases check --accept                       # you compared it with the page, and it is right
```

From then on `cases check` and `pytest` fail if the reader refuses that page again or reads something else in it. A refusal
is never accepted, nor is a page from which nothing is read. The tool cannot tell whether what is read is right: that is
the comparison you make before `--accept`.

`cases/` is out of git because a page may name people. To have CI check a case, anonymize its files (the page, and also
`case.json` and `expected.json`), accept it again and move its folder to `tests/data/cases/`. Saving the run again does
not write over a case that is already there.

Seeding a run deletes from Redis the finished ones seeded or requeued more than 7 days ago
(`FLEET_RUN_TTL_S`), so store them in the database (below) or export them with `verify --out`.

To go out through proxies, set `FLEET_PROXIES` before `docker compose up`
([how they are used](ncevp.md#leaving-through-proxies)). On Kubernetes it comes from an optional secret:
`kubectl -n fleet create secret generic proxies --from-literal=urls=...`.

## Finished runs in a database

Redis holds the runs in progress. [`fleet/storage.py`](../fleet/storage.py) keeps the finished
ones in MySQL, with SQLAlchemy and Alembic migrations:

```
docker compose run --rm --no-deps worker python -m fleet migrate
docker compose run --rm --no-deps worker python -m fleet store
```

- **`store`** takes every finished run in Redis, or the ones named. The verdict of a run is
  always stored; its items, only if the verdict is good and their number matches it. So half
  a day never gets mixed with the rest, and the bad run is still on record. A run fixed with
  `reread` or `requeue-dead` can be stored again.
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

## On Kubernetes, scaling with the queue

[`k8s/`](../k8s/) runs the fleet with [KEDA](https://keda.sh) deciding how many workers there
are: none without work, one for every 50 tasks left, 8 at most. The browser workers are a deployment
of their own ([`k8s/worker-browser.yaml`](../k8s/worker-browser.yaml)), scaled by the browser lane:
none while it is empty, 2 at most, with 1 GiB of memory and a writable `/tmp` and `/dev/shm`. With Docker, `kubectl` and
[kind](https://kind.sigs.k8s.io):

```
kind create cluster
docker build -t scraping-fleet:local . && kind load docker-image scraping-fleet:local
docker build --target browser -t scraping-fleet-browser:local . && kind load docker-image scraping-fleet-browser:local
kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
kubectl -n keda wait --for=condition=Available deployment --all --timeout=180s
kubectl apply -k k8s
k8s/smoke.sh
```

[`k8s/smoke.sh`](../k8s/smoke.sh) seeds a run with zero workers and requires more than one at
some point, an `ok` verdict, and zero again at the end. [`k8s/fleet.sh`](../k8s/fleet.sh) runs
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
