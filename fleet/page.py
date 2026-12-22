"""The public page of results: every day of every source collected daily, bad ones included.

Built from the database alone, as static files with no script and nothing loaded from elsewhere.
What a site wrote is escaped, and of the gazette there are only counts: its articles name people.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from . import storage
from .state import GOOD_STATUSES
from .storage import Run

BRASILIA = timezone(timedelta(hours=-3))
REPO = "https://github.com/Pauloh7/scraping-fleet"
SOURCES = ("sigpub", "ncevp", "crossref")
MAX_ROWS = 60  # days in each table


@dataclass
class Day:
    """A day of a source: its good run, or the last one if none is good."""

    day: str
    status: str  # "missing" = no run
    announced: int = 0
    listed: int = 0
    read: int = 0
    check: int | None = None  # ids of the independent check; None if the source has none
    groups: int = 0
    runs: int = 0
    reason: str = ""
    stored_at: datetime | None = None

    @property
    def good(self) -> bool:
        return self.status in GOOD_STATUSES


def _day_of(run: Run) -> str:
    """The day it is about, or, for a source that only has a present, the day it ran, in Brasília."""
    return run.params.get("day") or f"{run.created_at.replace(tzinfo=UTC).astimezone(BRASILIA):%Y-%m-%d}"


def days(engine: Engine, source: str) -> list[Day]:
    """Every day from the first one collected to the last, the most recent first."""
    with Session(engine) as session:
        runs = session.scalars(select(Run).where(Run.source == source).order_by(Run.created_at, Run.id)).all()
    by_day: dict[str, list[Run]] = {}
    for run in runs:
        if source != "crossref" or "day" in run.params:  # a run of several days at once is no day
            by_day.setdefault(_day_of(run), []).append(run)
    if not by_day:
        return []
    out = []
    for d in storage.days_back(date.fromisoformat(max(by_day)), date.fromisoformat(min(by_day))):
        tried = by_day.get(d.isoformat(), [])
        if not tried:
            out.append(Day(d.isoformat(), "missing"))
            continue
        run = next((r for r in reversed(tried) if r.status in GOOD_STATUSES), tried[-1])
        v = run.verdict
        out.append(
            Day(
                day=d.isoformat(),
                status=run.status,
                announced=v["announced_total"],
                listed=v["listed"],
                read=v["detailed"],
                check=v["checks"]["ids"] if v["checks"]["expected"] else None,
                groups=v["groups"],
                runs=len(tried),
                reason=v["reason"],
                stored_at=run.stored_at,
            )
        )
    return out


EN = {
    "lang": "en",
    "docs": "docs",
    "title": "scraping-fleet results",
    "other": ("pt.html", "Português", "pt-BR"),
    "headline": "{good} of {total} daily collections proven complete",
    "none": "No collection stored yet",
    "lead": "A scraper can miss a page and say nothing. This one ends each day with a verdict, and it is only "
    "<b>ok</b> when independent counts agree. Bad days stay here, with their reason.",
    "chart": "Gazette of {day}: do the counts agree?",
    "announced": "Announced by the site",
    "listed": "Found on the listings",
    "read": "Read in full",
    "pdf": "In the official PDFs",
    "yes": "They do, and the day is <b>{status}</b>.",
    "no": "They do not, and the day is <b>{status}</b>, not ok.",
    "sigpub": "Official gazette of Pernambuco, Brazil",
    "sigpub_text": "{groups} public bodies searched for {day}. The second source is the PDF editions of the same "
    "day. Only counts are shown here, because the articles name people.",
    "ncevp": "North Carolina purchasing portal, USA",
    "ncevp_text": "The open solicitations, with their attachments, on the day of each collection. The second source "
    "is the portal's spreadsheet.",
    "crossref": "SciELO Brazil works in Crossref",
    "crossref_text": "The works indexed on each day, from a JSON API. The announced total is the API's count by "
    "type, and there is no second source.",
    "how": "How it is checked",
    "cols": ("Day", "Announced", "Read", "Second source", "Verdict", "Runs", "Why"),
    "missing": "not collected",
    "nothing": "No daily collection stored yet.",
    "older": "Only the last {n} days are shown.",
    "changes": "What changed between the last two complete collections",
    "wait": "A second complete collection is needed to compare.",
    "opened": "Opened",
    "gone": "No longer open",
    "changed": "Changed",
    "fields": "changed: ",
    "foot": "Built on {when} (Brasília). Last collection stored on {last}.",
    "code": "Code and documentation",
    "history": "Database with every verdict",
}
PT = {
    "lang": "pt-BR",
    "docs": "docs/pt-BR",
    "title": "Resultados do scraping-fleet",
    "other": ("index.html", "English", "en"),
    "headline": "{good} de {total} coletas diárias provadas completas",
    "none": "Nenhuma coleta gravada ainda",
    "lead": "Um raspador pode perder uma página e não avisar. Este termina cada dia com um veredito, que só é "
    "<b>ok</b> quando contagens independentes batem. Os dias ruins ficam aqui, com o motivo.",
    "chart": "Diário de {day}: as contagens batem?",
    "announced": "Anunciado pelo site",
    "listed": "Achado nas listagens",
    "read": "Lido por inteiro",
    "pdf": "Nos PDFs oficiais",
    "yes": "Batem, e o dia é <b>{status}</b>.",
    "no": "Não batem, e o dia é <b>{status}</b>, não ok.",
    "sigpub": "Diário oficial de Pernambuco",
    "sigpub_text": "{groups} entidades públicas pesquisadas para {day}. A segunda fonte são as edições em PDF do "
    "mesmo dia. Aqui só aparecem contagens, porque as matérias citam pessoas.",
    "ncevp": "Portal de compras da Carolina do Norte, EUA",
    "ncevp_text": "As licitações abertas, com os anexos, no dia de cada coleta. A segunda fonte é a planilha do "
    "portal.",
    "crossref": "Obras da SciELO Brasil na Crossref",
    "crossref_text": "As obras indexadas em cada dia, de uma API JSON. O total anunciado é a contagem por tipo da "
    "API, e não há segunda fonte.",
    "how": "Como é conferido",
    "cols": ("Dia", "Anunciado", "Lido", "Segunda fonte", "Veredito", "Execuções", "Motivo"),
    "missing": "não coletado",
    "nothing": "Nenhuma coleta diária gravada ainda.",
    "older": "Só aparecem os últimos {n} dias.",
    "changes": "O que mudou entre as duas últimas coletas completas",
    "wait": "Falta uma segunda coleta completa para comparar.",
    "opened": "Abriram",
    "gone": "Não estão mais abertas",
    "changed": "Mudaram",
    "fields": "mudou: ",
    "foot": "Gerada em {when} (Brasília). Última coleta gravada em {last}.",
    "code": "Código e documentação",
    "history": "Banco com todos os vereditos",
}

CSS = """
:root{color-scheme:light dark;--bg:light-dark(#fff,#0f1217);--ink:light-dark(#10131a,#e9ecf1);
--soft:light-dark(#4d5562,#a7b0bd);--line:light-dark(#d5d9e0,#2c333e);--blue:light-dark(#0b4f8a,#7db8ee);
--red:light-dark(#b30f1c,#ff8088);--field:light-dark(#0b4f8a,#0a2f52)}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif}
.band{padding:clamp(28px,4vw,56px) max(5vw,16px)}
.band>*{max-width:1160px;margin-inline:auto}
.top{background:var(--field);color:#fff}
.top a{color:#fff}
nav{display:flex;justify-content:space-between;gap:16px;margin-bottom:clamp(24px,4vw,48px)}
nav a{padding-block:8px}
.hero{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,6fr);gap:clamp(24px,5vw,72px);align-items:center}
h1,h2{font-family:Georgia,"Times New Roman",serif;line-height:1.1;margin:0 0 .5em;text-wrap:balance}
h1{font-size:clamp(32px,4.6vw,52px)}
h2{font-size:clamp(24px,2.8vw,32px)}
h3{font-size:18px;margin:28px 0 8px}
p{max-width:68ch;margin:0 0 1em}
a{color:var(--blue)}
figure{margin:0;background:var(--bg);color:var(--ink);padding:clamp(16px,2.5vw,28px)}
figcaption{font-weight:600;margin-bottom:16px}
.bar{display:grid;grid-template-columns:1fr auto;gap:2px 12px;margin-bottom:14px}
.bar b{font-variant-numeric:tabular-nums;font-size:20px;line-height:1.2}
.bar i{grid-column:1/-1;height:16px;background:var(--line)}
.bar i::before{content:"";display:block;height:100%;width:var(--w);background:var(--blue)}
.bar.off i::before{background:var(--red)}
.bar.off b{color:var(--red)}
figure p{margin:18px 0 0}
section+section{border-top:1px solid var(--line)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:9px 14px 9px 0;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--soft);font-weight:600}
td:first-child{white-space:nowrap}
td:last-child{color:var(--soft);font-size:15px}
.n{text-align:right}
.v{font-weight:600;color:var(--blue);white-space:nowrap}
.bad{color:var(--red)}
ul{padding-left:20px;margin:0}
li{margin-bottom:8px;overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600;padding-block:10px}
footer{color:var(--soft);border-top:1px solid var(--line)}
footer a{margin-right:20px}
@media(max-width:760px){.hero{grid-template-columns:minmax(0,1fr)}
thead{display:none}tr{display:grid;grid-template-columns:1fr 1fr;border-bottom:1px solid var(--line);padding-block:10px}
td{border:0;padding:2px 0}td.n{text-align:left}td::before{content:attr(data-l)": ";color:var(--soft);font-weight:400}
td:last-child{grid-column:1/-1}td:empty{display:none}}
"""


def _date(day: str, lang: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%d/%m/%Y}" if lang == "pt-BR" else f"{d.day} {d:%b %Y}"


def _local(moment: datetime, lang: str) -> str:
    moment = moment.astimezone(BRASILIA)
    return f"{_date(f'{moment:%Y-%m-%d}', lang)}, {moment:%H:%M}"


def _number(n: int, lang: str) -> str:
    return f"{n:,}".replace(",", ".") if lang == "pt-BR" else f"{n:,}"


def _chart(d: Day, t: dict[str, Any]) -> str:
    counts = [(t["announced"], d.announced), (t["listed"], d.listed), (t["read"], d.read)]
    if d.check is not None:
        counts.append((t["pdf"], d.check))
    most = max(n for _, n in counts) or 1
    bars = "".join(
        f'<div class="bar{"" if n == d.announced else " off"}"><span>{label}</span>'
        f'<b>{_number(n, t["lang"])}</b><i style="--w:{100 * n / most:.1f}%"></i></div>'
        for label, n in counts
    )
    end = t["yes" if d.good else "no"].format(status=escape(d.status))
    caption = t["chart"].format(day=_date(d.day, t["lang"]))
    return f"<figure><figcaption>{caption}</figcaption>{bars}<p>{end}</p></figure>"


def _table(rows: list[Day], t: dict[str, Any]) -> str:
    if not rows:
        return f"<p>{t['nothing']}</p>"
    lang, cols = t["lang"], t["cols"]
    numeric = (1, 2, 3, 5)
    head = "".join(f"<th{' class=n' if i in numeric else ''}>{c}</th>" for i, c in enumerate(cols))
    body = []
    for d in rows[:MAX_ROWS]:
        if d.status == "missing":
            cells = [_date(d.day, lang), "", "", "", t["missing"], "", ""]
        else:
            check = "" if d.check is None else _number(d.check, lang)
            counts = [_number(d.announced, lang), _number(d.read, lang), check]
            why = f'<span lang="en">{escape(d.reason)}</span>'
            cells = [_date(d.day, lang), *counts, escape(d.status), str(d.runs), why]
        classes = ["", "n", "n", "n", "v" if d.good else "v bad", "n", ""]
        body.append(
            "<tr>"
            + "".join(
                f'<td class="{k}" data-l="{escape(c)}">{x}</td>' if x else "<td></td>"
                for k, c, x in zip(classes, cols, cells, strict=True)
            )
            + "</tr>"
        )
    older = f"<p>{t['older'].format(n=MAX_ROWS)}</p>" if len(rows) > MAX_ROWS else ""
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>{older}"


def _solicitation(item: dict[str, Any], extra: str = "") -> str:
    title = escape(" · ".join(str(item[k]) for k in ("number", "title") if item.get(k)) or item["id"])
    url = str(item.get("url") or "")
    if urlsplit(url)[:2] == ("https", "evp.nc.gov"):
        title = f'<a href="{escape(url)}">{title}</a>'
    where = f"<br>{escape(str(item['department']))}" if item.get("department") else ""
    return f'<li lang="en">{title}{where}{extra}</li>'


def _changes(c: storage.Changes, t: dict[str, Any]) -> str:
    if c.before is None:
        return f"<h3>{t['changes']}</h3><p>{t['wait']}</p>"
    out = [f"<h3>{t['changes']}</h3>"]
    for name, items in (
        (t["opened"], [_solicitation(i) for i in c.opened]),
        (t["gone"], [_solicitation(i) for i in c.gone]),
        (t["changed"], [_solicitation(i, f"<br>{t['fields']}{escape(', '.join(f))}") for i, f in c.changed]),
    ):
        label = f"{name}: {_number(len(items), t['lang'])}"
        out.append(
            f"<details><summary>{label}</summary><ul>{''.join(items)}</ul></details>" if items else f"<p>{label}</p>"
        )
    return "".join(out)


def render(by_source: dict[str, list[Day]], changes: storage.Changes, t: dict[str, Any], now: datetime) -> str:
    lang = t["lang"]
    every = [d for rows in by_source.values() for d in rows]
    good = sum(d.good for d in every)
    headline = t["headline"].format(good=good, total=len(every)) if every else t["none"]
    # The last gazette with articles, good or bad: a weekend has nothing to compare.
    shown = next((d for d in by_source["sigpub"] if d.announced), None)
    href, name, other = t["other"]
    sections = []
    for source in SOURCES:
        rows = by_source[source]
        text = t[f"{source}_text"]
        if source == "sigpub":
            text = text.format(groups=shown.groups, day=_date(shown.day, lang)) if shown else ""
        text += f' <a href="{REPO}/blob/main/{t["docs"]}/{source}.md">{t["how"]}</a>.'
        body = _table(rows, t) + (_changes(changes, t) if source == "ncevp" else "")
        sections.append(
            f'<section class="band" id="{source}"><div><h2>{t[source]}</h2><p>{text}</p>{body}</div></section>'
        )
    last = max((d.stored_at for d in every if d.stored_at), default=None)
    foot = t["foot"].format(when=_local(now, lang), last=_local(last.replace(tzinfo=UTC), lang)) if last else ""
    return (
        f'<!DOCTYPE html>\n<html lang="{lang}"><head><meta charset="utf-8"><title>{t["title"]}</title>'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="description" content="{headline}">'
        f'<link rel="alternate" hreflang="{other}" href="{href}"><style>{CSS}</style></head><body>'
        f'<header class="band top"><nav><a href="{REPO}">scraping-fleet</a>'
        f'<a href="{href}" lang="{other}">{name}</a></nav>'
        f'<div class="hero"><div><h1>{headline}</h1><p>{t["lead"]}</p></div>{_chart(shown, t) if shown else ""}</div>'
        f"</header><main>{''.join(sections)}</main>"
        f'<footer class="band"><div><p>{foot}</p><a href="{REPO}">{t["code"]}</a>'
        f'<a href="{REPO}/tree/data">{t["history"]}</a></div></footer></body></html>\n'
    )


def build(engine: Engine, out: Path, now: datetime | None = None) -> list[Path]:
    """Writes the page in both languages."""
    now = now or datetime.now(UTC)
    by_source = {source: days(engine, source) for source in SOURCES}
    changes = storage.changes(engine, "ncevp")
    out.mkdir(parents=True, exist_ok=True)
    files = []
    for name, texts in (("index.html", EN), ("pt.html", PT)):
        files.append(out / name)
        files[-1].write_text(render(by_source, changes, texts, now), encoding="utf-8", newline="\n")
    return files
