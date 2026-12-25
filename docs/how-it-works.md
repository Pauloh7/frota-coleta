[← README](../README.md)

# How it works

```
                 ┌─────────────── Redis ───────────────┐
 seed ──▶        │ fleet:tasks, fleet:tasks:browser    │ ◀── XCLAIM / XAUTOCLAIM
                 │   (streams, group fleet: two lanes) │
                 │   …:sites, …:site:{domain}          │
                 │ fleet:scheduled[:browser] (retries) │
                 │ fleet:pace:{domain} (SET NX PX)     │
                 │ fleet:run:{id}:*  (state)           │
                 └─────────────────────────────────────┘
                        ▲          ▲          ▲
                     worker     worker     worker  ── /metrics ──▶ Prometheus ──▶ Grafana
                        │          │          │
                        └──────────┴──────────┴──▶ site (curl_cffi with Chrome's TLS fingerprint,
                                                    or Chromium when the source asks for it)
```

- **Queue** ([`fleet/queue.py`](../fleet/queue.py)): a task only leaves the stream
  (`XACK` + `XDEL`) when it ends, done or dead. So `XLEN` is the work really left, and it is
  the number an autoscaler can read. A worker renews the claim of the task it is running,
  so a slow task keeps its owner; the task of a worker that died goes to another one
  through `XAUTOCLAIM` after the claim timeout. What must happen in one step (moving a due
  retry back to the stream, renewing only a claim still held, requeueing, purging) is a
  Lua script.
- **The site first**: each site with tasks waiting has a list of them. A worker takes from the site that has been
  free the longest and passes over the ones whose turn is not now, so no slot holds a task just to wait and a
  site on pause does not stop the others. In each worker only one slot at a time looks for work.
- **Lanes**: a task that needs a browser goes to `fleet:tasks:browser`, any other to `fleet:tasks`,
  and its retries stay in its lane. A worker serves the lanes in `FLEET_LANES`. The light image
  (323 MB, no Playwright) serves `http`; the browser image (1.15 GB, with Chromium) serves `browser`
  (both built on 21/12/2026). So each group scales by its own work, and a pod of 1 GB of memory is
  only up while there are listings to walk.
- **Retries** ([`fleet/worker.py`](../fleet/worker.py)): network errors, 5xx, incomplete
  pages and block pages come back with exponential backoff and jitter, up to
  `FLEET_MAX_ATTEMPTS`. An unknown layout, a page that contradicts itself and a 404 for
  something the listing itself showed die at once: trying again does not fix them, and
  someone needs to look. A 429 is the site's problem, not the task's: the task is deferred
  without using up an attempt, up to `FLEET_MAX_DEFERRALS`. An exception in our own code
  counts as an attempt and ends as a dead task with the exception as its reason. A task that
  takes down every worker that picks it up is given up on after `FLEET_MAX_DELIVERIES`.
- **Kept pages** ([`fleet/kept.py`](../fleet/kept.py)): when a task dies because the reader refused the page, the
  page stays in Redis with the run, without its cookies. `fleet reread` gives it to the fixed reader, and the
  result goes through the same verdict. A block page is not kept: the content is not in it.
  With a bucket ([`fleet/bucket.py`](../fleet/bucket.py)) the page goes to S3 and Redis has its address. If the bucket fails,
  the page stays in Redis and an alert says so. If it fails when the page is read back, `reread` stops with an error: only
  an answer that the object does not exist counts as a page that is gone.
  `fleet cases` ([`fleet/cases.py`](../fleet/cases.py)) saves those pages as files, to test the reader against them
  from then on.
- **Shutdown**: on SIGTERM a worker takes nothing new, has `FLEET_SHUTDOWN_GRACE_S` to finish
  what it is doing, and hands the rest back to the queue at once, without using up an
  attempt. So removing workers does not cost work.
- **Pacing** ([`fleet/pacing.py`](../fleet/pacing.py)): before each request the worker must
  take the key `fleet:pace:{domain}` with `SET NX PX`. Only one worker gets it per interval,
  across the whole fleet. The interval adapts by itself (AIMD):
  - it doubles on the first 429 of a streak and drops 2% on each good response;
  - it never goes below a floor, 1.5 times the interval at which the last 429 came;
  - what was learned is only forgotten after one hour without requests;
  - the burst of 429s from requests already in flight counts once.

  With `Retry-After`, the whole fleet waits that long. Without it, the pause starts at
  `FLEET_PAUSE_429_S` (30 s by default) and doubles on each 429 in a row. The reason is in
  [the limit of the real site](sigpub.md#the-site-limits-by-volume-and-answers-429-without-a-delay).
- **Sources** ([`fleet/sources/`](../fleet/sources/)): each source says how to seed a run and
  how to read each kind of task, which kinds need [a browser](ncevp.md), and which take a few requests
  that share cookies (`session_kinds`). Reading returns the new tasks, the totals the page
  announced per group, the ids listed, the items and, when there is one, an independent
  check.
- **Target site reader** ([`fleet/sources/notices.py`](../fleet/sources/notices.py)):
  - The listing says "Showing 41–60 of 1,234". If fewer rows come, it is `IncompletePage`, never a page with 19 notices.
  - Rows are read with or without `<tbody>`.
  - A missing structure is `UnknownStructure`, never "zero notices".
  - The block page and the "no notices" message are only recognized by the element and the whole text, and only when the result structure is not on the page.
  - An empty field, an impossible date and an amount out of format are errors.
- **Traces** ([`fleet/tracing.py`](../fleet/tracing.py)): with `OTEL_EXPORTER_OTLP_ENDPOINT` set,
  each task is a trace, with a span for each wait for the turn, the request (or the browser or HTTP
  session), the reading and the recording. Its outcome and failure are attributes, and a dead task is
  an error. A detail is linked to the listing that published it, so a run is not one trace of
  thousands of spans. Compose sends them to Jaeger (<http://localhost:16686>). Without the variable
  nothing is recorded.
- **Alerts** ([`infra/alerts.yml`](../infra/alerts.yml)): Prometheus raises one when tasks die, when
  a layout is no longer read, when more than one answer in ten is a 429 for 10 minutes, when work
  waits and nothing finishes for 15 minutes, and when a proxy fails more than half the time. Each
  rule has its test ([`infra/alerts_test.yml`](../infra/alerts_test.yml), `promtool test rules`, in
  CI). There is no Alertmanager: they show at <http://localhost:9090/alerts>.
- **Verdict** ([`fleet/state.py`](../fleet/state.py)):

| Status | When |
|---|---|
| `ok` | in each group, announced total = distinct ids listed; details read = listed; if the source has an independent check, its ids = the listed ids; no dead task |
| `confirmed_empty` | the site said, with its exact message, that there is nothing |
| `incomplete` | the counts do not match or some task died (the verdict lists which and why) |
| `suspect` | the site announced different totals for the same group, or the independent check has ids the listing does not have (or the other way round) |
| `error` | the first page was never read |
| `running` | there are still open tasks |

## The target site

[`target_site/app.py`](../target_site/app.py) is a fictitious notice board generated from a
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
