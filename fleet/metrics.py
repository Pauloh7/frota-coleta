"""Prometheus metrics of each worker (served at /metrics when FLEET_METRICS_PORT > 0)."""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter(
    "fleet_requests_total",
    "Requests made, by domain and result (ok, 429, 5xx, 404, network, other)",
    ["domain", "result"],
)
TASKS = Counter(
    "fleet_tasks_total",
    "Tasks processed, by kind and outcome (done, deferred, retried, dead, lost)",
    ["kind", "outcome"],
)
READ_ERRORS = Counter(
    "fleet_read_errors_total",
    "Pages received that could not be read in full, by error class",
    ["kind", "error_class"],
)
BUCKET_ERRORS = Counter(
    "fleet_bucket_errors_total",
    "Refused pages the bucket did not take, kept in Redis instead",
)
LATENCY = Histogram(
    "fleet_latency_seconds",
    "Duration of each HTTP request",
    ["domain"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20),
)
PACING_WAIT = Histogram(
    "fleet_pacing_wait_seconds",
    "Time spent waiting for the domain's turn before the request",
    ["domain"],
    buckets=(0, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
PROXY_REQUESTS = Counter(
    "fleet_proxy_requests_total",
    "Requests (or browser sessions) through each proxy, by result (ok, failed, site failed, unknown)",
    ["proxy", "result"],
)
BROWSER_SESSION = Histogram(
    "fleet_browser_session_seconds",
    "Duration of each browser session, turns waited for included",
    ["source"],
    buckets=(1, 2.5, 5, 10, 30, 60, 120, 300, 600),
)
PENDING = Gauge("fleet_queue_pending", "Tasks left across the whole fleet (stream + scheduled)")
INTERVAL = Gauge(
    "fleet_domain_interval_seconds", "Current adaptive interval between requests to the domain", ["domain"]
)
