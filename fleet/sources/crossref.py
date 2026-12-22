"""Crossref's REST API: the works a DOI prefix had indexed on each day, walked by cursor.

A JSON API instead of pages: nothing to parse, but the same question, did we get everything?
- One chain of tasks per day: `cursor=*`, then the `next-cursor` of each answer, until a page
  comes back short or empty. A cursor cannot be split, so the days are what runs in parallel.
- The first page asks for the facet `type-name:*`: how many of the day's works are of each type.
  Each (day, type) is a group, its facet count is the announced total, and the works the walk
  brought of that type must be exactly as many. The facet is a separate count kept by the API,
  not a second source: it catches a walk that skipped or repeated works, not works the index lacks.
- A page that comes short is the last one only if the walk has then read the whole total. The API sometimes
  answers 200 with fewer works than it has (examples/crossref_short_pages_2026-12-22.json): that page is
  asked again.
- Every page must carry the same `total-results` as the first, and only types the first one
  announced. Otherwise the index changed during the walk (Crossref says it can happen), and the
  run must be done again rather than trusted.

Rules of the API, read on 21/12/2026 at crossref.org/documentation/retrieve-metadata/rest-api/
(access-and-authentication, tips-for-using-the-crossref-rest-api): no key; the public pool allows
1 request a second and 1 at a time for lists, and answers 429 above that; `mailto` (FLEET_CONTACT)
moves to the polite pool, 3 a second. Measured the same day: 3.2 to 4.1 s a request, with 1000, 239 or 0 works.
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from ..fetcher import Response
from ..tasks import Task
from .base import IncompletePage, Inconsistent, ReadResult, UnknownStructure

API = "https://api.crossref.org"
ROWS = 1000  # the most the API gives in a page
FIELDS = "DOI,type,title,container-title,issued"
# GET /types on 21/12/2026: the id an item has, and the label its facet uses.
TYPES = {
    "book-section": "Book Section", "monograph": "Monograph", "report-component": "Report Component",
    "report": "Report", "peer-review": "Peer Review", "book-track": "Book Track",
    "journal-article": "Journal Article", "book-part": "Part", "other": "Other", "book": "Book",
    "journal-volume": "Journal Volume", "book-set": "Book Set", "reference-entry": "Reference Entry",
    "proceedings-article": "Proceedings Article", "journal": "Journal", "component": "Component",
    "book-chapter": "Book Chapter", "proceedings-series": "Proceedings Series", "report-series": "Report Series",
    "proceedings": "Proceedings", "database": "Database", "standard": "Standard",
    "reference-book": "Reference Book", "posted-content": "Posted Content", "journal-issue": "Journal Issue",
    "dissertation": "Dissertation", "grant": "Grant", "dataset": "Dataset", "book-series": "Book Series",
    "edited-book": "Edited Book",
}  # fmt: skip
LABELS = {label: id_ for id_, label in TYPES.items()}


def page_url(base: str, prefix: str, day: str, cursor: str, facet: bool, rows: int = ROWS) -> str:
    query = {
        "filter": f"from-index-date:{day},until-index-date:{day}",
        "rows": rows,
        "select": FIELDS,
        "cursor": cursor,
    }
    if facet:
        query["facet"] = "type-name:*"
    if os.environ.get("FLEET_CONTACT"):
        query["mailto"] = os.environ["FLEET_CONTACT"]
    return f"{base}/prefixes/{prefix}/works?{urlencode(query)}"


def group(day: str, type_id: str) -> str:
    return f"{day} {type_id}"


def days(start: str, end: str) -> list[str]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if last < first:
        raise ValueError(f"{end} is before {start}")
    return [(first + timedelta(n)).isoformat() for n in range((last - first).days + 1)]


def read_page(text: str) -> dict[str, Any]:
    """The page's message, after checking it has what a page of works has."""
    try:
        body = json.loads(text)
    except ValueError as e:
        raise IncompletePage(f"not JSON ({e}): a cut answer?") from e
    message = body.get("message") if isinstance(body, dict) else None
    if body.get("status") != "ok" or body.get("message-type") != "work-list" or not isinstance(message, dict):
        raise UnknownStructure(f"not a list of works: status {body.get('status')!r}, {body.get('message-type')!r}")
    for key, kind in (("items", list), ("total-results", int), ("items-per-page", int)):
        if not isinstance(message.get(key), kind):
            raise UnknownStructure(f"{key} missing or not {kind.__name__}")
    return message


def read_item(raw: Any, day: str) -> tuple[str, str, dict[str, Any]]:
    """(doi, type id, record). A work without DOI or of an unknown type is an error, not skipped."""
    if not isinstance(raw, dict) or not isinstance(raw.get("DOI"), str) or not raw["DOI"].strip():
        raise UnknownStructure(f"a work without DOI: {str(raw)[:200]}")
    type_id = raw.get("type")
    if type_id not in TYPES:
        raise UnknownStructure(f"{raw['DOI']}: type {type_id!r} is not one of GET /types")
    doi = raw["DOI"].strip().lower()  # DOIs are case-insensitive
    parts = (raw.get("issued") or {}).get("date-parts") or [[]]
    record = {
        "id": doi,
        "type": type_id,
        "title": " ".join(raw.get("title") or []),
        "journal": " ".join(raw.get("container-title") or []),
        "issued": "-".join(f"{p:02d}" if i else str(p) for i, p in enumerate(parts[0] or []) if isinstance(p, int)),
        "indexed_on": day,
    }
    return doi, type_id, record


def read_facet(message: dict[str, Any]) -> dict[str, int]:
    """Count of works per type id, from the facet. It must add up to the total."""
    try:
        values = message["facets"]["type-name"]["values"]
    except (KeyError, TypeError) as e:
        raise UnknownStructure("the first page has no type-name facet") from e
    counts: dict[str, int] = {}
    for label, count in values.items():
        if label not in LABELS or not isinstance(count, int):
            raise UnknownStructure(f"facet value {label!r}: {count!r}")
        counts[LABELS[label]] = count
    if sum(counts.values()) != message["total-results"]:
        raise Inconsistent(f"the facet adds up to {sum(counts.values())}, the total is {message['total-results']}")
    return counts


class CrossrefSource:
    name = "crossref"
    min_interval_ms = 5000  # 1 at a time in the public pool, and a request took up to 4.1 s
    browser_kinds: frozenset[str] = frozenset()
    base = API
    rows = ROWS

    def headers(self) -> dict[str, str]:
        """An API is asked as the program it is: not as a browser, which is what the fetcher looks like."""
        contact = os.environ.get("FLEET_CONTACT")
        agent = "fleet/1.0 (Crossref client" + (f"; mailto:{contact})" if contact else ")")
        return {"User-Agent": agent, "Accept": "application/json"}

    @staticmethod
    def slim(data: dict) -> dict:
        """A task's data has only the day, the prefix and counts: nothing to leave out."""
        return data

    def seed(self, run: str, **params: str) -> list[Task]:
        prefix = params.get("prefix", "10.1590")
        # `daily` asks for one `day`; `seed`, for a range.
        first, last = (params["day"], params["day"]) if "day" in params else (params["from"], params["until"])
        return [
            Task(
                run=run,
                source=self.name,
                kind="page",
                url=page_url(self.base, prefix, day, "*", facet=True, rows=self.rows),
                data={"prefix": prefix, "day": day},
            )
            for day in days(first, last)
        ]

    def read(self, task: Task, response: Response) -> ReadResult:
        day, first = task.data["day"], "total" not in task.data
        message = read_page(response.text)
        if message["items-per-page"] != self.rows:
            raise Inconsistent(f"asked for {self.rows} a page, got pages of {message['items-per-page']}")
        if not first and message["total-results"] != task.data["total"]:
            raise Inconsistent(
                f"{day}: the total went from {task.data['total']} to {message['total-results']} during the walk"
            )
        known = read_facet(message) if first else dict(task.data["types"])

        result = ReadResult()
        records = []
        for raw in message["items"]:
            doi, type_id, record = read_item(raw, day)
            if type_id not in known:
                raise Inconsistent(f"{doi} is a {type_id}, which the first page of {day} did not count")
            result.listed[doi] = group(day, type_id)
            records.append(record)
        if len(result.listed) != len(records):
            raise Inconsistent(f"{len(records) - len(result.listed)} DOIs repeated within one page")
        result.items = records

        if first:
            result.expected_groups = [group(day, t) for t in known] or [group(day, "-")]
            result.announced = {group(day, t): n for t, n in known.items()} or {group(day, "-"): 0}

        # A full page may have more after it; a short or empty one is the last, if nothing is missing.
        read = task.data.get("read", 0) + len(records)
        if len(records) < self.rows and read != message["total-results"]:
            raise IncompletePage(
                f"{day}: a page of {len(records)} works ends the day at {read} of {message['total-results']}"
            )
        cursor = message.get("next-cursor")
        if len(records) == self.rows:
            if not isinstance(cursor, str) or not cursor:
                raise UnknownStructure("a full page without next-cursor")
            query = parse_qs(urlsplit(task.url).query)
            if cursor == query.get("cursor", [""])[0]:
                raise Inconsistent("the next cursor is the one just used")
            data = {**task.data, "total": message["total-results"], "types": known, "read": read}
            result.new_tasks.append(
                Task(
                    run=task.run,
                    source=self.name,
                    kind="page",
                    url=page_url(self.base, task.data["prefix"], day, cursor, facet=False, rows=self.rows),
                    data=data,
                )
            )
        return result
