"""The public page of results, built from stored verdicts."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html.parser import HTMLParser

import pytest

from fleet import cli, page, storage

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)


def store(engine, source: str, run: str, created: str, status: str = "ok", total: int = 5, items=(), **options) -> None:
    params = {"day": options["day"]} if "day" in options else options.get("params", {})
    check = options.get("check", total)
    verdict = {
        "run": run, "status": status, "reason": options.get("reason", "because"), "source": source,
        "params": params, "created_at": created, "groups": 193, "announced_total": total, "listed": total,
        "detailed": len(items) or total, "checks": {"expected": int(check is not None), "read": 1, "ids": check or 0},
    }  # fmt: skip
    kept = list(items) or [{"id": str(n)} for n in range(total)]
    storage.store_run(engine, verdict, kept, keep_items=bool(items))


def solicitation(n: int, **changed) -> dict:
    url = f"https://evp.nc.gov/solicitations/details/?id={n}&x=1"
    return {"id": str(n), "number": f"NC-{n}", "title": f"Roof {n}", "department": "DOT", "url": url, **changed}


class Checker(HTMLParser):
    """Every tag closed in order, and what the page links to and loads."""

    def __init__(self, html: str):
        super().__init__()
        self.open: list[str] = []
        self.tags: list[str] = []
        self.links: list[str] = []
        self.loads: list[str] = []
        self.feed(html)
        self.close()
        assert self.open == []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag not in ("meta", "link", "br", "img"):
            self.open.append(tag)
        attributes = dict(attrs)
        assert not [a for a in attributes if a.startswith("on")]
        if tag == "a":
            self.links.append(attributes["href"])
        elif "src" in attributes or (tag == "link" and attributes.get("rel") != "alternate"):
            self.loads.append(str(attributes))

    def handle_endtag(self, tag):
        assert self.open.pop() == tag


def built(engine, tmp_path) -> tuple[str, str]:
    english, portuguese = (p.read_text(encoding="utf-8") for p in page.build(engine, tmp_path / "site", NOW))
    for html in (english, portuguese):
        checked = Checker(html)
        assert "script" not in checked.tags and checked.loads == []
    return english, portuguese


def row(html: str, day: str) -> list[str]:
    [found] = [r for r in re.findall(r"<tr>(.*?)</tr>", html) if f">{day}</td>" in r]
    return [re.sub("<[^>]+>", "", c) for c in re.findall(r"<td.*?</td>", found)]


def test_every_day_is_there_the_bad_and_the_missing_included(engine, tmp_path):
    store(engine, "sigpub", "a", "2026-12-18T10:00:00+00:00", "incomplete", 1606, day="2026-12-17", reason="2 dead")
    store(engine, "sigpub", "b", "2026-12-19T10:00:00+00:00", "ok", 1606, day="2026-12-17", reason="equal")
    store(
        engine,
        "sigpub",
        "c",
        "2026-12-20T10:00:00+00:00",
        "suspect",
        446,
        day="2026-12-19",
        check=299,
        reason="lacks 150",
    )
    english, portuguese = built(engine, tmp_path)
    assert row(english, "17 Dec 2026") == ["17 Dec 2026", "1,606", "1,606", "1,606", "ok", "2", "equal"]
    assert row(english, "18 Dec 2026") == ["18 Dec 2026", "", "", "", "not collected", "", ""]
    assert row(english, "19 Dec 2026") == ["19 Dec 2026", "446", "446", "299", "suspect", "1", "lacks 150"]
    assert row(portuguese, "17/12/2026") == ["17/12/2026", "1.606", "1.606", "1.606", "ok", "2", "equal"]
    assert row(portuguese, "18/12/2026")[4] == "não coletado"
    assert "<h1>1 of 3 daily collections proven complete</h1>" in english
    assert "<h1>1 de 3 coletas diárias provadas completas</h1>" in portuguese


@pytest.mark.parametrize(
    ("status", "check", "off", "says"), [("ok", 446, 0, "They do,"), ("suspect", 299, 1, "They do not,")]
)
def test_the_chart_is_of_the_last_gazette_with_articles_and_marks_what_differs(
    engine, tmp_path, status, check, off, says
):
    store(engine, "sigpub", "a", "2026-12-21T10:00:00+00:00", status, 446, day="2026-12-18", check=check)
    store(engine, "sigpub", "b", "2026-12-22T10:00:00+00:00", "confirmed_empty", 0, day="2026-12-19", check=None)
    english, _ = built(engine, tmp_path)
    figure = english[english.index("<figure>") : english.index("</figure>")]
    assert "Gazette of 18 Dec 2026" in figure and says in figure
    assert (figure.count('"bar"'), figure.count('"bar off"')) == (4 - off, off)
    assert f"--w:{100 * check / 446:.1f}%" in figure


def test_a_collection_of_the_present_is_of_the_day_it_ran_in_brasilia(engine, tmp_path):
    store(engine, "ncevp", "a", "2026-12-23T01:30:00+00:00", total=211, params={"status": "open"})
    english, _ = built(engine, tmp_path)
    assert row(english, "22 Dec 2026")[1] == "211"
    assert "A second complete collection is needed" in english


def test_what_changed_is_escaped_and_only_links_to_the_portal(engine, tmp_path):
    before = [solicitation(1), solicitation(2), solicitation(3)]
    after = [
        solicitation(2, title="<script>alert(1)</script> & co"),
        solicitation(3),
        solicitation(4, url="javascript:alert(1)", department='"><img src=x onerror=alert(1)>'),
        solicitation(5, url="https://evp.nc.gov.example.com/x"),
        solicitation(6, url='https://evp.nc.gov/"onmouseover="x'),
    ]
    store(engine, "ncevp", "a", "2026-12-21T12:00:00+00:00", total=3, items=before)
    store(engine, "ncevp", "b", "2026-12-22T12:00:00+00:00", total=5, items=after)
    for html, names in zip(
        built(engine, tmp_path),
        (("Opened", "No longer open", "Changed"), ("Abriram", "Não estão mais", "Mudaram")),
        strict=True,
    ):
        assert [n in html for n in names] == [True] * 3
        assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; co" in html and "<img" not in html
        links = [x for x in Checker(html).links if "evp.nc.gov" in x or "javascript" in x]
        assert sorted(links) == ['https://evp.nc.gov/"onmouseover="x', solicitation(1)["url"], solicitation(2)["url"]]
    assert "Opened: 3" in built(engine, tmp_path)[0]


def test_a_day_proven_once_stays_proven(engine, tmp_path):
    store(engine, "sigpub", "a", "2026-12-21T10:00:00+00:00", "ok", 7, day="2026-12-20")
    store(engine, "sigpub", "b", "2026-12-22T10:00:00+00:00", "incomplete", 9, day="2026-12-20")
    assert row(built(engine, tmp_path)[0], "20 Dec 2026")[1:6] == ["7", "7", "7", "ok", "2"]


def test_a_reason_is_escaped(engine, tmp_path):
    store(
        engine, "sigpub", "a", "2026-12-21T10:00:00+00:00", "suspect", 3, day="2026-12-20", reason="<b onclick=x>1</b>"
    )
    assert "&lt;b onclick=x&gt;" in built(engine, tmp_path)[0]


def test_an_empty_database_says_so(engine, tmp_path):
    english, portuguese = built(engine, tmp_path)
    assert "<h1>No collection stored yet</h1>" in english and "<figure>" not in english
    assert "<h1>Nenhuma coleta gravada ainda</h1>" in portuguese


def test_only_the_last_days_are_shown_and_it_says_so(engine, tmp_path):
    store(engine, "sigpub", "a", "2026-10-01T10:00:00+00:00", day="2026-09-01")
    store(engine, "sigpub", "b", "2026-12-21T10:00:00+00:00", day="2026-12-20")
    english, _ = built(engine, tmp_path)
    assert english.count("<tr>") == page.MAX_ROWS + 1 and "Only the last 60 days are shown." in english
    assert "2 of 111 daily" in english  # but all are counted


def test_both_languages_have_the_same_texts():
    assert page.EN.keys() == page.PT.keys()
    for key, text in page.EN.items():
        if isinstance(text, str):
            assert sorted(re.findall(r"{\w+}", text)) == sorted(re.findall(r"{\w+}", page.PT[key])), key
    assert len(page.EN["cols"]) == len(page.PT["cols"])


def test_the_command(tmp_path, monkeypatch, capsys, engine):
    store(engine, "sigpub", "a", "2026-12-21T10:00:00+00:00", day="2026-12-20")
    monkeypatch.setattr(cli, "_engine", lambda _config: engine)
    assert cli.main(["page", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "index.html").exists() and "pt.html" in capsys.readouterr().out
