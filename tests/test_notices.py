"""Notice Board reader against the HTML the site itself generates, and against mutations of it.

No mutation may come out as a page read with fewer notices than it says it has.
"""

from __future__ import annotations

import re

import pytest

from fleet.sources.notices import (
    BLOCK_TEXT,
    EMPTY_TEXT,
    Blocked,
    IncompletePage,
    Inconsistent,
    UnknownStructure,
    read_detail,
    read_listing,
)
from target_site.app import BLOCK_HTML, detail_html, generate_notices, listing_html, page_html

NOTICES = generate_notices(130, seed=7)
URL = "http://target/notices?page=2"


def page2() -> str:
    return listing_html(NOTICES, 2, len(NOTICES), v2=False, truncate=False)


def data_rows(html: str) -> list[str]:
    return re.findall(r'<tr class="notice".*?</tr>', html)


def test_real_listing_read_in_full():
    listing = read_listing(page2(), URL)
    assert (listing.total, listing.page, listing.pages) == (130, 2, 7)
    assert [i for i, _ in listing.items] == [n["id"] for n in NOTICES[20:40]]
    assert listing.items[0][1] == f"http://target/notices/{NOTICES[20]['id']}"


def test_last_page_with_fewer_rows_is_valid():
    listing = read_listing(listing_html(NOTICES, 7, 130, False, False), "http://target/notices?page=7")
    assert len(listing.items) == 10


def test_with_tbody_reads_the_same():
    html = page2().replace("</th></tr>", "</th></tr><tbody>", 1).replace("</table>", "</tbody></table>")
    assert len(read_listing(html, URL).items) == 20


@pytest.mark.parametrize("which", [0, 9, 19], ids=["first", "middle", "last"])
def test_missing_row_is_an_incomplete_page(which):
    html = page2()
    html = html.replace(data_rows(html)[which], "", 1)
    with pytest.raises(IncompletePage):
        read_listing(html, URL)


def test_truncation_by_the_site_is_detected():
    html = listing_html(NOTICES, 2, 130, v2=False, truncate=True)
    with pytest.raises(IncompletePage):
        read_listing(html, URL)


def test_td_turned_into_th_on_one_row_does_not_vanish_silently():
    html = page2()
    row = data_rows(html)[5]
    html = html.replace(row, row.replace("<td", "<th").replace("</td>", "</th>"), 1)
    with pytest.raises((IncompletePage, UnknownStructure)):
        read_listing(html, URL)


def test_layout_v2_is_unknown_structure():
    html = listing_html(NOTICES, 2, 130, v2=True, truncate=False)
    with pytest.raises(UnknownStructure):
        read_listing(html, URL)


def test_missing_summary_is_unknown_structure():
    html = re.sub(r'<p class="summary">.*?</p>', "", page2())
    with pytest.raises(UnknownStructure):
        read_listing(html, URL)


def test_broken_link_on_one_row():
    html = page2()
    row = data_rows(html)[3]
    html = html.replace(row, re.sub(r'href="/notices/\d+"', 'href="/notices/x"', row), 1)
    with pytest.raises(UnknownStructure):
        read_listing(html, URL)


def test_different_totals_on_the_same_page():
    html = page2().replace("130 notices found", "131 notices found")
    with pytest.raises(Inconsistent):
        read_listing(html, URL)


def test_page_other_than_the_one_requested():
    with pytest.raises(Inconsistent):
        read_listing(page2(), "http://target/notices?page=3")


def test_empty_only_with_the_exact_message():
    empty = listing_html([], 1, 0, False, False)
    assert read_listing(empty, "http://target/notices").total == 0
    with pytest.raises(UnknownStructure):
        read_listing(page_html("Notices", '<p class="empty">No notices.</p>'), "http://target/notices")
    with pytest.raises(UnknownStructure):
        read_listing(page_html("Notices", ""), "http://target/notices")


def test_loose_empty_phrase_does_not_hide_the_results():
    html = page2().replace("</main>", f'<p class="empty">{EMPTY_TEXT}</p></main>')
    assert len(read_listing(html, URL).items) == 20


def test_empty_message_with_a_table_on_the_page_is_an_error():
    html = page_html("Notices", f'<p class="empty">{EMPTY_TEXT}</p><table><tr><td>x</td></tr></table>')
    with pytest.raises(UnknownStructure):
        read_listing(html, "http://target/notices")


def test_block_page_recognized_only_without_results():
    with pytest.raises(Blocked):
        read_listing(BLOCK_HTML, URL)
    html = page2().replace("</main>", f'<form id="challenge"><p class="challenge">{BLOCK_TEXT}</p></form></main>')
    assert len(read_listing(html, URL).items) == 20


# Detail


def detail(n=None) -> str:
    return detail_html(n or NOTICES[0])


def test_real_detail():
    n = NOTICES[0]
    item = read_detail(detail(), n["id"])
    assert item["number"] == n["number"]
    assert item["published_on"] == n["published_on"]
    assert item["amount"] == f"{float(n['amount']):.2f}"


@pytest.mark.parametrize("field", ["number", "title", "agency", "published_on", "amount"])
def test_empty_detail_field_is_an_error(field):
    html = re.sub(rf'(<dd class="{field}">).*?(</dd>)', r"\1\2", detail())
    with pytest.raises(UnknownStructure):
        read_detail(html, NOTICES[0]["id"])


@pytest.mark.parametrize("field", ["number", "title", "agency", "published_on", "amount"])
def test_missing_detail_field_is_an_error(field):
    html = re.sub(rf'<dt>[^<]*</dt><dd class="{field}">.*?</dd>', "", detail())
    with pytest.raises(UnknownStructure):
        read_detail(html, NOTICES[0]["id"])


@pytest.mark.parametrize("amount", ["$12.5", "$1234.56", "12.50", "$1,234"])
def test_detail_amount_out_of_format(amount):
    html = re.sub(r'(<dd class="amount">).*?(</dd>)', rf"\g<1>{amount}\2", detail())
    with pytest.raises(UnknownStructure):
        read_detail(html, NOTICES[0]["id"])


def test_detail_impossible_date():
    html = re.sub(r'(<dd class="published_on">).*?(</dd>)', r"\g<1>2026-02-31\2", detail())
    with pytest.raises(UnknownStructure):
        read_detail(html, NOTICES[0]["id"])


def test_detail_of_another_notice():
    with pytest.raises(Inconsistent):
        read_detail(detail(), "999999")


def test_detail_block_page_and_missing_structure():
    with pytest.raises(Blocked):
        read_detail(BLOCK_HTML, "1")
    with pytest.raises(UnknownStructure):
        read_detail(page_html("x", "<p>No such notice.</p>"), "1")
