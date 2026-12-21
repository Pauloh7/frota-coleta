"""Reader of the North Carolina portal: pages recorded on 21/12/2026, and mutations of them.

The recorded pages are the first, the second and the last of a walk of 21, cut to the grid, which
has the count. Without the other 18 they are not a whole walk, so the walks here are made of them with
the count and the pagination rewritten (`walk`). The spreadsheet is the one the portal exported in
the same session, with the descriptions removed.
"""

from __future__ import annotations

import copy
import io
import json
import re
import zipfile
from pathlib import Path

import pytest

from fleet.fetcher import Response
from fleet.sources import SOURCES
from fleet.sources.base import IncompletePage, Inconsistent, ReadError, UnknownStructure
from fleet.sources.ncevp import (
    export_ids,
    notes_control,
    page_numbers,
    read_detail,
    read_export,
    read_listing,
    read_notes,
    read_page,
    read_token,
)
from fleet.tasks import Task

DATA = Path(__file__).parent / "data" / "ncevp"
URL = "https://evp.nc.gov/solicitations/?status=0"
ROW = re.compile(r'<tr data-id="[^"]+".*?</tr>', re.DOTALL)


def load(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


EXPORT = (DATA / "export.xlsx").read_bytes()
P1, P2, P21 = (load(f"listing_p{n}.html") for n in ("01", "02", "21"))


def walk(*pages: str, total: int | None = None) -> list[str]:
    """The pages as if they were the whole listing."""
    total = sum(len(ROW.findall(p)) for p in pages) if total is None else total
    out = []
    for n, html in enumerate(pages, start=1):
        links = "".join(
            f'<li{" class=active" if i == n else ""}><a href="#" data-page="{i}">{i}</a></li>'
            for i in range(1, len(pages) + 1)
        )
        html, a = re.subn(r"209 records found", f"{total} records found", html)
        html, b = re.subn(r'(<ul class="pagination">).*?</ul>', rf"\1{links}</ul>", html, flags=re.DOTALL)
        assert (a, b) == (1, 1)
        out.append(html)
    return out


WALK = walk(P1, P2, P21)


def test_recorded_pages_are_read_as_they_are():
    for html, page, rows in ((P1, 1, 10), (P2, 2, 10), (P21, 21, 9)):
        assert page_numbers(html) == (page, 21)  # on page 21, ">" points to a page 22
        total, cards = read_page(html, URL)
        assert (total, len(cards)) == (209, rows)
    assert read_page(P1, URL)[1][0] == {
        "id": "81c7843b-76fd-f111-a2d0-001dd80db495",
        "number": "298-FY27-CREF-BID-TWASTAGEAIRHANDLER",
        "title": "Replacement of the Thomas Wolfe Auditorium Stage Air Handler",
        "department": "CITY OF ASHEVILLE",
        "status": "Open",
        "url": "https://evp.nc.gov/solicitations/details/?id=81c7843b-76fd-f111-a2d0-001dd80db495",
    }


def test_recorded_rows_are_all_in_the_recorded_export():
    rows, cards = read_export(EXPORT), read_listing(WALK, URL)
    assert len(rows) == 209 and len(cards) == 29
    found = [i for i in export_ids(rows, cards) if not i.startswith("export:")]
    assert sorted(found) == sorted(c["id"] for c in cards)


def without_row(html: str, n: int) -> str:
    return html.replace(ROW.findall(html)[n], "", 1)


def in_row(html: str, n: int, old: str, new: str) -> str:
    row = ROW.findall(html)[n]
    changed, count = re.subn(old, new, row, count=1, flags=re.DOTALL)
    assert count == 1
    return html.replace(row, changed, 1)


def on_page(n: int, change) -> list[str]:
    return [change(html) if i == n else html for i, html in enumerate(WALK, start=1)]


CELL = r'(<td[^>]*data-attribute="{}"[^>]*>).*?</td>'

MUTATIONS = {
    **{
        f"row {n} missing on page {p}": on_page(p, lambda h, n=n: without_row(h, n))
        for p in (1, 2, 3)
        for n in (0, 4, -1)
    },
    **{
        f"row {n} without {what}": on_page(2, lambda h, n=n, a=attribute: in_row(h, n, CELL.format(a), r"\1</td>"))
        for n in (0, 4, -1)
        for what, attribute in (
            ("number", "evp_solicitationnbr"),
            ("title", "evp_name"),
            ("department", "owningbusinessunit"),
            ("status", "statuscode"),
        )
    },
    "a row without its id": on_page(3, lambda h: in_row(h, -1, r'data-id="[^"]+"', "")),
    "a link to another solicitation": on_page(1, lambda h: in_row(h, 0, r"details/\?id=\w{4}", "details/?id=0000")),
    "cells as th": on_page(1, lambda h: h.replace("<td", "<th").replace("</td>", "</th>")),
    "renamed columns": on_page(1, lambda h: h.replace("evp_solicitationnbr", "evp_number")),
    "a closed solicitation": on_page(
        2, lambda h: in_row(h, 3, r'(data-attribute="statuscode"[^>]*>)Open', r"\1Closed")
    ),
    "a row repeated in place of another": on_page(
        2, lambda h: h.replace(ROW.findall(h)[0], ROW.findall(WALK[0])[-1], 1)
    ),
    "last page not walked": WALK[:-1],
    "page skipped": [WALK[0], WALK[2]],
    "same page twice": [WALK[0], WALK[0], WALK[2]],
    "no page": [],
    "count missing": on_page(1, lambda h: h.replace("29 records found", "")),
    "count still being updated": on_page(3, lambda h: h.replace("29 records found", "Updating results")),
    "count changed on the way": on_page(3, lambda h: h.replace("29 records", "30 records")),
    "announces one more": walk(P1, P2, P21, total=30),
    "announces zero, with rows": walk(P1, P2, P21, total=0),
    "grid with another class": on_page(1, lambda h: h.replace("entitylist", "resultlist")),
    "no active page": on_page(2, lambda h: h.replace(" class=active", "")),
    "zero rows and zero announced": walk(ROW.sub("", P1), total=0),
}


@pytest.mark.parametrize("pages", MUTATIONS.values(), ids=MUTATIONS.keys())
def test_no_mutation_of_the_listing_is_read(pages):
    assert pages != WALK
    with pytest.raises(ReadError):
        read_listing(pages, URL)


def test_what_changes_while_walking_is_tried_again():
    for name in ("count changed on the way", "a row repeated in place of another", "row -1 missing on page 2"):
        with pytest.raises(IncompletePage):
            read_listing(MUTATIONS[name], URL)


# The export


def workbook(change) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(EXPORT)) as z, zipfile.ZipFile(out, "w") as w:
        for name in z.namelist():
            text = z.read(name).decode("utf-8")
            w.writestr(name, change(text) if "worksheets/" in name else text)
    return out.getvalue()


def listing_task(content: bytes, pages: list[str] | None = None):
    source = SOURCES["ncevp"]
    task = source.seed("r1", status="open")[0]
    return source.read(task, Response(task.url, 200, pages=pages or WALK, content=content))


def only_listed(change=lambda rows: rows) -> bytes:
    """The export cut to the 29 solicitations of WALK, then changed."""
    numbers = {c["number"] for c in read_listing(WALK, URL)}

    def cut(xml: str) -> str:
        rows = re.findall(r'<x:row r="\d+">.*?</x:row>', xml, re.DOTALL)
        kept = [r for r in rows[1:] if re.search(r"<x:t[^>]*>([^<]*)", r).group(1).strip() in numbers]
        assert len(kept) == 29
        return xml.replace("".join(rows), rows[0] + "".join(change(kept)))

    return workbook(cut)


def test_listing_and_export_agree():
    r = listing_task(only_listed())
    assert r.announced == {"open": 29} and r.expected_groups == ["open"]
    assert set(r.check_ids) == set(r.listed) and len(r.check_ids) == len(r.listed) == 29
    assert r.expected_checks == r.checks_read == ["export"]
    assert [t.kind for t in r.new_tasks] == ["detail"] * 29


@pytest.mark.parametrize("n", [0, 14, -1])
def test_a_row_missing_from_the_export_is_noticed(n):
    r = listing_task(only_listed(lambda rows: [x for x in rows if x is not rows[n]]))
    assert len(set(r.listed) - set(r.check_ids)) == 1 and not set(r.check_ids) - set(r.listed)


def test_a_row_only_in_the_export_is_noticed():
    r = listing_task(only_listed(lambda rows: [*rows, rows[0]]))  # even if equal to another
    assert len(set(r.check_ids) - set(r.listed)) == 1 and not set(r.listed) - set(r.check_ids)


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Error</html>",
        EXPORT[:2000],
        workbook(lambda x: x.replace("Solicitation Number", "Number")),
        workbook(lambda x: re.sub(r"<x:sheetData>.*</x:sheetData>", "<x:sheetData/>", x, flags=re.DOTALL)),
        workbook(lambda x: re.sub(r'(<x:c r="G210"[^>]*>).*?</x:c>', r"\1</x:c>", x, flags=re.DOTALL)),
    ],
    ids=["html", "cut short", "another header", "empty", "last row without department"],
)
def test_no_mutation_of_the_export_is_read(content):
    with pytest.raises(UnknownStructure):
        read_export(content)


# The details

CARD = read_page(P1, URL)[1][0]
DETAIL = load("detail_81c7843b.html")
NOTES = json.loads(load("notes_81c7843b.json"))


def test_recorded_detail():
    assert read_detail(DETAIL, CARD) == {
        "id": "81c7843b-76fd-f111-a2d0-001dd80db495",
        "number": "298-FY27-CREF-BID-TWASTAGEAIRHANDLER",
        "title": "Replacement of the Thomas Wolfe Auditorium Stage Air Handler",
        "department": "CITY OF ASHEVILLE",
        "status": "Open",
        "type": "IFB",
        "opens_at": "2027-01-19T16:00:00",
        "posted_at": "2026-12-21T19:39:52Z",
        "commodity": "Building and facility maintenance and repair services",
        "conference": None,
        "instructions": "Optional On-Site Pre-Bid Mtg 10am 1/5/27, Questions Due by 4pm 1/8/27",
        "description": "Replacement of the Thomas Wolfe Auditorium Stage Air Handler",
        "url": CARD["url"],
    }


FIELDS = [
    "evp_solicitationnbr",
    "owningbusinessunit_name",
    "statuscode",
    "evp_solicitationtype",
    "evp_opendate",
    "evp_posteddate",
    "evp_commcode_name",
    "evp_mandatoryconf",
    "evp_specinstr",
    "evp_description",
]


@pytest.mark.parametrize("name", FIELDS)
def test_a_field_that_disappears_is_an_error_even_an_optional_one(name):
    assert DETAIL.count(f'id="{name}"') == 1
    with pytest.raises(UnknownStructure):
        read_detail(DETAIL.replace(f'id="{name}"', f'id="{name}2"'), CARD)


@pytest.mark.parametrize(
    "value", ["298-FY27-CREF-BID-TWASTAGEAIRHANDLER", "CITY OF ASHEVILLE", "2027-01-19T16:00:00.0000000"]
)
def test_an_empty_required_field_is_an_error(value):
    assert f'value="{value}"' in DETAIL
    with pytest.raises(ReadError):
        read_detail(DETAIL.replace(f'value="{value}"', 'value=""'), CARD)


def test_an_id_that_does_not_exist_comes_with_status_200_and_is_an_error():
    assert "Does Not Exist" in load("detail_missing.html")
    with pytest.raises(UnknownStructure):
        read_detail(load("detail_missing.html"), CARD)


def test_the_detail_of_another_solicitation_is_an_error():
    with pytest.raises(Inconsistent):
        read_detail(DETAIL, {**CARD, "number": "298-FY27-CREF-BID-ASTONFENCING"})


def test_only_the_open_ones_can_be_seeded():
    with pytest.raises(ValueError):
        SOURCES["ncevp"].seed("r1", status="closed")
    with pytest.raises(UnknownStructure):
        SOURCES["ncevp"].read(Task(run="r1", source="ncevp", kind="other", url=URL), Response(URL, 200))


# Attachments: the recorded answer of /_services/entity-notes for 81c7843b, 21/12/2026

SOLICITATION = "81c7843b-76fd-f111-a2d0-001dd80db495"


def notes_page(records, count=None, pages=1, number=1) -> str:
    """As the portal sends it: MoreRecords false on every page, PageCount says how many."""
    count = len(records) if count is None else count
    return json.dumps(
        {"MoreRecords": False, "Records": records, "ItemCount": count, "PageCount": pages, "PageNumber": number}
    )


def test_the_recorded_attachment_is_read():
    (note,) = read_notes([json.dumps(NOTES)], SOLICITATION)
    assert note == {
        "id": "c13a8241-76fd-f111-a2d0-001dd80db495",
        "subject": "Solicitation File Attachment",
        "posted_at": "2026-12-21T19:39:42Z",
        "file": "POSTED Ad 298-FY27-CREF-BID-TWA-StageAirHandler.pdf",
        "size": "93.70 KB",
        "content_type": "application/pdf",
        "url": "/_entity/annotation/c13a8241-76fd-f111-a2d0-001dd80db495/863ea987-6d3e-ed11-9daf-001dd805ec0b",
    }
    assert "removed" not in json.dumps(note)  # who posted it is not kept


def test_the_page_says_where_its_attachments_are():
    url, body = notes_control(DETAIL, SOLICITATION)
    assert url == "/_services/entity-notes/863ea987-6d3e-ed11-9daf-001dd805ec0b"
    assert body["regarding"]["Id"] == SOLICITATION and body["pageSize"] == 15 and body["page"] == 1
    with pytest.raises(Inconsistent):
        notes_control(DETAIL, "00000001-76fd-f111-a2d0-001dd80db495")
    with pytest.raises(UnknownStructure):
        notes_control(DETAIL.replace("entity-notes", "entity-other"), SOLICITATION)
    assert read_token('<input name="__RequestVerificationToken" type="hidden" value="abc" />') == "abc"
    with pytest.raises(UnknownStructure):
        read_token("<html>Sign in</html>")


def many(n: int) -> list[dict]:
    out = []
    for i in range(n):
        r = copy.deepcopy(NOTES["Records"][0])
        r["Id"] = f"{i:08x}-76fd-f111-a2d0-001dd80db495"
        out.append(r)
    return out


@pytest.mark.parametrize("lost", [0, 8, 16])  # the first, one in the middle, the last of 17
def test_an_attachment_missing_from_the_pages_is_an_error(lost):
    records = many(17)
    del records[lost]
    pages = [notes_page(records[:15], 17, 2, 1), notes_page(records[15:], 17, 2, 2)]
    with pytest.raises(IncompletePage):
        read_notes(pages, SOLICITATION)


def test_attachments_on_two_pages_are_all_read():
    records = many(17)
    pages = [notes_page(records[:15], 17, 2, 1), notes_page(records[15:], 17, 2, 2)]
    assert len(read_notes(pages, SOLICITATION)) == 17
    with pytest.raises(IncompletePage):  # the portal said two pages, and only one was asked for
        read_notes(pages[:1], SOLICITATION)
    with pytest.raises(Inconsistent):  # the same one twice
        read_notes([notes_page(records[:15], 16, 2, 1), notes_page(records[14:15], 16, 2, 2)], SOLICITATION)
    with pytest.raises(Inconsistent):  # pages that disagree on the count
        read_notes([notes_page(records[:15], 17, 2, 1), notes_page(records[15:], 18, 2, 2)], SOLICITATION)


def test_the_recorded_two_pages_are_read_in_full():
    # 18 attachments of c6e05b31, recorded on 21/12/2026: MoreRecords is false on both pages.
    recorded = json.loads(load("notes_c6e05b31.json"))
    assert [p["MoreRecords"] for p in recorded] == [False, False] and recorded[0]["PageCount"] == 2
    pages = [json.dumps(p) for p in recorded]
    notes = read_notes(pages, "c6e05b31-8bd1-f111-a05c-001dd80db495")
    assert len(notes) == 18 == len({n["id"] for n in notes})
    with pytest.raises(IncompletePage):  # what the first version read: page 1 only
        read_notes(pages[:1], "c6e05b31-8bd1-f111-a05c-001dd80db495")


def test_no_attachments_is_an_answer_only_with_the_count():
    assert read_notes([notes_page([])], SOLICITATION) == []
    with pytest.raises(IncompletePage):
        read_notes([notes_page([], count=1)], SOLICITATION)
    with pytest.raises(UnknownStructure):
        read_notes([], SOLICITATION)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.pop("Attributes"),
        lambda r: r["Attributes"].clear(),
        lambda r: r.update(Id=""),
        lambda r: r.update(CreatedOnDisplay=""),
        lambda r: r.update(HasAttachment="True"),  # a string, not the bool the portal sends
        lambda r: r.update(AttachmentFileName=""),
        lambda r: r.update(AttachmentSizeDisplay=None),
        lambda r: r.update(AttachmentUrl="/somewhere/else"),
        lambda r: r.update(HasAttachment=False, Subject="", UnformattedText=""),
    ],
)
def test_an_attachment_missing_a_field_is_an_error(change):
    records = many(3)
    change(records[1])
    with pytest.raises(UnknownStructure):
        read_notes([notes_page(records)], SOLICITATION)


def test_an_attachment_of_another_solicitation_is_inconsistent():
    records = many(2)
    records[1]["Attributes"][0]["Value"]["Id"] = "00000001-76fd-f111-a2d0-001dd80db495"
    with pytest.raises(Inconsistent):
        read_notes([notes_page(records)], SOLICITATION)


@pytest.mark.parametrize(
    "text",
    ["<html>error</html>", '{"Records": []}', '{"Records": {}, "ItemCount": 0, "MoreRecords": false, "PageNumber": 1}'],
)
def test_an_answer_that_is_not_the_list_is_an_error(text):
    with pytest.raises(UnknownStructure):
        read_notes([text], SOLICITATION)


def test_a_note_without_a_file_keeps_its_text():
    record = {**many(1)[0], "HasAttachment": False, "UnformattedText": "Addendum 1: the due date moved to 15/01/2027."}
    (note,) = read_notes([notes_page([record])], SOLICITATION)
    assert note["text"].startswith("Addendum 1") and "file" not in note
