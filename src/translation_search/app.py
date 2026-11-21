import asyncio
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .config import Settings
from .models import BatchRequest, BatchResponse, SearchRequest, SearchResponse
from .service import SearchError, SearchService


def create_app(settings: Settings | None = None, service: SearchService | None = None) -> FastAPI:
    settings = settings or Settings()
    service = service or SearchService(settings)

    @asynccontextmanager
    async def lifespan(app):
        await service.open()
        try:
            yield
        finally:
            await service.close()

    app = FastAPI(title="Translation Search Service", version="0.1.0", lifespan=lifespan)
    app.state.service = service

    async def authorize(authorization: str | None = Header(None)):
        key = settings.service_api_key.get_secret_value()
        if key and not secrets.compare_digest(
            (authorization or "").encode(), ("Bearer " + key).encode()
        ):
            raise HTTPException(
                401, "Invalid service API key", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.exception_handler(SearchError)
    async def search_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "upstream_status": exc.upstream_status,
                }
            },
            headers={"Retry-After": "1"} if exc.status == 503 else None,
        )

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz", dependencies=[Depends(authorize)])
    async def ready():
        await service.cache.get("readiness-check")
        return {
            "status": "ok",
            "upstream_configured": bool(settings.deepseek_api_key.get_secret_value()),
            "corpus_filter_enabled": settings.leakage_corpus is not None,
        }

    @app.get("/metrics", dependencies=[Depends(authorize)])
    async def metrics():
        return Response(
            generate_latest(service.metrics.registry), headers={"Content-Type": CONTENT_TYPE_LATEST}
        )

    @app.post("/v1/search", response_model=SearchResponse, dependencies=[Depends(authorize)])
    async def search(request: SearchRequest):
        return await service.search(request)

    @app.post("/v1/search/batch", response_model=BatchResponse, dependencies=[Depends(authorize)])
    async def batch(request: BatchRequest):
        if len(request.queries) > settings.max_batch:
            raise HTTPException(422, f"At most {settings.max_batch} queries per batch")
        ids = [query.span_id for query in request.queries]
        if any(i is None for i in ids) or len(set(ids)) != len(ids):
            raise HTTPException(422, "Batch requires a unique span_id for every query")

        async def one(query):
            try:
                result = await service.search(query)
                return {"span_id": query.span_id, **result.model_dump()}
            except SearchError as exc:
                return {
                    "span_id": query.span_id,
                    "error": {
                        "code": exc.code,
                        "status": exc.status,
                        "upstream_status": exc.upstream_status,
                    },
                }

        # Preserve input order; one failed span does not discard evidence for the other spans.
        return BatchResponse(
            results_by_span=await asyncio.gather(*(one(query) for query in request.queries))
        )

    return app
