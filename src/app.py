from fastapi import FastAPI

from src.api.crawl_routes import router as crawl_router
from src.api.extractor_routes import router as extractor_router
from src.api.interaction_routes import get_interaction_settings
from src.api.interaction_routes import router as interaction_router
from src.api.routes import router
from src.api.schedule_routes import router as schedule_router
from src.api.schemas import HealthResponse
from src.config import Settings, configure_logging
from src.config import settings as default_settings


def create_app(settings: Settings = default_settings) -> FastAPI:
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

    async def interaction_settings_dependency() -> Settings:
        return settings

    application.dependency_overrides[get_interaction_settings] = interaction_settings_dependency

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(version=settings.app_version)

    return application


app = create_app()
