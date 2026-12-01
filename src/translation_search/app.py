import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import aiosqlite
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import ConfigDict, SecretStr, ValidationError, create_model

from .config import Settings
from .models import BatchRequest, BatchResponse, SearchRequest, SearchResponse
from .operations import HOT_FIELDS
from .service import SearchError, SearchService

RuntimeUpdate = create_model(
    "RuntimeUpdate",
    __config__=ConfigDict(extra="forbid", allow_inf_nan=False),
    **{name: (Settings.model_fields[name].rebuild_annotation(), None) for name in HOT_FIELDS},
    active_slot=(Literal["main", "backup"] | None, None),
)


def create_app(settings: Settings | None = None, service: SearchService | None = None) -> FastAPI:
    settings = settings or (service.settings if service else Settings())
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

    async def admin_authorize(authorization: str | None = Header(None)):
        key = settings.admin_api_key.get_secret_value()
        if not key:
            raise HTTPException(503, "Set TS_ADMIN_API_KEY to enable administration")
        if not secrets.compare_digest((authorization or "").encode(), ("Bearer " + key).encode()):
            raise HTTPException(
                401, "Invalid administrator key", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default response includes rejected input, which can contain API keys.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": e["loc"], "type": e["type"], "msg": "Invalid value"}
                    for e in exc.errors()
                ]
            },
        )

    @app.middleware("http")
    async def security_and_traffic(request: Request, call_next):
        is_search = request.url.path in ("/v1/search", "/v1/search/batch")
        if is_search:
            service.ops.record("http_requests")
        response = await call_next(request)
        if is_search and response.status_code >= 400:
            service.ops.record("http_errors")
            service.ops.event("search_http_error", status=response.status_code)
        if request.url.path.startswith(("/admin/", "/dashboard")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
        return response

    @app.get("/dashboard", include_in_schema=False)
    async def dashboard():
        return FileResponse(Path(__file__).parent / "static" / "dashboard.html")

    @app.get("/dashboard/{asset}", include_in_schema=False)
    async def dashboard_asset(asset: Literal["dashboard.js", "dashboard.css"]):
        return FileResponse(Path(__file__).parent / "static" / asset)

    @app.get("/admin/status", dependencies=[Depends(admin_authorize)])
    async def admin_status(minutes: int = Query(60, ge=1, le=10080)):
        cache = await service.cache_status()
        return {
            **service.ops.snapshot(minutes),
            "cache": cache,
            "runtime": service.runtime_status(),
            "balances": service.balance.snapshot(),
            "pending": len(service.tasks),
            "max_pending": settings.max_pending,
            "status": "degraded" if service.ops.alerts else "ok",
        }

    @app.get("/admin/config", dependencies=[Depends(admin_authorize)])
    async def admin_config():
        return service.runtime_status()

    @app.patch("/admin/config", dependencies=[Depends(admin_authorize)])
    async def update_config(update: RuntimeUpdate):
        values = update.model_dump(exclude_unset=True)
        slot = values.pop("active_slot", None)
        values = {
            k: v.get_secret_value() if isinstance(v, SecretStr) else v for k, v in values.items()
        }
        try:
            return await service.update_runtime(values, slot)
        except (ValidationError, ValueError):
            raise HTTPException(422, "Invalid runtime configuration") from None
        except (aiosqlite.Error, OSError):
            service.ops.alert("telemetry_storage_unavailable")
            raise HTTPException(503, "Configuration was not applied: storage unavailable") from None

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
        try:
            await service.cache.get("readiness-check")
            service.ops.resolve("cache_unavailable")
        except (aiosqlite.Error, OSError, AttributeError, ValueError):
            service.ops.alert("cache_unavailable")
        return {
            "status": "degraded" if service.ops.alerts else "ok",
            "upstream_configured": service.runtime_status()[
                "main_configured" if service.active_slot == "main" else "backup_configured"
            ],
            "circuit": service.runtime_status()["circuit"],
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
