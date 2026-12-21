# scraping-fleet

[![CI](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml)
[![Daily collection](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml/badge.svg)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml)

**English** · [Português](README.pt-BR.md)

**Distributed scraping that proves it got everything.** Workers share a queue and one pace per
site. Every run ends with a verdict, and it is only `ok` when independent counts agree.

Scaling a scraper makes silent failure worse: with 20 workers, a truncated page or a new layout
gets lost among thousands of successful requests. Here a page only becomes data if it was read in
full, and whatever was not is recorded with its reason.

![Seed publishes to Redis, which holds the queue, the retries, the pace and the state of the run. Workers claim tasks and request the site. KEDA scales the workers by the work left. The verdict compares the counts and the run goes to the database.](docs/img/how-it-works.svg)

## On real sites

The [Official Gazette of the Municipalities of Pernambuco](https://www.diariomunicipal.com.br/amupe/),
Brazil: 193 entities, about 800 requests per weekday, and a server that
[bans whoever asks too much](docs/sigpub.md#the-site-limits-by-volume-and-answers-429-without-a-delay).
Each day is checked against the codes printed in the PDF editions of that day.

| Gazette of | Announced by the site | Read | Codes in the PDFs | Verdict |
|---|---:|---:|---:|---|
| 17/12/2026 | 567 | 567 | 567 | [`ok`](examples/verdict_amupe_2026-12-17.json) |
| 18/12/2026 | 606 | 606 | 606 | [`ok`](examples/verdict_amupe_2026-12-18.json) |

It now runs [every day on GitHub Actions](docs/sigpub.md#collected-every-day). The result of each
day, bad ones included, goes to the [`data` branch](https://github.com/Pauloh7/scraping-fleet/tree/data).

The [vendor portal of North Carolina](docs/ncevp.md), USA, only shows its listing to a browser. The fleet
opens one for that and for nothing else: 21 pages by clicking, then 209 solicitations over plain HTTP.

| Open on | Announced by the site | Read | Rows in its spreadsheet | Verdict |
|---|---:|---:|---:|---|
| 21/12/2026 | 209 | 209 | 209 | [`ok`](examples/verdict_ncevp_2026-12-21.json) |

## What is in it

- **A queue that survives its workers** (Redis Streams): a task only leaves when it ends. If a worker
  dies, another one takes its task over.
- **A pace the whole fleet respects**: it slows down when the site answers 429, remembers the limit
  it found, and stays below it while the run lasts.
- **Retries only for what is transient**: a network error comes back later; an unknown layout stops
  at once, for someone to look.
- **A browser only when needed** (Playwright): each source says which pages ask for one. It waits for
  the same turns as everything else and says it is a browser without a window.
- **Proxies**, if you have them: one that fails is left alone for a while, and nothing goes out without
  one. They do not make the fleet ask for more.
- **A verdict**: announced = listed = read = independent check. Anything else is `incomplete`,
  `suspect` or `error`, with the reason.
- **Autoscaling on Kubernetes** (KEDA): from zero to 8 workers, by the work left.
- **History in MySQL**: every version of each item, and only the missing days are collected.
- **Metrics** in Prometheus and Grafana, and 239 tests, some on real Redis, MySQL and Chromium in
  [CI](.github/workflows/ci.yml).

![Grafana during a run: about 40 requests per second, the queue rising to 4,000 tasks and falling to zero, and the pages that came blocked or incomplete.](docs/img/grafana.png)

This is a run of 6,000 notices on the test site, with 5% of errors, 20% of the listings truncated
and 3% of the pages blocked on purpose. One listing came truncated in all of its 5 attempts, and the
verdict said so: `incomplete`, 5,980 of 6,000. Sending only that task back turned it into `ok`, with
6,000 of 6,000 ([both verdicts](examples/requeue_dead_2026-12-21.json)).

## Try it

Without Docker, with the test site and an in-memory Redis, in one process:

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
```

On Linux and macOS, use `.venv/bin/` in place of `.venv/Scripts/`.

The whole fleet, with 3 workers, Prometheus and Grafana (<http://localhost:3001/d/fleet>):

```
docker compose up -d --build
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <run>
```

The database, the faults and Kubernetes are in [Running it](docs/running.md).

## Read more

| | |
|---|---|
| [How it works](docs/how-it-works.md) | queue, retries, shutdown, pacing, reading, every verdict, and the test site whose faults are switched on at will |
| [The Official Gazette](docs/sigpub.md) | what is checked, how the site limits requests, and the daily collection |
| [A listing that needs a browser](docs/ncevp.md) | the North Carolina portal, what the browser may do, and proxies |
| [Running it](docs/running.md) | compose, database, Kubernetes with KEDA |
| [Measurements](docs/measurements.md) | the numbers of each run, and how they were taken |
| [Tests](docs/tests.md) | what each file proves |
| [Known limitations](docs/limitations.md) | what it does not do |

## Next steps

1. **OpenTelemetry:** one trace per task, from claim to completion.
2. **Other SIGPub associations:** the same source takes other states (`--association`), but the
   edition labels and messages were only checked on AMUPE.

## License

MIT.
