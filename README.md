# Daily collection

The gazette of the municipalities of Pernambuco (AMUPE), collected every day by the
[Daily collection](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml) workflow.
A day is only `ok` when the totals the site announces, the articles listed, the articles read
and the codes in the day's PDF editions are the same. Weekends usually end as `confirmed_empty`:
every entity answered that it has no article. `fleet.db` (SQLite) has the full verdict of every run.

**2 of 4 days proven complete, 0 items.** Bad runs: 0.

| Day | | Verdict | Items | Minutes | Runs | Why |
|---|---|---|---:|---:|---:|---|
| 2026-12-20 | Sun | `confirmed_empty` | 0 | 32 | 1 | every group announced zero, with the site's exact message |
| 2026-12-19 | Sat | `confirmed_empty` | 0 | 33 | 1 | every group announced zero, with the site's exact message |
| 2026-12-18 | Fri | not collected | | | | |
| 2026-12-17 | Thu | not collected | | | | |
