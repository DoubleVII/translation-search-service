import asyncio
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import aiosqlite
import httpx

from .balance import BalanceMonitor
from .cache import Cache, digest, validate_response
from .config import Settings
from .filtering import LeakFilter, corpus_rows
from .mail import AlertMailer
from .metrics import Metrics
from .models import SearchRequest, SearchResponse
from .operations import HOT_FIELDS, Operations


class SearchError(Exception):
    def __init__(
        self,
        code: str,
        status: int = 502,
        upstream_status: int | None = None,
        *,
        generation: int | None = None,
    ):
        super().__init__(code)
        self.code, self.status, self.upstream_status = code, status, upstream_status
        self.generation = generation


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
        self.ops = Operations(
            settings.operations_path or settings.cache_path.with_suffix(".ops.sqlite3")
        )
        if self.ops.path.resolve() == settings.cache_path.resolve():
            raise ValueError("operations_path must differ from cache_path")
        self.runtime_lock = asyncio.Lock()
        self.active_slot = "main"
        self.generation = 0
        self.failures = 0
        self.circuit_until = 0.0
        self.probing = False
        self.cache_counts = None
        self.cache_counts_lock = asyncio.Lock()
        self.cache_started = False
        self.maintenance_task = None
        self.metrics.bind_operations(self)
        self.balance = BalanceMonitor(self)
        self.mailer = AlertMailer(settings, self.ops, self.balance.mail_network_ready)

    async def open(self):
        try:
            await self.ops.open()
        except (aiosqlite.Error, OSError, ValueError, TypeError):
            if self.ops.db:
                await self.ops.db.close()
                self.ops.db = None
            self.ops.alert("telemetry_storage_unavailable")
        saved = self.ops.config
        values = {k: v for k, v in saved.items() if k in HOT_FIELDS}
        try:
            validated = Settings(_env_file=None, **{**self.settings.model_dump(), **values})
        except ValueError:
            self.ops.alert("runtime_config_invalid")
            self.ops.config = {}
            saved, values = {}, {}
            validated = self.settings
        for name in values:
            setattr(self.settings, name, getattr(validated, name))
        self.active_slot = saved.get("active_slot", "main")
        if self.active_slot == "backup":
            self.ops.alert("backup_key_active", slot="backup")
        self.limiter.interval = 1 / self.settings.upstream_qps
        self.cache.ttl = self.settings.cache_ttl
        try:
            await self.cache.open()
            self.cache_started = True
            self.ops.resolve("cache_unavailable")
        except (aiosqlite.Error, OSError):
            self.ops.alert("cache_unavailable")
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=self.settings.upstream_timeout,
                trust_env=self.settings.trust_env,
                limits=httpx.Limits(
                    max_connections=self.settings.max_concurrency,
                    max_keepalive_connections=self.settings.max_concurrency,
                ),
            )

        self.maintenance_task = asyncio.create_task(self._maintenance())
        self.balance.start()
        self.mailer.start()

    async def _maintenance(self):
        while True:
            await asyncio.sleep(60)
            try:
                if not self.cache_started:
                    await self.cache.open()
                    self.cache_started = True
                await self.cache.prune(self.settings.stale_if_error, max_rows=10000)
                self.ops.resolve("cache_unavailable")
            except (aiosqlite.Error, OSError, ValueError):
                self.ops.alert("cache_unavailable")

    async def close(self):
        await self.mailer.close()
        await self.balance.close()
        if self.maintenance_task:
            self.maintenance_task.cancel()
            await asyncio.gather(self.maintenance_task, return_exceptions=True)
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.owns_client:
            await self.client.aclose()
        try:
            if hasattr(self.cache, "db"):
                await self.cache.close()
        finally:
            await self.ops.close()

    async def cache_status(self):
        async with self.cache_counts_lock:
            if self.cache_counts and time.time() - self.cache_counts["checked_at"] < 30:
                return {"available": True, **self.cache_counts}
            try:
                async with asyncio.timeout(1):
                    self.cache_counts = await self.cache.counts()
                return {"available": True, **self.cache_counts}
            except (TimeoutError, aiosqlite.Error, OSError, AttributeError):
                return {"available": False, **(self.cache_counts or {})}

    def runtime_status(self):
        values = {
            name: getattr(self.settings, name) for name in HOT_FIELDS if "api_key" not in name
        }
        return {
            **values,
            "main_configured": bool(self.settings.deepseek_api_key.get_secret_value()),
            "backup_configured": bool(self.settings.deepseek_backup_api_key.get_secret_value()),
            "active_slot": self.active_slot,
            "generation": self.generation,
            "circuit": "open"
            if time.monotonic() < self.circuit_until
            else "half_open"
            if self.circuit_until
            else "closed",
            "consecutive_failures": self.failures,
        }

    async def update_runtime(self, changes, active_slot=None):
        async with self.runtime_lock:
            if set(changes) - HOT_FIELDS or active_slot not in (None, "main", "backup"):
                raise ValueError("Unsupported runtime configuration")
            candidate = Settings(_env_file=None, **{**self.settings.model_dump(), **changes})
            slot = active_slot or self.active_slot
            key = (
                candidate.deepseek_api_key if slot == "main" else candidate.deepseek_backup_api_key
            )
            if active_slot and not key.get_secret_value():
                raise ValueError("Selected key is empty")
            stored = {**self.ops.config, **changes, "active_slot": slot}
            await self.ops.save_config(stored)
            for name in changes:
                setattr(self.settings, name, getattr(candidate, name))
            self.active_slot = slot
            self.generation += 1
            self.limiter.interval = 1 / candidate.upstream_qps
            self.cache.ttl = candidate.cache_ttl
            self.failures, self.circuit_until = 0, 0.0
            self.ops.resolve("upstream_unavailable")
            self.ops.resolve("circuit_open")
            if slot == "main":
                self.ops.resolve("backup_key_active")
            else:
                self.ops.alert("backup_key_active", slot="backup")
            for name in changes:
                if "api_key" in name:
                    self.ops.resolve(
                        "main_key_rejected" if name == "deepseek_api_key" else "backup_key_rejected"
                    )
            if any("api_key" in name or name.startswith("balance_") for name in changes):
                self.balance.changed()
            self.ops.resolve("runtime_config_invalid")
            self.ops.event("runtime_config_updated", slot=slot)
            return self.runtime_status()

    async def _failover(self, generation):
        async with self.runtime_lock:
            if generation != self.generation:
                return True
            if (
                self.active_slot != "main"
                or not self.settings.deepseek_backup_api_key.get_secret_value()
            ):
                return False
            try:
                await self.ops.save_config({**self.ops.config, "active_slot": "backup"})
            except (aiosqlite.Error, OSError):
                self.ops.alert("telemetry_storage_unavailable")
            self.active_slot = "backup"
            self.generation += 1
            self.ops.record("failovers")
            self.ops.alert("backup_key_active", slot="backup")
            return True

    async def _cache_get(self, key, stale_for=0):
        try:
            value = await self.cache.get(key, stale_for=stale_for)
            self.ops.resolve("cache_unavailable")
            return value
        except (aiosqlite.Error, OSError, ValueError, AttributeError):
            self.ops.alert("cache_unavailable")
            return None

    def _failure(self, error):
        if error.upstream_status in (400, 404, 422):
            return
        self.failures += 1
        if self.failures >= self.settings.circuit_threshold:
            self.circuit_until = time.monotonic() + self.settings.circuit_cooldown
            self.ops.alert("upstream_unavailable", status=error.upstream_status)
            self.ops.alert("circuit_open")

    async def _upstream(self, body):
        if time.monotonic() < self.circuit_until or self.probing:
            raise SearchError("upstream_circuit_open", 503)
        probe = bool(self.circuit_until)
        if probe:
            self.probing = True
        try:
            response, attempts, generation = await self._call_upstream(body)
            if generation == self.generation:
                self.failures, self.circuit_until = 0, 0.0
                self.ops.resolve("upstream_unavailable")
                self.ops.resolve("circuit_open")
            return response, attempts
        except SearchError as exc:
            if exc.code != "upstream_circuit_open" and exc.generation == self.generation:
                self._failure(exc)
            raise
        finally:
            if probe:
                self.probing = False

    async def _call_upstream(self, body: dict) -> tuple[dict, list[dict], int]:
        attempts = []
        number, switched = 0, False
        retries = self.settings.max_retries
        while number <= retries:
            delay = 0.0
            async with self.semaphore:
                await self.limiter.acquire()
                if time.monotonic() < self.circuit_until:
                    raise SearchError("upstream_circuit_open", 503)
                generation, slot = self.generation, self.active_slot
                secret = (
                    self.settings.deepseek_api_key
                    if slot == "main"
                    else self.settings.deepseek_backup_api_key
                ).get_secret_value()
                if not secret:
                    if not switched and await self._failover(generation):
                        switched = True
                        continue
                    self.ops.alert("api_key_missing", slot=slot)
                    raise SearchError("deepseek_api_key_missing", 503, generation=generation)
                start = time.monotonic()
                try:
                    response = await self.client.post(
                        self.settings.upstream_url,
                        json=body,
                        headers={"Authorization": "Bearer " + secret},
                        timeout=self.settings.upstream_timeout,
                    )
                except httpx.TransportError:
                    status = "transport_error"
                    self.ops.event("upstream_transport_error", slot=slot)
                else:
                    status = response.status_code
                attempts.append(
                    {"status": status, "seconds": time.monotonic() - start, "slot": slot}
                )
                self.metrics.attempts.labels(str(status)).inc()
                self.ops.record("upstream_attempts")
                if status == 200:
                    try:
                        validated = validate_response(response.json())
                    except ValueError as exc:
                        self.ops.event("invalid_upstream_response", status=200, slot=slot)
                        raise SearchError(
                            "invalid_upstream_response", generation=generation
                        ) from exc
                    self.ops.resolve("api_key_missing")
                    if generation == self.generation:
                        self.ops.resolve(slot + "_key_rejected")
                    return validated, attempts, generation
                if isinstance(status, int):
                    self.ops.event("upstream_http_error", status=status, slot=slot)
                    if status in (401, 402, 403):
                        if generation == self.generation:
                            self.ops.alert(slot + "_key_rejected", status=status, slot=slot)
                        if not switched and await self._failover(generation):
                            switched = True
                            continue
                    if status != 408 and status != 429 and not 500 <= status <= 599:
                        raise SearchError(
                            "upstream_rejected_request", 502, status, generation=generation
                        )
                    delay = retry_after(response.headers.get("Retry-After"))
            if number == retries:
                raise SearchError(
                    "upstream_retries_exhausted",
                    503,
                    status if isinstance(status, int) else None,
                    generation=generation,
                )
            backoff = min(self.settings.retry_max, self.settings.retry_base * 2**number)
            await asyncio.sleep(max(delay, random.uniform(backoff / 2, backoff)))
            number += 1
        raise AssertionError("unreachable")

    async def _fill(self, key: str, body: dict):
        self.metrics.inflight.inc()
        generation = self.generation
        try:
            async with asyncio.timeout(self.settings.request_timeout) as deadline:
                # Recheck after scheduling, including persistent entries from another process.
                cached = await self._cache_get(key)
                if cached is not None:
                    return cached, [], True
                response, attempts = await self._upstream(body)
                remaining = deadline.when() - asyncio.get_running_loop().time()
                try:
                    # A slow or locked cache must not discard an upstream success.
                    async with asyncio.timeout(
                        min(self.settings.cache_write_timeout, max(0, remaining / 2))
                    ):
                        await self.cache.put(key, body, response)
                    self.ops.resolve("cache_write_unavailable")
                except (aiosqlite.Error, OSError, ValueError, AttributeError, TimeoutError):
                    self.ops.alert("cache_write_unavailable")
                return response, attempts, False
        except TimeoutError as exc:
            error = SearchError("search_deadline_exceeded", 504)
            if generation == self.generation:
                self._failure(error)
            self.ops.event(error.code)
            raise error from exc
        finally:
            self.metrics.inflight.dec()
            self.tasks.pop(key, None)

    @staticmethod
    def _consume_exception(task: asyncio.Task):
        if not task.cancelled():
            task.exception()  # A disconnected sole caller must not cause an unhandled task error.

    async def search(self, request: SearchRequest) -> SearchResponse:
        started = time.monotonic()
        self.ops.begin()
        outcome = "errors"
        stale = False
        body = {
            "query": request.query,
            "count": self.settings.result_count,
            "need_content": request.need_content,
        }
        key = digest(body)
        try:
            response = await self._cache_get(key)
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
                try:
                    response, shared_attempts, cached = await asyncio.shield(task)
                    attempts = [] if coalesced else shared_attempts
                except SearchError as exc:
                    if not self.settings.stale_if_error or exc.upstream_status in (400, 404, 422):
                        raise
                    response = await self._cache_get(key, self.settings.stale_if_error)
                    if response is None:
                        raise
                    stale, cached = True, False
                    self.ops.event("stale_cache_served", status=exc.upstream_status)
            kept, removed = self.filter.apply(response["results"])
            for item in removed:
                self.metrics.filtered.labels(item["reason"]).inc()
            outcome = (
                "stale"
                if stale
                else "cache"
                if cached
                else "coalesced"
                if coalesced
                else "upstream"
            )
            self.metrics.searches.labels(outcome).inc()
            return SearchResponse(
                results=kept,
                filtered_count=len(removed),
                meta={
                    "cache_key": key,
                    "cache_hit": cached,
                    "stale": stale,
                    "degraded": stale,
                    "coalesced": coalesced,
                    "request": body,
                    "http_attempts": attempts,
                    "filtered": removed,
                    "raw_count": len(response["results"]),
                    "seconds": time.monotonic() - started,
                },
            )
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            self.ops.event(
                exc.code if isinstance(exc, SearchError) else "internal_search_error",
                status=exc.upstream_status if isinstance(exc, SearchError) else None,
            )
            self.metrics.searches.labels("error").inc()
            raise
        finally:
            elapsed = time.monotonic() - started
            self.ops.active -= 1
            self.ops.record(outcome)
            self.ops.record("latency_seconds", elapsed)
            self.metrics.latency.observe(elapsed)
