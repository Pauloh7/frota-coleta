# Daily collection

The gazette of the municipalities of Pernambuco (AMUPE), collected every day by the
[Daily collection](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml) workflow.
A day is only `ok` when the totals the site announces, the articles listed, the articles read
and the codes in the day's PDF editions are the same. Weekends usually end as `confirmed_empty`:
every entity answered that it has no article. `fleet.db` (SQLite) has the full verdict of every run.

The open solicitations of North Carolina are collected after it: [ncevp.md](ncevp.md) says what
opened, closed or changed between the last two runs proven complete.

**4 of 5 days proven complete, 1,173 items.** Bad runs: 2.

| Day | | Verdict | Items | Minutes | Runs | Why |
|---|---|---|---:|---:|---:|---|
| 2026-12-21 | Mon | `suspect` |  | 108 | 2 | the independent check has 3 ids the listing does not have and lacks 150 the listing has |
| 2026-12-20 | Sun | `confirmed_empty` | 0 | 32 | 1 | every group announced zero, with the site's exact message |
| 2026-12-19 | Sat | `confirmed_empty` | 0 | 33 | 1 | every group announced zero, with the site's exact message |
| 2026-12-18 | Fri | `ok` | 606 | 135 | 1 | announced = listed = detailed = 606 in 193 groups, equal to the 606 ids of 2 independent checks |
| 2026-12-17 | Thu | `ok` | 567 | 128 | 1 | announced = listed = detailed = 567 in 193 groups, equal to the 567 ids of 2 independent checks |
