# The pace during the run of 18/12/2026

Run `20261221T170427Z-2ee9`, collected on 21/12/2026 from 14:04:27 to 16:33:08 (Brasília time),
starting at one request every 6 s. These are readings of the keys
`fleet:pace:www.diariomunicipal.com.br:*` in Redis (`GET` and `PTTL`), taken by hand while it ran:

| Time | `interval` (ms) | `floor` (ms) | Time left of `floor` |
|---|---:|---:|---|
| 15:53:49 | 29406 | 29406 | not read |
| 15:55:19 | 29406 | 29406 | 424.677 s |
| 16:12:22 | 17381 | gone | |
| 16:13:18 | 16358 | gone | |
| 16:13:59 | 15394 | gone | |
| 16:15:06 | 14198 | gone | |
| 16:33:17 | 6000 | gone | |

- `floor` is written only by the first 429 of a streak, with 3600 s to live
  (`record_429` in [`fleet/pacing.py`](../fleet/pacing.py)). 424.677 s left at 15:55:19 puts the
  last write at 15:02:24, 58 minutes after the start.
- `floor` was still gone at the end, so no 429 started a new streak after it expired at 16:02:24.
- One sequence that ends in exactly these values, replayed with `record_429` and `record_ok`: a 429 at
  6000 (interval 12000), 3 good responses (11293), a 429 (22586), 7 good responses (19604) and a 429
  (floor 19604 x 1.5 = 29406). The worker did not log its 429s, so the real sequence and the time of
  the first one are not verified.
