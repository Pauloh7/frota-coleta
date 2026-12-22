"""Traces of a run on the target site, kept in memory."""

from __future__ import annotations

from collections import Counter

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from fleet import tracing
from target_site.app import Faults

from .conftest import target_site
from .test_end_to_end import collect


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    assert tracing.setup(exporter)
    yield exporter
    tracing.shutdown()


def tasks_of(finished):
    return [s for s in finished if s.name.startswith("notices ")]


async def test_every_task_has_its_trace_with_each_step(redis, spans):
    with target_site(45, Faults(p_5xx=0.15)) as (base, app):
        v = await collect(redis, base, workers=2)
    assert v["status"] == "ok", v
    finished = spans.get_finished_spans()
    tasks = tasks_of(finished)
    outcomes = Counter(s.attributes["fleet.outcome"] for s in tasks)
    assert outcomes["done"] == 3 + 45  # 3 listing pages of 20, and the details
    assert outcomes["retried"] == app.state.counts["503"] > 0  # the faults happened, one span each

    by_id = {s.context.span_id: s for s in finished}
    for task in tasks:
        children = [s.name for s in finished if s.parent and s.parent.span_id == task.context.span_id]
        if task.attributes["fleet.outcome"] == "done":
            assert children == ["wait for the turn", "GET", "read", "record"], children
        else:
            assert children == ["wait for the turn", "GET"]
            assert task.attributes["fleet.failure"] == "Server5xx"
            assert [e.name for e in task.events] == ["retried"]
        assert task.attributes["fleet.run"] == v["run"] and task.attributes["fleet.lane"] == "http"
        assert task.parent is None  # each task its own trace
        get = next(s for s in finished if s.parent and s.parent.span_id == task.context.span_id and s.name == "GET")
        assert get.attributes["url.full"] == task.attributes["url.full"]

    # Each detail is linked to the record step of the listing that published it.
    for detail in (t for t in tasks if t.attributes["fleet.kind"] == "detail"):
        (link,) = detail.links
        record = by_id[link.context.span_id]
        listing = by_id[record.parent.span_id]
        assert record.name == "record" and listing.attributes["fleet.kind"] == "listing"


async def test_a_dead_task_is_an_error_with_its_reason(redis, spans):
    with target_site(45, Faults(layout_v2_from=2)) as (base, _):
        v = await collect(redis, base, workers=1)
    assert v["status"] == "incomplete", v
    dead = [s for s in tasks_of(spans.get_finished_spans()) if s.attributes["fleet.outcome"] == "dead"]
    assert len(dead) == v["dead_tasks"] == 2
    for span in dead:
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes["fleet.failure"] == "UnknownStructure"
        assert "UnknownStructure" in span.status.description


async def test_without_an_endpoint_nothing_is_set_up(monkeypatch):
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    assert not tracing.setup()
    with tracing.tracer().start_as_current_span("x") as span:
        assert not span.is_recording()
    assert tracing.traceparent() is None and tracing.links(None) == []


async def test_a_browser_session_shows_each_turn_it_waited_for(redis, monkeypatch, spans):
    from .fake_evp import create_portal
    from .test_browser import collect as collect_browser

    v = await collect_browser(redis, monkeypatch, create_portal(23))
    assert v["status"] == "ok", v
    finished = spans.get_finished_spans()
    (listing,) = [s for s in finished if s.name == "ncevp listing"]
    assert listing.attributes["fleet.lane"] == "browser"
    (session,) = [
        s for s in finished if s.parent and s.parent.span_id == listing.context.span_id and s.name == "browser session"
    ]
    turns = [s for s in finished if s.parent and s.parent.span_id == session.context.span_id]
    # The page, two clicks and the export.
    assert [s.name for s in turns] == ["wait for the turn"] * 4 and session.attributes["fleet.turns"] == 4
