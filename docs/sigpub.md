[← README](../README.md)

# The Official Gazette, collected every day

## Real source: the Official Gazette of the Municipalities of Pernambuco

[`fleet/sources/sigpub.py`](../fleet/sources/sigpub.py) collects every article of one day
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
   identifier codes in the PDF are the independent check. Only the ones in an article's footer count:
   an article may cite the code of another.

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
fleet stopped, even with one request every 5 minutes. Hence the [pacing rules](how-it-works.md#how-it-works):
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
[measurements](measurements.md#measured-on-20122026)) and 18/12/2026, whose last one came 58 minutes after the start,
by the [readings of the pace in Redis](../examples/pace_amupe_2026-12-18.md). In the same readings the
floor learned from the 429s is gone one hour later, with the run still going: `record_ok` renewed it
only when the value changed. Now every answer renews it, and the least interval for this site is 10 s.
A whole weekday at 10 s: 18/12/2026
again, on [GitHub Actions](https://github.com/Pauloh7/scraping-fleet/actions/runs/51057760258) on
22/12/2026, `ok` with 606 of 606 in 135 minutes.

## Collected every day

The [Daily collection](../.github/workflows/daily.yml) workflow collects the gazette of the day before
on GitHub Actions, and one more day while some are missing. The
[`data` branch](https://github.com/Pauloh7/scraping-fleet/tree/data) shows the result day by day,
bad runs included.

```
python -m fleet daily sigpub --association amupe --since 2026-12-17 --limit 2 --max-minutes 300 --halfway halfway.json
python -m fleet history sigpub --association amupe --since 2026-12-17
```

- **One day at a time** ([`fleet/daily.py`](../fleet/daily.py)): each one goes from seeding to the
  database before the next starts.
- **A day the time runs out on goes on in the next run** ([`fleet/halfway.py`](../fleet/halfway.py)),
  though each one starts with an empty Redis: `--halfway` keeps in a file what was read and what is
  left, and no page is asked twice. With `--verdicts-only` that file has codes and counts, never the
  text or the title of an article, because it goes to a public branch. Its minutes on the page count
  from the first start, the wait in between included.
- **A failure opens an issue** ([`scripts/daily_issue.sh`](../scripts/daily_issue.sh)), one at a time,
  closed by the next run that ends well. A [watchdog](../.github/workflows/watchdog.yml) opens it too
  when no scheduled run started in 30 hours: GitHub starts them late, 7 h 39 min on 22/12/2026.
- **A public page** ([`fleet/page.py`](../fleet/page.py)): `python -m fleet page` writes it from the
  database, and [a workflow](../.github/workflows/page.yml) publishes it [here](https://pauloh7.github.io/scraping-fleet/)
  after each collection, good or bad. Of the gazette it has only counts and verdicts.
- **Dead tasks get one more round** at the end of the day, when a passing failure of the site is
  over. One that was not passing dies again after a request or a few.
- **A bad day is tried again** by the next calls, up to `--max-tries` runs (3) of the same
  reader: once its code changes, a day it failed on gets new tries. After that it stays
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
[`examples/verdict_amupe_2026-12-18.json`](../examples/verdict_amupe_2026-12-18.json). The first
collection on GitHub Actions was [started by hand](https://github.com/Pauloh7/scraping-fleet/actions/runs/50882971890)
on the same day: 20/12 and 19/12/2026, a Sunday and a Saturday, both `confirmed_empty`, in 65 minutes.

The gazette of 21/12/2026 first ended [`suspect`](https://github.com/Pauloh7/scraping-fleet/actions/runs/51057760258), and the fault
was in the PDF reader. From page 100 of edition 4248 on, the text comes out with a null byte along with
each letter, so 150 codes were not seen; and 3 codes that articles cite from other editions were taken
as articles. With both fixed, that edition gives 444 codes, and with the 2 of the day's other one, the
446 announced. The rule gives the same codes as before on the whole editions 4246 (562) and 4247 (601)
([counts](../examples/pdf_codes_2026-12-22.json)).
