"""Testes da Sprint 6: S6-05 (Dados de demonstração), S6-06 (Dashboard do gestor) e Módulo Preditivo."""
from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.db.postgres.models import (
    Base,
    CategorySpendForecast,
    Expense,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.db.seed import DEMO_MONTHS, seed_demo_data
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import Settings
from app.infrastructure.tokens import TokenService
from app.main import create_app
from app.modules.analytics.service import (
    calculate_weighted_moving_average,
    forecast_weighted_moving_average_series,
)
from app.modules.analytics.worker import (
    calculate_category_forecasts,
    configure_analytics_beat_schedule,
)
from app.modules.ocr.worker import celery_app

TENANT_A_ID = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
TENANT_B_ID = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")
ADMIN_A_ID = UUID("00000000-0000-0000-0000-000000000101")
FINANCEIRO_A_ID = UUID("00000000-0000-0000-0000-000000000102")
COLAB_A_ID = UUID("00000000-0000-0000-0000-000000000103")
ADMIN_B_ID = UUID("00000000-0000-0000-0000-000000000201")

JWT_SECRET = "s6-analytics-test-secret-with-32-chars-minimum"


def _make_token(user_id: UUID, tenant_id: UUID | None, role: str) -> str:
    service = TokenService(JWT_SECRET)
    return service.create_access_token(
        AuthenticatedUser(id=user_id, tenant_id=tenant_id, role=role)
    )


def test_s6_weighted_moving_average_calculation() -> None:
    # Pesos 1..6 (soma = 21) para Hospedagem da Empresa A:
    # [1200, 1350, 1420, 1500, 1650, 1800]
    # Numerador: 1*1200 + 2*1350 + 3*1420 + 4*1500 + 5*1650 + 6*1800 = 33210
    # 33210 / 21 = 1581.42857... -> 1581.43
    hospedagem_a = [
        Decimal("1200.00"),
        Decimal("1350.00"),
        Decimal("1420.00"),
        Decimal("1500.00"),
        Decimal("1650.00"),
        Decimal("1800.00"),
    ]
    wma = calculate_weighted_moving_average(hospedagem_a)
    assert wma == Decimal("1581.43")

    series = forecast_weighted_moving_average_series(
        hospedagem_a, window_months=6, horizon_months=3
    )
    assert len(series) == 3
    assert series[0] == Decimal("1581.43")
    assert all(val > Decimal("0.00") for val in series)


def test_s6_05_demo_seed_is_idempotent_and_has_no_real_pii(tmp_path) -> None:
    async def _run() -> None:
        db_file = tmp_path / "s6_05_seed.db"
        sync_engine = create_engine(f"sqlite:///{db_file}")
        Base.metadata.create_all(sync_engine)
        sync_engine.dispose()
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

        session_maker = async_sessionmaker(engine, expire_on_commit=False)

        # Primeira execução do seed S6-05
        async with session_maker() as session:
            await seed_demo_data(session)
            await session.commit()

            tenant_count_1 = await session.scalar(select(func.count()).select_from(Tenant))
            user_count_1 = await session.scalar(select(func.count()).select_from(User))
            policy_count_1 = await session.scalar(
                select(func.count()).select_from(ReimbursementPolicy)
            )
            trip_count_1 = await session.scalar(select(func.count()).select_from(Trip))
            expense_count_1 = await session.scalar(select(func.count()).select_from(Expense))
            forecast_count_1 = await session.scalar(
                select(func.count()).select_from(CategorySpendForecast)
            )

        # Segunda execução (idempotência: pode ser repetido sem duplicar dados)
        async with session_maker() as session:
            await seed_demo_data(session)
            await session.commit()

            tenant_count_2 = await session.scalar(select(func.count()).select_from(Tenant))
            user_count_2 = await session.scalar(select(func.count()).select_from(User))
            policy_count_2 = await session.scalar(
                select(func.count()).select_from(ReimbursementPolicy)
            )
            trip_count_2 = await session.scalar(select(func.count()).select_from(Trip))
            expense_count_2 = await session.scalar(select(func.count()).select_from(Expense))
            forecast_count_2 = await session.scalar(
                select(func.count()).select_from(CategorySpendForecast)
            )

            assert tenant_count_1 == tenant_count_2 == 2
            assert user_count_1 == user_count_2 == 7
            assert policy_count_1 == policy_count_2 == 2
            assert trip_count_1 == trip_count_2
            assert expense_count_1 == expense_count_2
            assert forecast_count_1 == forecast_count_2

            # Verifica 6 meses de viagens encerradas e aprovadas para cada tenant
            for t_id in (TENANT_A_ID, TENANT_B_ID):
                approved_trips = (
                    await session.scalars(
                        select(Trip).where(
                            Trip.tenant_id == t_id,
                            Trip.status == TripStatus.encerrada,
                            Trip.approval_status == "aprovada",
                        )
                    )
                ).all()
                months_covered = {
                    (t.start_date.year, t.start_date.month) for t in approved_trips
                }
                assert months_covered == set(DEMO_MONTHS)
                assert len(approved_trips) == 6

            # Verifica ausência de dados pessoais reais (nenhum CPF ou telefone real)
            users = (await session.scalars(select(User))).all()
            for u in users:
                assert u.cpf is None
                assert u.phone is None
                assert u.email.endswith(("@credly.com", "@empresaa.com", "@empresab.com"))

        await engine.dispose()

    asyncio.run(_run())


def test_s6_celery_beat_job_saves_forecasts_in_postgres(tmp_path) -> None:
    # Valida configuração do Celery Beat
    schedule = configure_analytics_beat_schedule()
    assert "calculate-category-spend-forecasts-daily" in schedule
    beat_entry = schedule["calculate-category-spend-forecasts-daily"]
    assert beat_entry["task"] == "analytics.calculate_category_forecasts"
    assert "analytics.calculate_category_forecasts" in celery_app.tasks

    db_file = tmp_path / "s6_beat.db"
    sync_engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(sync_engine)
    sync_session_maker = sessionmaker(bind=sync_engine, expire_on_commit=False)

    # Popula banco com o seed S6-05 e limpa previsões para testar o job do Celery Beat isoladamente
    import asyncio

    async def _prepare() -> None:
        async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        maker = async_sessionmaker(async_engine, expire_on_commit=False)
        async with maker() as s:
            await seed_demo_data(s)
            existing = (await s.scalars(select(CategorySpendForecast))).all()
            for item in existing:
                await s.delete(item)
            await s.commit()
        await async_engine.dispose()

    asyncio.run(_prepare())

    with sync_session_maker() as s:
        assert s.scalar(select(func.count()).select_from(CategorySpendForecast)) == 0

    result = calculate_category_forecasts(
        reference_month="2026-10-01",
        window_months=6,
        horizon_months=3,
        session_factory=sync_session_maker,
    )
    assert result["status"] == "completed"
    assert result["method"] == "weighted_moving_average"
    assert result["forecasts_saved"] == 30  # 2 tenants * 5 categorias * 3 meses

    with sync_session_maker() as s:
        hosp_nov_a = s.scalar(
            select(CategorySpendForecast).where(
                CategorySpendForecast.tenant_id == TENANT_A_ID,
                CategorySpendForecast.category_name == "Hospedagem",
                CategorySpendForecast.forecast_month == date(2026, 11, 1),
            )
        )
        assert hosp_nov_a is not None
        assert Decimal(str(hosp_nov_a.predicted_amount)) == Decimal("1581.43")

        hosp_nov_b = s.scalar(
            select(CategorySpendForecast).where(
                CategorySpendForecast.tenant_id == TENANT_B_ID,
                CategorySpendForecast.category_name == "Hospedagem",
                CategorySpendForecast.forecast_month == date(2026, 11, 1),
            )
        )
        assert hosp_nov_b is not None
        # Empresa B Hospedagem: [900, 950, 1020, 1100, 1180, 1260] -> 23720 / 21 = 1129.52
        assert Decimal(str(hosp_nov_b.predicted_amount)) == Decimal("1129.52")

    sync_engine.dispose()


def test_s6_06_manager_dashboard_and_tenant_isolation(tmp_path, monkeypatch) -> None:
    db_file = tmp_path / "s6_06_dashboard.db"
    sync_engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(sync_engine)
    sync_engine.dispose()
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    async def _setup() -> async_sessionmaker:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            await seed_demo_data(session)
            await session.commit()
        return maker

    session_maker = asyncio.run(_setup())
    monkeypatch.setattr("app.presentation.http.analytics.async_session_factory", session_maker)

    settings = Settings(
        _env_file=None,
        environment="test",
        jwt_secret=JWT_SECRET,
        redis_url="redis://localhost:6379/0",
    )
    app = create_app(settings)
    app.state.sessions = session_maker

    token_admin_a = _make_token(ADMIN_A_ID, TENANT_A_ID, UserRole.admin.value)
    token_fin_a = _make_token(FINANCEIRO_A_ID, TENANT_A_ID, UserRole.financeiro.value)
    token_colab_a = _make_token(COLAB_A_ID, TENANT_A_ID, UserRole.colaborador.value)
    token_admin_b = _make_token(ADMIN_B_ID, TENANT_B_ID, UserRole.admin.value)

    client = TestClient(app)

    # Sem token -> 401
    unauth = client.get("/analytics/dashboard")
    assert unauth.status_code == 401

    # Colaborador -> 403
    forbidden = client.get(
        "/analytics/dashboard",
        headers={"Authorization": f"Bearer {token_colab_a}"},
    )
    assert forbidden.status_code == 403

    # Gestor Admin da Empresa A -> só vê dados da Empresa A
    resp_a = client.get(
        "/analytics/dashboard",
        headers={"Authorization": f"Bearer {token_admin_a}"},
    )
    assert resp_a.status_code == 200
    data_a = resp_a.json()
    assert data_a["tenant_id"] == str(TENANT_A_ID)
    assert data_a["pending_approval_count"] == 2
    assert data_a["approved_trips_count"] == 6
    assert data_a["average_approval_time_hours"] == 7.0
    assert len(data_a["spending_by_month"]) == 6
    assert len(data_a["spending_by_category"]) == 5
    assert Decimal(data_a["total_spent"]) == Decimal("16480.00")

    # Previsão por categoria no dashboard da Empresa A
    hosp_forecast_a = next(
        item
        for item in data_a["forecast_by_category"]
        if item["category_name"] == "Hospedagem"
    )
    assert Decimal(hosp_forecast_a["next_month_predicted_amount"]) == Decimal("1581.43")
    assert len(hosp_forecast_a["predictions"]) == 3

    # Financeiro da Empresa A também tem acesso de gestor
    resp_fin_a = client.get(
        "/analytics/forecasts",
        headers={"Authorization": f"Bearer {token_fin_a}"},
    )
    assert resp_fin_a.status_code == 200
    assert len(resp_fin_a.json()) == 5

    # Gestor Admin da Empresa B -> só vê dados da Empresa B (isolamento estrito de tenant)
    resp_b = client.get(
        "/analytics/dashboard",
        headers={"Authorization": f"Bearer {token_admin_b}"},
    )
    assert resp_b.status_code == 200
    data_b = resp_b.json()
    assert data_b["tenant_id"] == str(TENANT_B_ID)
    assert data_b["pending_approval_count"] == 1
    assert data_b["approved_trips_count"] == 6
    assert data_b["average_approval_time_hours"] == 12.0
    assert Decimal(data_b["total_spent"]) == Decimal("11775.00")
    assert data_b["pending_approval_trips"][0]["origin_city"] == "Manaus"

    hosp_forecast_b = next(
        item
        for item in data_b["forecast_by_category"]
        if item["category_name"] == "Hospedagem"
    )
    assert Decimal(hosp_forecast_b["next_month_predicted_amount"]) == Decimal("1129.52")

    asyncio.run(engine.dispose())
