"""The pages the readers could not read, kept with the run to be read again once the reader is fixed.

A page the reader refuses (an unknown layout, for example) stops the task, and the fix is in our code,
not on the site. So the worker keeps the answer it got, and `fleet reread <run>` gives it to the
current reader without asking the site for anything. `requeue-dead` is for the other failures, where
there is no page or the page was not the content.

- What is kept is what `Source.read` got: address, status, headers, body and the pages of a browser session.
  Never the cookies.
- It stays in Redis with the run, up to `kept_pages_mb` per run, and goes when the task succeeds or the
  run is purged. It never goes to the file of a day left halfway that may be published (halfway.py).
- With `s3_bucket`, the page goes to the bucket (bucket.py) and Redis only has its address, whatever the size of
  the pages. If the bucket fails, the page stays in Redis as above, and the failure is logged and counted.
- Reading again changes nothing in what counts as proof: the result goes through the same verdict, and a page
  the reader still refuses stays dead, with its new reason.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import zlib
from base64 import b64decode, b64encode
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime

from redis.asyncio import Redis

from . import bucket, metrics, state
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


async def keep(queue: Queue, task: Task, response: Response, limit_mb: int, s3_bucket: str = "") -> bool:
    """Keeps the page a task is about to die with. False if there was no room left for it."""
    packed = await asyncio.to_thread(pack, response)
    if s3_bucket:
        # The task has one name in the run: dying again, it writes over the page it had.
        name = f"{bucket.PREFIX}{task.run}/{hashlib.sha256(task.key().encode()).hexdigest()[:32]}.json.gz"
        try:
            address = await asyncio.to_thread(bucket.put, s3_bucket, name, packed)
        except bucket.BucketError as e:
            metrics.BUCKET_ERRORS.inc()
            log.error("page not in the bucket, keeping it in Redis: %s — %s", task.url, e)
        else:
            return await queue.keep_page(task, address)
    return await queue.keep_page(task, packed, limit_mb * 1024 * 1024)


async def fetch(queue: Queue, run: str, key: str) -> str | None:
    """The kept page of a dead task, wherever it is, or None. A bucket that fails raises BucketError."""
    kept = await queue.kept_page(run, key)
    if kept is None or not kept.startswith(bucket.SCHEME):
        return kept
    page = await asyncio.to_thread(bucket.get, kept)
    if page is None:
        log.warning("the page is no longer in the bucket: %s", kept)
    return page


def _read(task: Task, packed: str) -> ReadResult:
    return SOURCES[task.source].read(task, unpack(packed))


@dataclass
class Reread:
    read: int = 0
    refused: Counter[str] = field(default_factory=Counter)  # failure class → pages still not read
    without_page: int = 0  # dead for another reason, over the limit or gone from the bucket: for requeue-dead


async def reread(redis: Redis, queue: Queue, run: str, only: str | None = None) -> Reread:
    """Gives the kept pages of the run's dead tasks to the current readers.

    `only` limits it to one failure class ("UnknownStructure").
    """
    result = Reread()
    for key, record in (await queue.dead(run)).items():
        if only and failure_class(record["reason"]) != only:
            continue
        packed = await fetch(queue, run, key)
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
