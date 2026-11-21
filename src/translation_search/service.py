import asyncio
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from .cache import Cache, digest, validate_response
from .config import Settings
from .filtering import LeakFilter, corpus_rows
from .metrics import Metrics
from .models import SearchRequest, SearchResponse


class SearchError(Exception):
    def __init__(self, code: str, status: int = 502, upstream_status: int | None = None):
        super().__init__(code)
        self.code, self.status, self.upstream_status = code, status, upstream_status


class RateLimiter:
    """Pace every upstream attempt, including retries, without accumulating burst tokens."""

    def __init__(self, qps: float):
        self.interval = 1 / qps
        self.next_time = 0.0
        self.lock = asyncio.Lock()

    async def acquire(self):
        async with self.lock:
            await asyncio.sleep(max(0, self.next_time - time.monotonic()))
            self.next_time = time.monotonic() + self.interval


def retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        return max(0, float(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            return max(0, (date - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


class SearchService:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.cache = Cache(settings.cache_path, settings.upstream_url, settings.cache_ttl)
        self.filter = LeakFilter(
            corpus_rows(settings.leakage_corpus) if settings.leakage_corpus else ()
        )
        self.client = client
        self.owns_client = client is None
        self.limiter = RateLimiter(settings.upstream_qps)
        self.semaphore = asyncio.Semaphore(settings.max_concurrency)
        self.tasks: dict[str, asyncio.Task] = {}
        self.metrics = Metrics()

    async def open(self):
        await self.cache.open()
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=self.settings.upstream_timeout,
                trust_env=self.settings.trust_env,
                limits=httpx.Limits(
                    max_connections=self.settings.max_concurrency,
                    max_keepalive_connections=self.settings.max_concurrency,
                ),
            )

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.owns_client:
            await self.client.aclose()
        await self.cache.close()

    async def _upstream(self, body: dict) -> tuple[dict, list[dict]]:
        if not self.settings.deepseek_api_key.get_secret_value():
            raise SearchError("deepseek_api_key_missing", 503)
        attempts = []
        for number in range(self.settings.max_retries + 1):
            delay = 0.0
            async with self.semaphore:
                await self.limiter.acquire()
                start = time.monotonic()
                try:
                    response = await self.client.post(
                        self.settings.upstream_url,
                        json=body,
                        headers={
                            "Authorization": "Bearer "
                            + self.settings.deepseek_api_key.get_secret_value()
                        },
                    )
                except httpx.TransportError:
                    attempts.append(
                        {"status": "transport_error", "seconds": time.monotonic() - start}
                    )
                    self.metrics.attempts.labels("transport_error").inc()
                else:
                    status = response.status_code
                    self.metrics.attempts.labels(str(status)).inc()
                    attempts.append({"status": status, "seconds": time.monotonic() - start})
                    if status == 200:
                        try:
                            return validate_response(response.json()), attempts
                        except ValueError as exc:
                            raise SearchError("invalid_upstream_response") from exc
                    if status != 408 and status != 429 and not 500 <= status <= 599:
                        raise SearchError("upstream_rejected_request", 502, status)
                    delay = retry_after(response.headers.get("Retry-After"))
            if number == self.settings.max_retries:
                raise SearchError(
                    "upstream_retries_exhausted",
                    503,
                    attempts[-1]["status"] if isinstance(attempts[-1]["status"], int) else None,
                )
            backoff = min(self.settings.retry_max, self.settings.retry_base * 2**number)
            # Do not retry earlier than Retry-After; the overall deadline still applies.
            await asyncio.sleep(max(delay, random.uniform(backoff / 2, backoff)))
        raise AssertionError("unreachable")

    async def _fill(self, key: str, body: dict):
        self.metrics.inflight.inc()
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                # Recheck after scheduling, including persistent entries from another process.
                cached = await self.cache.get(key)
                if cached is not None:
                    return cached, [], True
                response, attempts = await self._upstream(body)
                await self.cache.put(key, body, response)
                return response, attempts, False
        except TimeoutError as exc:
            raise SearchError("search_deadline_exceeded", 504) from exc
        finally:
            self.metrics.inflight.dec()
            self.tasks.pop(key, None)

    @staticmethod
    def _consume_exception(task: asyncio.Task):
        if not task.cancelled():
            task.exception()  # A disconnected sole caller must not cause an unhandled task error.

    async def search(self, request: SearchRequest) -> SearchResponse:
        started = time.monotonic()
        body = {
            "query": request.query,
            "count": self.settings.result_count,
            "need_content": request.need_content,
        }
        key = digest(body)
        try:
            response = await self.cache.get(key)
            attempts, coalesced, cached = [], False, response is not None
            if response is None:
                task = self.tasks.get(key)
                coalesced = task is not None
                if task is None:
                    if len(self.tasks) >= self.settings.max_pending:
                        raise SearchError("search_queue_full", 503)
                    task = asyncio.create_task(self._fill(key, body))
                    self.tasks[key] = task
                    task.add_done_callback(self._consume_exception)
                # Cancellation of one rollout must not cancel work shared by other rollouts.
                response, shared_attempts, cached = await asyncio.shield(task)
                attempts = [] if coalesced else shared_attempts
            kept, removed = self.filter.apply(response["results"])
            for item in removed:
                self.metrics.filtered.labels(item["reason"]).inc()
            self.metrics.searches.labels(
                "cache" if cached else "coalesced" if coalesced else "upstream"
            ).inc()
            return SearchResponse(
                results=kept,
                filtered_count=len(removed),
                meta={
                    "cache_key": key,
                    "cache_hit": cached,
                    "coalesced": coalesced,
                    "request": body,
                    "http_attempts": attempts,
                    "filtered": removed,
                    "raw_count": len(response["results"]),
                    "seconds": time.monotonic() - started,
                },
            )
        except Exception:
            self.metrics.searches.labels("error").inc()
            raise
        finally:
            self.metrics.latency.observe(time.monotonic() - started)
