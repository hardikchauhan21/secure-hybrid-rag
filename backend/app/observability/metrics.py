"""Prometheus metrics (scraped from ``/metrics``)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry(auto_describe=True)

HTTP_REQUESTS = Counter(
    "copilot_http_requests_total", "HTTP requests", ["method", "path", "status"], registry=REGISTRY
)
HTTP_LATENCY = Histogram(
    "copilot_http_request_seconds", "HTTP request latency", ["method", "path"], registry=REGISTRY,
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
CHAT_REQUESTS = Counter(
    "copilot_chat_requests_total", "Chat requests by route and outcome", ["route", "blocked", "mode"],
    registry=REGISTRY,
)
CHAT_LATENCY = Histogram(
    "copilot_chat_seconds", "End-to-end agent latency", ["route"], registry=REGISTRY,
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32),
)
NODE_LATENCY = Histogram(
    "copilot_agent_node_seconds", "Latency per LangGraph node", ["node"], registry=REGISTRY,
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
GUARDRAIL_EVENTS = Counter(
    "copilot_guardrail_events_total", "Guardrail / security events", ["type"], registry=REGISTRY
)
GROUNDING = Histogram(
    "copilot_answer_grounding", "Grounding score of released answers", registry=REGISTRY,
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
)
INDEXED_CHUNKS = Gauge("copilot_indexed_chunks", "Chunks in the vector index", registry=REGISTRY)


def observe_agent_run(state: dict, seconds: float) -> None:
    route = state.get("route") or ("blocked" if state.get("blocked") else "none")
    CHAT_REQUESTS.labels(route, str(bool(state.get("blocked"))).lower(), state.get("generation_mode", "none")).inc()
    CHAT_LATENCY.labels(route).observe(seconds)
    for step in state.get("trace", []):
        NODE_LATENCY.labels(step["node"]).observe(step.get("ms", 0) / 1000)
    for event in state.get("events", []):
        GUARDRAIL_EVENTS.labels(event.get("type", "unknown")).inc()
    grounding = (state.get("output_verdict") or {}).get("grounding")
    if grounding is not None:
        GROUNDING.observe(grounding)
