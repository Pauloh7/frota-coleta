"""The whole SIGPub chain (entities → listings → articles and editions → verdict), offline.

The fleet runs for real; only the network is replaced, by `Gazette`, which answers each URL
of 17/12/2026 with what was recorded from the AMUPE gazette on 20/12/2026:
- the search page with its 193 entities, the 3 articles of Arcoverde and the 27 of Garanhuns
  (2 pages) are the recorded ones, unchanged;
- every other entity gets the recorded "no articles" page.

Two things are derived, because not every article was recorded: each article page is the
recorded CDC8B7FF with its code replaced, and the edition is a small PDF written here with
the codes of the day. The parsing of real PDFs is covered in test_sigpub.py.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from urllib.parse import parse_qs, urlsplit

import pytest

from fleet import state
from fleet.config import Config
from fleet.fetcher import Response
from fleet.queue import Queue
from fleet.sources import SOURCES
from fleet.sources.base import UnknownStructure
from fleet.sources.sigpub import search_url
from fleet.tasks import Task
from fleet.worker import run

from .test_sigpub import META, cards, load

DAY = "2026-12-17"
ARCOVERDE, GARANHUNS = "44432", META["entity_id"]
CONFIG = Config(domain_interval_ms=1, backoff_base_s=0.01, backoff_max_s=0.05, max_attempts=3, concurrency=4)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(SOURCES["sigpub"], "min_interval_ms", 0)


RECORDED = {
    (ARCOVERDE, 1): "search_44432_2026-12-17.html",
    (GARANHUNS, 1): "search_paginated_p1.html",
    (GARANHUNS, 2): "search_paginated_last.html",
}


def listed_codes() -> list[str]:
    links = (re.findall(r"/amupe/materia/([0-9A-F]{8})", "".join(cards(load(f)))) for f in RECORDED.values())
    return sorted({code for page in links for code in page})


def edition_pdf(number: str, codes: list[str]) -> bytes:
    """A one-page PDF with the edition header and the footer of each article."""
    lines = [
        f"ANO XVII | Nº {number}",
        *(x for c in codes for x in ("Publicado por:", "Someone", f"Código Identificador:{c}")),
    ]
    text = b"BT /F1 8 Tf 12 TL 40 800 Td " + b" ".join(b"(" + ln.encode("cp1252") + b") Tj T*" for ln in lines) + b" ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, body)
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref


class Gazette:
    """Fetcher that answers from the recorded pages. `changed` replaces the answer of a listing page."""

    def __init__(self, changed: dict[tuple[str, int], str | int] | None = None, pdf_codes: list[str] | None = None):
        self.pages = {k: load(name) for k, name in RECORDED.items()} | (changed or {})
        self.search = load("search_amupe.html")
        self.empty = load("search_44432_2026-12-19_empty.html")
        self.article = load("article_CDC8B7FF.html")
        self.pdf = edition_pdf("4246", listed_codes() if pdf_codes is None else pdf_codes)
        self.requests: Counter[str] = Counter()

    async def fetch(self, url: str) -> Response:
        path, query = urlsplit(url).path, parse_qs(urlsplit(url).query)
        kind, _, code = path.removeprefix("/amupe/").rpartition("/")
        if path == "/amupe/pesquisar" and not query:
            self.requests["entities"] += 1
            return Response(url, 200, self.search)
        if path == "/amupe/pesquisar":
            self.requests["listing"] += 1
            assert query["busca_avancada[dataInicio]"] == query["busca_avancada[dataFim]"] == [DAY]
            key = (query["busca_avancada[entidade]"][0], int(query["busca_avancada[pagina]"][0]))
            page = self.pages.get(key, self.empty)
            return Response(url, page) if isinstance(page, int) else Response(url, 200, page)
        self.requests[kind] += 1
        if kind == "materia":
            return Response(url, 200, self.article.replace("CDC8B7FF", code))
        if kind == "download/edicao":
            return Response(url, 200, content=self.pdf)
        return Response(url, 404)


async def collect(redis, gazette: Gazette) -> dict:
    queue = Queue(redis)
    await queue.setup()
    run_id = await state.create_run(redis, queue, SOURCES["sigpub"], association="amupe", day=DAY)
    workers = (run(redis, gazette, CONFIG, until_empty=True, name=f"w{i}") for i in range(2))
    await asyncio.wait_for(asyncio.gather(*workers), timeout=60)
    v = await state.verdict(redis, queue, run_id)
    v["items"] = await state.items(redis, run_id)
    return v


async def test_the_whole_day_ends_ok(redis):
    gazette = Gazette()
    v = await collect(redis, gazette)
    assert v["status"] == "ok", v
    assert v["groups"] == 193
    assert v["announced_total"] == v["listed"] == v["detailed"] == META["total"] + META["arcoverde_total"] == 30
    assert v["checks"] == {"expected": 1, "read": 1, "ids": 30}
    # One request per page: 193 entities plus Garanhuns' second page, and the edition only once,
    # although 30 articles point to it.
    assert gazette.requests == {"entities": 1, "listing": 194, "materia": 30, "download/edicao": 1}
    assert [i["id"] for i in v["items"]] == listed_codes()
    assert Counter(i["entity"] for i in v["items"]) == {META["entity"]: 27, "Município de Arcoverde": 3}
    one = next(i for i in v["items"] if i["id"] == "CDC8B7FF")
    assert one["entity_id"] == ARCOVERDE and one["edition"] == "4246" and one["circulation_date"] == DAY
    assert one["url"].endswith("/amupe/materia/CDC8B7FF") and one["title"] and one["text"]


async def test_article_only_in_the_pdf_is_suspect(redis):
    v = await collect(redis, Gazette(pdf_codes=[*listed_codes(), "0BADC0DE"]))
    assert v["status"] == "suspect", v
    assert v["in_check_not_in_listing"] == ["0BADC0DE"] and v["in_listing_not_in_check"] == []


async def test_article_missing_from_the_pdf_is_suspect(redis):
    codes = listed_codes()
    v = await collect(redis, Gazette(pdf_codes=codes[:-1]))
    assert v["status"] == "suspect", v
    assert v["in_listing_not_in_check"] == codes[-1:] and v["in_check_not_in_listing"] == []


def empty_with_other_words() -> str:
    html, n = re.subn(r"Nenhuma\s+matéria\s+encontrada", "Nada por aqui", load("search_44432_2026-12-19_empty.html"))
    assert n == 1
    return html


def without_last_card() -> str:
    html = load("search_paginated_last.html")
    return html.replace(cards(html)[-1], "", 1)


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({(GARANHUNS, 2): without_last_card()}, "IncompletePage (after 3 attempts)"),
        ({(GARANHUNS, 2): 404}, "Status404"),
        ({(ARCOVERDE, 1): 503}, "Server5xx (after 3 attempts)"),
        ({(ARCOVERDE, 1): empty_with_other_words()}, "UnknownStructure"),
    ],
    ids=["card missing", "second page 404", "entity down", "empty with other words"],
)
async def test_one_bad_listing_never_ends_ok(redis, changed, reason):
    v = await collect(redis, Gazette(changed))
    assert v["dead_by_reason"] == {reason: 1}, v
    assert v["status"] in ("incomplete", "suspect"), v


# SigpubSource.read, one task at a time


def read(kind: str, response: Response, url: str = "", **data):
    task = Task(run="r1", source="sigpub", kind=kind, url=url, data={"association": "amupe", "day": DAY, **data})
    return SOURCES["sigpub"].read(task, response)


def test_first_page_publishes_the_others_and_the_last_does_not():
    for page, name, pages, articles in [(1, RECORDED[GARANHUNS, 1], [2], 25), (2, RECORDED[GARANHUNS, 2], [], 2)]:
        url = search_url("amupe", GARANHUNS, DAY, page)
        r = read("listing", Response(url, 200, load(name)), url, entity_id=GARANHUNS, entity=META["entity"])
        published = Counter(t.kind for t in r.new_tasks)
        assert (published["article"], published["listing"]) == (articles, len(pages))
        assert [t.url for t in r.new_tasks if t.kind == "listing"] == [
            search_url("amupe", GARANHUNS, DAY, p) for p in pages
        ]
        assert r.announced == {GARANHUNS: 27} and len(r.listed) == articles
        assert {t.key() for t in r.new_tasks if t.kind == "edition"} == {"sigpub:edition:4246"}


def test_empty_entity_announces_zero_and_publishes_nothing():
    url = search_url("amupe", ARCOVERDE, DAY, 1)
    page = Response(url, 200, load("search_44432_2026-12-19_empty.html"))
    r = read("listing", page, url, entity_id=ARCOVERDE, entity="Município de Arcoverde")
    assert r.announced == {ARCOVERDE: 0} and not r.listed and not r.new_tasks


def test_unknown_kind_is_an_error():
    with pytest.raises(UnknownStructure):
        read("other", Response("", 200))
