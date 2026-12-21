[← README](../README.md)

# Measurements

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
The full verdict is in [`examples/verdict_amupe_2026-12-17.json`](../examples/verdict_amupe_2026-12-17.json)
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
own test in [`tests/test_queue.py`](../tests/test_queue.py).

**Changed layout** (`demo`, 4 workers, 400 notices, `{"layout_v2_from": 15}`):
- Verdict `incomplete`: 400 announced, 280 listed and detailed.
- 6 dead tasks, pages 15 to 20, with `UnknownStructure: listing: 0 .list tables, expected 1`.

## The run in the README picture, 21/12/2026

On compose (Windows 11, 3 workers, 8 concurrent tasks each, 10 ms interval per domain to start with):
run `20261221T202017Z-2bcf`, 6,000 notices, faults
`{"p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03, "rate_limit_rps": 30}`. The picture is the
Grafana dashboard from 17:20:00 to 17:23:22 (Brasília time).

- First verdict: `incomplete`, 6,000 announced and 5,980 listed and read, one dead task with
  `IncompletePage (after 5 attempts)`.
- After `fleet requeue-dead`: `ok`, 6,000 of 6,000. The site counted 6,000 details served in all, so
  none was asked for twice.

Both verdicts: [`examples/requeue_dead_2026-12-21.json`](../examples/requeue_dead_2026-12-21.json).
