"""Bounded operational history and durable, private runtime configuration."""

import asyncio
import json
import logging
import os
import time
from collections import Counter, deque
from pathlib import Path

import aiosqlite

logger = logging.getLogger("translation_search.operations")
RETENTION = 7 * 86400
HOT_FIELDS = {
    "balance_check_interval",
    "balance_check_timeout",
    "balance_low_cny",
    "balance_low_usd",
    "deepseek_api_key",
    "deepseek_backup_api_key",
    "upstream_qps",
    "max_pending",
    "request_timeout",
    "upstream_timeout",
    "max_retries",
    "retry_base",
    "retry_max",
    "cache_ttl",
    "cache_write_timeout",
    "stale_if_error",
    "circuit_threshold",
    "circuit_cooldown",
}


class Operations:
    def __init__(self, path: Path):
        self.path = path
        self.totals = Counter()
        self.buckets = {}
        self.dirty = set()
        self.events = deque(maxlen=100)
        self.alerts = {}
        self.mail_last_sent = {}
        self.active = 0
        self.peak_active = 0
        self.peak_qps = 0
        self.second = 0
        self.second_count = 0
        self.started = time.time()
        self.db = None
        self.lock = asyncio.Lock()
        self.config = {}
        self.task = None

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA busy_timeout=1000")
        await self.db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)")
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS history (minute INTEGER PRIMARY KEY, value TEXT)"
        )
        async with self.db.execute("SELECT key, value FROM state") as cursor:
            state = {key: json.loads(value) for key, value in await cursor.fetchall()}
        self.config = state.get("config", {})
        if not isinstance(self.config, dict):
            self.config = {}
            self.alert("runtime_config_invalid")
        self.totals.update(state.get("totals", {}))
        self.events.extend(state.get("events", []))
        self.alerts.update(state.get("alerts", {}))
        self.mail_last_sent.update(state.get("mail_last_sent", {}))
        self.peak_active = state.get("peak_active", 0)
        self.peak_qps = state.get("peak_qps", 0)
        async with self.db.execute(
            "SELECT minute, value FROM history WHERE minute >= ?", (time.time() - RETENTION,)
        ) as cursor:
            self.buckets = {minute: json.loads(value) for minute, value in await cursor.fetchall()}
        self.task = asyncio.create_task(self._periodic())

    def record(self, name, value=1, *, now=None):
        minute = int((time.time() if now is None else now) // 60) * 60
        if len(self.buckets) > RETENTION // 60:
            for old in list(self.buckets):
                if old < minute - RETENTION:
                    self.buckets.pop(old)
                    self.dirty.discard(old)
        bucket = self.buckets.setdefault(minute, {})
        bucket[name] = bucket.get(name, 0) + value
        self.totals[name] += value
        self.dirty.add(minute)

    def begin(self):
        now = time.time()
        self.record("requests", now=now)
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        second = int(now)
        if second != self.second:
            self.second, self.second_count = second, 0
        self.second_count += 1
        self.peak_qps = max(self.peak_qps, self.second_count)
        minute = second // 60 * 60
        bucket = self.buckets[minute]
        bucket["peak_qps"] = max(bucket.get("peak_qps", 0), self.second_count)
        bucket["peak_active"] = max(bucket.get("peak_active", 0), self.active)

    def event(self, code, *, status=None, slot=None):
        # Never include exception text, provider bodies, queries or credentials.
        entry = {"time": time.time(), "code": code, "status": status, "slot": slot}
        self.events.append(entry)
        logger.warning("service_event code=%s status=%s slot=%s", code, status, slot)

    def alert(self, code, *, status=None, slot=None):
        if code not in self.alerts:
            self.event(code, status=status, slot=slot)
        self.alerts[code] = {
            "since": self.alerts.get(code, {}).get("since", time.time()),
            "status": status,
            "slot": slot,
        }

    def resolve(self, code):
        if self.alerts.pop(code, None) is not None:
            self.event(code + "_resolved")

    async def save_config(self, config):
        async with self.lock:
            if self.db is None:
                raise OSError("Operational storage unavailable")
            await self.db.execute(
                "INSERT OR REPLACE INTO state VALUES ('config', ?)", (json.dumps(config),)
            )
            self.config = dict(config)

    async def flush(self):
        async with self.lock:
            dirty = {m: dict(self.buckets[m]) for m in self.dirty if m in self.buckets}
            self.dirty.clear()
            state = {
                "totals": dict(self.totals),
                "events": list(self.events),
                "alerts": dict(self.alerts),
                "mail_last_sent": dict(self.mail_last_sent),
                "peak_active": self.peak_active,
                "peak_qps": self.peak_qps,
            }
            try:
                await self.db.execute("BEGIN")
                await self.db.executemany(
                    "INSERT OR REPLACE INTO history VALUES (?, ?)",
                    [(m, json.dumps(v)) for m, v in dirty.items()],
                )
                await self.db.executemany(
                    "INSERT OR REPLACE INTO state VALUES (?, ?)",
                    [(k, json.dumps(v)) for k, v in state.items()],
                )
                await self.db.execute(
                    "DELETE FROM history WHERE minute < ?", (time.time() - RETENTION,)
                )
                await self.db.commit()
            except BaseException:
                self.dirty.update(dirty)
                await self.db.rollback()
                raise
            cutoff = time.time() - RETENTION
            for minute in list(self.buckets):
                if minute < cutoff and minute not in self.dirty:
                    del self.buckets[minute]

    async def _periodic(self):
        while True:
            await asyncio.sleep(5)
            try:
                await self.flush()
                self.resolve("telemetry_storage_unavailable")
            except (aiosqlite.Error, OSError):
                self.alert("telemetry_storage_unavailable")

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.db:
            try:
                await self.flush()
            except (aiosqlite.Error, OSError):
                self.alert("telemetry_storage_unavailable")
            finally:
                await self.db.close()

    def snapshot(self, minutes):
        end = int(time.time() // 60) * 60
        history = [
            {"time": m, **self.buckets.get(m, {})}
            for m in range(end - (minutes - 1) * 60, end + 1, 60)
        ]
        requests = self.totals["requests"]
        return {
            "started": self.started,
            "totals": dict(self.totals),
            "active": self.active,
            "peak_active": self.peak_active,
            "peak_qps": self.peak_qps,
            "cache_hit_ratio": self.totals["cache"] / requests if requests else 0,
            "alerts": self.alerts,
            "events": list(reversed(self.events)),
            "history": history,
        }
