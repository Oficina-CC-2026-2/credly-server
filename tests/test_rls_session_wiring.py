"""M1: viagens, aprovações, despesas e analytics rodam na sessão com RLS (api_user + tenant).

As rotas com dados do tenant usam o factory de `app.db.session`, que injeta `app.current_tenant` a
cada checkout. O engine do lifespan (`app.state.sessions`) também passa pelo RLS (credencial
restrita e os mesmos hooks, ver `test_rls_all_sessions.py`), mas é o das consultas de autenticação
e de usuários/convites; por isso estas rotas não podem tocá-lo. Os testes trocam o factory por
`app.state.tenant_sessions`.
"""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.middleware.tenant_context import tenant_context
from app.db import session as db_session
from app.presentation.http import analytics as analytics_module
from app.presentation.http import trips as trips_module
from trip_flow_support import ADMIN, TENANT_A, build_scenario, trip_spec


class SpyFactory:
    """Embrulha um sessionmaker e conta as sessões abertas."""

    def __init__(self, maker):
        self.maker = maker
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.maker()


def lifespan_sessions_must_not_be_used():
    raise AssertionError("a rota usou app.state.sessions em vez do factory de app.db.session")


async def scenario_without_session_override(monkeypatch):
    scenario = await build_scenario(ADMIN, {"t": trip_spec()})
    # build_scenario injeta a sessão pelo override; aqui o caminho de produção fica ativo.
    scenario.app.dependency_overrides.pop(trips_module.session)
    scenario.app.state.sessions = lifespan_sessions_must_not_be_used
    spy = SpyFactory(scenario.sessions)
    monkeypatch.setattr(trips_module, "async_session_factory", spy)
    return scenario, spy


def test_trip_and_analytics_routes_use_the_rls_session_factory_not_the_lifespan_one(monkeypatch):
    async def scenario_run():
        scenario, spy = await scenario_without_session_override(monkeypatch)
        trips = await scenario.client.get("/trips")
        assert trips.status_code == 200 and trips.json()["total"] == 1
        forecasts = await scenario.client.get("/analytics/forecasts")
        assert forecasts.status_code == 200
        assert spy.calls == 2
        await scenario.close()

    asyncio.run(scenario_run())


def test_tenant_sessions_on_app_state_replaces_the_factory(monkeypatch):
    async def scenario_run():
        scenario, module_spy = await scenario_without_session_override(monkeypatch)
        injected = SpyFactory(scenario.sessions)
        scenario.app.state.tenant_sessions = injected
        response = await scenario.client.get("/trips")
        assert response.status_code == 200
        assert injected.calls == 1 and module_spy.calls == 0
        await scenario.close()

    asyncio.run(scenario_run())


class FakeSessionContext:
    async def __aenter__(self):
        return "sessao-com-rls"

    async def __aexit__(self, *exc):
        return False


def test_analytics_session_dependency_also_skips_the_lifespan_sessions(monkeypatch):
    spy = SpyFactory(FakeSessionContext)
    monkeypatch.setattr(analytics_module, "async_session_factory", spy)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        sessions=lifespan_sessions_must_not_be_used,
    )))

    async def pick():
        return await analytics_module.get_analytics_session(request).__anext__()

    assert asyncio.run(pick()) == "sessao-com-rls"
    assert spy.calls == 1


def test_production_session_factory_is_the_one_with_the_rls_hooks():
    assert trips_module.async_session_factory is db_session.async_session_factory
    engine = db_session.async_session_factory.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("hooks de RLS só existem em PostgreSQL")
    assert event.contains(engine.sync_engine, "checkout", db_session.receive_checkout)
    assert event.contains(engine.sync_engine, "checkin", db_session.receive_checkin)


def test_trips_session_runs_as_api_user_with_the_request_tenant():
    """Com PostgreSQL de verdade: a sessão da dependência é `api_user` e carrega o tenant."""
    if db_session.engine.dialect.name != "postgresql":
        pytest.skip("exige PostgreSQL")
    who = "SELECT current_user, current_setting('app.current_tenant', true)"

    async def probe():
        # Engine do dono do schema (migração e seed): sem hooks nem papel restrito.
        bare = create_async_engine(db_session.settings.async_database_url)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            sessions=async_sessionmaker(bare, expire_on_commit=False),
        )))
        token = tenant_context.set(str(TENANT_A))
        try:
            async with request.app.state.sessions() as bare_session:
                bare_row = tuple((await bare_session.execute(text(who))).one())
            generator = trips_module.session(request)
            opened = await generator.__anext__()
            rls_row = tuple((await opened.execute(text(who))).one())
            with pytest.raises(StopAsyncIteration):
                await generator.__anext__()
            return bare_row, rls_row
        finally:
            tenant_context.reset(token)
            await bare.dispose()
            await db_session.engine.dispose()

    try:
        bare_row, rls_row = asyncio.run(probe())
    except OSError as error:  # host do banco não resolve/recusa fora do ambiente de verificação
        pytest.skip(f"PostgreSQL indisponível: {type(error).__name__}")
    assert bare_row[0] != "api_user", "o engine do dono do schema não passa por SET ROLE"
    assert rls_row == ("api_user", str(TENANT_A))
