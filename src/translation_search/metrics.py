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
