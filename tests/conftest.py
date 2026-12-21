from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

import fakeredis
import pytest
import uvicorn
from redis.asyncio import Redis

from target_site.app import Faults, create_app


@pytest.fixture
async def redis():
    """In-memory Redis, or a real one with TEST_REDIS_URL (its database is ERASED at each test)."""
    if url := os.environ.get("TEST_REDIS_URL"):
        r = Redis.from_url(url, decode_responses=True)
        await r.flushdb()
    else:
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@contextmanager
def target_site(count: int, faults: Faults | None = None, seed: int = 7):
    """Starts the target site on a free port and yields (base url, app)."""
    app = create_app(count=count, seed=seed, faults=faults or Faults())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", app
    finally:
        server.should_exit = True
        thread.join(timeout=5)
