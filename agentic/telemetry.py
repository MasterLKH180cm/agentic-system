"""Optional OpenTelemetry with bounded, content-free attributes."""
import math
import os
import time
from contextlib import contextmanager
from functools import lru_cache

from agentic.features import Features

SAFE_ATTRIBUTES = {"run.id", "step.id", "tool.name", "model.route", "model.provider",
                   "http.method", "http.route", "http.status_code", "outcome", "token.count"}


class Telemetry:
    def __init__(self, allowed: bool | None = None):
        if allowed is None:
            allowed = Features.from_env().enabled("telemetry")
        self.enabled = allowed and os.getenv("AGENT_TELEMETRY_ENABLED", "0") == "1"
        self.provider = None
        if not self.enabled:
            return
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        if not endpoint:
            raise ValueError("Enabled telemetry requires OTEL_EXPORTER_OTLP_ENDPOINT")
        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as exc:
            raise ValueError("Install the telemetry extra to enable OpenTelemetry") from exc
        resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "agentic-system")})
        self.provider = TracerProvider(resource=resource)
        self.provider.add_span_processor(BatchSpanProcessor(
            OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces", timeout=3),
            schedule_delay_millis=1000,
        ))
        self.tracer = self.provider.get_tracer("agentic.runtime", "0.2.0")
        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint.rstrip("/") + "/v1/metrics", timeout=3),
            export_interval_millis=1000,
        )
        self.meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        meter = self.meter_provider.get_meter("agentic.runtime", "0.2.0")
        self.calls = meter.create_counter("agentic.operations", unit="1")
        self.latency = meter.create_histogram("agentic.operation.duration", unit="s")

        self.queue_submissions = meter.create_counter("agentic.queue.submissions", unit="1")
        self.queue_wait = meter.create_histogram(
            "agentic.queue.initial_wait", unit="s",
            description="Time from admission to first dispatch for workflows reaching a worker.",
            explicit_bucket_boundaries_advisory=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900),
        )

    def queue_admission(self, outcome: str) -> None:
        if self.enabled and outcome in {"accepted", "duplicate", "full"}:
            self.queue_submissions.add(1, {"outcome": outcome})

    def queue_first_dispatch(self, workload: str, seconds: float | None) -> None:
        if (self.enabled and workload in {"interactive", "batch"} and seconds is not None
                and math.isfinite(seconds) and seconds >= 0):
            self.queue_wait.record(seconds, {"queue.class": workload})

    @contextmanager
    def span(self, name: str, attributes: dict | None = None, context=None):
        if not self.enabled:
            yield None
            return
        from opentelemetry.trace import Status, StatusCode
        attrs = {k: v for k, v in (attributes or {}).items()
                 if k in SAFE_ATTRIBUTES and isinstance(v, (str, int, float, bool))}
        attrs["openinference.span.kind"] = {"model.request": "LLM", "workflow.step": "TOOL"}.get(name, "CHAIN")
        started = time.monotonic()
        with self.tracer.start_as_current_span(name, attributes=attrs, context=context,
                                              record_exception=False, set_status_on_exception=False) as active:
            outcome = "success"
            try:
                yield active
            except BaseException as exc:
                outcome = "error"
                active.set_status(Status(StatusCode.ERROR))
                active.add_event("error", {"error.type": type(exc).__name__})
                raise
            finally:
                # Run/step identifiers stay in traces, never high-cardinality metric labels.
                labels = {"operation": name, "outcome": outcome}
                self.calls.add(1, labels)
                self.latency.record(time.monotonic() - started, labels)

    def flush(self):
        if self.enabled:
            self.provider.force_flush(timeout_millis=5000)
            self.meter_provider.force_flush(timeout_millis=5000)

    def shutdown(self):
        if self.enabled:
            self.provider.shutdown()
            self.meter_provider.shutdown()


@lru_cache(maxsize=3)
def get_telemetry(allowed: bool | None = None) -> Telemetry:
    return Telemetry(allowed)


def trace_headers(enabled: bool) -> dict[str, str]:
    """Carry only W3C IDs and sampling flags across the queue and RAG boundary."""
    if not enabled:
        return {}
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return {"traceparent": carrier["traceparent"]} if "traceparent" in carrier else {}


def parent_context(value):
    from opentelemetry.context import Context
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    empty = Context()
    if not isinstance(value, str) or len(value) != 55 or not value.startswith("00-"):
        return empty
    return TraceContextTextMapPropagator().extract({"traceparent": value}, context=empty)


def span(name: str, attributes: dict | None = None, *, allowed: bool | None = None, parent=None):
    telemetry = get_telemetry(allowed)
    context = parent_context(parent) if telemetry.enabled and parent is not None else None
    return telemetry.span(name, attributes, context=context)


def install_telemetry(app, *, allowed: bool | None = None):
    telemetry = get_telemetry(allowed)
    app.state.telemetry = telemetry

    @app.middleware("http")
    async def instrument(request, call_next):
        context = None
        if telemetry.enabled:
            values = request.headers.getlist("traceparent")
            context = parent_context(values[0] if len(values) == 1 else None)
        with telemetry.span("http.request", {"http.method": request.method}, context=context) as active:
            response = await call_next(request)
            if active is not None:
                route = request.scope.get("route")
                active.set_attribute("http.route", getattr(route, "path", "unmatched"))
                active.set_attribute("http.status_code", response.status_code)
            return response
