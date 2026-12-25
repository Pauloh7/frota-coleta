"""Configuration read from the environment, with defaults for running locally."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Config:
    # 127.0.0.1 and not localhost: on Windows the async client tries ::1 first, and the
    # Docker Desktop IPv6 forward does not answer (timeout, measured on 20/12/2026).
    redis_url: str = "redis://127.0.0.1:6379/0"
    # Minimum interval between two requests to the same domain, across the whole fleet. A source
    # may ask for a longer one (`min_interval_ms`), and then that is the minimum.
    domain_interval_ms: int = 50
    # Ceiling of the adaptive interval, which doubles on each 429 (see pacing.py).
    max_interval_ms: int = 30_000
    # Fleet pause on a 429 without Retry-After: starts here and doubles on each 429 in a row.
    pause_429_s: float = 30.0
    max_pause_429_s: float = 1800.0  # diariomunicipal.com.br bans lasted 15 to 30 min (20/12/2026)
    max_attempts: int = 5
    # A 429 does not use up an attempt (the problem is the site, not the task), but has its own cap.
    max_deferrals: int = 40
    backoff_base_s: float = 0.5
    backoff_max_s: float = 30.0
    # A claim not renewed for this long goes to another worker (the worker died). The worker
    # renews it every third of this while the task runs, so it does not limit the task itself.
    claim_timeout_ms: int = 30_000
    # How many workers may die holding the same task before the task is given up on.
    max_deliveries: int = 5
    # On SIGTERM, how long to finish the tasks in progress before handing them back. It must be
    # shorter than what the orchestrator waits before SIGKILL (30 s in compose and Kubernetes here).
    shutdown_grace_s: float = 20.0
    # Seeding a run deletes the finished ones older than this, so Redis does not grow forever.
    run_ttl_s: float = 7 * 24 * 3600
    # How much of the pages the readers refused each run keeps in Redis, compressed, for `fleet reread`
    # (kept.py). 0 = none.
    kept_pages_mb: int = 64
    # With a bucket, those pages go there and Redis only has their addresses (bucket.py).
    s3_bucket: str = ""
    # Where finished runs are stored (any SQLAlchemy URL; tested with MySQL and SQLite).
    database_url: str = ""
    concurrency: int = 8
    timeout_s: float = 20.0
    # For the pages that need a browser: how long each step may take, and how many sessions of
    # Chromium a worker may have open at a time.
    browser_timeout_s: float = 30.0
    browser_sessions: int = 1
    # The lanes of the queue this worker serves (queue.py): http, browser or both.
    lanes: tuple[str, ...] = ("http", "browser")
    # scheme://user:password@host:port, separated by commas or spaces. Empty = straight out.
    # Not in the repr, because of the passwords.
    proxies: tuple[str, ...] = field(default=(), repr=False)
    # A proxy that fails is not used for this long, doubling on each failure in a row.
    proxy_cooldown_s: float = 30.0
    max_proxy_cooldown_s: float = 900.0
    metrics_port: int = 0  # 0 = do not expose /metrics

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            redis_url=os.environ.get("FLEET_REDIS_URL", cls.redis_url),
            domain_interval_ms=_int("FLEET_DOMAIN_INTERVAL_MS", cls.domain_interval_ms),
            max_interval_ms=_int("FLEET_MAX_INTERVAL_MS", cls.max_interval_ms),
            pause_429_s=_float("FLEET_PAUSE_429_S", cls.pause_429_s),
            max_pause_429_s=_float("FLEET_MAX_PAUSE_429_S", cls.max_pause_429_s),
            max_attempts=_int("FLEET_MAX_ATTEMPTS", cls.max_attempts),
            max_deferrals=_int("FLEET_MAX_DEFERRALS", cls.max_deferrals),
            backoff_base_s=_float("FLEET_BACKOFF_BASE_S", cls.backoff_base_s),
            backoff_max_s=_float("FLEET_BACKOFF_MAX_S", cls.backoff_max_s),
            claim_timeout_ms=_int("FLEET_CLAIM_TIMEOUT_MS", cls.claim_timeout_ms),
            max_deliveries=_int("FLEET_MAX_DELIVERIES", cls.max_deliveries),
            shutdown_grace_s=_float("FLEET_SHUTDOWN_GRACE_S", cls.shutdown_grace_s),
            run_ttl_s=_float("FLEET_RUN_TTL_S", cls.run_ttl_s),
            kept_pages_mb=_int("FLEET_KEPT_PAGES_MB", cls.kept_pages_mb),
            s3_bucket=os.environ.get("FLEET_S3_BUCKET", cls.s3_bucket),
            database_url=os.environ.get("FLEET_DATABASE_URL", cls.database_url),
            concurrency=_int("FLEET_CONCURRENCY", cls.concurrency),
            timeout_s=_float("FLEET_TIMEOUT_S", cls.timeout_s),
            browser_timeout_s=_float("FLEET_BROWSER_TIMEOUT_S", cls.browser_timeout_s),
            browser_sessions=_int("FLEET_BROWSER_SESSIONS", cls.browser_sessions),
            lanes=tuple(os.environ.get("FLEET_LANES", ",".join(cls.lanes)).replace(",", " ").split()),
            proxies=tuple(os.environ.get("FLEET_PROXIES", "").replace(",", " ").split()),
            proxy_cooldown_s=_float("FLEET_PROXY_COOLDOWN_S", cls.proxy_cooldown_s),
            max_proxy_cooldown_s=_float("FLEET_MAX_PROXY_COOLDOWN_S", cls.max_proxy_cooldown_s),
            metrics_port=_int("FLEET_METRICS_PORT", cls.metrics_port),
        )
