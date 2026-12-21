"""Reader for the Notice Board (the local target site).

General rule: only what was recognized in full becomes data. A page without the expected
structure is an error, never "zero notices"; a listing with fewer rows than the page itself
says it has is an error; an empty field is an error.

Order matters: first look for the result structure. Only if it is not on the page does the
reader look for the block page or the "no notices" message, and both are recognized by the
element and the whole text, not by a loose phrase somewhere in the HTML.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urljoin, urlsplit

from parsel import Selector

from ..fetcher import Response
from ..tasks import Task
from .base import Blocked, IncompletePage, Inconsistent, ReadError, ReadResult, UnknownStructure

__all__ = ["Blocked", "IncompletePage", "Inconsistent", "NoticesSource", "ReadError", "UnknownStructure"]

GROUP = "notices"

EMPTY_TEXT = "No notices found."
BLOCK_TEXT = "Confirm you are not a robot to continue."

RE_SUMMARY = re.compile(r"^([\d,]+) notices? found$")
RE_RANGE = re.compile(r"^Showing ([\d,]+)–([\d,]+) of ([\d,]+)$")
RE_PAGINATION = re.compile(r"^Page (\d+) of (\d+)$")
RE_LINK = re.compile(r"^/notices/(\d+)$")
RE_NUMBER = re.compile(r"^NT-\d{4}-\d{5}$")
RE_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
RE_AMOUNT = re.compile(r"^\$(\d{1,3}(?:,\d{3})*)\.(\d{2})$")


@dataclass
class Listing:
    total: int
    page: int
    pages: int
    items: list[tuple[str, str]]  # (notice id, detail URL)


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def _texts(sel: Selector, css: str) -> list[str]:
    return [" ".join(t.split()) for t in sel.css(css).xpath("string()").getall()]


def _one(sel: Selector, css: str, what: str) -> str | None:
    """Text of the element if there is exactly one; more than one is an error."""
    texts = _texts(sel, css)
    if len(texts) > 1:
        raise UnknownStructure(f"{what}: {len(texts)} elements, expected 1")
    return texts[0] if texts else None


def _no_result(sel: Selector, where: str) -> ReadError:
    """The result structure is not on the page: a recognized block, or an unknown layout."""
    if _texts(sel, "form#challenge p.challenge") == [BLOCK_TEXT]:
        return Blocked("verification page instead of the content")
    return UnknownStructure(f"{where}: result structure not found")


def requested_page(url: str) -> int:
    values = parse_qs(urlsplit(url).query).get("page", ["1"])
    return int(values[0])


def page_url(listing_url: str, page: int) -> str:
    parts = urlsplit(listing_url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}?page={page}"


def read_listing(html: str, url: str) -> Listing:
    sel = Selector(text=html)
    summary = _one(sel, "p.summary", "summary")

    if summary is None:
        # No summary: only the exact "no notices" message counts, and with no table on the page.
        if _texts(sel, "p.empty") == [EMPTY_TEXT] and not sel.css("table"):
            return Listing(total=0, page=requested_page(url), pages=1, items=[])
        raise _no_result(sel, "listing")

    m_summary = RE_SUMMARY.match(summary)
    m_range = RE_RANGE.match(_one(sel, "p.range", "range") or "")
    m_page = RE_PAGINATION.match(_one(sel, "span.pagination", "pagination") or "")
    if not (m_summary and m_range and m_page):
        raise UnknownStructure(f"listing: summary/range/pagination out of format ({summary!r})")

    total = _int(m_summary.group(1))
    first, last, range_total = (_int(g) for g in m_range.groups())
    page, pages = int(m_page.group(1)), int(m_page.group(2))
    if range_total != total:
        raise Inconsistent(f"summary total ({total}) differs from range total ({range_total})")
    if page != requested_page(url):
        raise Inconsistent(f"asked for page {requested_page(url)} and got page {page}")
    if not (1 <= first <= last <= total):
        raise Inconsistent(f"impossible range: {first}–{last} of {total}")

    tables = sel.xpath("//table[contains(concat(' ', normalize-space(@class), ' '), ' list ')]")
    if len(tables) != 1:
        raise UnknownStructure(f"listing: {len(tables)} .list tables, expected 1")

    # Data rows = rows with <td>, with or without <tbody>. The header row only has <th>.
    rows = tables[0].xpath(".//tr[td]")
    expected = last - first + 1
    if len(rows) != expected:
        raise IncompletePage(f"the page says {expected} notices ({first}–{last}) and has {len(rows)} rows")

    items: list[tuple[str, str]] = []
    for n, row in enumerate(rows, start=1):
        href = row.css("td.number a::attr(href)").get()
        number = " ".join(row.css("td.number a").xpath("string()").get("").split())
        m_link = RE_LINK.match(href or "")
        if not m_link or not RE_NUMBER.match(number):
            raise UnknownStructure(f"row {n}: link or number out of format ({href!r}, {number!r})")
        items.append((m_link.group(1), urljoin(url, href)))

    ids = [i for i, _ in items]
    if len(set(ids)) != len(ids):
        raise Inconsistent("the same page listed a notice twice")
    return Listing(total=total, page=page, pages=pages, items=items)


DETAIL_FIELDS = ("number", "title", "agency", "published_on", "amount")


def read_detail(html: str, expected_id: str) -> dict[str, str]:
    sel = Selector(text=html)
    blocks = sel.css("dl.notice")
    if not blocks:
        raise _no_result(sel, "detail")
    if len(blocks) != 1:
        raise UnknownStructure(f"detail: {len(blocks)} dl.notice blocks, expected 1")
    block = blocks[0]
    if block.attrib.get("data-id") != expected_id:
        raise Inconsistent(f"asked for notice {expected_id} and got {block.attrib.get('data-id')!r}")

    raw: dict[str, str] = {}
    for name in DETAIL_FIELDS:
        texts = _texts(block, f"dd.{name}")
        if len(texts) != 1 or not texts[0]:
            raise UnknownStructure(f"detail {expected_id}: field {name} missing, empty or repeated")
        raw[name] = texts[0]

    if not RE_NUMBER.match(raw["number"]):
        raise UnknownStructure(f"detail {expected_id}: number out of format ({raw['number']!r})")
    m_date = RE_DATE.match(raw["published_on"])
    if not m_date:
        raise UnknownStructure(f"detail {expected_id}: date out of format ({raw['published_on']!r})")
    y, m, d = (int(g) for g in m_date.groups())
    try:
        iso_date = date(y, m, d).isoformat()
    except ValueError as e:
        raise UnknownStructure(f"detail {expected_id}: invalid date ({raw['published_on']!r})") from e
    m_amount = RE_AMOUNT.match(raw["amount"])
    if not m_amount:
        raise UnknownStructure(f"detail {expected_id}: amount out of format ({raw['amount']!r})")
    amount = Decimal(f"{m_amount.group(1).replace(',', '')}.{m_amount.group(2)}")

    return {
        "id": expected_id,
        "number": raw["number"],
        "title": raw["title"],
        "agency": raw["agency"],
        "published_on": iso_date,
        "amount": f"{amount:.2f}",
    }


class NoticesSource:
    """The target site's Notice Board: a single group, a paginated listing and one detail per notice."""

    name = "notices"
    min_interval_ms = 0  # it is ours
    browser_kinds: frozenset[str] = frozenset()

    def seed(self, run: str, **params: str) -> list[Task]:
        return [Task(run=run, source=self.name, kind="listing", url=params["url"])]

    def read(self, task: Task, response: Response) -> ReadResult:
        if task.kind == "detail":
            item = read_detail(response.text, task.url.rstrip("/").rsplit("/", 1)[-1])
            return ReadResult(items=[item])

        listing = read_listing(response.text, task.url)
        result = ReadResult(
            announced={GROUP: listing.total},
            listed={i: GROUP for i, _ in listing.items},
            new_tasks=[Task(run=task.run, source=self.name, kind="detail", url=url) for _, url in listing.items],
        )
        if listing.page == 1:
            result.expected_groups = [GROUP]
            result.new_tasks += [
                Task(run=task.run, source=self.name, kind="listing", url=page_url(task.url, p))
                for p in range(2, listing.pages + 1)
            ]
        return result
