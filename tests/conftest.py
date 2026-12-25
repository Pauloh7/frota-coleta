from __future__ import annotations

import os
import threading
import time
import uuid
from contextlib import contextmanager

import fakeredis
import pytest
import uvicorn
from redis.asyncio import Redis
from sqlalchemy import create_engine, text

from fleet import bucket, storage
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


@pytest.fixture(scope="session")
def s3_server():
    """The address of an S3 in this process (moto), or of a real server with TEST_S3_ENDPOINT."""
    if url := os.environ.get("TEST_S3_ENDPOINT"):
        yield url
        return
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture
def s3(s3_server, monkeypatch):
    """The name of a new bucket on that server, which the fleet's own setup created."""
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", s3_server)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fleet")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fleet-local")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    bucket.client.cache_clear()
    name = f"fleet-test-{uuid.uuid4().hex[:12]}"
    assert bucket.setup(name, 30)
    yield name
    bucket.client.cache_clear()


@pytest.fixture
def engine(tmp_path):
    """Migrated SQLite file, or a real server with TEST_DATABASE_URL (its fleet tables are DROPPED)."""
    e = create_engine(os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'fleet.db'}")
    with e.begin() as connection:
        for table in ("run_items", "items", "runs", "alembic_version"):
            connection.execute(text(f"DROP TABLE IF EXISTS {table}"))
    storage.migrate(e)
    yield e
    e.dispose()


@contextmanager
def serve(app):
    """Runs the app on a free port and yields its base URL."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@contextmanager
def target_site(count: int, faults: Faults | None = None, seed: int = 7):
    """Starts the target site on a free port and yields (base url, app)."""
    app = create_app(count=count, seed=seed, faults=faults or Faults())
    with serve(app) as base:
        yield base, app
