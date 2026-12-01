"""SQLite WAL: persistent raw responses; one short transaction per write."""

import hashlib
import json
import time
from pathlib import Path

import aiosqlite


def digest(body: dict) -> str:
    # Preserve the pilot's request-body digest, including JSON separators.
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validate_response(response: dict) -> dict:
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise ValueError("Upstream response must contain a results array")
    for item in response["results"]:
        if not isinstance(item, dict):
            raise ValueError("Search result must be an object")
        for field in ("title", "url", "snippet", "summary", "content"):
            if item.get(field) is not None and not isinstance(item[field], str):
                raise ValueError(f"Search result {field} must be a string")
    return response


class Cache:
    def __init__(self, path: Path, namespace: str, ttl: float):
        self.path, self.namespace, self.ttl = path, namespace, ttl

    async def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            await self._initialize()
        except BaseException:
            await self.db.close()
            raise

    async def _initialize(self):
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA busy_timeout=5000")
        await self.db.execute("""CREATE TABLE IF NOT EXISTS search_cache (
            namespace TEXT NOT NULL, key TEXT NOT NULL, request TEXT NOT NULL,
            response TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY(namespace, key))""")
        await self.db.execute(
            "CREATE INDEX IF NOT EXISTS search_cache_expiry ON search_cache(namespace, created)"
        )

    async def close(self):
        await self.db.close()

    async def get(self, key: str, stale_for: float = 0) -> dict | None:
        async with self.db.execute(
            "SELECT response, created FROM search_cache WHERE namespace=? AND key=?",
            (self.namespace, key),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or (self.ttl and time.time() - row[1] >= self.ttl + stale_for):
            return None
        return validate_response(json.loads(row[0]))

    async def put(self, key: str, request: dict, response: dict, created: float | None = None):
        await self.db.execute(
            "INSERT OR REPLACE INTO search_cache VALUES (?, ?, ?, ?, ?)",
            (
                self.namespace,
                key,
                json.dumps(request, ensure_ascii=False),
                json.dumps(response, ensure_ascii=False),
                time.time() if created is None else created,
            ),
        )

    async def counts(self) -> dict:
        now = time.time()
        async with self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN ? = 0 OR created > ? "
            "THEN 1 ELSE 0 END), 0) FROM search_cache WHERE namespace=?",
            (self.ttl, now - self.ttl, self.namespace),
        ) as cursor:
            total, fresh = await cursor.fetchone()
        return {"total": total, "fresh": fresh, "expired": total - fresh, "checked_at": now}

    async def prune(self, stale_for: float = 0, max_rows: int = -1) -> int:
        if not self.ttl:
            return 0
        cursor = await self.db.execute(
            "DELETE FROM search_cache WHERE rowid IN ("
            "SELECT rowid FROM search_cache WHERE namespace=? AND created < ? LIMIT ?)",
            (self.namespace, time.time() - self.ttl - stale_for, max_rows),
        )
        return cursor.rowcount

    async def import_jsonl(self, path: Path) -> int:
        count = 0
        with path.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                if digest(row["request"]) != row["key"]:
                    raise ValueError(f"Invalid pilot cache key at line {number}")
                await self.put(
                    row["key"], row["request"], validate_response(row["response"]), row.get("time")
                )
                count += 1
        return count
