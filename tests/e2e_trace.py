"""Verify the actual queue and OTLP wire formats against a sibling RAGs checkout."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from e2e_support import ROOT, QUESTION, SOURCE, Services, eventually, require


@contextmanager
def receiver():
    packets = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 2_000_000:
                self.send_error(413)
                return
            packets.append((self.path, self.headers.get_content_type(), self.rfile.read(length)))
            self.send_response(200)
            self.send_header("Content-Type", self.headers.get_content_type())
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", packets
        finally:
            server.shutdown()
            thread.join(timeout=3)


def spans(packets):
    for path, mime, body in list(packets):
        if path != "/v1/traces":
            continue
        if mime == "application/json":
            for resource in json.loads(body)["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    for span in scope["spans"]:
                        yield span["name"], span["traceId"], span["spanId"], span.get("parentSpanId")
        else:
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        yield span.name, span.trace_id.hex(), span.span_id.hex(), span.parent_span_id.hex()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rag-root", type=Path, default=ROOT.parent / "RAGs")
    checkout = parser.parse_args().rag_root.resolve()
    require((checkout / "rags/monitoring.py").is_file(), "Missing RAGs trace receiver checkout")
    trace, root = "a" * 32, "b" * 16
    with receiver() as (url, packets):
        with Services(rag_root=checkout, rag_env={
            "RAGS_OTEL_ENABLED": "true", "RAGS_OTEL_ENDPOINT": url,
            "RAGS_OTEL_ALLOW_INSECURE": "true", "RAGS_OTEL_TRUST_TRACEPARENT": "true",
        }, agent_env={"AGENT_TELEMETRY_ENABLED": "1", "OTEL_EXPORTER_OTLP_ENDPOINT": url}) as services:
            payload = {"goal": QUESTION, "steps": [{"id": "read", "tool": "rag.search"}],
                       "idempotency_key": "trace-test-duplicate"}
            result = services.client.post(services.agent_url + "/workflows", json=payload, headers={
                "Authorization": "Bearer " + services.key, "traceparent": f"00-{trace}-{root}-01",
                "baggage": "private=must-never-propagate", "tracestate": "private=must-never-propagate",
            })
            require(result.status_code == 202, "submission failed")
            run = result.json()["id"]
            require(services.submit(**payload) == run, "duplicate changed run")
            state = services.finish(run)
            require(state["status"] == "completed", "RAG search failed")
            require("_traceparent" not in json.dumps(state), "internal context exposed")
            eventually(lambda: len([s for s in spans(packets) if s[1] == trace]) >= 3,
                       description="API, worker and authenticated RAG spans")
            chain = {s[0]: s for s in spans(packets) if s[1] == trace}
            parent = root
            for name in ("http.request", "workflow.step", "POST /query"):
                require(chain[name][3] == parent, f"incorrect parent for {name}")
                parent = chain[name][2]
            private = (services.key, services.rag_key, services.tenant, QUESTION, SOURCE, "must-never-propagate")
        require(all(value.encode() not in body for _, _, body in packets for value in private),
                "confidential telemetry")
    print("PASS API -> durable queue -> worker -> RAG query, duplicate, OTLP JSON/protobuf and redaction")


if __name__ == "__main__":
    main()
