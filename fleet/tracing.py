"""Traces (OpenTelemetry): one per task, from the claim to its outcome.

On only with `OTEL_EXPORTER_OTLP_ENDPOINT` (or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`), the usual
variables of OpenTelemetry: then the spans go out over OTLP/HTTP, to Jaeger in the compose file.
Without them nothing is recorded and nothing changes.

A task's trace has a span per step: each wait for the domain's turn, the request (or the browser
session), the reading and the recording. Its outcome (done, retried, deferred, dead) and failure
are attributes of the task's span. A task published by another one carries a link to it, so a
detail leads to its listing without making the whole run a single trace of thousands of spans.
"""

from __future__ import annotations

import os
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Link
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_tracer: trace.Tracer | None = None
_provider: TracerProvider | None = None
_propagator = TraceContextTextMapPropagator()


def setup(exporter: SpanExporter | None = None, service: str = "scraping-fleet") -> bool:
    """Starts sending spans. Returns False, and changes nothing, when nothing says where to."""
    global _tracer, _provider
    processor: SpanProcessor
    if exporter is not None:
        processor = SimpleSpanProcessor(exporter)  # tests: every span at once
    elif os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        processor = BatchSpanProcessor(OTLPSpanExporter())
    else:
        return False
    _provider = TracerProvider(resource=Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service)}))
    _provider.add_span_processor(processor)
    _tracer = _provider.get_tracer("fleet")
    return True


def shutdown() -> None:
    """Sends what is left. Without it, the last spans of a worker that exits are lost."""
    global _tracer, _provider
    if _provider is not None:
        _provider.shutdown()
    _tracer = _provider = None


def tracer() -> trace.Tracer:
    return _tracer or trace.NoOpTracer()


def traceparent() -> str | None:
    """The current span, as the W3C header carries it: for the tasks this one publishes."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get("traceparent")


def links(parent: str | None) -> list[Link]:
    if not parent:
        return []
    context = trace.get_current_span(_propagator.extract({"traceparent": parent})).get_span_context()
    return [Link(context)] if context.is_valid else []


def attributes(**values: Any) -> dict[str, Any]:
    return {f"fleet.{k}": v for k, v in values.items() if v is not None}
