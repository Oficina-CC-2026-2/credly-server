from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure.settings import Settings, get_settings
from app.application.auth import Login
from app.application.tokens import AuthenticateToken
from app.application.session import GetMe, Logout, RefreshSession
from app.infrastructure.tokens import TokenService
from app.infrastructure.auth import Argon2PasswordVerifier, SqlAlchemyUserRepository
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.session import RedisTokenDenylist, SqlAlchemyUserByIdRepository
from app.presentation.http.auth import router as auth_router
from app.presentation.http.policies import router as policies_router
from app.presentation.http.invites import router as invites_router
from app.presentation.http.users import router as users_router
from app.presentation.http.routes import create_system_router
from app.presentation.http.sprint3 import tenants, categories, onboarding
from app.presentation.http.uploads import router as uploads_router
from app.presentation.http.trips import router as trips_router
from app.presentation.http.notifications import router as notifications_router
from app.presentation.http.analytics import router as analytics_router
from app.presentation.http.super_admin_dashboard import router as super_admin_dashboard_router
from app.core.object_storage import S3ReceiptStorage
from app.core.middleware.security_headers import SecurityHeadersMiddleware
from app.infrastructure.health import DependencyHealth

class _DevSqliteRateLimiter(LoginRateLimiter):
    """Fallback em memória apenas para desenvolvimento local com SQLite sem Redis."""

    def __init__(self, redis: Redis, attempts: int = 5, window_seconds: int = 900) -> None:
        super().__init__(redis, attempts=attempts, window_seconds=window_seconds)
        self._redis_offline = False

    async def transition(self, ip: str, event: str = "check") -> int:
        if self._redis_offline:
            return 0
        try:
            return await super().transition(ip, event)
        except Exception:
            self._redis_offline = True
            return 0


class _DevSqliteTokenDenylist(RedisTokenDenylist):
    """Fallback em memória apenas para desenvolvimento local com SQLite sem Redis."""

    def __init__(self, redis: Redis) -> None:
        super().__init__(redis)
        self._local_revoked: set[str] = set()
        self._redis_offline = False

    async def revoke(self, jti: str, ttl_seconds: int) -> None:
        self._local_revoked.add(jti)
        if self._redis_offline:
            return
        try:
            await super().revoke(jti, ttl_seconds)
        except Exception:
            self._redis_offline = True

    async def is_revoked(self, jti: str) -> bool:
        if jti in self._local_revoked:
            return True
        if self._redis_offline:
            return False
        try:
            return await super().is_revoked(jti)
        except Exception:
            self._redis_offline = True
            return False


def build_login(settings: Settings, sessions: async_sessionmaker | None,
                limiter: LoginRateLimiter) -> Login | None:
    if sessions is None or settings.jwt_secret is None:
        return None
    return Login(SqlAlchemyUserRepository(sessions), Argon2PasswordVerifier(),
                 TokenService(settings.jwt_secret.get_secret_value(),
                              settings.jwt_issuer, settings.jwt_audience,
                              settings.access_token_ttl_seconds,
                              settings.refresh_token_ttl_seconds), limiter)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the HTTP application and connect its concrete dependencies."""
    app_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        engine = None
        is_dev_sqlite = (
            app_settings.environment == "development"
            and "sqlite" in app_settings.async_database_url
        )
        redis = Redis.from_url(app_settings.redis_url.get_secret_value(),
                               socket_connect_timeout=1 if is_dev_sqlite else 2,
                               socket_timeout=1 if is_dev_sqlite else 2)
        application.state.login_limiter = (
            _DevSqliteRateLimiter(redis) if is_dev_sqlite else LoginRateLimiter(redis)
        )
        if app_settings.database_url:
            engine = create_async_engine(app_settings.database_url.get_secret_value(),
                                         hide_parameters=True, pool_pre_ping=True)
            application.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
        application.state.login_use_case = build_login(
            app_settings, application.state.sessions, application.state.login_limiter,
        )
        # S1-04: session use-cases (refresh, logout, /me)
        token_service = (
            TokenService(app_settings.jwt_secret.get_secret_value(),
                         app_settings.jwt_issuer, app_settings.jwt_audience,
                         app_settings.access_token_ttl_seconds,
                         app_settings.refresh_token_ttl_seconds)
            if app_settings.jwt_secret is not None else None
        )
        denylist = _DevSqliteTokenDenylist(redis) if is_dev_sqlite else RedisTokenDenylist(redis)
        application.state.refresh_use_case = (
            RefreshSession(token_service, denylist) if token_service else None
        )
        application.state.logout_use_case = (
            Logout(token_service, denylist) if token_service else None
        )
        application.state.get_me_use_case = (
            GetMe(SqlAlchemyUserByIdRepository(application.state.sessions))
            if application.state.sessions else None
        )
        application.state.dependency_health = DependencyHealth(
            app_settings, application.state.sessions, redis,
        )
        try:
            yield
        finally:
            application.state.dependency_health.close()
            await redis.aclose()
            if engine is not None:
                await engine.dispose()

    production = app_settings.environment == "production"
    application = FastAPI(
        title=app_settings.app_name,
        version=app_settings.app_version,
        lifespan=lifespan,
        docs_url=None if production else "/docs",
        redoc_url=None if production else "/redoc",
        openapi_url=None if production else "/openapi.json",
    )

    application.add_middleware(
        SecurityHeadersMiddleware,
        hsts_enabled=app_settings.security_hsts_enabled,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_origin_regex=(
            r"^http://(localhost|127\.0\.0\.1):\d+$" if not production else None
        ),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["Idempotency-Replayed"],
    )
    application.state.authenticate_token = (
        AuthenticateToken(TokenService(app_settings.jwt_secret.get_secret_value(),
                                      app_settings.jwt_issuer, app_settings.jwt_audience,
                                      app_settings.access_token_ttl_seconds,
                                      app_settings.refresh_token_ttl_seconds))
        if app_settings.jwt_secret is not None else None
    )
    application.state.settings = app_settings
    application.state.sessions = None
    application.state.login_use_case = None
    application.state.refresh_use_case = None
    application.state.logout_use_case = None
    application.state.get_me_use_case = None
    application.state.receipt_storage = S3ReceiptStorage(
        endpoint=app_settings.object_storage_endpoint,
        access_key=app_settings.object_storage_access_key,
        secret_key=app_settings.object_storage_secret_key.get_secret_value(),
        bucket=app_settings.object_storage_bucket,
        region=app_settings.object_storage_region,
        expires_in=app_settings.receipt_url_ttl_seconds,
        max_size_bytes=app_settings.receipt_max_size_bytes,
    )

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # FastAPI's default validation response includes the raw rejected input.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]})

    application.include_router(create_system_router())
    application.include_router(auth_router)
    application.include_router(policies_router)
    application.include_router(invites_router)
    application.include_router(users_router)
    application.include_router(tenants)
    application.include_router(categories)
    application.include_router(onboarding)
    application.include_router(uploads_router)
    application.include_router(trips_router)
    application.include_router(notifications_router)
    application.include_router(analytics_router)
    application.include_router(super_admin_dashboard_router)
    return application


app = create_app()
