from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class Metrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        self.searches = Counter(
            "search_requests_total", "Logical queries", ["outcome"], registry=self.registry
        )
        self.attempts = Counter(
            "search_upstream_attempts_total", "HTTP attempts", ["status"], registry=self.registry
        )
        self.filtered = Counter(
            "search_filtered_results_total", "Removed results", ["reason"], registry=self.registry
        )
        self.inflight = Gauge("search_inflight", "Distinct active queries", registry=self.registry)
        self.latency = Histogram(
            "search_duration_seconds", "Logical query duration", registry=self.registry
        )

    def bind_operations(self, service):
        import time

        values = {
            "active_alerts": ("Active operational alerts", lambda: len(service.ops.alerts)),
            "circuit_open": (
                "Upstream breaker open",
                lambda: int(time.monotonic() < service.circuit_until),
            ),
            "backup_key_active": (
                "Backup credential selected",
                lambda: int(service.active_slot == "backup"),
            ),
            "peak_qps": ("Peak logical queries per calendar second", lambda: service.ops.peak_qps),
            "cache_hit_ratio": (
                "Fresh hits divided by logical queries",
                lambda: service.ops.totals["cache"] / max(1, service.ops.totals["requests"]),
            ),
        }
        for name, (description, callback) in values.items():
            Gauge("search_" + name, description, registry=self.registry).set_function(callback)
