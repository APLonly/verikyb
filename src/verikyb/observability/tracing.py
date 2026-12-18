"""Tracing with OpenTelemetry, exported to Langfuse when its keys are set, and nowhere otherwise.

A run of the agents is a trace whose session is the request ID; each graph node, MCP tool call,
LLM call and guardrail check is a span inside it. LLM spans carry the model, the tokens, the cost
and the prompt's name and version under the attribute names Langfuse reads (`gen_ai.*`,
`langfuse.*`). Spans never carry message text: the prompts hold case data, and a trace store is
one more place it could leak from.

Without both keys nothing is exported and a span costs next to nothing (OpenTelemetry's no-op
tracer). The tracer provider is this module's own, not OpenTelemetry's process-wide one, which can
be set only once per process: tests configure and reset it freely.
"""

import base64
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Literal

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Tracer

from verikyb import __version__
from verikyb.settings import Settings

logger = logging.getLogger(__name__)
Kind = Literal["agent", "chain", "generation", "tool", "guardrail"]  # Langfuse observation types
Attributes = Mapping[str, str | int | float | bool | None]
_NO_OP: Tracer = trace.NoOpTracer()
_state: dict[str, TracerProvider | None] = {"provider": None}


def configure_tracing(settings: Settings, exporter: SpanExporter | None = None) -> bool:
    """Sends spans to Langfuse's OpenTelemetry endpoint when both keys are set; True if it does.
    Tests pass their own `exporter`, whose spans are handed over at once."""
    if exporter is None:
        if not (settings.langfuse_public_key and settings.langfuse_secret_key):
            if settings.langfuse_public_key or settings.langfuse_secret_key:
                logger.warning("tracing is off: Langfuse needs both VERIKYB_LANGFUSE_PUBLIC_KEY and VERIKYB_LANGFUSE_SECRET_KEY")
            return False
        exporter = _langfuse(settings)
        processor: BatchSpanProcessor | SimpleSpanProcessor = BatchSpanProcessor(exporter)  # sent in the background, in batches
    else:
        processor = SimpleSpanProcessor(exporter)
    reset_tracing()
    provider = TracerProvider(resource=Resource.create({"service.name": "verikyb", "service.version": __version__}))
    provider.add_span_processor(processor)
    _state["provider"] = provider
    return True


def reset_tracing() -> None:
    """Sends what is pending and stops tracing: at shutdown, and in tests."""
    if (provider := _state["provider"]) is not None:
        provider.shutdown()
    _state["provider"] = None


def flush() -> None:
    if (provider := _state["provider"]) is not None:
        provider.force_flush()


@contextmanager
def span(name: str, kind: Kind, attributes: Attributes | None = None, *, current: bool = True) -> Iterator[Span]:
    """A span, ended on leaving the block. Attributes that are None are left out (OpenTelemetry
    refuses them). `current=False` for a span around an async generator, which may be closed from
    another context: it is not made the current span, so no context has to be restored there."""
    tracer = provider.get_tracer("verikyb", __version__) if (provider := _state["provider"]) else _NO_OP
    with tracer.start_as_current_span(name) if current else tracer.start_span(name) as opened:
        opened.set_attribute("langfuse.observation.type", kind)
        record(opened, attributes or {})
        yield opened


def record(opened: Span, attributes: Attributes) -> None:
    for key, value in attributes.items():
        if value is not None:
            opened.set_attribute(key, value)


def _langfuse(settings: Settings) -> OTLPSpanExporter:
    assert settings.langfuse_public_key
    assert settings.langfuse_secret_key
    keys = f"{settings.langfuse_public_key}:{settings.langfuse_secret_key.get_secret_value()}"
    return OTLPSpanExporter(
        endpoint=f"{str(settings.langfuse_host).rstrip('/')}/api/public/otel/v1/traces",
        headers={"Authorization": f"Basic {base64.b64encode(keys.encode()).decode()}", "x-langfuse-ingestion-version": "4"},
    )
