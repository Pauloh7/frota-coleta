"""Open solicitations of the North Carolina electronic Vendor Portal (evp.nc.gov).

The first page of the listing arrives without a single solicitation: a script asks for them with
a configuration the portal encrypted into that page, and the others only come by clicking. That
is what the browser is for (`browse`). The details come whole over plain HTTP, so they never open
one: about 200 requests that cost a fraction of what a browser page does.

Completeness, along two paths through the portal:

1. Listing: every page says how many solicitations there are ("209 records found"). The ids read
   across the pages must add up to that.
2. Export: the "Export Results" button makes the portal write the whole result in a spreadsheet,
   without pages. Its rows must be exactly the ones the listing showed. It has no ids, so a row is
   recognized by number, title and department; one that is not in the listing becomes the id
   `export:<number>`, and the run `suspect`.

The two come from the same database: this proves that nothing was lost on the way, not that the
portal knows about every solicitation in the state.

Tasks: `listing` (one browser session, all the pages and the export) → `detail` (per id: the page,
and its attachments over the same session).

Attachments and addenda: the page draws them with a script that asks `/_services/entity-notes/...`
(a POST with the portal's anti-forgery token, from `/_layout/tokenhtml`, and its cookie). Plain
HTTP does the same: one token per session, then one request per page of 15. The answer says how
many there are (`ItemCount`) and in how many pages (`PageCount`; `MoreRecords` comes `false` even on
page 1 of 2). The attachments read must be that many, each tied by `objectid` to the solicitation
asked for (seen on 21/12/2026).

If a solicitation opens or closes while the pages are being walked, rows move from one page to
another. The totals or the repeated ids give it away, and the walk starts over.

Not collected: the additional commodity codes, which the detail page also loads by script, the
files of the attachments (their name, size and link are), and, on purpose, the names of the state
employees who own the solicitation or posted its attachments.

An id that does not exist is answered with status 200 and "... Does Not Exist" in the page
(seen on 21/12/2026). It has none of the fields, so it is an error here, like any other page
without them.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import defaultdict
from datetime import datetime
from html import unescape
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin

from parsel import Selector

from ..fetcher import Response
from ..tasks import Task
from .base import IncompletePage, Inconsistent, ReadResult, UnknownStructure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..browser import PacedPage
    from ..fetcher import StickySession

GROUP = "open"
EXPORT = "export"
OPEN = "Open"

NEXT = ".entity-grid.entitylist .pagination a.entity-pager-next-link"
DOWNLOAD = "button.entitylist-download"

# The listing is drawn in steps: the rows of the default view, then the filtered ones. It is ready
# when nothing is loading, the count is back (it says "Updating results" meanwhile) and the page asked for is the one on the screen,
# with other rows than the previous one.
READY_JS = """([page, previous]) => {
  const grid = document.querySelector('.entity-grid.entitylist');
  const count = document.querySelector('[id^="SearchCountText"]');
  if (!grid || !count || !/^\\s*[\\d,]+ records? found\\s*$/.test(count.textContent)) return false;
  const loading = grid.querySelector('.view-loading');
  if (!loading || getComputedStyle(loading).display !== 'none') return false;
  const active = grid.querySelector('.pagination li.active a');
  if ((active ? Number(active.dataset.page) : 1) !== page) return false;
  const first = grid.querySelector('tbody tr[data-id]');
  return first !== null && first.dataset.id !== previous;
}"""

RE_COUNT = re.compile(r"^([\d,]+) records? found$")
RE_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
RE_COLUMN = re.compile(r"^([A-Z]+)\d+$")

COLUMNS = {
    "number": "evp_solicitationnbr",
    "title": "evp_name",
    "department": "owningbusinessunit",
    "status": "statuscode",
}
EXPORT_HEADER = [
    "Solicitation Number",
    "Project Title",
    "Description",
    "Opening Date",
    "Posted Date",
    "Status",
    "Department",
]
SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _grid(sel: Selector) -> Selector:
    grids = sel.css(".entity-grid.entitylist")
    if len(grids) != 1:
        raise UnknownStructure(f"listing: {len(grids)} grids, expected 1")
    return grids[0]


def page_numbers(html: str) -> tuple[int, int]:
    """(page on the screen, how many there are). Without pagination there is a single one."""
    links = _grid(Selector(text=html)).css(".pagination a[data-page]")
    if not links:
        return 1, 1
    # The arrows also name a page, and on the last one ">" names the next, which does not exist.
    named = [a.attrib["data-page"] for a in links if "entity-pager" not in a.attrib.get("class", "")]
    numbers = [int(n) for n in named if n.isdigit()]
    active = links.xpath("self::*[parent::li[contains(@class, 'active')]]/@data-page").getall()
    if len(active) != 1 or not active[0].isdigit() or not numbers:
        raise UnknownStructure(f"listing: pagination out of format ({named!r}, active {active!r})")
    return int(active[0]), max(numbers)


def first_id(html: str) -> str:
    return _grid(Selector(text=html)).css("tbody tr[data-id]::attr(data-id)").get("")


def read_page(html: str, url: str) -> tuple[int, list[dict[str, str]]]:
    """(announced total, the solicitations on this page)."""
    sel = Selector(text=html)
    counts = [_clean(t) for t in sel.css('[id^="SearchCountText"]').xpath("string()").getall()]
    m = RE_COUNT.match(counts[0]) if len(counts) == 1 else None
    if not m:
        raise UnknownStructure(f"listing: count out of format ({counts!r})")

    # Every row with cells, not only the ones with an id: one that lost it must not just vanish.
    rows = _grid(sel).xpath(".//tr[td]")
    cards = []
    for n, row in enumerate(rows, start=1):
        card = {}
        for name, attribute in COLUMNS.items():
            cells = [_clean(t) for t in row.css(f'td[data-attribute="{attribute}"]').xpath("string()").getall()]
            if len(cells) != 1 or not cells[0]:
                raise UnknownStructure(f"row {n}: {name} missing, empty or repeated")
            card[name] = cells[0]
        card["id"] = row.attrib.get("data-id", "")
        href = row.css("a.details-link::attr(href)").get("")
        if not RE_ID.match(card["id"]) or href != f"/solicitations/details/?id={card['id']}":
            raise UnknownStructure(f"row {n}: id and link out of format ({card['id']!r}, {href!r})")
        card["url"] = urljoin(url, href)
        if card["status"] != OPEN:
            raise Inconsistent(f"row {n}: status {card['status']!r}, the listing was of the open ones")
        cards.append(card)
    return int(m.group(1).replace(",", "")), cards


def read_listing(pages: list[str], url: str) -> list[dict[str, str]]:
    """The solicitations of the whole walk, which are as many as the portal announced."""
    if not pages:
        raise UnknownStructure("listing: no page was read")
    announced: set[int] = set()
    cards: list[dict[str, str]] = []
    sizes = []
    for n, html in enumerate(pages, start=1):
        shown, last = page_numbers(html)
        if shown != n:
            raise Inconsistent(f"listing: expected page {n} and got page {shown}")
        if n == len(pages) and last != n:
            raise IncompletePage(f"listing: {last} pages, and the walk ended on page {n}")
        total, found = read_page(html, url)
        announced.add(total)
        cards += found
        sizes.append(len(found))
    if len(announced) != 1:
        raise IncompletePage(f"the listing changed while it was read: {sorted(announced)} solicitations")
    total = announced.pop()
    if total == 0 or not cards:
        # Never seen, and a state without one open solicitation is hard to believe: someone must look.
        raise UnknownStructure(f"listing: {total} announced and {len(cards)} rows")
    if len({c["id"] for c in cards}) != len(cards):
        raise IncompletePage("the listing changed while it was read: the same solicitation on two pages")
    if len(cards) != total:
        raise IncompletePage(f"the portal announces {total} solicitations and the pages have {len(cards)} ({sizes})")
    return cards


def read_export(content: bytes) -> list[dict[str, str]]:
    """Number, title and department of every row of the spreadsheet."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            sheets = [n for n in z.namelist() if n.startswith("xl/worksheets/")]
            if len(sheets) != 1:
                raise UnknownStructure(f"export: {len(sheets)} sheets, expected 1")
            xml = z.read(sheets[0]).decode("utf-8-sig")
    except zipfile.BadZipFile as e:
        raise UnknownStructure("export: the file is not a spreadsheet") from e
    sel = Selector(text=xml, type="xml")
    sel.register_namespace("x", SHEET)
    table = []
    for row in sel.xpath("//x:sheetData/x:row"):
        cells = {}
        for cell in row.xpath("x:c"):
            m = RE_COLUMN.match(cell.attrib.get("r", ""))
            if not m:
                raise UnknownStructure(f"export: cell reference out of format ({cell.attrib.get('r')!r})")
            cells[m.group(1)] = _clean(cell.xpath("string()").get())
        table.append(cells)
    letters = "ABCDEFG"
    if not table or [table[0].get(c, "") for c in letters] != EXPORT_HEADER or len(table[0]) != len(letters):
        raise UnknownStructure(f"export: header out of format ({table[:1]!r})")
    rows = []
    for n, cells in enumerate(table[1:], start=2):
        values = dict(zip(EXPORT_HEADER, (cells.get(c, "") for c in letters), strict=True))
        kept = {
            "number": values["Solicitation Number"],
            "title": values["Project Title"],
            "department": values["Department"],
        }
        if not all(kept.values()):
            raise UnknownStructure(f"export: row {n} without number, title or department")
        rows.append(kept)
    return rows


def _same(row: dict[str, str]) -> tuple[str, str, str]:
    return row["number"], row["title"], row["department"]


def export_ids(rows: list[dict[str, str]], cards: list[dict[str, str]]) -> list[str]:
    """The id of each row of the export, one for one: two equal rows need two equal cards."""
    waiting = defaultdict(list)
    for card in cards:
        waiting[_same(card)].append(card["id"])
    ids = []
    for n, row in enumerate(rows, start=2):
        same = waiting[_same(row)]
        ids.append(same.pop() if same else f"{EXPORT}:{row['number'][:40]}:{n}")
    return ids


def _date(text: str | None, what: str) -> str:
    """ "2027-01-19T16:00:00.0000000" → "2027-01-19T16:00:00". A final Z (UTC) stays."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z?)$", text or "")
    try:
        if m is None:
            raise ValueError
        datetime.fromisoformat(m.group(1))
    except ValueError as e:
        raise UnknownStructure(f"{what} out of format ({text!r})") from e
    return m.group(1) + m.group(2)


def read_detail(html: str, card: dict[str, str]) -> dict[str, Any]:
    where = f"solicitation {card['id']}"
    forms = Selector(text=html).css('.crmEntityFormView[data-form-name="Portal Solicitation"]')
    if len(forms) != 1:
        raise UnknownStructure(f"{where}: {len(forms)} forms, expected 1")
    form = forms[0]

    def field(name: str, xpath: str, required: bool = True) -> str | None:
        found = form.xpath(f'.//*[@id="{name}"]')
        if len(found) != 1:
            raise UnknownStructure(f"{where}: {len(found)} {name} fields, expected 1")
        value = found.xpath(xpath).get("").strip()
        if required and not value:
            raise UnknownStructure(f"{where}: {name} is empty")
        return value or None

    number, department = (
        _clean(field("evp_solicitationnbr", "@value")),
        _clean(field("owningbusinessunit_name", "@value")),
    )
    if (number, department) != (card["number"], card["department"]):
        raise Inconsistent(f"{where}: {number!r} of {department!r}, the listing says {_same(card)}")
    return {
        "id": card["id"],
        "number": number,
        "title": card["title"],
        "department": department,
        "status": field("statuscode", "string()"),
        "type": field("evp_solicitationtype", ".//option[@selected]/text()", required=False),
        "opens_at": _date(field("evp_opendate", "@value"), f"{where}: opening date"),  # Eastern Time
        "posted_at": _date(field("evp_posteddate", "@value"), f"{where}: posted date"),
        "commodity": field("evp_commcode_name", "@value", required=False),
        "conference": field("evp_mandatoryconf", "@value", required=False),
        "instructions": field("evp_specinstr", "@value", required=False),
        "description": field("evp_description", "string()"),
        "url": card["url"],
    }


NOTES_PAGES = 20  # 15 attachments a page; a solicitation with more than 300 is an error here


def notes_control(html: str, solicitation: str) -> tuple[str, dict[str, Any]]:
    """Where the page asks for its attachments, and the body it sends (the page's own settings)."""
    controls = Selector(text=html).css("#notescontrol .entity-notes")
    if len(controls) != 1:
        raise UnknownStructure(f"solicitation {solicitation}: {len(controls)} attachment lists, expected 1")
    c = controls[0].attrib
    try:
        target, orders, size = (
            json.loads(unescape(c["data-target"])),
            json.loads(unescape(c["data-orders"])),
            int(c["data-pagesize"]),
        )
        url = c["data-url-get"]
    except (KeyError, ValueError) as e:
        raise UnknownStructure(f"solicitation {solicitation}: attachment list without {e}") from e
    if target.get("Id") != solicitation or target.get("LogicalName") != "evp_solicitation":
        raise Inconsistent(f"solicitation {solicitation}: the attachment list is of {target.get('Id')}")
    if not url.startswith("/_services/entity-notes/"):
        raise UnknownStructure(f"solicitation {solicitation}: attachments at {url!r}")
    return url, {"regarding": target, "orders": orders, "page": 1, "pageSize": size}


def read_token(html: str) -> str:
    token = Selector(text=html).css('input[name="__RequestVerificationToken"]::attr(value)').get("")
    if not token:
        raise UnknownStructure("/_layout/tokenhtml without __RequestVerificationToken")
    return token


def read_notes(pages: list[str], solicitation: str) -> list[dict[str, Any]]:
    """The attachments and notes, all of them or an error: the count the portal gives must match."""
    where = f"solicitation {solicitation}"
    notes: list[dict[str, Any]] = []
    counts = set()
    for n, text in enumerate(pages, 1):
        try:
            page = json.loads(text)
            records, count, of, number = page["Records"], page["ItemCount"], page["PageCount"], page["PageNumber"]
        except (ValueError, KeyError, TypeError) as e:
            raise UnknownStructure(f"{where}: attachments page {n} is not the list ({e})") from e
        if not isinstance(records, list) or not isinstance(count, int) or not isinstance(of, int) or number != n:
            raise UnknownStructure(
                f"{where}: attachments page {n}: {type(records).__name__}, {count!r}, page {number!r}"
            )
        counts.add((count, of))
        notes += [read_note(r, where) for r in records]
    if not pages:
        raise UnknownStructure(f"{where}: the attachments were not asked for")
    if len(counts) != 1:
        raise Inconsistent(f"{where}: the attachment count changed between pages: {sorted(counts)}")
    count, of = counts.pop()
    if len(pages) != max(of, 1):
        raise IncompletePage(f"{where}: {len(pages)} attachment pages read, the portal has {of}")
    if len(notes) != count:
        raise IncompletePage(f"{where}: {len(notes)} attachments read, the portal counts {count}")
    if len({n["id"] for n in notes}) != len(notes):
        raise Inconsistent(f"{where}: an attachment came twice")
    for note in notes:
        if note.pop("of") != solicitation:
            raise Inconsistent(f"{where}: attachment {note['id']} is of another solicitation")
    return notes


def read_note(r: Any, where: str) -> dict[str, Any]:
    try:
        (of,) = [a["Value"]["Id"] for a in r["Attributes"] if a.get("Name") == "objectid"]
        note = {"id": r["Id"], "of": of, "subject": r["Subject"] or "", "posted_at": r["CreatedOnDisplay"]}
        has_file = r["HasAttachment"]
    except (KeyError, TypeError, ValueError) as e:
        raise UnknownStructure(f"{where}: an attachment without {e}") from e
    if not isinstance(has_file, bool) or not RE_ID.match(str(note["id"])) or not note["posted_at"]:
        raise UnknownStructure(f"{where}: attachment {note['id']!r} has no id, date or HasAttachment")
    if has_file:
        name, url, size = r.get("AttachmentFileName"), r.get("AttachmentUrl"), r.get("AttachmentSizeDisplay")
        if not name or not size or not str(url).startswith("/_entity/annotation/"):
            raise UnknownStructure(f"{where}: attachment {note['id']} without name, size or link")
        note.update(file=name, size=size, content_type=r.get("AttachmentContentType") or "", url=url)
    else:
        text = (r.get("UnformattedText") or "").strip()
        if not text and not note["subject"]:
            raise UnknownStructure(f"{where}: note {note['id']} has neither file nor text")
        note["text"] = text
    return note


class NcevpSource:
    name = "ncevp"
    base = "https://evp.nc.gov"
    # The portal has no robots.txt and its terms set no pace (21/12/2026). This one is ours.
    min_interval_ms = 3_000
    browser_kinds = frozenset({"listing"})
    session_kinds = frozenset({"detail"})
    browser_options: ClassVar[dict[str, Any]] = {"locale": "en-US", "timezone_id": "America/New_York"}

    def seed(self, run: str, **params: str) -> list[Task]:
        if params != {"status": "open"}:
            raise ValueError(f"only the open solicitations can be collected, not {params}")
        return [Task(run=run, source=self.name, kind="listing", url=f"{self.base}/solicitations/?status=0")]

    async def exchange(self, task: Task, http: StickySession, turn: Callable[[], Awaitable[None]]) -> Response:
        """The detail page, then its attachments, page by page, with the session's token."""
        await turn()
        detail = await http.get(task.url)
        if detail.status != 200:
            return detail
        url, body = notes_control(detail.text, task.data["card"]["id"])
        pages: list[str] = []
        while len(pages) < NOTES_PAGES:
            if "token" not in http.memo:
                await turn()
                answer = await http.get(f"{self.base}/_layout/tokenhtml")
                if answer.status != 200:
                    return answer
                http.memo["token"] = read_token(answer.text)
            await turn()
            answer = await http.post_json(
                self.base + url,
                {**body, "page": len(pages) + 1},
                {"__RequestVerificationToken": http.memo["token"], "X-Requested-With": "XMLHttpRequest"},
            )
            if answer.status != 200:
                http.memo.pop("token", None)  # an old token gets a 500: the next try asks for a new one
                return answer
            pages.append(answer.text)
            try:
                # Not MoreRecords: the portal sends false on page 1 of 2 (21/12/2026).
                more = len(pages) < int(json.loads(answer.text)["PageCount"])
            except (ValueError, KeyError, TypeError):
                more = False  # `read` says what is wrong with it
            if not more:
                break
        return Response(url=task.url, status=200, text=detail.text, pages=pages)

    async def browse(self, task: Task, page: PacedPage) -> Response:
        await page.open(task.url)
        await page.wait("page 1 of the listing", READY_JS, [1, ""])
        pages = [await page.html()]
        _, last = page_numbers(pages[0])
        for n in range(2, last + 1):
            await page.click(NEXT)
            await page.wait(f"page {n} of the listing", READY_JS, [n, first_id(pages[-1])])
            pages.append(await page.html())
        return Response(url=task.url, status=200, pages=pages, content=await page.download(DOWNLOAD))

    def read(self, task: Task, response: Response) -> ReadResult:
        if task.kind == "listing":
            cards = read_listing(response.pages, task.url)
            return ReadResult(
                expected_groups=[GROUP],
                announced={GROUP: len(cards)},
                listed={c["id"]: GROUP for c in cards},
                expected_checks=[EXPORT],
                checks_read=[EXPORT],
                check_ids=export_ids(read_export(response.content), cards),
                new_tasks=[
                    Task(run=task.run, source=self.name, kind="detail", url=c["url"], data={"card": c}) for c in cards
                ],
            )
        if task.kind == "detail":
            item = read_detail(response.text, task.data["card"])
            item["attachments"] = read_notes(response.pages, task.data["card"]["id"])
            return ReadResult(items=[item])
        raise UnknownStructure(f"unknown task kind: {task.kind}")
