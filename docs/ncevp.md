[← README](../README.md)

# A listing that needs a browser

[`fleet/sources/ncevp.py`](../fleet/sources/ncevp.py) collects the open solicitations of the
[North Carolina electronic Vendor Portal](https://evp.nc.gov/solicitations/), what the state and its
agencies are buying today.

```
python -m fleet seed ncevp
```

## Why a browser, and only there

Over plain HTTP the listing arrives without a single solicitation and without the total, with or
without `&page=2` in the address ([what the portal answered](../examples/verdict_ncevp_2026-12-21.json),
under `the_portal`, on 21/12/2026). A script on the page asks for them. Each solicitation's own page,
on the other hand, arrives whole.

So the source says which kind of task needs a browser (`browser_kinds`), and only the listing opens
one:

| Task | How | What it brings |
|---|---|---|
| `listing` | one browser session | every page of the listing, and the spreadsheet of the "Export Results" button |
| `detail` | plain HTTP, one per solicitation | number, department, type, dates, commodity, description |

The browser changes how a page is reached and nothing about how it is trusted. It hands over the pages
as rendered, and the same kind of reader checks them ([`fleet/browser.py`](../fleet/browser.py)):

- **Every open, click and download waits for its turn**, the same one plain HTTP waits for.
- **A refusal ends the session at once.** A 429 to something a script asked for in the background
  pauses the whole fleet, instead of looking like a page that never finished loading
  ([tested](../tests/test_browser.py) at each step of the session).
- **A page is ready when it says so**: nothing loading, the count back on the screen, the page asked for
  marked as current, and other rows than the page before. No fixed waits.
- **It says what it is.** The User-Agent of headless Chromium stays as it comes. Two other
  portals were left out on 21/12/2026: California answered it with 403, and the `robots.txt` of Texas
  says `Disallow: /` ([both answers](../examples/verdict_ncevp_2026-12-21.json)).

## What is checked

The verdict is only `ok` if three things match:
- the total the portal announces, the same on every page of the walk;
- the ids read across the pages, without repetition;
- the rows of the spreadsheet, which the portal writes in one go, without pages. It has no ids, so
  they are matched by number, title and department, one for one.

Then each solicitation's page must repeat the number and the department of the listing.

The spreadsheet and the listing come from the same portal. This proves that nothing was lost on the
way, not that the portal knows about every solicitation in the state.

Three things seen on the site that would have gone wrong quietly:
- An id that does not exist is answered with **status 200** ([recorded
  answer](../tests/data/ncevp/detail_missing.html)). The page has none of the fields, so it is an error.
- The count says "Updating results" while the rows are already there. The first walk read all 21 pages
  like that, and the reader refused them. Now the page is only ready when the count is back
  ([`READY_JS`](../fleet/sources/ncevp.py)).
- On page 21 of 21, the disabled "next" arrow points to a page 22 ([recorded
  page](../tests/data/ncevp/listing_p21.html)).

If a solicitation opens or closes during the walk, rows move between pages. The total or a repeated id
gives it away, and the walk starts over.

## Measured on 21/12/2026

Run `20261221T210030Z-cc2d`, one worker on Windows 11, one request every 3 s
([verdict and evidence](../examples/verdict_ncevp_2026-12-21.json)):

| | |
|---|---|
| Verdict | `ok`: announced = listed = detailed = 209, equal to the 209 rows of the spreadsheet; no dead task |
| Duration | 11 min 37 s, from 18:00:30 to 18:12:07 (Brasília time) |
| Checked outside the fleet | number, title and department of the 209 items equal to a spreadsheet downloaded in an earlier session; 209 distinct ids, all open |
| The listing again, in the Docker image | 21 pages and the spreadsheet in 65 s, 209 of 209, with a memory peak of 323 MB |

On that day the site had no `robots.txt` (404), and its [terms of
use](https://eprocurement.nc.gov/evp-terms-use/open) did not mention robots, crawling or automated
reading. One request every 3 s is this project's choice. The name of the employee who owns each
solicitation is on the page and is not collected.

## Leaving through proxies

`FLEET_PROXIES` takes a list of `scheme://user:password@host:port`, separated by commas
([`fleet/proxies.py`](../fleet/proxies.py)). It is valid for plain HTTP and for the browser.

- **One at random among the healthy ones** for each request, or for each browser session.
- **One that fails is left alone** for 30 s, doubling each time in a row up to 15 minutes, and the whole
  fleet knows, through Redis.
- **With all of them down, the fleet waits.** It never goes out directly.
- **They do not make it faster.** The pace is per site, whatever the way out: ten proxies ask for as
  many pages per minute as none. They are there for sites that only answer some countries, or for a
  network that only lets a proxy out, not to get around a limit
  (`test_more_proxies_do_not_ask_for_more_pages_per_minute`).
- **Credentials stay in the process.** In logs, metrics and Redis a proxy is `host:port#abc123`.

Tested with small proxies on the same machine ([`tests/test_proxies.py`](../tests/test_proxies.py)),
not with a commercial provider.
