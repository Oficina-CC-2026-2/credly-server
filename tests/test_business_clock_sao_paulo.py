"""O dia de hoje para o usuário é o de São Paulo, não o do contêiner (UTC).

Às 22h de 09/12 em São Paulo já é 10/12 em UTC. Encerrar a viagem sem `end_date` usava
`date.today()` do contêiner e gravava o fim no dia seguinte; a mesma conta errada estava na
política vigente, na previsão e na conferência de data futura do OCR. Todos os testes abaixo
fixam o relógio às 22h de São Paulo (01:00 UTC do dia 10).
"""
import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.domain.clock as clock
from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import Base, PolicyRule, PolicyRuleType, ReimbursementPolicy, Tenant, TripStatus
from app.domain.entities.ocr_validation import (
    CategoryOption,
    FieldConfidence,
    validate_and_calibrate_extraction,
)
from app.modules.analytics.service import _resolve_reference_month
from app.modules.policies.default_policy import seed_default_policy
from app.modules.policies.service import PolicyVersionService
from trip_flow_support import COLAB, build_scenario, trip_spec

# 22h de 09/12/2026 em São Paulo (UTC-3) = 01:00 de 10/12 em UTC.
NIGHT_UTC = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)
SP_TODAY = date(2026, 12, 9)
UTC_TODAY = date(2026, 12, 10)


@pytest.fixture
def at_22h_in_sao_paulo(monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NIGHT_UTC.astimezone(tz) if tz is not None else NIGHT_UTC.replace(tzinfo=None)

    monkeypatch.setattr(clock, "datetime", FixedClock)
    return FixedClock


def test_the_fixture_is_the_boundary_where_utc_and_sao_paulo_disagree():
    assert NIGHT_UTC.date() == UTC_TODAY
    assert NIGHT_UTC.astimezone(clock.business_timezone()).date() == SP_TODAY


def test_today_and_local_date_follow_the_sao_paulo_calendar(at_22h_in_sao_paulo):
    assert clock.today_sao_paulo() == SP_TODAY
    assert clock.now_sao_paulo().hour == 22
    assert clock.local_date(NIGHT_UTC) == SP_TODAY
    # 02:59 UTC ainda é o dia anterior em São Paulo; 03:00 UTC já é o dia novo
    assert clock.local_date(datetime(2026, 12, 10, 2, 59, tzinfo=timezone.utc)) == SP_TODAY
    assert clock.local_date(datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)) == UTC_TODAY
    assert clock.local_date(datetime(2026, 12, 10, 1, 0)) == SP_TODAY  # sem fuso: tratado como UTC


def test_closing_a_trip_without_end_date_uses_the_sao_paulo_day(at_22h_in_sao_paulo):
    async def scenario():
        s = await build_scenario(COLAB, {"t": trip_spec(status=TripStatus.aberta)})
        trip_id = s.trips["t"]
        response = await s.client.patch(f"/trips/{trip_id}/close", json={})
        assert response.status_code == 200, response.text
        assert response.json()["end_date"] == SP_TODAY.isoformat()  # e não 2026-12-10
        await s.close()

    asyncio.run(scenario())


def test_closing_with_an_explicit_end_date_is_untouched(at_22h_in_sao_paulo):
    async def scenario():
        s = await build_scenario(COLAB, {"t": trip_spec(status=TripStatus.aberta)})
        response = await s.client.patch(f"/trips/{s.trips['t']}/close", json={"end_date": "2026-11-20"})
        assert response.status_code == 200
        assert response.json()["end_date"] == "2026-11-20"
        await s.close()

    asyncio.run(scenario())


def test_expense_dated_tomorrow_in_sao_paulo_is_in_the_future_even_if_utc_says_today(at_22h_in_sao_paulo):
    """A conferência de data futura e o encerramento usam o mesmo dia."""
    async def scenario():
        s = await build_scenario(COLAB, {"t": trip_spec(status=TripStatus.aberta)})
        from trip_flow_support import CATEGORY_ID
        today = await s.client.post(f"/trips/{s.trips['t']}/expenses", json={
            "category_id": str(CATEGORY_ID), "amount": "10.00", "expense_date": SP_TODAY.isoformat()})
        tomorrow = await s.client.post(f"/trips/{s.trips['t']}/expenses", json={
            "category_id": str(CATEGORY_ID), "amount": "10.00", "expense_date": UTC_TODAY.isoformat()})
        assert tomorrow.status_code == 422, tomorrow.text  # 10/12 ainda é amanhã para o colaborador
        assert today.status_code != 422 or "futuro" not in today.text
        await s.close()

    asyncio.run(scenario())


def test_default_policy_starts_on_the_sao_paulo_day(at_22h_in_sao_paulo):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            tenant = Tenant(id=uuid4(), name="Acme", cnpj="12345678000199")
            session.add(tenant)
            await session.commit()
            policy = await seed_default_policy(session, tenant.id, tenant_name="Acme")
            assert policy.vigente_desde == SP_TODAY
        await engine.dispose()

    asyncio.run(scenario())


def test_editing_the_active_policy_without_a_date_takes_effect_on_the_sao_paulo_day(at_22h_in_sao_paulo):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            tenant = Tenant(name="Empresa", cnpj="90000000000000")
            session.add(tenant)
            await session.flush()
            original = ReimbursementPolicy(tenant_id=tenant.id, nome="P", versao=1,
                                           vigente_desde=date(2026, 1, 1), ativa=True)
            session.add(original)
            await session.flush()
            session.add(PolicyRule(policy_id=original.id, category_id=uuid4(),
                                   tipo=PolicyRuleType.limite_por_despesa, valor=Decimal("80.00"),
                                   unidade="BRL"))
            await session.commit()
            created = await PolicyVersionService(PolicyRepository(session)).edit_active_policy(
                original.id, tenant.id, {"nome": "P2"})
            assert created.vigente_desde == SP_TODAY
        await engine.dispose()

    asyncio.run(scenario())


def test_forecast_reference_month_without_expenses_is_the_sao_paulo_month(monkeypatch):
    class LastNightOfTheMonth(datetime):
        @classmethod
        def now(cls, tz=None):  # 23h de 30/11 em São Paulo = 02:00 de 01/12 em UTC
            return datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(clock, "datetime", LastNightOfTheMonth)
    assert _resolve_reference_month([], None) == date(2026, 11, 1)  # e não dezembro


def _validated(date_str):
    category = CategoryOption(id="cat-food-01", name="Alimentação")
    return validate_and_calibrate_extraction(
        amount=50.0, date_str=date_str, issuer_cnpj=None, suggested_category="Alimentação",
        field_confidence=FieldConfidence(amount=0.9, category=0.9, expense_date=0.9, issuer_cnpj=0.9),
        available_categories=[category], sanitized_ocr_text="", sanitized_raw_json={},
        llm_model="teste", latency_ms=1,
    )


def test_ocr_date_of_tomorrow_in_sao_paulo_is_flagged_as_future(at_22h_in_sao_paulo):
    assert "data_no_futuro" in _validated(UTC_TODAY.isoformat()).alerts  # 10/12: amanhã em SP
    assert "data_no_futuro" not in _validated(SP_TODAY.isoformat()).alerts  # 09/12: hoje em SP


def test_no_business_rule_asks_the_container_for_the_day():
    """`date.today()` e `datetime.now()` sem fuso dão o dia do contêiner (UTC): use app.domain.clock."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "app"
    pattern = re.compile(r"\bdate\.today\(\)|\bdatetime\.now\(\s*\)|\bdatetime\.utcnow\(\)")
    found = [
        f"{path.relative_to(root.parent)}:{number}"
        for path in root.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line) and not line.lstrip().startswith("#")
    ]
    assert not found, f"Use today_sao_paulo()/now_sao_paulo() (app/domain/clock.py): {found}"
