"""Local target site: a fictitious notice board with faults you can switch on and off.

It is the fleet's test bench. Nothing here imitates a real site.

Pages:
- GET /notices?page=N   listing, 20 notices per page, with "N notices found"
                        and "Showing A–B of N"
- GET /notices/{id}     one notice
- GET /_faults          faults switched on right now
- PUT /_faults          replaces the faults (JSON with the fields of Faults)
- GET /_state           how many responses of each kind the site has served

Faults (all off by default):
- rate_limit_rps   above this many requests per second, per client, answer 429 with Retry-After
- retry_after      False: the 429 comes without Retry-After (like the Apache at diariomunicipal.com.br)
- penalty_s        a client that goes over the limit gets 429 on everything for this long
- p_5xx            probability of answering 503
- p_truncate       probability of a listing losing its last row, silently
- p_block          probability of answering 200 with a "prove you are human" page
- layout_v2_from   from this page on, the listing uses different HTML classes
- latency_ms       fixed delay on every response
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from collections import Counter, defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal
from html import escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

PAGE_SIZE = 20


class Faults(BaseModel):
    rate_limit_rps: float | None = Field(default=None, gt=0)
    retry_after: bool = True
    penalty_s: float = Field(default=0.0, ge=0)
    p_5xx: float = Field(default=0.0, ge=0, le=1)
    p_truncate: float = Field(default=0.0, ge=0, le=1)
    p_block: float = Field(default=0.0, ge=0, le=1)
    layout_v2_from: int | None = Field(default=None, ge=1)
    latency_ms: int = Field(default=0, ge=0)


AGENCIES = [
    "Public Works Department",
    "Health Department",
    "Education Department",
    "Water and Sewage Authority",
    "Administration Department",
]
SUBJECTS = [
    "Purchase of office supplies",
    "Cleaning services contract",
    "Renovation of a health clinic",
    "School meals supply",
    "Sewer network maintenance",
    "Vehicle rental",
]


def generate_notices(count: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    start = date(2026, 1, 2)
    notices = []
    for i in range(1, count + 1):
        cents = rng.randint(100_00, 5_000_000_00)
        notices.append(
            {
                "id": str(i),
                "number": f"NT-2026-{i:05d}",
                "title": f"{rng.choice(SUBJECTS)} ({i})",
                "agency": rng.choice(AGENCIES),
                "published_on": (start + timedelta(days=rng.randint(0, 340))).isoformat(),
                "amount": str(Decimal(cents) / 100),
            }
        )
    # Most recent first, as on most portals.
    notices.sort(key=lambda n: (n["published_on"], int(n["id"])), reverse=True)
    return notices


def format_int(n: int) -> str:
    return f"{n:,}"


def format_amount(value: str) -> str:
    return f"${Decimal(value):,.2f}"


def page_html(title: str, body: str) -> str:
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{escape(title)}</title></head><body>"
        "<header><h1>Notice Board (fictitious)</h1></header>"
        f"<main>{body}</main></body></html>"
    )


def listing_html(notices: list[dict], page: int, total: int, v2: bool, truncate: bool) -> str:
    pages = max(1, -(-total // PAGE_SIZE))
    start = (page - 1) * PAGE_SIZE
    chunk = notices[start : start + PAGE_SIZE]
    if total == 0:
        return page_html("Notices", '<p class="empty">No notices found.</p>')

    range_text = f"Showing {start + 1}–{start + len(chunk)} of {format_int(total)}"
    if truncate and chunk:
        chunk = chunk[:-1]  # a row disappears; the range still says they are all there

    table_cls, row_cls = ("results", "item") if v2 else ("list", "notice")
    rows = "".join(
        f'<tr class="{row_cls}" data-id="{n["id"]}">'
        f'<td class="number"><a href="/notices/{n["id"]}">{n["number"]}</a></td>'
        f'<td class="title">{escape(n["title"])}</td>'
        f'<td class="date">{n["published_on"]}</td>'
        "</tr>"
        for n in chunk
    )
    nav = f'<span class="pagination">Page {page} of {pages}</span>'
    if page < pages:
        nav += f' <a class="next" href="/notices?page={page + 1}">Next</a>'
    body = (
        f'<p class="summary">{format_int(total)} notices found</p>'
        f'<p class="range">{range_text}</p>'
        f'<table class="{table_cls}"><tr><th>Number</th><th>Subject</th><th>Published</th></tr>'
        f"{rows}</table><nav>{nav}</nav>"
    )
    return page_html(f"Notices — page {page}", body)


def detail_html(n: dict) -> str:
    fields = [
        ("number", "Number", n["number"]),
        ("title", "Subject", escape(n["title"])),
        ("agency", "Agency", escape(n["agency"])),
        ("published_on", "Published", n["published_on"]),
        ("amount", "Estimated amount", format_amount(n["amount"])),
    ]
    items = "".join(f'<dt>{label}</dt><dd class="{cls}">{value}</dd>' for cls, label, value in fields)
    return page_html(n["number"], f'<dl class="notice" data-id="{n["id"]}">{items}</dl>')


BLOCK_HTML = page_html(
    "Verification",
    '<form id="challenge"><p class="challenge">Confirm you are not a robot to continue.</p>'
    "<button>Continue</button></form>",
)


def create_app(count: int | None = None, seed: int | None = None, faults: Faults | None = None) -> FastAPI:
    count = int(os.environ.get("TARGET_COUNT", "1234")) if count is None else count
    seed = int(os.environ.get("TARGET_SEED", "7")) if seed is None else seed
    notices = generate_notices(count, seed)
    by_id = {n["id"]: n for n in notices}

    app = FastAPI(title="Notice Board (fictitious)")
    app.state.faults = faults or Faults.model_validate_json(os.environ.get("TARGET_FAULTS", "{}"))
    app.state.counts = Counter()
    app.state.rng = random.Random(seed + 1)
    windows: dict[str, deque] = defaultdict(deque)
    penalized: dict[str, float] = {}

    def roll(p: float) -> bool:
        return p > 0 and app.state.rng.random() < p

    async def common_fault(request: Request) -> Response | None:
        f: Faults = app.state.faults
        if f.latency_ms:
            await asyncio.sleep(f.latency_ms / 1000)
        if f.rate_limit_rps:
            now = time.monotonic()
            client = request.client.host if request.client else "?"
            window = windows[client]
            while window and now - window[0] > 1.0:
                window.popleft()
            if len(window) >= f.rate_limit_rps or now < penalized.get(client, 0.0):
                if len(window) >= f.rate_limit_rps and f.penalty_s:
                    penalized[client] = now + f.penalty_s
                app.state.counts["429"] += 1
                headers = {"Retry-After": "1"} if f.retry_after else {}
                return Response("Too many requests", status_code=429, headers=headers)
            window.append(now)
        if roll(f.p_5xx):
            app.state.counts["503"] += 1
            return Response("Service unavailable", status_code=503)
        if roll(f.p_block):
            app.state.counts["block"] += 1
            return HTMLResponse(BLOCK_HTML)
        return None

    @app.get("/notices", response_class=HTMLResponse)
    async def listing(request: Request, page: int = 1):
        if (r := await common_fault(request)) is not None:
            return r
        pages = max(1, -(-len(notices) // PAGE_SIZE))
        if page < 1 or page > pages:
            app.state.counts["404"] += 1
            return HTMLResponse(page_html("Not found", "<p>No such page.</p>"), status_code=404)
        f: Faults = app.state.faults
        v2 = f.layout_v2_from is not None and page >= f.layout_v2_from
        truncate = roll(f.p_truncate)
        app.state.counts["listing_truncated" if truncate else "listing"] += 1
        return HTMLResponse(listing_html(notices, page, len(notices), v2, truncate))

    @app.get("/notices/{notice_id}", response_class=HTMLResponse)
    async def detail(request: Request, notice_id: str):
        if (r := await common_fault(request)) is not None:
            return r
        n = by_id.get(notice_id)
        if n is None:
            app.state.counts["404"] += 1
            return HTMLResponse(page_html("Not found", "<p>No such notice.</p>"), status_code=404)
        app.state.counts["detail"] += 1
        return HTMLResponse(detail_html(n))

    @app.get("/_faults")
    async def get_faults():
        return app.state.faults

    @app.put("/_faults")
    async def set_faults(new: Faults):
        app.state.faults = new
        return new

    @app.get("/_state")
    async def state():
        return JSONResponse({"notices": len(notices), "responses": dict(app.state.counts)})

    return app


app = create_app()
