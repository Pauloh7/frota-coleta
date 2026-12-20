from __future__ import annotations

import threading
import time
from contextlib import contextmanager

import fakeredis
import pytest
import uvicorn

from alvo.app import Falhas, criar_app


@pytest.fixture
async def redis():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@contextmanager
def site_alvo(quantidade: int, falhas: Falhas | None = None, semente: int = 7):
    """Sobe o site-alvo numa porta livre e devolve (url base, app)."""
    app = criar_app(quantidade=quantidade, semente=semente, falhas=falhas or Falhas())
    servidor = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=servidor.run, daemon=True)
    thread.start()
    while not servidor.started:
        time.sleep(0.02)
    porta = servidor.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{porta}", app
    finally:
        servidor.should_exit = True
        thread.join(timeout=5)
