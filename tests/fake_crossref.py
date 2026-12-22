"""A stand-in for Crossref's /prefixes/{prefix}/works, serving the works recorded on 21/12/2026.

It pages by cursor the way the API does (a short page, then nothing), and `Trouble` says what goes
wrong: a page that lacks works the API has, works dropped or repeated by the walk, a total that changes halfway, a facet that does not
add up, a 429, a cut answer.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from fleet.sources.crossref import TYPES

RECORDED = json.loads(
    Path(__file__).with_name("data").joinpath("crossref", "10.1590_2026-12-17.json").read_text("utf-8")
)


@dataclass
class Trouble:
    skip: set[int] = field(default_factory=set)  # positions the walk never gives
    repeat: set[int] = field(default_factory=set)  # positions given a second time, on the next page
    total_after_first: int | None = None  # total-results from the second page on
    facet_off: int = 0  # added to the first facet value
    page_429: int | None = None  # this request (from 1) answers 429 once
    cut_page: int | None = None  # this request answers half its JSON, once
    short: dict[int, int] = field(default_factory=dict)  # this request (from 1) lacks this many works
    always_short: bool = False  # every request lacks one
    no_cursor: bool = False  # full pages without next-cursor
    as_html: bool = False  # a 200 page that is not the API


def create_api(days: dict[str, list[dict]] | None = None, trouble: Trouble | None = None) -> FastAPI:
    days = {"2026-12-17": RECORDED["items"]} if days is None else days
    trouble = trouble or Trouble()
    app = FastAPI()
    app.state.requests = Counter()
    app.state.seen = []

    @app.get("/prefixes/{prefix}/works")
    async def works(prefix: str, request: Request):
        q = request.query_params
        app.state.requests["all"] += 1
        n = app.state.requests["all"]
        app.state.seen.append(dict(q))
        if trouble.page_429 == n:
            return JSONResponse({"status": "error"}, status_code=429, headers={"Retry-After": "0"})
        if trouble.as_html:
            return Response("<html><body>Maintenance</body></html>", media_type="text/html")
        start, end = q["filter"].split(",")
        day = start.removeprefix("from-index-date:")
        assert end == f"until-index-date:{day}"
        works = days.get(day, [])
        rows = int(q["rows"])
        offset = 0 if q["cursor"] == "*" else int(q["cursor"].removeprefix("c"))
        given = [w for i, w in enumerate(works) if i not in trouble.skip]
        page = given[offset : offset + rows]
        page += [works[i] for i in sorted(trouble.repeat) if offset <= i + rows < offset + rows][: rows - len(page)]
        lacking = trouble.short.get(n, int(trouble.always_short))
        page = page[: len(page) - lacking]
        total = len(works)
        if offset and trouble.total_after_first is not None:
            total = trouble.total_after_first
        message = {"items": page, "items-per-page": rows, "total-results": total, "query": {"start-index": 0}}
        if page:
            message["next-cursor"] = None if trouble.no_cursor else f"c{offset + rows}"
        if "facet" in q:
            counts = Counter(TYPES[w["type"]] for w in works)
            if trouble.facet_off and counts:
                first = next(iter(counts))
                counts[first] += trouble.facet_off
            message["facets"] = {"type-name": {"value-count": len(counts), "values": dict(counts)}}
        body = json.dumps({"status": "ok", "message-type": "work-list", "message-version": "1.0.0", "message": message})
        if trouble.cut_page == n:
            trouble.cut_page = None
            body = body[: len(body) // 2]
        return Response(body, media_type="application/json")

    return app
