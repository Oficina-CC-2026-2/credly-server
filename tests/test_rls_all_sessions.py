"""Toda sessão da aplicação passa pelo RLS: credencial restrita + hooks de tenant.

Não precisa de PostgreSQL: os engines são criados (a conexão é preguiçosa) e inspecionados.
O comportamento contra o banco real está em `test_rls_postgres_real.py`.

O teste de rotas é o que falha se alguma rota registrada alcançar uma sessão sem RLS: ele percorre
`app.routes`, junta o endpoint e todas as dependências de cada rota e confere cada fonte de sessão
que esse código referencia (engine ou sessionmaker de módulo, `app.state.sessions`,
`app.state.tenant_sessions`). Um engine PostgreSQL sem os hooks de `app.db.session` reprova.
"""
import ast
import asyncio
import base64
import importlib.util
import inspect
import logging
import os
import secrets
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.db import session as db_session
from app.infrastructure.settings import Settings
from app.main import create_app
from credly_test_support.routes import api_route_contexts

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
JWT = secrets.token_urlsafe(48)
OWNER_URL = "postgresql+asyncpg://credly:owner-secret@127.0.0.1:1/credly"
APP_URL = "postgresql+asyncpg://api_user:app-secret@127.0.0.1:1/credly"

ENGINE_BUILDERS = {"create_async_engine", "create_engine", "engine_from_config", "async_engine_from_config"}
OWNER_URL_ATTRIBUTES = {"database_url", "async_database_url", "sync_database_url"}

# Único código que pode abrir engine próprio: o módulo de sessões da aplicação (credencial
# restrita + hooks) e o que roda com a credencial do dono do schema (seed, provisionamento do
# papel e rotação das chaves de cifra de PII, que reescreve linhas de todos os tenants).
ENGINE_BUILDERS_ALLOWED = {
    "app/db/session.py",
    "app/db/seed.py", "app/db/seed_demo.py", "app/db/seed_notifications.py",
    "app/db/app_role.py", "app/db/rotate_pii_keys.py",
}
# Quem lê a credencial do dono: as Settings (que a definem), o seed, o provisionamento e a rotação
# de chaves. `main.py` só testa `database_url` para decidir se há banco configurado; a conexão vem de `create_rls_engine`.
OWNER_URL_ALLOWED = ENGINE_BUILDERS_ALLOWED - {"app/db/session.py"} | {
    "app/infrastructure/settings.py", "app/main.py",
}


def app_sources():
    for path in sorted(APP_ROOT.rglob("*.py")):
        yield path.relative_to(APP_ROOT.parent).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def called_names(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            yield func.id if isinstance(func, ast.Name) else getattr(func, "attr", None), node.lineno


def test_only_the_rls_module_and_owner_code_create_engines():
    offenders = [
        f"{path}:{line} {name}()"
        for path, tree in app_sources() if path not in ENGINE_BUILDERS_ALLOWED
        for name, line in called_names(tree) if name in ENGINE_BUILDERS
    ]
    assert not offenders, (
        "Engine criado fora de app/db/session.py: a sessão ficaria sem os hooks de RLS e com a "
        "credencial errada. Use create_rls_engine/create_rls_sync_engine. " + "; ".join(offenders)
    )


def test_owner_credential_is_read_only_by_settings_seed_and_role_provisioning():
    offenders = [
        f"{path}:{node.lineno} .{node.attr}"
        for path, tree in app_sources() if path not in OWNER_URL_ALLOWED
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in OWNER_URL_ATTRIBUTES
    ]
    assert not offenders, (
        "A credencial do dono do schema (CREDLY_DATABASE_URL) é só de migração e seed; a aplicação "
        "usa runtime_async_database_url. " + "; ".join(offenders)
    )


def test_runtime_url_prefers_the_app_credential_and_falls_back_to_the_owner_only_without_it():
    owner_only = Settings(database_url=OWNER_URL, app_database_url=None, _env_file=None)
    assert not owner_only.uses_app_database_role
    assert owner_only.runtime_async_database_url == OWNER_URL
    assert owner_only.runtime_sync_database_url == OWNER_URL.replace("+asyncpg", "")

    both = Settings(database_url=OWNER_URL, app_database_url=APP_URL, _env_file=None)
    assert both.uses_app_database_role
    assert both.runtime_async_database_url == APP_URL
    assert both.runtime_sync_database_url == APP_URL.replace("+asyncpg", "")
    # Migração e seed continuam na credencial do dono.
    assert both.async_database_url == OWNER_URL
    assert both.sync_database_url == OWNER_URL.replace("+asyncpg", "")

    blank = Settings(database_url=OWNER_URL, app_database_url="", _env_file=None)
    assert not blank.uses_app_database_role and blank.runtime_async_database_url == OWNER_URL


def test_create_rls_engine_uses_the_app_credential_and_installs_every_hook():
    settings = Settings(database_url=OWNER_URL, app_database_url=APP_URL, _env_file=None)
    engine = db_session.create_rls_engine(settings)
    sync_engine = db_session.create_rls_sync_engine(settings)
    for built in (engine.sync_engine, sync_engine):
        assert built.url.username == "api_user"
        assert db_session.has_rls_hooks(built)
    raw = create_async_engine(OWNER_URL)
    assert not db_session.has_rls_hooks(raw.sync_engine)
    # SQLite (testes) não tem RLS: nunca é tratado como engine sem proteção.
    assert db_session.has_rls_hooks(create_async_engine("sqlite+aiosqlite://").sync_engine)


# --- rotas registradas -------------------------------------------------------------------------

SESSION_ATTRIBUTES = ("sessions", "tenant_sessions")


def route_callables(app: FastAPI):
    def walk(dependant):
        if dependant.call is not None:
            yield dependant.call
        for child in dependant.dependencies:
            yield from walk(child)

    for route in api_route_contexts(app):
        seen = set()
        for call in (route.endpoint, *walk(route.dependant)):
            if id(call) not in seen:
                seen.add(id(call))
                yield route, call


def referenced(call):
    """Nomes globais e atributos que o código do callable usa."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(call)))
    except (OSError, TypeError, SyntaxError):
        return {}, set()
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    scope = getattr(inspect.unwrap(call), "__globals__", {})
    return {name: scope[name] for name in names if name in scope}, attributes


def bound_engine(source):
    if isinstance(source, (AsyncEngine, Engine)):
        return source
    if isinstance(source, (async_sessionmaker, sessionmaker)):
        bind = source.kw.get("bind")
        return bind if isinstance(bind, (AsyncEngine, Engine)) else None
    return None


def rls_violations(app: FastAPI) -> list[str]:
    """Rotas que alcançam uma fonte de sessão sem RLS (engine PostgreSQL sem os hooks)."""
    problems = []
    for route, call in route_callables(app):
        names, attributes = referenced(call)
        sources = dict(names)
        for attribute in attributes.intersection(SESSION_ATTRIBUTES):
            if getattr(app.state, attribute, None) is not None:
                sources[f"app.state.{attribute}"] = getattr(app.state, attribute)
        for label, source in sources.items():
            engine = bound_engine(source)
            if engine is not None:
                sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
                if not db_session.has_rls_hooks(sync_engine):
                    problems.append(f"{route.methods} {route.path} -> {call.__name__} usa {label} sem RLS")
    return problems


def run_lifespan(settings: Settings):
    app = create_app(settings)

    async def scenario(check):
        async with app.router.lifespan_context(app):
            return check(app)

    return app, scenario


def postgres_settings(**overrides) -> Settings:
    return Settings(jwt_secret=JWT, database_url=OWNER_URL, app_database_url=APP_URL,
                    environment="development", _env_file=None, **overrides)


def test_every_registered_route_reaches_the_database_only_through_rls_sessions():
    app, scenario = run_lifespan(postgres_settings())

    def check(running_app):
        sessions = running_app.state.sessions
        assert sessions is not None
        engine = bound_engine(sessions)
        assert engine.sync_engine.url.username == "api_user"
        assert db_session.has_rls_hooks(engine.sync_engine)
        assert len(list(route_callables(running_app))) > 50  # percorreu a API de verdade
        return rls_violations(running_app)

    assert asyncio.run(scenario(check)) == []


def load_module(tmp_path, name, source):
    path = tmp_path / f"{name}.py"
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_route_check_fails_for_a_route_with_a_session_outside_rls(tmp_path):
    """Controle negativo: o teste acima só vale se ele de fato reprova uma rota assim."""
    module = load_module(tmp_path, "rogue_routes", f"""
        from fastapi import APIRouter, Depends, Request
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        raw_engine = create_async_engine("{OWNER_URL}")
        raw_sessions = async_sessionmaker(raw_engine, expire_on_commit=False)
        router = APIRouter()

        async def rogue_session():
            async with raw_sessions() as session:
                yield session

        @router.get("/rogue")
        async def rogue(session=Depends(rogue_session)):
            return {{}}

        @router.get("/rogue-state")
        async def rogue_state(request: Request):
            async with request.app.state.sessions() as session:
                return {{}}
    """)
    app = FastAPI()
    app.include_router(module.router)
    app.state.sessions = async_sessionmaker(create_async_engine(OWNER_URL), expire_on_commit=False)
    problems = rls_violations(app)
    assert any("/rogue " in item and "rogue_session usa raw_sessions" in item for item in problems), problems
    assert any("/rogue-state" in item and "app.state.sessions" in item for item in problems), problems

    # O mesmo app com o sessionmaker de verdade (com hooks) passa.
    app.state.sessions = async_sessionmaker(
        db_session.create_rls_engine(postgres_settings()), expire_on_commit=False,
    )
    assert [item for item in rls_violations(app) if "app.state.sessions" in item] == []


# --- credencial restrita em production -----------------------------------------------------------

def _pii_keys() -> dict[str, str]:
    """Em production a API também exige as chaves de cifra de PII (LGPD); aqui só valem para subir."""
    new_key = lambda: base64.urlsafe_b64encode(os.urandom(32)).decode()  # noqa: E731
    return {"pii_encryption_keys": f"k1:{new_key()}", "pii_blind_index_key": new_key()}


def test_production_refuses_to_start_without_the_app_credential():
    production = Settings(jwt_secret=JWT, database_url=OWNER_URL, app_database_url=None,
                          environment="production", _env_file=None, **_pii_keys())
    _, scenario = run_lifespan(production)
    with pytest.raises(RuntimeError, match="CREDLY_APP_DATABASE_URL"):
        asyncio.run(scenario(lambda app: None))

    with_app_role = Settings(jwt_secret=JWT, database_url=OWNER_URL, app_database_url=APP_URL,
                             environment="production", _env_file=None, **_pii_keys())
    _, scenario = run_lifespan(with_app_role)
    assert asyncio.run(scenario(lambda app: app.state.sessions is not None)) is True


class FakeCursor:
    """Cursor que responde ao que `receive_connect` pergunta: papel de login, pid e (opcional) a chave do RLS."""

    def __init__(self, connection):
        self.connection = connection
        self.row = None

    def execute(self, statement, *args):
        self.connection.statements.append(statement)
        if "FROM pg_roles" in statement:
            self.row = self.connection.login_row
        elif "to_regprocedure" in statement:
            self.row = (self.connection.hardened,)
        elif "credly_rls_tenant()" in statement:
            self.row = (self.connection.tenant_answer,)
        else:
            self.row = None

    def fetchone(self):
        return self.row

    def close(self):
        pass


class FakeConnection:
    """`hardened`: o banco já tem a migração do RLS endurecido; `tenant_answer`: o que a função responde."""

    def __init__(self, login_row, *, hardened=False, tenant_answer="probe"):
        self.login_row = login_row
        self.hardened = hardened
        self.tenant_answer = tenant_answer
        self.statements = []
        self.rolled_back = False

    def cursor(self):
        return FakeCursor(self)

    def rollback(self):
        self.rolled_back = True


@pytest.fixture
def environment(monkeypatch):
    def use(name):
        monkeypatch.setattr(db_session, "get_settings",
                            lambda: SimpleNamespace(environment=name))
    return use


def test_a_privileged_login_role_is_refused_in_production(environment):
    environment("production")
    record = SimpleNamespace(info={})
    with pytest.raises(RuntimeError, match="superusuário ou tem BYPASSRLS"):
        db_session.receive_connect(FakeConnection((True, "credly", 4242)), record)


def test_a_privileged_login_role_only_warns_in_development(environment, caplog):
    environment("development")
    record = SimpleNamespace(info={})
    with caplog.at_level(logging.WARNING, logger="credly.security"):
        db_session.receive_connect(FakeConnection((True, "credly", 4242)), record)
    assert "SET ROLE" in caplog.text and record.info["credly_login_role"] == "credly"


def test_the_restricted_role_connects_in_production_without_noise(environment, caplog):
    environment("production")
    record = SimpleNamespace(info={})
    connection = FakeConnection((False, "api_user", 4242))
    with caplog.at_level(logging.WARNING, logger="credly.security"):
        db_session.receive_connect(connection, record)
    assert caplog.text == "" and connection.rolled_back
