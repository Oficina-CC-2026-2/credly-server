import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.settings import Settings, get_settings, is_public_jwt_secret
from app.application.auth import Login
from app.application.tokens import AuthenticateToken
from app.application.session import (
    REFRESH_CONSUMED, REFRESH_GRACE, REFRESH_REUSED, REFRESH_REVOKED, GetMe, Logout,
    RefreshSession, RotationResult,
)
from app.infrastructure.tokens import TokenService
from app.infrastructure.auth import Argon2PasswordVerifier, SqlAlchemyUserRepository
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.session import (
    RedisTokenDenylist, SqlAlchemyUserByIdRepository, SqlAlchemyUserSessionRepository,
)
from app.presentation.http.auth import router as auth_router
from app.presentation.http.password_reset import router as password_reset_router
from app.presentation.http.policies import router as policies_router
from app.presentation.http.invites import router as invites_router
from app.presentation.http.users import router as users_router
from app.presentation.http.privacy import router as privacy_router
from app.presentation.http.routes import create_system_router
from app.presentation.http.sprint3 import tenants, categories, onboarding
from app.presentation.http.uploads import router as uploads_router
from app.presentation.http.trips import router as trips_router
from app.presentation.http.notifications import router as notifications_router
from app.presentation.http.payments import router as payments_router
from app.presentation.http.analytics import router as analytics_router
from app.presentation.http.super_admin_dashboard import router as super_admin_dashboard_router
from app.core.object_storage import S3ReceiptStorage
from app.core.middleware.security_headers import SecurityHeadersMiddleware
from app.db.session import create_rls_engine
from app.infrastructure.health import DependencyHealth
from app.infrastructure.field_encryption import cipher_from_settings
from app.infrastructure.observability import (
    ObservabilityMiddleware,
    configure_structured_logging,
    init_sentry,
    install_metrics_endpoint,
)

class _DevSqliteRateLimiter(LoginRateLimiter):
    """Fallback em memória apenas para desenvolvimento local com SQLite sem Redis."""

    def __init__(self, redis: Redis, attempts: int = 5, window_seconds: int = 900,
                 **account_options) -> None:
        super().__init__(redis, attempts=attempts, window_seconds=window_seconds, **account_options)
        self._redis_offline = False

    async def transition(self, ip: str, event: str = "check") -> int:
        if self._redis_offline:
            return 0
        try:
            return await super().transition(ip, event)
        except Exception:
            self._redis_offline = True
            return 0

    async def check(
        self, key: str, *, namespace: str, attempts: int, window_seconds: int,
    ) -> int:
        if self._redis_offline:
            return 0
        try:
            return await super().check(
                key, namespace=namespace, attempts=attempts, window_seconds=window_seconds,
            )
        except Exception:
            self._redis_offline = True
            return 0

    async def transition_account(self, account: str, event: str = "check") -> int:
        if self._redis_offline:
            return 0
        try:
            return await super().transition_account(account, event)
        except Exception:
            self._redis_offline = True
            return 0


class _DevSqliteTokenDenylist(RedisTokenDenylist):
    """Fallback em memória apenas para desenvolvimento local com SQLite sem Redis."""

    def __init__(self, redis: Redis) -> None:
        super().__init__(redis)
        self._local_revoked: set[str] = set()
        self._local_sessions: set[str] = set()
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

    async def rotate(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
        access_token: str, refresh_token: str, grace_seconds: int,
    ) -> RotationResult:
        if session_id in self._local_sessions:
            return RotationResult(REFRESH_REVOKED)
        if not self._redis_offline:
            try:
                result = await super().rotate(
                    jti, session_id, ttl_seconds, session_ttl_seconds,
                    access_token, refresh_token, grace_seconds,
                )
            except Exception:
                self._redis_offline = True
            else:
                if result.outcome == REFRESH_CONSUMED:
                    self._local_revoked.add(jti)
                elif result.outcome != REFRESH_GRACE:
                    self._local_sessions.add(session_id)
                return result
        # Sem Redis (só neste fallback de desenvolvimento): rotação estrita em memória.
        if jti in self._local_revoked:
            self._local_sessions.add(session_id)
            return RotationResult(REFRESH_REUSED)
        self._local_revoked.add(jti)
        return RotationResult(REFRESH_CONSUMED)

    async def revoke_session(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
    ) -> None:
        self._local_revoked.add(jti)
        self._local_sessions.add(session_id)
        if self._redis_offline:
            return
        try:
            await super().revoke_session(
                jti, session_id, ttl_seconds, session_ttl_seconds,
            )
        except Exception:
            self._redis_offline = True

    async def is_session_revoked(self, session_id: str) -> bool:
        if session_id in self._local_sessions:
            return True
        if self._redis_offline:
            return False
        try:
            return await super().is_session_revoked(session_id)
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


# Os nomes abaixo precisam ser idênticos às `tags` dos routers, senão o Swagger
# mostra a tag sem descrição (tests/test_openapi_tags.py garante a correspondência).
OPENAPI_TAGS = [
    {
        "name": "Autenticação",
        "description": "Ciclo de vida de sessão: login JWT com Argon2id, renovação com refresh token, logout seguro e consulta de perfil `/auth/me`.",
    },
    {
        "name": "Viagens e despesas",
        "description": "Viagens corporativas, registro de despesas com avaliação automática de conformidade, resultado e correção manual do OCR/NFC-e, e fluxo de aprovação do gestor (individual, em lote, rejeição com motivo obrigatório).",
    },
    {
        "name": "Upload de notas",
        "description": "URLs pré-assinadas S3/MinIO para enviar e ler comprovantes (JPEG, PNG ou PDF), sempre isoladas por tenant.",
    },
    {
        "name": "Dashboard do Gestor e Módulo Preditivo",
        "description": "Agregados gerenciais em tempo real por categoria/mês, tempo médio de aprovação e projeções preditivas via Média Móvel Ponderada (WMA).",
    },
    {
        "name": "Políticas de reembolso",
        "description": "Definição de regras de teto, categorias bloqueadas, exigência de notas e simulador de despesas sem persistência.",
    },
    {
        "name": "Usuários",
        "description": "Gestão de colaboradores da empresa: convite, importação por CSV, edição, desativação e anonimização de titulares desligados (LGPD).",
    },
    {
        "name": "Privacidade (LGPD)",
        "description": "Direitos do titular: exportação em JSON de todos os dados pessoais do próprio usuário (ou, a pedido dele, pelo admin do tenant), com auditoria.",
    },
    {
        "name": "Convites",
        "description": "Emissão, reenvio e aceite de convites do primeiro Admin de cada empresa.",
    },
    {
        "name": "Tenants",
        "description": "Cadastro das empresas clientes: criação, consulta, edição e suspensão/reativação.",
    },
    {
        "name": "Categorias",
        "description": "Categorias de despesa da empresa usadas pelas viagens e pelas políticas.",
    },
    {
        "name": "Onboarding",
        "description": "Progresso do assistente de configuração inicial da empresa.",
    },
    {
        "name": "Notificações",
        "description": "Notificações internas do usuário: listagem, marcação como lida e leitura em massa.",
    },
    {
        "name": "Pagamentos e contabilidade",
        "description": "Lotes de reembolso, liquidação pelo financeiro, situação de pagamento por viagem e exportação contábil.",
    },
    {
        "name": "Dashboard Super Admin",
        "description": "Painel global da plataforma com métricas agregadas de todos os tenants e monitoramento de falhas de comprovantes.",
    },
    {
        "name": "system",
        "description": "Healthchecks liveness (`/health`) e readiness (`/health/ready`) com monitoramento ativo de Postgres, MongoDB, Redis e MinIO.",
    },
]

API_DESCRIPTION = """
## Credly API — Plataforma Corporativa de Viagens e Gestão de Despesas

Documentação OpenAPI/Swagger completa dos contratos de serviço do **Credly**.

### Como se autenticar no Swagger
1. Realize o login no endpoint **`POST /auth/login`** com suas credenciais corporativas.
2. Copie o `access_token` retornado no corpo da resposta.
3. Clique no botão **Authorize** (cadeado) no topo superior direito desta página.
4. Digite: `Bearer SEU_ACCESS_TOKEN`.
5. Clique em **Authorize** e feche o modal. Todas as chamadas protegidas respeitarão sua role e tenant!

### Isolamento Multi-Tenant
Todas as operações pertencem estritamente à empresa do usuário logado via **Row Level Security (RLS)** no PostgreSQL e validação de token JWT.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the HTTP application and connect its concrete dependencies."""
    app_settings = settings or get_settings()
    configure_structured_logging("api", app_settings.log_level)
    init_sentry(
        dsn=app_settings.sentry_dsn,
        environment=app_settings.environment,
        release=app_settings.app_version,
        traces_sample_rate=app_settings.sentry_traces_sample_rate,
    )
    if app_settings.jwt_secret is not None and is_public_jwt_secret(
        app_settings.jwt_secret.get_secret_value()
    ):  # Settings já recusa isso fora de development; aqui só avisa no ambiente local
        logging.getLogger("credly.security").warning(
            "JWT_SECRET_KEY de exemplo em uso (só development): gere um segredo próprio."
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        # LGPD: em production a API não sobe sem as chaves de cifra de CPF, telefone e chave PIX.
        cipher_from_settings(app_settings)
        engine = None
        is_dev_sqlite = (
            app_settings.environment == "development"
            and "sqlite" in app_settings.runtime_async_database_url
        )
        redis = Redis.from_url(app_settings.redis_url.get_secret_value(),
                               socket_connect_timeout=1 if is_dev_sqlite else 2,
                               socket_timeout=1 if is_dev_sqlite else 2)
        account_limits = {
            "account_attempts": app_settings.login_account_attempts,
            "account_window_seconds": app_settings.login_account_window_seconds,
            "account_backoff_seconds": app_settings.login_account_backoff_seconds,
            "account_max_backoff_seconds": app_settings.login_account_max_backoff_seconds,
        }
        application.state.login_limiter = (
            _DevSqliteRateLimiter(redis, **account_limits) if is_dev_sqlite
            else LoginRateLimiter(redis, **account_limits)
        )
        application.state.password_reset_limiter = application.state.login_limiter
        if app_settings.database_url or app_settings.uses_app_database_role:
            if app_settings.environment == "production" and not app_settings.uses_app_database_role:
                raise RuntimeError(
                    "Em production a aplicação precisa de CREDLY_APP_DATABASE_URL (papel api_user, sem "
                    "superusuário e sem BYPASSRLS); CREDLY_DATABASE_URL é só para migração e seed."
                )
            # Toda sessão da API passa pelo RLS: credencial restrita + hooks de tenant no checkout
            # (app.db.session). Login, convite e redefinição de senha, que acontecem antes de haver
            # tenant, consultam por funções SECURITY DEFINER estreitas (migração u9f4a7c1d2e8).
            engine = create_rls_engine(app_settings, hide_parameters=True)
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
        application.state.token_denylist = denylist
        application.state.refresh_use_case = (
            RefreshSession(token_service, denylist,
                           SqlAlchemyUserSessionRepository(application.state.sessions),
                           app_settings.refresh_token_ttl_seconds,
                           app_settings.auth_refresh_reuse_grace_seconds)
            if token_service and application.state.sessions else None
        )
        application.state.logout_use_case = (
            Logout(token_service, denylist, app_settings.refresh_token_ttl_seconds)
            if token_service else None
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
        description=API_DESCRIPTION,
        version=app_settings.app_version,
        openapi_tags=OPENAPI_TAGS,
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
        allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
        expose_headers=["Idempotency-Replayed", "X-Request-ID"],
    )
    application.add_middleware(ObservabilityMiddleware)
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
    application.state.password_reset_limiter = None
    application.state.refresh_use_case = None
    application.state.logout_use_case = None
    application.state.token_denylist = None
    application.state.get_me_use_case = None
    application.state.receipt_storage = S3ReceiptStorage(
        endpoint=app_settings.object_storage_endpoint,
        internal_endpoint=app_settings.object_storage_internal_endpoint,
        access_key=app_settings.object_storage_access_key,
        secret_key=app_settings.object_storage_secret_key.get_secret_value(),
        bucket=app_settings.object_storage_bucket,
        region=app_settings.object_storage_region,
        expires_in=app_settings.receipt_url_ttl_seconds,
        max_size_bytes=app_settings.receipt_max_size_bytes,
    )

    install_metrics_endpoint(application, app_settings.metrics_token, app_settings.redis_url)

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # FastAPI's default validation response includes the raw rejected input.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]})

    application.include_router(create_system_router())
    application.include_router(auth_router)
    application.include_router(password_reset_router)
    application.include_router(policies_router)
    application.include_router(invites_router)
    application.include_router(users_router)
    application.include_router(privacy_router)
    application.include_router(tenants)
    application.include_router(categories)
    application.include_router(onboarding)
    application.include_router(uploads_router)
    application.include_router(trips_router)
    application.include_router(notifications_router)
    application.include_router(payments_router)
    application.include_router(analytics_router)
    application.include_router(super_admin_dashboard_router)
    return application


app = create_app()
