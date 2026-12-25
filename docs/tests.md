[← README](../README.md)

# Tests

`pytest -n 5`: 417 tests, one to two minutes (25/12/2026). They use an in-memory Redis, and the ones with a
browser need `playwright install --only-shell chromium`. With
`TEST_REDIS_URL`, the queue and end-to-end ones run against a real server, whose database is
**erased** before each test. [CI](../.github/workflows/ci.yml) does both, and also starts the
fleet on compose with faults switched on and on a kind cluster with KEDA, and requires an
`ok` verdict in both. It stops if the tests cover less than 88% of the package (92% on 25/12/2026, lines and
branches; the commands in `cli.py` are the least covered, at 68%). CI also type-checks the package with mypy and tests the alert rules with
`promtool test rules` ([`infra/alerts_test.yml`](../infra/alerts_test.yml)): each rule fires when it
should and stays quiet just before.

- **Target site reader** ([`tests/test_notices.py`](../tests/test_notices.py)): the HTML the
  site itself generates, and mutations of it. First, middle and last row removed; `td`
  turned into `th`; with and without `<tbody>`; table class changed; summary missing;
  broken link; totals that contradict each other; a loose "no notices" phrase and block
  form on a page with results; each detail field empty and missing; amount and date out of
  format. No mutation comes out as a page read with fewer notices.
- **HTTP client** ([`tests/test_fetcher.py`](../tests/test_fetcher.py)): a worker with 25 tasks at the
  same time has 25 connections, not the 10 that curl_cffi opens by default.
- **Kept pages** ([`tests/test_kept.py`](../tests/test_kept.py)): a gazette reader that does not know the edition
  label refuses the recorded listings; once fixed, `reread` takes the run to `ok`, and the site gets the same requests
  as if the label had been known from the start. A page still refused stays dead; a block and a 404 keep
  no page; the limit per run holds; a task requeued meanwhile is not touched; the pages stay out of the file that may be
  published.
- **Refused pages as cases** ([`tests/test_cases.py`](../tests/test_cases.py)): the gazette pages refused by a reader that
  does not know the label are saved, accepted once it is fixed, and refused again if the fix is undone. A field read
  differently is noticed; a refusal and an empty reading are never accepted; saving again keeps what was edited by
  hand. The cases in `cases/` and `tests/data/cases/` are checked here too; the repository has none yet.
- **Refused pages in a bucket** ([`tests/test_bucket.py`](../tests/test_bucket.py)), on moto here and on SeaweedFS with
  `TEST_S3_ENDPOINT`: the run ends `ok` with the pages read from the bucket. With the bucket down, missing or refusing the
  key, the page stays in Redis and is counted. A bucket down on the way back is an error, not a page missing, and nothing
  changes in the run; an object cut short or damaged is an error too. The setup leaves the rules of others.
- **Queue and pacing** ([`tests/test_queue.py`](../tests/test_queue.py)): the same URL is not
  published twice; a rescheduled task only comes back after its wait; a dead worker's task
  goes to another; a renewed claim does not, and renewing never steals a task back;
  workers releasing retries at the same time do not duplicate them; a requeued task comes
  back whole, with a clean count; finishing the same task twice does not break the count;
  pacing holds across workers; a 429 pauses the domain; 429s in a row lengthen the pause without
  changing the pace; a burst of 429s counts once; the learned floor, kept while there are requests; without 429s, the
  interval returns to the minimum.
- **Choice of the site** ([`tests/test_sites.py`](../tests/test_sites.py)): a site whose turn is not now is passed
  over and comes as soon as its turn does; a site on pause does not stop the others; a small site does not wait
  for a big one; 6 workers over 60 tasks never get the same one; after each of 150 random operations every task
  is either claimed or in the list of its site; tasks queued by version 1.0.0 are not forgotten; idle slots look
  for work one at a time.
- **SIGPub** ([`tests/test_sigpub.py`](../tests/test_sigpub.py)): real pages of the AMUPE
  gazette, downloaded on 20/12/2026 (search, one day's listing, a two-page listing, an
  empty search, articles, the whole extraordinary PDF, 4 pages of the regular one, and 5
  of 21/12/2026 with null bytes and cited codes), and
  mutations of them: first, middle and last card removed; a card with another class; empty
  code; another day; another entity; summary missing; empty message with other wording and
  loose on a page with results; article body and footer missing; edition, day and code
  that do not match; unknown edition labels.
- **SIGPub, the whole chain** ([`tests/test_sigpub_end_to_end.py`](../tests/test_sigpub_end_to_end.py)):
  the fleet collects one day offline from the recorded search pages: 193 entities, 30
  articles and the edition. The article pages and the PDF are derived from what was
  recorded, as the file explains. It ends `ok` with one request per page. A code only in the
  PDF, or missing from it, is `suspect`. A card missing on page 2, a 404 on page 2, an entity
  that is down and an empty message with other wording never end `ok`.
- **North Carolina** ([`tests/test_ncevp.py`](../tests/test_ncevp.py)): pages and spreadsheet recorded
  on 21/12/2026, and mutations of them: first, middle and last row removed from each page; each cell
  of the first, middle and last row empty; renamed columns; a page skipped, repeated or not walked; the
  count missing, still updating or changing on the way; a row missing from the spreadsheet or only
  there; each field of the detail missing, even the optional ones; the 200 for an id that does not exist.
  Attachments, from the recorded answer: the first, middle and last of 17 missing from two pages; a page
  fewer pages read than `PageCount`; the
  recorded answer of 18 attachments in two pages, whose `MoreRecords` is false on both; one given twice; each field empty or of another type; one tied
  to another solicitation; a count with no list. None comes out as fewer attachments.
- **Browser** ([`tests/test_browser.py`](../tests/test_browser.py)): real Chromium against a
  [stand-in for that portal](../tests/fake_evp.py). A 429 at any step pauses the fleet without waiting
  for the step to time out; a 403 is not insisted on; rows that move make the walk start over; a lost
  row never ends `ok`; every step waits for its turn; the details never open the browser. Each detail
  brings its attachments with the session's token, the 20th in two pages; an attachment missing from
  the list, or tied to another solicitation, never ends `ok`; a token that stops working is replaced.
  Light and browser workers each take only their lane.
- **Proxies** ([`tests/test_proxies.py`](../tests/test_proxies.py)), with small ones on the machine:
  every request goes through them, the browser's too; a dead one is put aside; with all of them down
  the site gets nothing; more proxies do not raise the pace; the credentials are in no log, verdict nor
  Redis key. A site that is down behind a live proxy, a proxy that answers 502 to the CONNECT and one that
  does not answer leave it in use, over HTTP, HTTPS and in Chromium; the errors curl_cffi and Chromium
  gave on 21/12/2026 are each charged to the right side.
- **Database** ([`tests/test_storage.py`](../tests/test_storage.py)), on SQLite here and on MySQL
  with `TEST_DATABASE_URL`, whose fleet tables are **dropped**: the migrations create exactly
  the models; a collected run comes back identical, and storing it again adds nothing; a
  changed item gets a new version and the old run keeps its own; a wrong count and a failure
  halfway leave nothing behind; four stores at the same time all succeed; an incomplete run
  has no items until it is fixed; only the missing days are seeded. The changes between runs come only
  from two `ok` runs: an `incomplete` one in between is skipped.
- **Daily collection** ([`tests/test_daily.py`](../tests/test_daily.py)), offline: only the missing
  days, one after the other; a passing failure gets another round; a bad day is on record and is
  given up on, until the reader changes; every id that does not match is stored; out of time, it stops cleanly and the next call asks for nothing twice; no item is
  left behind with `--verdicts-only`; the page says which days are missing.
- **Results page** ([`tests/test_page.py`](../tests/test_page.py)): bad and missing days are there; what
  differs is marked in the chart; what a site wrote is escaped, and only links to the portal become links;
  no script, and nothing loaded from elsewhere; both languages have the same texts.
- **A day left halfway** ([`tests/test_halfway.py`](../tests/test_halfway.py)): stopped after 2, 100, 200
  and 215 requests, it goes on in an empty Redis, ends with the verdict of an uninterrupted day and asks
  for no page twice; the file has no title nor text of an article; a damaged file is ignored and the day
  starts over; an open task missing from the queue stops the saving.
- **Crossref** ([`tests/test_crossref.py`](../tests/test_crossref.py)): [its own page](crossref.md#tested).
- **Traces** ([`tests/test_tracing.py`](../tests/test_tracing.py)), kept in memory: every task of a run
  with 5xx faults has its trace, with the wait, the request, the reading and the recording, or the
  failure that made it come back; each detail is linked to the listing that published it; a dead task
  is an error with its reason; a browser session shows each turn it waited for; without an endpoint
  nothing is set up.
- **Lanes** ([`tests/test_queue.py`](../tests/test_queue.py)): a browser task goes to its lane and
  stays there when retried, handed back, killed or requeued; a dead browser worker's task is taken by
  another one; a worker with both lanes alternates; an unknown lane is refused.
- **End to end** ([`tests/test_end_to_end.py`](../tests/test_end_to_end.py)): three workers
  against the target site.
  - Without faults and with transient faults: `ok`, and each item is compared field by
    field with the data the site generated. The test also checks that the faults really
    happened.
  - Changed layout: `incomplete`.
  - The metric of pending tasks follows the queue while every worker is busy.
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
