"""SIGPub reader against real pages of the AMUPE gazette, downloaded on 20/12/2026, and mutations of them.

Files in tests/data/sigpub/ (the pages are in Portuguese, as served):
- search_amupe.html                       search page (filter with the entities)
- search_44432_2026-12-17.html            search for Arcoverde on 17/12/2026
- search_paginated_p1.html, _last.html    Garanhuns on 17/12/2026: 27 articles, 2 pages
- search_44432_2026-12-19_empty.html      search with no result
- article_CDC8B7FF.html                   one article
- edition_4246_p1-4.pdf                   the first 4 pages of edition 4246 (17/12/2026)
- search_1280884_2026-12-17_p2.html       page with an article from the extraordinary edition 4246a
- article_107A818E.html                   article from the extraordinary edition
- edition_4246a_extraordinary.pdf         the whole extraordinary edition (12 pages)
- edition_4248_5_pages.pdf                pages 1, 39, 66, 81 and 251 of edition 4248 (21/12/2026): three cite
                                          the code of another edition, and the last comes with null bytes
- paginated.json                          what is known about the pages above (entity, total)
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from pypdf import PdfReader

from fleet.sources.base import IncompletePage, Inconsistent, UnknownStructure
from fleet.sources.sigpub import (
    EMPTY_TEXT,
    edition_key,
    read_article,
    read_edition,
    read_entities,
    read_listing,
    search_url,
)

DATA = Path(__file__).parent / "data" / "sigpub"
META = json.loads((DATA / "paginated.json").read_text(encoding="utf-8"))


def load(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


def search_arcoverde(html: str | None = None, page: int = 1):
    return read_listing(
        html if html is not None else load("search_44432_2026-12-17.html"),
        search_url("amupe", "44432", "2026-12-17", page),
        "amupe",
        "2026-12-17",
        "Município de Arcoverde",
    )


def search_paginated(name: str, page: int, html: str | None = None):
    return read_listing(
        html if html is not None else load(name),
        search_url("amupe", META["entity_id"], META["day"], page),
        "amupe",
        META["day"],
        META["entity"],
    )


def cards(html: str) -> list[str]:
    return re.findall(r'<li class="materia-card">.*?</li>', html, flags=re.DOTALL)


# Entities


def test_amupe_entities():
    entities = read_entities(load("search_amupe.html"))
    assert len(entities) == 193
    assert entities["44432"] == "Município de Arcoverde"
    assert "" not in entities


def test_missing_entity_filter_is_an_error():
    html = re.sub(r'<select id="busca_avancada_entidade".*?</select>', "", load("search_amupe.html"), flags=re.DOTALL)
    with pytest.raises(UnknownStructure):
        read_entities(html)


# Listing


def test_search_of_one_day():
    listing = search_arcoverde()
    assert listing["total"] == len(listing["articles"]) == META["arcoverde_total"]
    codes = [a["code"] for a in listing["articles"]]
    assert "CDC8B7FF" in codes and "22B65B37" in codes
    assert all(a["circulation_date"] == "2026-12-17" and a["edition"] == "4246" for a in listing["articles"])


def test_paginated_search_first_and_last_page():
    p1 = search_paginated("search_paginated_p1.html", 1)
    last = search_paginated("search_paginated_last.html", META["pages"])
    assert (p1["total"], p1["pages"], len(p1["articles"])) == (META["total"], META["pages"], 25)
    assert last["page"] == META["pages"]
    assert len(last["articles"]) == META["total"] - 25 * (META["pages"] - 1)


def test_page_other_than_the_one_requested():
    with pytest.raises(Inconsistent):
        search_paginated("search_paginated_p1.html", 2)


@pytest.mark.parametrize("which", [0, 12, -1], ids=["first", "middle", "last"])
def test_missing_card_is_an_incomplete_page(which):
    html = load("search_paginated_p1.html")
    html = html.replace(cards(html)[which], "", 1)
    with pytest.raises(IncompletePage):
        search_paginated("", 1, html)


def test_card_with_another_class_does_not_vanish():
    html = load("search_paginated_p1.html")
    c = cards(html)[3]
    html = html.replace(c, c.replace('class="materia-card"', 'class="materia-card-v2"'), 1)
    with pytest.raises(UnknownStructure):
        search_paginated("", 1, html)


def test_card_without_code():
    html = load("search_44432_2026-12-17.html")
    c = cards(html)[0]
    html = html.replace(c, re.sub(r"<code>[0-9A-F]{8}</code>", "<code></code>", c), 1)
    with pytest.raises(UnknownStructure):
        search_arcoverde(html)


def test_card_from_another_day():
    html = load("search_44432_2026-12-17.html")
    c = cards(html)[0]
    html = html.replace(c, c.replace("17/12/2026", "16/12/2026"), 1)
    with pytest.raises(Inconsistent):
        search_arcoverde(html)


def test_card_from_another_entity():
    html = load("search_44432_2026-12-17.html")
    c = cards(html)[0]
    html = html.replace(c, c.replace("Município de Arcoverde", "Município de Garanhuns"), 1)
    with pytest.raises(Inconsistent):
        search_arcoverde(html)


def test_missing_summary_is_an_error():
    html = re.sub(
        r'<p class="busca-avancada__resumo">.*?</p>', "", load("search_44432_2026-12-17.html"), flags=re.DOTALL
    )
    with pytest.raises(UnknownStructure):
        search_arcoverde(html)


def test_empty_only_with_the_exact_message():
    empty = read_listing(
        load("search_44432_2026-12-19_empty.html"),
        search_url("amupe", "44432", "2026-12-19", 1),
        "amupe",
        "2026-12-19",
        "Município de Arcoverde",
    )
    assert empty["total"] == 0
    other = load("search_44432_2026-12-19_empty.html").replace(
        "Nenhuma matéria encontrada", "Nenhuma matéria localizada"
    )
    with pytest.raises(UnknownStructure):
        read_listing(other, search_url("amupe", "44432", "2026-12-19", 1), "amupe", "2026-12-19", "x")


def test_loose_empty_phrase_does_not_hide_results():
    html = load("search_44432_2026-12-17.html").replace(
        "</form>", f'</form><p class="busca-avancada__aviso">{EMPTY_TEXT}</p>', 1
    )
    assert search_arcoverde(html)["total"] == META["arcoverde_total"]


# Article


def test_real_article():
    a = read_article(load("article_CDC8B7FF.html"), "CDC8B7FF", "2026-12-17", "4246")
    assert a["entity_in_document"] == "MUNICÍPIO DE ARCOVERDE"
    assert "AVISO DE DISPENSA ELETRÔNICA Nº 078/2026" in a["text"]


@pytest.mark.parametrize(
    "code,day,edition",
    [("AAAAAAAA", "2026-12-17", "4246"), ("CDC8B7FF", "2026-12-16", "4246"), ("CDC8B7FF", "2026-12-17", "4245")],
    ids=["other_code", "other_day", "other_edition"],
)
def test_article_that_does_not_match(code, day, edition):
    with pytest.raises(Inconsistent):
        read_article(load("article_CDC8B7FF.html"), code, day, edition)


def test_article_with_empty_body():
    html = re.sub(
        r'(<div id="materia"[^>]*>).*?(</div>\s*<footer)',
        r"\1</div>\n<footer",
        load("article_CDC8B7FF.html"),
        flags=re.DOTALL,
    )
    with pytest.raises(UnknownStructure):
        read_article(html, "CDC8B7FF", "2026-12-17", "4246")


def test_article_without_footer():
    html = re.sub(r'<footer class="verificacao">.*?</footer>', "", load("article_CDC8B7FF.html"), flags=re.DOTALL)
    with pytest.raises(UnknownStructure):
        read_article(html, "CDC8B7FF", "2026-12-17", "4246")


# PDF edition


def test_real_pdf_edition():
    codes = read_edition((DATA / "edition_4246_p1-4.pdf").read_bytes(), "4246")
    assert codes == [
        "075F810D", "1A8B75B9", "2B37F94F", "2C239EFE", "501CBE5E", "834D3E4E", "9E01F7F3", "BD95D7FF", "F298F6E3",
    ]  # fmt: skip


def test_null_bytes_and_cited_codes_in_a_real_edition():
    pdf = (DATA / "edition_4248_5_pages.pdf").read_bytes()
    text = [p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages]
    assert ["\0" in t for t in text] == [False, False, False, False, True]
    codes = read_edition(pdf, "4248")
    assert codes == [
        "1586BBA4",
        "1DE915CE",
        "216C62CA",
        "4574E066",
        "6211F160",
        "98B07B52",
        "AAB99FCE",
        "C032F146",
        "C4443DF5",
        "CBCB543E",
        "ED31485D",
    ]
    for cited in ("C15619C0", "F6696290", "7651B222"):
        assert cited in "".join(text) and cited not in codes


def test_edition_with_another_number():
    with pytest.raises(Inconsistent):
        read_edition((DATA / "edition_4246_p1-4.pdf").read_bytes(), "4245")


def test_edition_that_is_not_a_pdf():
    with pytest.raises(UnknownStructure):
        read_edition(b"<html>error</html>", "4246")


# Extraordinary edition (17/12/2026: 4246a, with 5 articles)


def test_card_from_an_extraordinary_edition():
    name = read_entities(load("search_amupe.html"))["1280884"]
    listing = read_listing(
        load("search_1280884_2026-12-17_p2.html"),
        search_url("amupe", "1280884", "2026-12-17", 2),
        "amupe",
        "2026-12-17",
        name,
    )
    extra = [a for a in listing["articles"] if a["code"] == "107A818E"]
    assert extra and extra[0]["edition"] == "4246a extraordinária"
    assert edition_key(extra[0]["edition"]) == "4246a"


@pytest.mark.parametrize("label", ["4246 extraordinária", "4246b extra", "4246A extraordinária", "edição 4246"])
def test_unknown_edition_label_is_an_error(label):
    with pytest.raises(UnknownStructure):
        edition_key(label)


def test_article_from_an_extraordinary_edition():
    a = read_article(load("article_107A818E.html"), "107A818E", "2026-12-17", "4246a extraordinária")
    assert a["text"]
    with pytest.raises(Inconsistent):
        read_article(load("article_107A818E.html"), "107A818E", "2026-12-17", "4246")


def test_extraordinary_edition_pdf():
    pdf = (DATA / "edition_4246a_extraordinary.pdf").read_bytes()
    assert read_edition(pdf, "4246a") == ["107A818E", "18716C74", "7234D2A9", "DF583DD6", "FA3DA554"]
    with pytest.raises(Inconsistent):
        read_edition(pdf, "4246")  # the extraordinary PDF does not pass as the regular edition
