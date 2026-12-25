"""Pages a reader refused, saved as files, so that the fix stays tested against the markup that broke it.

`fleet reread` proves a fix once, and the page goes when it is read. A case stays:

1. `fleet cases save <run>` writes the kept pages (kept.py) of the run to a folder, one folder for each page;
2. the reader is fixed, and `fleet cases check` says what it reads in each page now;
3. a person compares that with the page, and `fleet cases check --accept` writes it down as `expected.json`;
4. from then on, `cases check` and tests/test_cases.py fail if the reader refuses the page or reads something else.

The folder is out of git (`/cases/`): a page may name people. One that can be public, or was anonymized by hand,
can be moved to tests/data/cases, where CI also checks it. Edit the page, then accept again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import kept
from .fetcher import Response
from .queue import Queue, failure_class
from .sources import SOURCES
from .sources.base import ReadError, ReadResult
from .tasks import Task

log = logging.getLogger("fleet.cases")

FOLDER = Path("cases")
RUN = "case"  # in the place of the run's id, which would change what is read (it goes to the new tasks)


@dataclass
class Saved:
    new: list[Path] = field(default_factory=list)
    already: list[Path] = field(default_factory=list)  # never written over: it may have been anonymized
    without_page: int = 0


@dataclass
class Checked:
    case: Path
    status: str  # ok, new (nothing accepted yet), changed or refused
    detail: str


async def save(queue: Queue, run: str, folder: Path, only: str | None = None) -> Saved:
    """Writes the kept pages of the run's dead tasks. Redis is left as it is."""
    result = Saved()
    for key, record in (await queue.dead(run)).items():
        if only and failure_class(record["reason"]) != only:
            continue
        packed = await kept.fetch(queue, run, key)
        if packed is None:
            result.without_page += 1
            continue
        task, response = Task.model_validate(record["task"]), kept.unpack(packed)
        path = folder / _name(task, response)
        if path.exists():
            result.already.append(path)
            continue
        write(path, task, response, record["reason"])
        result.new.append(path)
    return result


def _name(task: Task, response: Response) -> str:
    """The same page gives the same name, and another version of it gives another."""
    digest = hashlib.sha256(task.key().encode())
    for part in (response.content, response.text.encode(errors="surrogatepass"), *map(str.encode, response.pages)):
        digest.update(b"\0" + part)
    return re.sub(r"[^\w-]+", "_", f"{task.source}-{task.kind}") + f"-{digest.hexdigest()[:10]}"


def _extension(content: bytes) -> str:
    start = content.lstrip()[:4]
    if start == b"%PDF":
        return "pdf"
    if start[:2] == b"PK":
        return "zip"
    return "json" if start[:1] in (b"{", b"[") else "html"


def write(path: Path, task: Task, response: Response, reason: str) -> None:
    # In another folder until it is whole, or a save cut short would count as already saved.
    part = path.with_name(f".{path.name}.part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    body = f"page.{_extension(response.content)}"
    (part / body).write_bytes(response.content)
    if response.text != response.content.decode("utf-8", errors="replace"):
        (part / "text.txt").write_bytes(response.text.encode("utf-8", errors="surrogatepass"))
    for n, page in enumerate(response.pages, 1):
        (part / f"browser_{n}.html").write_bytes(page.encode("utf-8", errors="surrogatepass"))
    clean = task.model_copy(update={"run": RUN, "attempts": 0, "deferrals": 0, "last_error": None, "parent": None})
    case = {
        "refused": reason,
        "task": clean.model_dump(),
        "response": {"url": response.url, "status": response.status, "headers": response.headers},
        "body": body,
        "browser_pages": len(response.pages),
    }
    _write_json(part / "case.json", case)
    part.rename(path)


def load(path: Path) -> tuple[Task, Response]:
    case = json.loads(_text(path / "case.json"))
    content = (path / case["body"]).read_bytes()
    text = path / "text.txt"
    pages = [path / f"browser_{n}.html" for n in range(1, case["browser_pages"] + 1)]
    response = Response(
        **case["response"],
        content=content,
        text=_text(text) if text.exists() else content.decode("utf-8", errors="replace"),
        pages=[_text(p) for p in pages],
    )
    return Task.model_validate(case["task"]), response


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="surrogatepass")


def _write_json(path: Path, value: Any) -> None:
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8", errors="surrogatepass"))


def find(folder: Path) -> list[Path]:
    return sorted(p.parent for p in folder.glob("*/case.json") if not p.parent.name.startswith("."))


def check(path: Path, accept: bool = False) -> Checked:
    """Gives the page to the current reader. `accept` writes down what it read, but never a refusal."""
    try:
        task, response = load(path)
        result = SOURCES[task.source].read(task, response)
    except ReadError as e:
        return Checked(path, "refused", f"{type(e).__name__}: {e.reason}")
    except Exception as e:  # a bug in the reader, or a broken case: the other cases are still checked
        log.exception("unexpected error at %s", path)
        return Checked(path, "refused", f"UnexpectedError: {type(e).__name__}: {e}")
    if not any(vars(result).values()):
        # An empty listing announces a total of 0. This reader found nothing and did not notice.
        return Checked(path, "refused", "the reader takes the page and reads nothing from it")
    got = json.loads(json.dumps(_facts(result), ensure_ascii=False))
    expected = path / "expected.json"
    if accept:
        _write_json(expected, got)
    elif not expected.exists():
        return Checked(path, "new", f"reads {_summary(result)}; compare with the page, then --accept")
    else:
        before = json.loads(_text(expected))
        if different := [k for k in {**before, **got} if before.get(k) != got.get(k)]:
            return Checked(path, "changed", f"reads something else in: {', '.join(different)}")
    return Checked(path, "ok", f"reads {_summary(result)}")


def _facts(result: ReadResult) -> dict[str, Any]:
    return {**asdict(result), "new_tasks": [t.model_dump() for t in result.new_tasks]}


def _summary(result: ReadResult) -> str:
    counts = {k: len(v) for k, v in vars(result).items() if v}
    return ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items())
