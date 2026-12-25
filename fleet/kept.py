"""The pages the readers could not read, kept with the run to be read again once the reader is fixed.

A page the reader refuses (an unknown layout, for example) stops the task, and the fix is in our code,
not on the site. So the worker keeps the answer it got, and `fleet reread <run>` gives it to the
current reader without asking the site for anything. `requeue-dead` is for the other failures, where
there is no page or the page was not the content.

- What is kept is what `Source.read` got: address, status, headers, body and the pages of a browser session.
  Never the cookies.
- It stays in Redis with the run, up to `kept_pages_mb` per run, and goes when the task succeeds or the
  run is purged. It never goes to the file of a day left halfway that may be published (halfway.py).
- Reading again changes nothing in what counts as proof: the result goes through the same verdict, and a page
  the reader still refuses stays dead, with its new reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import zlib
from base64 import b64decode, b64encode
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from redis.asyncio import Redis

from . import state
from .fetcher import Response
from .queue import Queue, failure_class
from .sources import SOURCES
from .sources.base import ReadError, ReadResult
from .tasks import Task

log = logging.getLogger("fleet.kept")


def _zip(data: bytes) -> str:
    return b64encode(zlib.compress(data)).decode("ascii")


def _unzip(data: str) -> bytes:
    return zlib.decompress(b64decode(data))


def pack(response: Response) -> str:
    """The response as text, because the fleet opens Redis with decode_responses."""
    kept = {
        "url": response.url,
        "status": response.status,
        "headers": {k: v for k, v in response.headers.items() if k.lower() != "set-cookie"},
        "kept_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "content": _zip(response.content),
        "pages": _zip(json.dumps(response.pages).encode()),
    }
    if response.text != response.content.decode("utf-8", errors="replace"):
        kept["text"] = _zip(response.text.encode("utf-8", errors="surrogatepass"))
    return json.dumps(kept, ensure_ascii=False)


def unpack(packed: str) -> Response:
    kept = json.loads(packed)
    content = _unzip(kept["content"])
    if "text" in kept:
        text = _unzip(kept["text"]).decode("utf-8", errors="surrogatepass")
    else:
        text = content.decode("utf-8", errors="replace")
    return Response(
        url=kept["url"],
        status=kept["status"],
        text=text,
        content=content,
        headers=kept["headers"],
        pages=json.loads(_unzip(kept["pages"])),
    )


def _read(task: Task, packed: str) -> ReadResult:
    return SOURCES[task.source].read(task, unpack(packed))


@dataclass
class Reread:
    read: int = 0
    refused: Counter[str] = field(default_factory=Counter)  # failure class → pages still not read
    without_page: int = 0  # dead for another reason, or over the limit: for requeue-dead


async def reread(redis: Redis, queue: Queue, run: str, only: str | None = None) -> Reread:
    """Gives the kept pages of the run's dead tasks to the current readers.

    `only` limits it to one failure class ("UnknownStructure").
    """
    result = Reread()
    for key, record in (await queue.dead(run)).items():
        if only and failure_class(record["reason"]) != only:
            continue
        packed = await queue.kept_page(run, key)
        if packed is None:
            result.without_page += 1
            continue
        task = Task.model_validate(record["task"])
        try:
            read = await asyncio.to_thread(_read, task, packed)
        except ReadError as e:
            reason = f"{type(e).__name__}: {e.reason}"
        except Exception as e:  # a bug in the reader must not stop the other pages from being read
            log.exception("unexpected error at %s", task.url)
            reason = f"UnexpectedError: {type(e).__name__}: {e}"
        else:
            reason = ""
        if reason:
            log.warning("still not read: %s %s — %s", task.kind, task.url, reason)
            result.refused[failure_class(reason)] += 1
            await queue.still_dead(run, key, record, reason)
            continue
        # The same order as in the worker: what was read, the next tasks, and only then the task itself.
        # It stays dead until the end, so no verdict can be `ok` halfway.
        await state.record(redis, run, read)
        for new in read.new_tasks:
            await queue.publish(new)
        result.read += await queue.revive(run, key, record)
    return result
