from fastapi import FastAPI

from app.infrastructure.settings import Settings, get_settings
from app.presentation.http.routes import create_system_router


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the HTTP application and connect its concrete dependencies."""
    app_settings = settings or get_settings()
    application = FastAPI(
        title=app_settings.app_name,
        version=app_settings.app_version,
    )
    from app.presentation.http.test_s1_06_router import router as s1_06_router
    from app.presentation.http.test_s1_05_router import router as s1_05_router
    application.include_router(s1_06_router)
    application.include_router(s1_05_router)
    application.include_router(create_system_router())
    return application


app = create_app()
