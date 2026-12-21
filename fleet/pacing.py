"""Per-domain pacing, shared by the whole fleet, that adapts to what the site can take.

Turn: every request to a domain must first take the key `fleet:pace:{dom}` with
SET NX PX: only one worker gets it per interval.

Adaptive interval (AIMD): `fleet:pace:{dom}:interval` starts at the configured minimum,
doubles on the first 429 of a streak (up to `max_interval_ms`) and drops 2% on each ok
response. It never drops below the minimum nor below the learned floor
(`fleet:pace:{dom}:floor`): 1.5 times the interval at which the last 429 came. Without the
floor, the fleet would speed up to the same limit again and get banned again; at
diariomunicipal.com.br both bans lasted 15 to 30 min (20/12/2026).
Every answer, good or 429, renews what was learned: it is only forgotten after `TTL_S`
without requests. Renewing only when the value changed lost it in the middle of a run: at
the floor nothing changes (seen on 21/12/2026, examples/pace_amupe_2026-12-18.md).

Pause on a 429: with Retry-After, the whole fleet waits that long. Without it (the Apache at
diariomunicipal.com.br does not send it, seen on 20/12/2026), the pause starts at `base_s`
and doubles on each 429 in a row (`fleet:pace:{dom}:streak429`), up to `max_s`. An ok
response resets the streak. Pausing for 1 s and hitting again keeps the ban going.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from redis.asyncio import Redis

RELIEF_FACTOR = 0.98
TTL_S = 3600  # the learned pace is kept for one hour without requests


def domain(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _key(dom: str, suffix: str = "") -> str:
    return f"fleet:pace:{dom}{':' + suffix if suffix else ''}"


async def current_interval(redis: Redis, dom: str, min_ms: int) -> int:
    value = await redis.get(_key(dom, "interval"))
    return max(min_ms, int(value)) if value else min_ms


async def wait_turn(redis: Redis, dom: str, min_ms: int) -> float:
    """Waits until a request to the domain is allowed. Returns how many seconds it waited."""
    waited = 0.0
    while True:
        interval = await current_interval(redis, dom, min_ms)
        if await redis.set(_key(dom), "1", nx=True, px=max(1, interval)):
            return waited
        left_ms = await redis.pttl(_key(dom))
        pause = max(left_ms, 5) / 1000 if left_ms > 0 else 0.005
        await asyncio.sleep(pause)
        waited += pause


async def _renew(redis: Redis, dom: str) -> None:
    """The site answered: what was learned about it is still in use."""
    for suffix in ("interval", "floor"):
        await redis.expire(_key(dom, suffix), TTL_S)


async def pause_domain(redis: Redis, dom: str, seconds: float) -> None:
    """Makes the whole fleet wait `seconds` before the next request to the domain."""
    await redis.set(_key(dom), "429", px=max(1, int(seconds * 1000)))


async def record_429(
    redis: Redis,
    dom: str,
    retry_after_s: float | None,
    min_ms: int,
    max_interval_ms: int,
    base_s: float,
    max_s: float,
) -> float:
    """Doubles the interval, pauses the domain and returns the pause applied, in seconds.

    Requests already in flight when the site started refusing all come back with 429:
    the burst counts once. While the pause of a 429 is in force (`fleet:pace:{dom}:brake`),
    another 429 only returns what is left of it.
    """
    left_ms = await redis.pttl(_key(dom, "brake"))
    if left_ms > 0:
        return left_ms / 1000
    streak = await redis.incr(_key(dom, "streak429"))
    await redis.expire(_key(dom, "streak429"), TTL_S)
    if streak == 1:
        # Only the 429 that came right after a good response says something about the pace.
        # The following ones (the site still banning) come at any pace: they only lengthen the pause.
        current = await current_interval(redis, dom, min_ms)
        floor = int(await redis.get(_key(dom, "floor")) or 0)
        await redis.set(_key(dom, "floor"), min(max_interval_ms, max(floor, int(current * 1.5))), ex=TTL_S)
        await redis.set(_key(dom, "interval"), min(max_interval_ms, max(current * 2, min_ms)), ex=TTL_S)
    await _renew(redis, dom)
    pause = retry_after_s if retry_after_s is not None else min(max_s, base_s * 2 ** (streak - 1))
    await redis.set(_key(dom, "brake"), "1", px=max(1, int(pause * 1000)))
    await pause_domain(redis, dom, pause)
    return pause


async def record_ok(redis: Redis, dom: str, min_ms: int) -> int:
    """Resets the 429 streak and eases the interval. Returns the new interval, in ms."""
    await redis.delete(_key(dom, "streak429"))
    current = await current_interval(redis, dom, min_ms)
    floor = int(await redis.get(_key(dom, "floor")) or 0)
    new = max(min_ms, floor, int(current * RELIEF_FACTOR))
    if new != current:
        await redis.set(_key(dom, "interval"), new, ex=TTL_S)
    await _renew(redis, dom)
    return new
