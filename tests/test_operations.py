import asyncio
import json
import stat
import time
from contextlib import asynccontextmanager

import aiosqlite
import httpx
import pytest
from test_service import running, settings

from translation_search.app import create_app
from translation_search.cache import digest
from translation_search.models import SearchRequest
from translation_search.service import SearchError


@asynccontextmanager
async def dashboard(config, handler):
    async with running(config, handler) as service:
        app = create_app(config, service)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield service, client


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_failover_without_retry_budget_and_manual_restore(tmp_path, status, caplog):
    seen = []

    def upstream(request):
        key = request.headers["Authorization"]
        seen.append(key)
        return httpx.Response(
            status if key == "Bearer test-not-real" else 200, json={"results": []}
        )

    config = settings(tmp_path, deepseek_backup_api_key="backup-secret", max_retries=0)
    async with running(config, upstream) as service:
        result = await service.search(SearchRequest(query="first"))
        assert [a["status"] for a in result.meta["http_attempts"]] == [status, 200]
        assert service.active_slot == "backup"
        assert "backup_key_active" in service.ops.alerts
        await service.search(SearchRequest(query="second"))
        assert seen == ["Bearer test-not-real", "Bearer backup-secret", "Bearer backup-secret"]
        await service.update_runtime({"deepseek_api_key": "new-main"}, "main")
        await service.search(SearchRequest(query="third"))
        assert seen[-1] == "Bearer new-main"
        assert "backup_key_active" not in service.ops.alerts
        assert "main_key_rejected" not in service.ops.alerts
        assert "backup-secret" not in json.dumps(service.ops.snapshot(60))
        assert "new-main" not in caplog.text


async def test_both_keys_invalid_bounded_and_alerted(tmp_path):
    seen = []

    def upstream(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(401)

    async with running(settings(tmp_path, deepseek_backup_api_key="backup"), upstream) as s:
        with pytest.raises(SearchError):
            await s.search(SearchRequest(query="fail"))
        assert len(seen) == 2
        assert {
            "main_key_rejected",
            "backup_key_rejected",
            "backup_key_active",
        } <= s.ops.alerts.keys()


async def test_runtime_and_statistics_survive_restart(tmp_path):
    config = settings(tmp_path, deepseek_backup_api_key="backup")
    async with running(config, lambda r: httpx.Response(200, json={"results": []})) as s:
        await s.search(SearchRequest(query="cached"))
        await s.search(SearchRequest(query="cached"))
        await s.update_runtime({"deepseek_api_key": "updated", "upstream_qps": 75}, "backup")
        path = s.ops.path
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    async with running(settings(tmp_path, deepseek_backup_api_key="backup"), lambda r: None) as s:
        assert s.settings.deepseek_api_key.get_secret_value() == "updated"
        assert s.settings.upstream_qps == 75 and s.limiter.interval == 1 / 75
        assert s.active_slot == "backup"
        assert s.ops.totals["requests"] == 2
        assert s.ops.totals["cache"] == 1
        assert s.ops.snapshot(60)["cache_hit_ratio"] == 0.5
        assert len(s.ops.snapshot(60)["history"]) == 60
        assert any(p.get("requests") == 2 for p in s.ops.snapshot(60)["history"])


async def test_circuit_single_half_open_probe_and_recovery(tmp_path):
    failed, calls = True, 0
    entered, release = asyncio.Event(), asyncio.Event()

    async def upstream(request):
        nonlocal calls
        calls += 1
        if failed:
            return httpx.Response(503)
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"results": []})

    async with running(settings(tmp_path, max_retries=0, circuit_threshold=2), upstream) as s:
        for i in range(2):
            with pytest.raises(SearchError):
                await s.search(SearchRequest(query=f"fail{i}"))
        assert calls == 2 and "circuit_open" in s.ops.alerts
        with pytest.raises(SearchError, match="circuit_open"):
            await s.search(SearchRequest(query="blocked"))
        assert calls == 2
        s.circuit_until = time.monotonic() - 1
        failed = False
        probe = asyncio.create_task(s.search(SearchRequest(query="probe")))
        await entered.wait()
        with pytest.raises(SearchError, match="circuit_open"):
            await s.search(SearchRequest(query="other probe"))
        release.set()
        await probe
        assert calls == 3
        assert not s.ops.alerts and s.failures == 0


async def test_stale_fallback_refilters_and_grace_is_bounded(tmp_path):
    config = settings(tmp_path, cache_ttl=10, stale_if_error=30, max_retries=0)
    async with running(config, lambda r: httpx.Response(503)) as s:
        body = {"query": "old", "count": 5, "need_content": False}
        await s.cache.put(
            digest(body),
            body,
            {"results": [{"title": "WMT24"}, {"title": "safe"}]},
            time.time() - 20,
        )
        result = await s.search(SearchRequest(query="old"))
        assert result.results == [{"title": "safe"}]
        assert result.meta["stale"] and not result.meta["cache_hit"]
        assert s.ops.totals["stale"] == 1
        await s.cache.put(digest(body), body, {"results": []}, time.time() - 50)
        with pytest.raises(SearchError):
            await s.search(SearchRequest(query="old"))
        config.stale_if_error = 0
        await s.cache.put(digest(body), body, {"results": []}, time.time() - 20)
        with pytest.raises(SearchError):
            await s.search(SearchRequest(query="old"))


async def test_cache_failure_does_not_discard_upstream_success(tmp_path, monkeypatch):
    async def broken(*args, **kwargs):
        raise aiosqlite.OperationalError("disk failed")

    async with running(
        settings(tmp_path), lambda r: httpx.Response(200, json={"results": []})
    ) as s:
        monkeypatch.setattr(s.cache, "get", broken)
        monkeypatch.setattr(s.cache, "put", broken)
        result = await s.search(SearchRequest(query="available"))
        assert result.results == []
        assert "cache_unavailable" in s.ops.alerts


async def test_corrupt_cache_is_treated_as_miss(tmp_path):
    async with running(
        settings(tmp_path), lambda r: httpx.Response(200, json={"results": []})
    ) as s:
        body = {"query": "corrupt", "count": 5, "need_content": False}
        await s.cache.put(digest(body), body, {"not_results": []})
        assert (await s.search(SearchRequest(query="corrupt"))).results == []
        assert (await s.search(SearchRequest(query="corrupt"))).meta["cache_hit"]


async def test_admin_auth_validation_redaction_and_assets(tmp_path):
    config = settings(tmp_path, admin_api_key="admin", service_api_key="training")
    async with dashboard(config, lambda r: httpx.Response(200, json={"results": []})) as (s, c):
        assert (await c.get("/dashboard")).status_code == 200
        for asset in ("dashboard.js", "dashboard.css"):
            response = await c.get("/dashboard/" + asset)
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert (await c.get("/admin/status")).status_code == 401
        c.headers["Authorization"] = "Bearer training"
        assert (await c.get("/admin/status")).status_code == 401
        c.headers["Authorization"] = "Bearer admin"
        assert (await c.get("/admin/status?minutes=10081")).status_code == 422
        response = await c.patch(
            "/admin/config", json={"deepseek_api_key": "new-secret", "upstream_qps": -1}
        )
        assert response.status_code == 422 and "new-secret" not in response.text
        assert s.settings.deepseek_api_key.get_secret_value() == "test-not-real"
        assert (
            await c.patch("/admin/config", json={"deepseek_api_key": {"bad": "secret"}})
        ).status_code == 422
        assert (await c.patch("/admin/config", json={"max_concurrency": 1})).status_code == 422
        assert (await c.patch("/admin/config", json={"active_slot": "backup"})).status_code == 422
        response = await c.patch(
            "/admin/config",
            json={"deepseek_api_key": "new-secret", "active_slot": "main", "upstream_qps": 13},
        )
        assert response.status_code == 200 and "new-secret" not in response.text
        assert s.limiter.interval == 1 / 13
        for route in ("/admin/config", "/admin/status"):
            assert "new-secret" not in (await c.get(route)).text
        assert (await c.get("/admin/status")).json()["runtime"]["main_configured"]


async def test_admin_disabled_without_dedicated_key(tmp_path):
    async with dashboard(settings(tmp_path), lambda r: None) as (_, c):
        assert (await c.get("/admin/status")).status_code == 503
        assert (await c.patch("/admin/config", json={})).status_code == 503


async def test_config_storage_failure_is_atomic(tmp_path, monkeypatch):
    async def broken(config):
        raise OSError("disk full")

    async with dashboard(settings(tmp_path, admin_api_key="admin"), lambda r: None) as (s, c):
        monkeypatch.setattr(s.ops, "save_config", broken)
        c.headers["Authorization"] = "Bearer admin"
        assert (await c.patch("/admin/config", json={"upstream_qps": 1})).status_code == 503
        assert s.settings.upstream_qps == 10000


async def test_failover_works_even_if_persistence_is_down(tmp_path, monkeypatch):
    async def broken(config):
        raise OSError("disk full")

    def upstream(r):
        return httpx.Response(
            401 if r.headers["Authorization"] == "Bearer test-not-real" else 200,
            json={"results": []},
        )

    async with running(settings(tmp_path, deepseek_backup_api_key="backup"), upstream) as s:
        monkeypatch.setattr(s.ops, "save_config", broken)
        assert (await s.search(SearchRequest(query="failover"))).results == []
        assert "telemetry_storage_unavailable" in s.ops.alerts
        assert s.active_slot == "backup"


async def test_old_inflight_failure_does_not_poison_new_configuration(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def upstream(r):
        if r.headers["Authorization"] == "Bearer test-not-real":
            entered.set()
            await release.wait()
            return httpx.Response(503)
        return httpx.Response(200, json={"results": []})

    async with running(settings(tmp_path, max_retries=0, circuit_threshold=1), upstream) as s:
        task = asyncio.create_task(s.search(SearchRequest(query="old")))
        await entered.wait()
        await s.update_runtime({"deepseek_api_key": "new"}, "main")
        release.set()
        with pytest.raises(SearchError):
            await task
        assert s.failures == 0 and "circuit_open" not in s.ops.alerts
        assert (await s.search(SearchRequest(query="new"))).results == []


async def test_cache_startup_failure_allows_live_queries(tmp_path):
    # A directory where a database file is expected simulates an unavailable volume.
    config = settings(tmp_path)
    config.cache_path.mkdir()
    async with running(config, lambda r: httpx.Response(200, json={"results": []})) as s:
        assert "cache_unavailable" in s.ops.alerts
        assert (await s.search(SearchRequest(query="live"))).results == []


async def test_telemetry_startup_failure_keeps_search_available(tmp_path):
    path = tmp_path / "unavailable"
    path.mkdir()
    config = settings(tmp_path, operations_path=path)
    async with running(config, lambda r: httpx.Response(200, json={"results": []})) as s:
        assert "telemetry_storage_unavailable" in s.ops.alerts
        assert (await s.search(SearchRequest(query="live"))).results == []
        with pytest.raises(OSError):
            await s.update_runtime({"max_retries": 0})


async def test_prune_preserves_stale_grace_and_other_namespaces(tmp_path):
    async with running(settings(tmp_path, cache_ttl=10), lambda r: None) as s:
        for name, age in (("grace", 20), ("expired", 50)):
            await s.cache.put(name, {}, {"results": []}, time.time() - age)
        assert await s.cache.prune(stale_for=30) == 1
        assert await s.cache.get("grace", stale_for=30) == {"results": []}


async def test_missing_main_uses_configured_backup(tmp_path):
    config = settings(tmp_path, deepseek_backup_api_key="backup")
    from pydantic import SecretStr

    config.deepseek_api_key = SecretStr("")
    async with running(config, lambda r: httpx.Response(200, json={"results": []})) as s:
        assert (await s.search(SearchRequest(query="backup only"))).results == []
        assert s.active_slot == "backup"


async def test_concurrent_failures_only_switch_once(tmp_path):
    ready, release = asyncio.Event(), asyncio.Event()
    main_calls = 0

    async def upstream(r):
        nonlocal main_calls
        if r.headers["Authorization"] == "Bearer test-not-real":
            main_calls += 1
            if main_calls == 4:
                ready.set()
            await release.wait()
            return httpx.Response(401)
        return httpx.Response(200, json={"results": []})

    async with running(
        settings(tmp_path, deepseek_backup_api_key="backup", max_retries=0), upstream
    ) as s:
        tasks = [
            asyncio.create_task(s.search(SearchRequest(query=f"parallel{i}"))) for i in range(4)
        ]
        await asyncio.wait_for(ready.wait(), 1)
        release.set()
        await asyncio.gather(*tasks)
        assert s.ops.totals["failovers"] == 1
        assert s.active_slot == "backup" and s.failures == 0


async def test_429_does_not_switch_credentials(tmp_path):
    async with running(
        settings(tmp_path, deepseek_backup_api_key="backup", max_retries=0),
        lambda r: httpx.Response(429),
    ) as s:
        with pytest.raises(SearchError):
            await s.search(SearchRequest(query="quota"))
        assert s.active_slot == "main"


async def test_slow_cache_write_preserves_success_within_deadline(tmp_path, monkeypatch):
    async def slow_write(*args, **kwargs):
        await asyncio.sleep(1)

    async with running(
        settings(tmp_path, request_timeout=0.05, circuit_threshold=1),
        lambda r: httpx.Response(200, json={"results": []}),
    ) as s:
        monkeypatch.setattr(s.cache, "put", slow_write)
        assert (await s.search(SearchRequest(query="slow cache"))).results == []
        assert "cache_write_unavailable" in s.ops.alerts
        assert "circuit_open" not in s.ops.alerts


async def test_retry_budget_update_during_request_is_safe(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def upstream(r):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return httpx.Response(503)

    async with running(settings(tmp_path, max_retries=1), upstream) as s:
        task = asyncio.create_task(s.search(SearchRequest(query="updating retries")))
        await entered.wait()
        await s.update_runtime({"max_retries": 0})
        release.set()
        with pytest.raises(SearchError, match="retries_exhausted"):
            await task
        assert calls == 2
        with pytest.raises(SearchError, match="retries_exhausted"):
            await s.search(SearchRequest(query="new budget"))
        assert calls == 3


async def test_dashboard_cache_counts_and_batch_accounting(tmp_path):
    config = settings(tmp_path, admin_api_key="admin", cache_ttl=10)
    async with dashboard(config, lambda r: httpx.Response(200, json={"results": []})) as (s, c):
        # Multiple namespaces and expired entries must not inflate current fresh entries.
        await s.cache.put("old", {}, {"results": []}, time.time() - 20)
        await s.cache.db.execute(
            "INSERT INTO search_cache VALUES (?, ?, ?, ?, ?)",
            ("other-provider", "other", "{}", '{"results": []}', time.time()),
        )
        body = {"queries": [{"query": "first", "span_id": 0}, {"query": "second", "span_id": 1}]}
        assert (await c.post("/v1/search/batch", json=body)).status_code == 200
        assert (await c.post("/v1/search", json={"query": "first"})).status_code == 200
        c.headers["Authorization"] = "Bearer admin"
        response = (await c.get("/admin/status")).json()
        assert response["totals"]["requests"] == 3
        assert response["totals"]["http_requests"] == 2
        assert response["totals"]["upstream_attempts"] == 2
        assert response["totals"]["cache"] == 1
        assert response["cache"]["total"] == 3
        assert response["cache"]["fresh"] == 2
        assert response["cache"]["expired"] == 1
        config.cache_ttl = 0
        s.cache.ttl = 0
        counts = await s.cache.counts()
        assert counts["fresh"] == counts["total"] == 3
        assert counts["expired"] == 0


async def test_cache_counts_failure_keeps_dashboard_available(tmp_path, monkeypatch):
    async def broken():
        raise aiosqlite.OperationalError("unavailable")

    async with dashboard(settings(tmp_path, admin_api_key="admin"), lambda r: None) as (s, c):
        monkeypatch.setattr(s.cache, "counts", broken)
        c.headers["Authorization"] = "Bearer admin"
        response = await c.get("/admin/status")
        assert response.status_code == 200
        assert response.json()["cache"] == {"available": False}


async def test_cache_write_timeout_default_and_hot_update(tmp_path, monkeypatch):
    config = settings(tmp_path, request_timeout=5)
    assert config.cache_write_timeout == 0.2
    async with dashboard(config, lambda r: httpx.Response(200, json={"results": []})) as (s, c):
        original = s.cache.put

        async def delayed(*args, **kwargs):
            await asyncio.sleep(0.12)
            await original(*args, **kwargs)

        monkeypatch.setattr(s.cache, "put", delayed)
        await s.search(SearchRequest(query="default permits over 100ms"))
        assert "cache_write_unavailable" not in s.ops.alerts
        c.headers["Authorization"] = "Bearer admin"
        # Configure authorization for this test without reading the environment.
        from pydantic import SecretStr

        config.admin_api_key = SecretStr("admin")
        for invalid in (0, -1):
            assert (
                await c.patch("/admin/config", json={"cache_write_timeout": invalid})
            ).status_code == 422
        response = await c.patch("/admin/config", json={"cache_write_timeout": 0.01})
        assert response.status_code == 200
        assert response.json()["cache_write_timeout"] == 0.01
        assert s.ops.config["cache_write_timeout"] == 0.01
        await s.search(SearchRequest(query="configured shorter timeout"))
        assert "cache_write_unavailable" in s.ops.alerts
