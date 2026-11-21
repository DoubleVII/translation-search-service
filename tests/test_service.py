import asyncio
import json
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from pydantic import ValidationError

from translation_search.app import create_app
from translation_search.cache import digest
from translation_search.config import Settings
from translation_search.filtering import LeakFilter
from translation_search.models import SearchRequest
from translation_search.service import SearchError, SearchService, retry_after


def settings(tmp_path, **kwargs):
    return Settings(
        _env_file=None,
        deepseek_api_key="test-not-real",
        cache_path=tmp_path / "cache.sqlite3",
        upstream_qps=10000,
        retry_base=0.001,
        retry_max=0.002,
        **kwargs,
    )


@asynccontextmanager
async def running(config, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = SearchService(config, client)
        await service.open()
        try:
            yield service
        finally:
            await service.close()


@pytest.mark.parametrize("query", ["", "  ", "x" * 129, "term site:example.org", "word lang:zh"])
def test_invalid_query(query):
    with pytest.raises(ValidationError):
        SearchRequest(query=query)


def test_strict_parameters():
    for fields in ({"need_content": "false"}, {"count": 50}, {"span_id": True}):
        with pytest.raises(ValidationError):
            SearchRequest(query="What does this mean?", **fields)
    assert SearchRequest(query="  这个词是什么意思？  ").query == "这个词是什么意思？"


def test_filter_full_text_and_metadata():
    source = "An unusually distinctive source sentence " * 5
    filter_ = LeakFilter([{"src_text": source}])
    kept, removed = filter_.apply(
        [
            {"url": "https://host/wmt%32%34pp"},
            {"content": "x " * 8000 + source.upper().replace(" ", "\n")},
            {"url": "https://dictionary.org", "summary": "definition", "authority": 0},
        ]
    )
    assert len(removed) == 2
    assert kept == [{"url": "https://dictionary.org", "summary": "definition", "authority": 0}]


async def test_different_keys_overlap_and_same_key_coalesces(tmp_path):
    calls, active, peak = 0, 0, 0

    async def upstream(request):
        nonlocal calls, active, peak
        calls += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return httpx.Response(200, json={"results": []})

    async with running(settings(tmp_path), upstream) as service:
        queries = [SearchRequest(query=f"What is term {i % 5}?") for i in range(50)]
        results = await asyncio.gather(*(service.search(q) for q in queries))
        assert calls == 5 and peak == 5
        assert sum(r.meta["coalesced"] for r in results) == 45


async def test_persistent_cache_refilters_and_content_is_separate(tmp_path):
    source = "A distinctive benchmark source with enough text for matching. " * 3
    calls = 0

    def upstream(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"results": [{"summary": source}]})

    config = settings(tmp_path)
    query = SearchRequest(query="What does this term mean?")
    async with running(config, upstream) as service:
        assert len((await service.search(query)).results) == 1
        await service.search(SearchRequest(query=query.query, need_content=True))
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps([{"src_text": source}]))
    config.leakage_corpus = corpus
    async with running(config, upstream) as service:
        result = await service.search(query)
        assert result.meta["cache_hit"] and result.filtered_count == 1
        assert not result.results and calls == 2


async def test_retry_after_429_and_5xx(tmp_path):
    statuses = iter([429, 503, 200])

    def upstream(request):
        status = next(statuses)
        return httpx.Response(status, headers={"Retry-After": "0.01"}, json={"results": []})

    async with running(settings(tmp_path), upstream) as service:
        result = await service.search(SearchRequest(query="Meaning?"))
        assert [a["status"] for a in result.meta["http_attempts"]] == [429, 503, 200]
    assert retry_after("not-a-date") == 0
    assert retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
async def test_permanent_errors_are_not_retried_or_cached(tmp_path, status):
    calls = 0

    def upstream(request):
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"error": "secret upstream body"})

    async with running(settings(tmp_path), upstream) as service:
        for _ in range(2):
            with pytest.raises(SearchError) as error:
                await service.search(SearchRequest(query="Meaning?"))
            assert error.value.upstream_status == status
        assert calls == 2


async def test_transport_retries_exhaustion_and_invalid_json(tmp_path):
    calls = 0

    def disconnected(request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("connection lost")

    async with running(settings(tmp_path, max_retries=2), disconnected) as service:
        with pytest.raises(SearchError, match="retries_exhausted"):
            await service.search(SearchRequest(query="Meaning?"))
        assert calls == 3
    async with running(settings(tmp_path), lambda r: httpx.Response(200, json={})) as service:
        with pytest.raises(SearchError, match="invalid_upstream_response"):
            await service.search(SearchRequest(query="Meaning?"))


async def test_overload_and_shared_cancellation(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def upstream(request):
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"results": []})

    async with running(settings(tmp_path, max_pending=1), upstream) as service:
        query = SearchRequest(query="Meaning?")
        first = asyncio.create_task(service.search(query))
        await entered.wait()
        second = asyncio.create_task(service.search(query))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(SearchError, match="queue_full"):
            await service.search(SearchRequest(query="Different meaning?"))
        release.set()
        assert (await second).meta["coalesced"]
        assert not service.tasks


async def test_deadline_cleans_up_tasks(tmp_path):
    async def upstream(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"results": []})

    async with running(settings(tmp_path, request_timeout=0.02), upstream) as service:
        with pytest.raises(SearchError, match="deadline_exceeded"):
            await service.search(SearchRequest(query="Meaning?"))
        assert not service.tasks


async def test_cache_import_ttl_and_prune(tmp_path):
    async with running(settings(tmp_path, cache_ttl=10), lambda r: None) as service:
        body = {"query": "Old meaning?", "count": 5, "need_content": False}
        row = {
            "key": digest(body),
            "request": body,
            "response": {"results": []},
            "time": time.time() - 20,
        }
        path = tmp_path / "pilot.jsonl"
        path.write_text(json.dumps(row) + "\n")
        assert await service.cache.import_jsonl(path) == 1
        assert await service.cache.get(row["key"]) is None
        assert await service.cache.prune() == 1
        row["key"] = "invalid"
        path.write_text(json.dumps(row))
        with pytest.raises(ValueError, match="Invalid pilot cache key"):
            await service.cache.import_jsonl(path)


async def test_http_auth_batch_validation_partial_errors_and_metrics(tmp_path):
    calls = 0

    def upstream(request):
        nonlocal calls
        calls += 1
        if json.loads(request.content)["query"] == "Fail?":
            return httpx.Response(401)
        return httpx.Response(200, json={"results": []})

    config = settings(tmp_path, service_api_key="local-secret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        service = SearchService(config, provider)
        app = create_app(config, service)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post("/v1/search", json={"query": "Meaning?"})).status_code == 401
            client.headers["Authorization"] = "Bearer local-secret"
            bad = {"queries": [{"span_id": 0, "query": "Meaning?"}] * 2}
            assert (await client.post("/v1/search/batch", json=bad)).status_code == 422
            assert calls == 0
            body = {
                "queries": [{"span_id": 0, "query": "Meaning?"}, {"span_id": 1, "query": "Fail?"}]
            }
            response = await client.post("/v1/search/batch", json=body)
            assert response.status_code == 200
            rows = response.json()["results_by_span"]
            assert rows[0]["results"] == [] and rows[1]["error"]["upstream_status"] == 401
            assert "search_upstream_attempts_total" in (await client.get("/metrics")).text
            assert (await client.get("/readyz")).json()["upstream_configured"]


async def test_attempts_are_rate_limited(tmp_path):
    starts = []

    def upstream(request):
        starts.append(time.monotonic())
        return httpx.Response(200, json={"results": []})

    config = settings(tmp_path)
    config.upstream_qps = 50
    async with running(config, upstream) as service:
        await asyncio.gather(
            *(service.search(SearchRequest(query=f"Meaning {i}?")) for i in range(4))
        )
    assert all(b - a >= 0.018 for a, b in zip(starts, starts[1:], strict=False))


def test_blank_optional_env_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TS_LEAKAGE_CORPUS=\nTS_DEEPSEEK_API_KEY=\n")
    config = Settings(_env_file=env)
    assert config.leakage_corpus is None
    assert config.deepseek_api_key.get_secret_value() == ""
