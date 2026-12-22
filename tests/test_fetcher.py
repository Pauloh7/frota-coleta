"""The HTTP client of a worker."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI

from fleet import cli
from fleet.config import Config

from .conftest import serve


@pytest.mark.parametrize("slots", [4, 25])
async def test_a_worker_has_a_connection_for_each_of_its_tasks(slots):
    """25 is above the 10 that curl_cffi opens by default: the other 15 used to wait, unannounced."""
    app = FastAPI()
    now = most = 0

    @app.get("/")
    async def page():
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.5)
        now -= 1
        return "ok"

    fetcher = cli._fetcher(Config(concurrency=slots))
    with serve(app) as base:
        responses = await asyncio.gather(*(fetcher.fetch(base) for _ in range(slots)))
        await fetcher.close()
    assert [r.status for r in responses] == [200] * slots
    assert most == slots
