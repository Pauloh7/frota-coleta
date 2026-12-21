"""A stand-in for the North Carolina portal, for a real browser to walk through.

It draws the recorded markup the way the portal does: the page comes without solicitations, a
script asks for each page, and while it waits the count says "Updating results". `Trouble` says
what goes wrong.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from html import escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .test_ncevp import DETAIL, EXPORT, P1, ROW

PAGE_SIZE = 10
CARD_ID, NUMBER, TITLE = (
    "81c7843b-76fd-f111-a2d0-001dd80db495",
    "298-FY27-CREF-BID-TWASTAGEAIRHANDLER",
    "Replacement of the Thomas Wolfe Auditorium Stage Air Handler",
)

SCRIPT = """
const grid = document.querySelector('.entity-grid.entitylist');
const count = document.querySelector('[id^="SearchCountText"]');
const loading = grid.querySelector('.view-loading');
const pages = grid.querySelector('.pagination');
async function show(page) {
  loading.style.display = 'block';
  count.textContent = 'Updating results';
  const r = await fetch('/_services/grid?page=' + page, {method: 'POST'});
  loading.style.display = 'none';
  if (!r.ok) { grid.querySelector('.view-error').style.display = 'block'; return; }
  const d = await r.json();
  grid.querySelector('tbody').innerHTML = d.rows;
  pages.innerHTML = d.pagination;
  setTimeout(() => { count.textContent = d.count; }, 30);
}
pages.addEventListener('click', e => { e.preventDefault(); show(Number(e.target.dataset.page)); });
document.querySelector('button.entitylist-download').addEventListener('click', async () => {
  const r = await fetch('/_services/download-as-excel', {method: 'POST'});
  if (r.ok) window.location = (await r.json()).url;
});
show(1);
"""


@dataclass
class Trouble:
    refuse: dict[str, list[int]] = field(default_factory=dict)  # "grid 2" → statuses, one per request
    lose_row_on: int = 0  # page that loses its last row, silently
    moved_once: bool = False  # on the first walk, page 2 starts with the last row of page 1
    export_without: int = 0  # rows missing from the end of the spreadsheet
    two_buttons: bool = False  # another button like the export's
    never_counts: bool = False  # the count stays at "Updating results"


def solicitations(count: int) -> list[dict[str, str]]:
    return [
        {"id": f"{n:08x}-76fd-f111-a2d0-001dd80db495", "number": f"NC-{n:04d}", "title": f"Purchase {n}"}
        for n in range(1, count + 1)
    ]


def spreadsheet(cards: list[dict[str, str]]) -> bytes:
    """The recorded one, with these rows."""
    with zipfile.ZipFile(io.BytesIO(EXPORT)) as z:
        parts = {name: z.read(name).decode("utf-8") for name in z.namelist()}
    name = next(n for n in parts if "worksheets/" in n)
    rows = re.findall(r'<x:row r="\d+">.*?</x:row>', parts[name], re.DOTALL)
    made = [
        rows[1].replace(NUMBER, c["number"]).replace(TITLE, escape(c["title"])).replace('2"', f'{n}"')
        for n, c in enumerate(cards, start=2)
    ]
    parts[name] = parts[name].replace("".join(rows), rows[0] + "".join(made))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as w:
        for part, text in parts.items():
            w.writestr(part, text)
    return out.getvalue()


def create_portal(count: int, trouble: Trouble | None = None) -> FastAPI:
    trouble = trouble or Trouble()
    cards = solicitations(count)
    last = -(-count // PAGE_SIZE)
    template = ROW.findall(P1)[0]
    app = FastAPI()
    app.state.requests = Counter()
    app.state.agents = set()
    app.state.detail_agents = set()

    def refused(what: str) -> Response | None:
        app.state.requests[what] += 1
        statuses = trouble.refuse.get(what)
        return Response(status_code=statuses.pop(0)) if statuses else None

    @app.get("/solicitations/", response_class=HTMLResponse)
    async def listing(request: Request):
        app.state.agents.add(request.headers["user-agent"])
        if r := refused("page"):
            return r
        empty = ROW.sub("", P1).replace("209 records found", "Updating results")
        if trouble.two_buttons:
            empty = empty.replace("</body>", '<button class="entitylist-download">Export</button></body>')
        return empty.replace("</body>", f"<script>{SCRIPT}</script></body>")

    @app.post("/_services/grid")
    async def grid(page: int):
        if r := refused(f"grid {page}"):
            return r
        chunk = cards[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        if trouble.moved_once and page == 2 and app.state.requests["grid 2"] == 1:
            chunk = [cards[PAGE_SIZE - 1], *chunk[1:]]
        if page == trouble.lose_row_on:
            chunk = chunk[:-1]
        rows = "".join(
            template.replace(CARD_ID, c["id"]).replace(NUMBER, c["number"]).replace(TITLE, c["title"]) for c in chunk
        )
        numbers = "".join(
            f'<li{" class=active" if n == page else ""}><a href="#" data-page="{n}">{n}</a></li>'
            for n in range(1, last + 1)
        )
        arrow = f'<li><a href="#" data-page="{page + 1}" class="entity-pager-next-link">&gt;</a></li>'
        text = "Updating results" if trouble.never_counts else f"{count} records found"
        return JSONResponse({"rows": rows, "pagination": numbers + arrow, "count": text})

    @app.post("/_services/download-as-excel")
    async def export():
        return refused("export") or JSONResponse({"url": "/_services/file"})

    @app.get("/_services/file")
    async def file():
        content = spreadsheet(cards[: count - trouble.export_without])
        return Response(content, headers={"Content-Disposition": 'attachment; filename="Portal Solicitations.xlsx"'})

    @app.get("/solicitations/details/", response_class=HTMLResponse)
    async def detail(request: Request, id: str):
        app.state.detail_agents.add(request.headers["user-agent"])
        if r := refused("detail"):
            return r
        card = next(c for c in cards if c["id"] == id)
        return DETAIL.replace(NUMBER, card["number"])

    return app
