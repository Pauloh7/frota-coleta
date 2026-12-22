"""Official gazettes of municipal associations on the SIGPub platform (diariomunicipal.com.br).

Collects one day's articles from every entity (municipalities, city councils, consortia) of
an association, and proves completeness along two independent paths:

1. Search: the search page lists the entities. Each entity is searched for the day, and the
   search announces the total ("Mostrando 1 a 25 de 83 matérias."). The codes read across
   all of the entity's pages must add up to that total.
2. PDF edition: every listed article says which edition it appeared in. The whole edition is
   downloaded, and the identifier codes in the PDF must be exactly the codes from the search.
   An article in the PDF and not in the search (or the other way round) marks the run
   `suspect`.

Tasks: `entities` → `listing` (per entity and page) → `article` (per code) and `edition`
(one per edition number, downloaded through the first article seen from it).

The site is in Portuguese, so every string matched against it (summary, empty message,
labels, "extraordinária") stays in Portuguese on purpose.

What this reader does not cover: an edition of the day none of whose articles shows up in
the search is never downloaded, because an edition is only reached through one of its articles.
"""

from __future__ import annotations

import io
import re
from datetime import date
from urllib.parse import parse_qs, urlencode, urlsplit

from parsel import Selector

from ..fetcher import Response
from ..tasks import Task
from .base import Blocked, IncompletePage, Inconsistent, ReadResult, UnknownStructure

BASE = "https://www.diariomunicipal.com.br"
EMPTY_TEXT = "Nenhuma matéria encontrada com esses filtros. Tente ampliar o período ou usar menos palavras na busca."
RE_SUMMARY = re.compile(r"^Mostrando ([\d.]+) a ([\d.]+) de ([\d.]+) matérias?\.$")
RE_PAGINATION = re.compile(r"^Página (\d+) de (\d+)$")
RE_CODE = re.compile(r"^[0-9A-F]{8}$")
RE_ARTICLE_LINK = re.compile(r"^/(?P<assoc>[a-z0-9-]+)/materia/(?P<code>[0-9A-F]{8})$")
RE_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
# The footer of an article. The label alone is not enough: an article may cite the code of another one,
# from another edition (3 did in edition 4248, 21/12/2026).
RE_PDF_CODE = re.compile(r"Publicado por:\s*\n[^\n]*\nC[óo]digo Identificador:\s*([0-9A-F]{8})")
RE_PDF_EDITION = re.compile(r"Nº\s*(\d+)([a-z]?)\b")
# Edition labels seen in the search (20/12/2026): "4246" and "4246a extraordinária".
RE_EDITION = re.compile(r"^(\d+)(?:([a-z]) extraordinária)?$")

# Labels of the <dl> pairs on the site, in Portuguese.
LABEL_CODE = "Código identificador"
LABEL_CIRCULATION = "Circulação"
LABEL_EDITION = "Edição"
LABEL_PUBLISHED = "Publicada em"


def edition_key(label: str) -> str:
    """ "4246" → "4246"; "4246a extraordinária" → "4246a". Any other format is an error."""
    m = RE_EDITION.match(label)
    if not m:
        raise UnknownStructure(f"edition out of format ({label!r})")
    return m.group(1) + (m.group(2) or "")


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _texts(sel: Selector, css: str) -> list[str]:
    return [_clean(t) for t in sel.css(css).xpath("string()").getall()]


def _one(sel: Selector, css: str, what: str, required: bool = True) -> str | None:
    texts = _texts(sel, css)
    if len(texts) > 1:
        raise UnknownStructure(f"{what}: {len(texts)} elements, expected 1")
    if not texts or not texts[0]:
        if required:
            raise UnknownStructure(f"{what}: missing or empty")
        return None
    return texts[0]


def _br_date(text: str, what: str) -> str:
    m = RE_DATE.match(text)
    if not m:
        raise UnknownStructure(f"{what} out of format: {text!r}")
    d, month, y = (int(g) for g in m.groups())
    try:
        return date(y, month, d).isoformat()
    except ValueError as e:
        raise UnknownStructure(f"{what} invalid: {text!r}") from e


def _dl_pairs(dl: Selector) -> dict[str, str]:
    """<dt>/<dd> pairs of a <dl>, with or without a <div> around each pair."""
    labels = [_clean(t) for t in dl.xpath(".//dt").xpath("string()").getall()]
    values = [_clean(t) for t in dl.xpath(".//dd").xpath("string()").getall()]
    if len(labels) != len(values):
        raise UnknownStructure(f"<dl> with {len(labels)} <dt> and {len(values)} <dd>")
    pairs: dict[str, str] = {}
    for label, value in zip(labels, values, strict=True):
        if label in pairs:
            raise UnknownStructure(f"<dl> with the label {label!r} repeated")
        pairs[label] = value
    return pairs


def search_url(assoc: str, entity: str, day: str, page: int) -> str:
    fields = {
        "busca_avancada[entidade]": entity,
        "busca_avancada[texto]": "",
        "busca_avancada[titulo]": "",
        "busca_avancada[dataInicio]": day,
        "busca_avancada[dataFim]": day,
        "busca_avancada[ordenacao]": "antiga",
        "busca_avancada[pagina]": str(page),
    }
    return f"{BASE}/{assoc}/pesquisar?{urlencode(fields)}"


def _page_from_url(url: str) -> int:
    return int(parse_qs(urlsplit(url).query).get("busca_avancada[pagina]", ["1"])[0])


def read_entities(html: str) -> dict[str, str]:
    """id → name of the entities in the search filter (without the "all municipalities" option)."""
    sel = Selector(text=html)
    selects = sel.css("select#busca_avancada_entidade")
    if len(selects) != 1:
        raise UnknownStructure(f"search: {len(selects)} entity filters, expected 1")
    entities: dict[str, str] = {}
    for option in selects[0].css("option"):
        value = option.attrib.get("value", "")
        name = _clean(option.xpath("string()").get())
        if value == "":
            continue
        if not value.isdigit() or not name:
            raise UnknownStructure(f"search: entity out of format ({value!r}, {name!r})")
        if value in entities:
            raise Inconsistent(f"search: entity {value} repeated in the filter")
        entities[value] = name
    if not entities:
        raise UnknownStructure("search: the entity filter has no entity")
    return entities


def read_listing(html: str, url: str, assoc: str, day: str, entity_name: str) -> dict:
    """Reads one search page for one entity on one day.

    Returns {"total", "page", "pages", "articles": [card data]}.
    """
    sel = Selector(text=html)
    summary = _one(sel, "p.busca-avancada__resumo", "summary", required=False)
    asked_page = _page_from_url(url)

    if summary is None:
        # No summary: only the exact "no articles" message counts as zero, and with no list on the page.
        notices = _texts(sel, "p.busca-avancada__aviso")
        if notices == [EMPTY_TEXT] and not sel.css("ul.lista-materias, li.materia-card"):
            if asked_page != 1:
                raise Inconsistent(f"page {asked_page} has no results, after page 1 had some")
            return {"total": 0, "page": 1, "pages": 1, "articles": []}
        if not sel.css("form#form-busca") and not sel.css("main, article"):
            raise Blocked("page without the search form and without content (possible block)")
        raise UnknownStructure(f"search: no summary and no 'no articles' message ({notices!r})")

    m = RE_SUMMARY.match(summary)
    if not m:
        raise UnknownStructure(f"search: summary out of format ({summary!r})")
    first, last, total = (int(g.replace(".", "")) for g in m.groups())
    if not (1 <= first <= last <= total):
        raise Inconsistent(f"search: impossible range ({summary!r})")

    position = _one(sel, "p.paginacao__posicao", "pagination", required=False)
    if position is None:
        # Without pagination, the page must carry everything.
        if last != total or first != 1:
            raise UnknownStructure(f"search: no pagination and the range does not cover everything ({summary!r})")
        page, pages = 1, 1
    else:
        mp = RE_PAGINATION.match(position)
        if not mp:
            raise UnknownStructure(f"search: pagination out of format ({position!r})")
        page, pages = int(mp.group(1)), int(mp.group(2))
    if page != asked_page:
        raise Inconsistent(f"search: asked for page {asked_page} and got page {page}")

    lists = sel.css("ul.lista-materias")
    if len(lists) != 1:
        raise UnknownStructure(f"search: {len(lists)} article lists, expected 1")
    cards = lists[0].xpath("./li")
    expected = last - first + 1
    if len(cards) != expected:
        raise IncompletePage(f"the search says {expected} articles ({first}–{last}) and the page has {len(cards)}")

    articles: list[dict] = []
    for n, card in enumerate(cards, start=1):
        if "materia-card" not in card.attrib.get("class", "").split():
            raise UnknownStructure(f"card {n}: class {card.attrib.get('class')!r}")
        href = card.css("h2.materia-card__titulo a::attr(href)").get()
        m_link = RE_ARTICLE_LINK.match(href or "")
        title = _one(card, "h2.materia-card__titulo", f"card {n}: title")
        entity = _one(card, "span.materia-card__entidade", f"card {n}: entity")
        body = _one(card, "span.materia-card__orgao", f"card {n}: issuing body", required=False)
        dls = card.css("dl.materia-card__dados")
        if not m_link or m_link.group("assoc") != assoc or len(dls) != 1:
            raise UnknownStructure(f"card {n}: link or data out of format ({href!r})")
        data = _dl_pairs(dls[0])
        code = data.get(LABEL_CODE, "")
        if not RE_CODE.match(code) or code != m_link.group("code"):
            raise UnknownStructure(f"card {n}: code {code!r} does not match the link {href!r}")
        circulation = _br_date(data.get(LABEL_CIRCULATION, ""), f"card {n}: circulation date")
        if circulation != day:
            raise Inconsistent(f"card {n} ({code}): circulation {circulation}, the search was for {day}")
        if entity != entity_name:
            raise Inconsistent(f"card {n} ({code}): entity {entity!r}, the search was for {entity_name!r}")
        edition = data.get(LABEL_EDITION)
        if edition is not None:
            try:
                edition_key(edition)
            except UnknownStructure as e:
                raise UnknownStructure(f"card {n} ({code}): {e.reason}") from e
        articles.append(
            {
                "code": code,
                "title": title,
                "entity": entity,
                "issuing_body": body,
                "circulation_date": circulation,
                "edition": edition,
            }
        )

    codes = [a["code"] for a in articles]
    if len(set(codes)) != len(codes):
        raise Inconsistent("search: the same page listed an article twice")
    return {"total": total, "page": page, "pages": pages, "articles": articles}


def read_article(html: str, code: str, day: str, edition: str | None) -> dict:
    sel = Selector(text=html)
    docs = sel.css("article.documento")
    if len(docs) != 1:
        if not sel.css("main, form"):
            raise Blocked("page without the document and without content (possible block)")
        raise UnknownStructure(f"article {code}: {len(docs)} documents on the page, expected 1")
    doc = docs[0]
    entity = _one(doc, "h1.documento__entidade", f"article {code}: entity")
    bodies = doc.css("div#materia")
    if len(bodies) != 1:
        raise UnknownStructure(f"article {code}: {len(bodies)} bodies, expected 1")
    text = _clean(bodies[0].xpath("string()").get())
    if not text:
        raise UnknownStructure(f"article {code}: empty body")
    footers = doc.css("footer.verificacao dl.verificacao__dados")
    if len(footers) != 1:
        raise UnknownStructure(f"article {code}: verification footer missing")
    data = _dl_pairs(footers[0])
    if data.get(LABEL_CODE) != code:
        raise Inconsistent(f"article {code}: the footer says {data.get(LABEL_CODE)!r}")
    published = _br_date(data.get(LABEL_PUBLISHED, ""), f"article {code}: published on")
    if published != day:
        raise Inconsistent(f"article {code}: published on {published}, the search was for {day}")
    # The search shows "4246a extraordinária"; the article footer shows just "4246a".
    expected = edition_key(edition) if edition is not None else None
    if data.get(LABEL_EDITION) != expected:
        raise Inconsistent(
            f"article {code}: edition {data.get(LABEL_EDITION)!r} on the page and {edition!r} in the search"
        )
    return {"code": code, "entity_in_document": entity, "published_on": published, "text": text}


def read_edition(pdf: bytes, number: str) -> list[str]:
    """Identifier codes of every article in the PDF edition. `number` is the key ("4246", "4246a")."""
    if not pdf.startswith(b"%PDF"):
        raise UnknownStructure(f"edition {number}: the response is not a PDF")
    from pypdf import PdfReader  # imported here: only the workers that read PDFs need it

    reader = PdfReader(io.BytesIO(pdf))
    # From page 100 of edition 4248 (21/12/2026) on, pypdf gives a null byte along with each letter.
    pages = [(p.extract_text() or "").replace("\0", "") for p in reader.pages]
    if not pages or not pages[0]:
        raise UnknownStructure(f"edition {number}: PDF without text on the first page")
    header = pages[0].split("\n", 1)[0]
    m = RE_PDF_EDITION.search(header)
    if not m:
        raise UnknownStructure(f"edition {number}: edition number not in the header ({header!r})")
    if m.group(1) + m.group(2) != number:
        raise Inconsistent(f"asked for edition {number} and the PDF is {m.group(1) + m.group(2)}")
    codes = RE_PDF_CODE.findall("\n".join(pages))
    if not codes:
        raise UnknownStructure(f"edition {number}: no identifier code in the PDF")
    return sorted(set(codes))


class SigpubSource:
    name = "sigpub"
    # At 2 and at 0.65 requests per second the site banned us. At one every 6 s the two weekdays
    # collected (17 and 18/12/2026) still got 429s: docs/sigpub.md and examples/pace_amupe_2026-12-18.md.
    min_interval_ms = 10_000
    browser_kinds: frozenset[str] = frozenset()

    @staticmethod
    def slim(data: dict) -> dict:
        """A task's data without what the site wrote about the article: a title may name people."""
        if "card" not in data:
            return data
        return {**data, "card": {k: data["card"][k] for k in ("code", "edition")}}

    def seed(self, run: str, **params: str) -> list[Task]:
        assoc, day = params["association"], params["day"]
        date.fromisoformat(day)
        return [
            Task(
                run=run,
                source=self.name,
                kind="entities",
                url=f"{BASE}/{assoc}/pesquisar",
                data={"association": assoc, "day": day},
            )
        ]

    def read(self, task: Task, response: Response) -> ReadResult:
        d = task.data
        assoc, day = d["association"], d["day"]

        def new(kind: str, url: str, **extra) -> Task:
            return Task(
                run=task.run,
                source=self.name,
                kind=kind,
                url=url,
                data={"association": assoc, "day": day, **extra},
            )

        if task.kind == "entities":
            entities = read_entities(response.text)
            return ReadResult(
                expected_groups=list(entities),
                new_tasks=[
                    new("listing", search_url(assoc, eid, day, 1), entity_id=eid, entity=name)
                    for eid, name in entities.items()
                ],
            )

        if task.kind == "listing":
            listing = read_listing(response.text, task.url, assoc, day, d["entity"])
            eid = d["entity_id"]
            result = ReadResult(
                announced={eid: listing["total"]},
                listed={a["code"]: eid for a in listing["articles"]},
            )
            for a in listing["articles"]:
                result.new_tasks.append(new("article", f"{BASE}/{assoc}/materia/{a['code']}", entity_id=eid, card=a))
                if a["edition"]:
                    number = edition_key(a["edition"])
                    result.expected_checks.append(number)
                    result.new_tasks.append(
                        new("edition", f"{BASE}/{assoc}/download/edicao/{a['code']}", number=number, key=number)
                    )
            if listing["page"] == 1:
                result.new_tasks += [
                    new("listing", search_url(assoc, eid, day, p), entity_id=eid, entity=d["entity"])
                    for p in range(2, listing["pages"] + 1)
                ]
            return result

        if task.kind == "article":
            card = d["card"]
            page = read_article(response.text, card["code"], day, card["edition"])
            item = {
                "id": card["code"],
                "association": assoc,
                "entity_id": d["entity_id"],
                **card,
                "entity_in_document": page["entity_in_document"],
                "text": page["text"],
                "url": task.url,
            }
            item.pop("code")
            return ReadResult(items=[item])

        if task.kind == "edition":
            codes = read_edition(response.content, d["number"])
            return ReadResult(check_ids=codes, checks_read=[d["number"]])

        raise UnknownStructure(f"unknown task kind: {task.kind}")
