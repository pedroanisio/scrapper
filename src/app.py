from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from src.api.collection_routes import router as collection_router
from src.api.crawl_routes import router as crawl_router
from src.api.extractor_routes import router as extractor_router
from src.api.ingest_routes import router as ingest_router
from src.api.interaction_routes import get_interaction_settings
from src.api.interaction_routes import router as interaction_router
from src.api.routes import router
from src.api.schedule_routes import router as schedule_router
from src.api.schemas import ReadinessResponse
from src.config import Settings, configure_logging
from src.config import settings as default_settings
from src.services.readiness import ReadinessReport, build_readiness_probe
from src.services.telemetry import metrics

type ReadinessProbe = Callable[[], Awaitable[ReadinessReport]]


def create_app(
    settings: Settings = default_settings,
    *,
    readiness_probe: ReadinessProbe | None = None,
) -> FastAPI:
    """Build the ASGI application without performing external I/O."""
    configure_logging(settings.log_level)
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Capture rendered pages and extract searchable text asynchronously.",
    )
    application.include_router(router, prefix="/api")
    application.include_router(extractor_router, prefix="/api")
    application.include_router(interaction_router, prefix="/api")
    application.include_router(schedule_router, prefix="/api")
    application.include_router(crawl_router, prefix="/api")
    application.include_router(collection_router, prefix="/api")
    application.include_router(ingest_router, prefix="/api")

    async def interaction_settings_dependency() -> Settings:
        return settings

    application.dependency_overrides[get_interaction_settings] = interaction_settings_dependency

    probe = readiness_probe or build_readiness_probe(settings)

    @application.get(
        "/health",
        response_model=ReadinessResponse,
        responses={503: {"model": ReadinessResponse}},
        tags=["system"],
    )
    async def health() -> Response:
        report = await probe()
        response = ReadinessResponse(
            status="ok" if report.ready else "degraded",
            version=settings.app_version,
            dependencies=report.dependencies,
        )
        return JSONResponse(
            status_code=200 if report.ready else 503,
            content=response.model_dump(mode="json"),
        )

    @application.get("/metrics", response_class=PlainTextResponse, tags=["system"])
    async def metrics_endpoint() -> PlainTextResponse:
        """Expose low-cardinality aggregate boundary timings."""
        return PlainTextResponse(metrics.render_prometheus())

    return application


app = create_app()
