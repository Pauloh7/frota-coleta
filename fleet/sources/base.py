"""The contract between the fleet and a source.

A source never talks to Redis or to the queue. It gets the task and the response and
returns a `ReadResult`: what it saw, what to collect next and what the site announced. Or
it raises a `ReadError` if it could not read the whole page. The fleet does the storing,
the publishing and the verdict.

How the proof of completeness is built from the results:
- `expected_groups`: what must have an announced total (every entity of the gazette, or
  the single group of the target site);
- `announced`: the total the site announced for a group. Two pages announcing different
  totals for the same group is a conflict;
- `listed`: id → group, every item seen on a listing;
- `items`: the full record of each item (the detail page);
- `expected_checks` and `check_ids`: a second source, independent of the listing (the PDF
  edition, for example), with the ids it carries. Its set must equal the listed set.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from ..fetcher import Response, StickySession
from ..tasks import Task

if TYPE_CHECKING:
    from ..browser import PacedPage


class ReadError(Exception):
    """The page could not be read in full. `transient` says whether trying again may help."""

    transient = False

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class UnknownStructure(ReadError):
    """The layout is not the one the reader knows. Trying again does not help."""


class Inconsistent(ReadError):
    """The page contradicts itself or the request (another total, another page, another id)."""


class IncompletePage(ReadError):
    """The page says it has N rows and brought fewer (or more). Can be a passing glitch."""

    transient = True


class Blocked(ReadError):
    """The site answered with its verification page instead of the content."""

    transient = True


@dataclass
class ReadResult:
    new_tasks: list[Task] = field(default_factory=list)
    expected_groups: list[str] = field(default_factory=list)
    announced: dict[str, int] = field(default_factory=dict)
    listed: dict[str, str] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    expected_checks: list[str] = field(default_factory=list)
    checks_read: list[str] = field(default_factory=list)
    check_ids: list[str] = field(default_factory=list)


class Source(Protocol):
    name: str
    # The least time between two requests to its site, whatever the fleet was configured with: any
    # worker on the queue may get its tasks, including one set up to hammer the local target site.
    min_interval_ms: int
    # The kinds of task whose page only exists in a browser. Any other goes over plain HTTP. A
    # source that has some is a `BrowserSource`.
    browser_kinds: frozenset[str]

    def seed(self, run: str, **params: str) -> list[Task]: ...

    def read(self, task: Task, response: Response) -> ReadResult: ...


class SessionSource(Source, Protocol):
    # Kinds of task that take a few requests sharing cookies, over plain HTTP: `exchange` makes them,
    # calling `turn()` before each one, and returns the response `read` gets.
    session_kinds: frozenset[str]

    async def exchange(self, task: Task, http: StickySession, turn: Callable[[], Awaitable[None]]) -> Response: ...


class BrowserSource(Source, Protocol):
    browser_options: dict[str, Any]  # of Playwright's new_context: locale, time zone

    async def browse(self, task: Task, page: PacedPage) -> Response:
        """What to do on the page. It only gathers what `read` needs, and decides nothing."""
        ...
