[← README](../README.md)

# A JSON API, walked by cursor

[`fleet/sources/crossref.py`](../fleet/sources/crossref.py) collects the works that a DOI prefix
had indexed in [Crossref](https://www.crossref.org/) on each day. By default the prefix is
`10.1590`, SciELO Brazil's journals.

```
python -m fleet seed crossref --from 2026-12-17 --until 2026-12-19 [--prefix 10.1590]
```

The [Daily collection](../.github/workflows/daily.yml) workflow takes the day before, and up to two
more while some are missing, and keeps only the verdicts:

```
python -m fleet daily crossref --since 2026-12-21 --limit 3 --max-minutes 20 --verdicts-only
```

Here there are no pages to parse, but the question is the same: did the walk bring every work?

## How it walks

- **One chain of tasks per day.** The first request sends `cursor=*` and each answer gives the
  `next-cursor`. A cursor cannot be split, so a day is walked one page at a time. The days are what
  runs side by side.
- **1,000 works a page**, the most the API gives. A short page or an empty one ends the day, if by then the
  walk has read as many works as `total-results`: on 21/12/2026 the page after a short one came empty and without `next-cursor`.
- **Asked as the program it is.** The fetcher looks like Chrome to websites. An API is asked with plain
  curl, `User-Agent: fleet/1.0 (Crossref client)` and no browser client hints
  (`test_the_api_is_asked_as_a_program_not_as_a_browser`).

## What is checked

The first page also asks for the facet `type-name:*`: how many of the day's works are of each type.
- Each (day, type) is a group, and the facet count is its announced total. The works the walk
  brought of that type must be exactly as many.
- The facet must add up to `total-results`.
- A short page that leaves works missing is asked again, up to 5 times. On 22/12/2026 the API answered 200 with
  a total of 725 and only 714, 701 and 689 works, in 3 of 13 requests for the same day
  ([each answer](../examples/crossref_short_pages_2026-12-22.json)). If it never comes whole, the task dies and
  the day is not `ok`.
- Every later page must carry the same `total-results` as the first, and only types the first one
  counted. Otherwise the index changed during the walk, which [Crossref's
  tips](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/)
  say can happen, and the day must be collected again rather than trusted.
- A DOI repeated within a page, a work without DOI and a type that `GET /types` does not have are
  errors, not skipped.

The facet is a count kept by the same API, not a second source. It catches a walk that skipped or
repeated works, not a work missing from the index itself.

## Measured on 21/12/2026

Run `20261221T220931Z-5571`, three days of SciELO Brazil, one worker with 3 slots on Windows 11
([verdict and outside check](../examples/verdict_crossref_2026-12-21.json)):

| Indexed on | Facet: total | Facet: by type | Collected | Verdict |
|---|---:|---|---:|---|
| 17/12/2026 | 1,239 | 1,236 articles, 3 posted content | 1,239 | |
| 18/12/2026 | 2,212 | 2,175 articles, 27 posted content, 10 components | 2,212 | |
| 19/12/2026 | 1,609 | 1,604 articles, 5 posted content | 1,609 | |
| | **5,060** | 7 groups | **5,060 distinct DOIs** | `ok` |

- 91 s for the seed and the worker to finish. The first requests got one 429, the fleet paused 30 s and went on at
  one request every 10 s.
- Checked outside the fleet: right after the run, the API's own count of each day and type
  (`rows=0`) was equal to what was collected, type by type.

## The API's rules, read on 21/12/2026

From [access and authentication](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/):
- no key and no sign-up;
- the public pool allows 1 request a second and 1 at a time for lists, and answers 429 above that;
- with `mailto` (set `FLEET_CONTACT`), requests go to the polite pool, 3 a second. The address goes in
  the query and in the User-Agent. It is optional, and the fleet sends none by default.

Each request took 3.2 to 4.1 s that day, the empty page too (one day walked by hand: 1,000, 239 and 0
works), so the source keeps 5 s between requests
(`min_interval_ms`), and the fleet's pace slows down from there if the API asks.

The metadata is free to reuse: Crossref says almost none of it is subject to copyright. Abstracts can
be, so they are not asked for (`select=DOI,type,title,container-title,issued`).

## Tested

[`tests/test_crossref.py`](../tests/test_crossref.py) against [a stand-in for the
API](../tests/fake_crossref.py) that serves the 1,239 works recorded for 17/12/2026, in pages of 100:
- the recorded day in full, 13 requests and the facet asked once;
- three days side by side, and an empty day, which is `confirmed_empty`;
- a work the walk skipped (the first, one in the middle, the last), a work given twice, a total that
  changes halfway, a facet that does not add up: none ends `ok`;
- a page that lacks 1, 20 or 39 works (the first, one in the middle, the last) is asked again and the day ends
  `ok`; if every answer lacks one, it never does. This was only seen on the stand-in: the 16 real runs made after
  the fix got every page whole;
- a 429 and a cut answer are tried again;
- a full page without `next-cursor` and a 200 that is not the API are errors.
