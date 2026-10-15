from fastapi import FastAPI

from app.infrastructure.settings import Settings, get_settings
from app.presentation.http.routes import create_system_router
from app.presentation.http import user_routes
from app.presentation.http import policy_routes
from app.presentation.http import trip_routes, expense_routes

def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the HTTP application and connect its concrete dependencies."""
    app_settings = settings or get_settings()
    application = FastAPI(
        title=app_settings.app_name,
        version=app_settings.app_version,
    )
    application.include_router(create_system_router())
    application.include_router(user_routes.router)
    application.include_router(policy_routes.router)
    # Inclui as rotas das tarefas S4-02 e S4-04
    app.include_router(trip_routes.router)
    app.include_router(expense_routes.router)
    return application

app = create_app()
