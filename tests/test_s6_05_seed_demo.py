"""S6-05 · o seed de demonstração cria 2 tenants com 6 meses de dados, é
idempotente e não usa dados pessoais reais."""
import asyncio
from datetime import date, datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import seed_demo
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, PolicyRule, Receipt, ReimbursementPolicy, Tenant, Trip,
    TripStatus, User, UserRole,
)

REFERENCIA = date(2026, 11, 18)
AGORA = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
MODELOS = (Tenant, User, ExpenseCategory, ReimbursementPolicy, PolicyRule, Trip, Expense, Receipt)


async def _contagens(engine) -> dict[str, int]:
    async with AsyncSession(engine) as s:
        return {m.__name__: await s.scalar(select(func.count()).select_from(m)) for m in MODELOS}


async def _rodar(referencias: list[date], resetar_no_fim: bool = False):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    resultados = []
    for ref in referencias:
        await seed_demo.aplicar(engine, referencia=ref, agora=AGORA, senha="senha-de-teste")
        resultados.append(await _contagens(engine))
    if resetar_no_fim:
        await seed_demo.aplicar(engine, referencia=referencias[-1], agora=AGORA, resetar=True,
                                senha="senha-de-teste")
        resultados.append(await _contagens(engine))
    async with AsyncSession(engine) as s:
        users = (await s.scalars(select(User))).all()
        trips = (await s.scalars(select(Trip))).all()
        expenses = (await s.scalars(select(Expense))).all()
    await engine.dispose()
    return resultados, users, trips, expenses


def test_cria_dois_tenants_com_seis_meses_de_viagens():
    (cont,), users, trips, expenses = asyncio.run(_rodar([REFERENCIA]))
    assert cont["Tenant"] == 2
    assert cont["ReimbursementPolicy"] == 2
    assert cont["Trip"] == sum(t.viagens + seed_demo.ABERTAS_POR_TENANT for t in seed_demo.TENANTS)
    assert cont["Expense"] == cont["Receipt"] > 0
    enviadas = [t for t in trips if t.status != TripStatus.aberta]
    assert all(t.end_date < REFERENCIA for t in enviadas)
    meses = {(t.start_date.year, t.start_date.month) for t in enviadas}
    assert meses == {(2026, m) for m in range(5, 11)}  # maio a outubro
    assert {e.policy_status for e in expenses} <= {"conforme", "alerta"}
    assert any(e.policy_status == "alerta" for e in expenses)


def test_viagens_usam_o_fluxo_real_de_aprovacao_com_despesas_coerentes():
    _, users, trips, expenses = asyncio.run(_rodar([REFERENCIA]))
    admins = {u.tenant_id: u.id for u in users if u.role == UserRole.admin}
    despesas = {}
    for e in expenses:
        despesas.setdefault(e.trip_id, []).append(e)
    assert all(t.status != TripStatus.encerrada for t in trips)  # nada no formato legado

    for tenant in seed_demo.TENANTS:
        do_tenant = [t for t in trips if t.tenant_id == tenant.id]
        por_status = {s: [t for t in do_tenant if t.status.value == s]
                      for s in ("aberta", "aguardando_aprovacao", "aprovada", "rejeitada")}
        assert len(por_status["aguardando_aprovacao"]) == seed_demo.PENDENTES_POR_TENANT
        assert len(por_status["aberta"]) == seed_demo.ABERTAS_POR_TENANT
        assert por_status["aprovada"] and por_status["rejeitada"]
        assert sum(map(len, por_status.values())) == len(do_tenant)

        for t in por_status["aberta"]:
            assert t.end_date is None
            assert (t.submitted_at, t.decided_at, t.decided_by_user_id, t.rejection_reason) == (None,) * 4
            assert t.approval_status == "pendente"
            assert despesas[t.id] and {e.status for e in despesas[t.id]} == {"registrada"}
        for t in por_status["aguardando_aprovacao"]:
            assert t.submitted_at is not None
            assert (t.decided_at, t.decided_by_user_id, t.rejection_reason) == (None,) * 3
            assert t.approval_status == "aguardando_aprovacao" and t.closed_at == t.submitted_at
            assert {e.status for e in despesas[t.id]} == {"registrada"}
        for t in por_status["aprovada"]:
            assert t.submitted_at <= t.decided_at
            assert t.decided_by_user_id == admins[tenant.id] and t.rejection_reason is None
            assert t.approval_status == "aprovada" and t.approved_at == t.decided_at
            assert {e.status for e in despesas[t.id]} == {"aprovada"}
        for t in por_status["rejeitada"]:
            assert t.submitted_at <= t.decided_at
            assert t.decided_by_user_id == admins[tenant.id] and t.rejection_reason
            assert t.approval_status == "rejeitada" and t.approved_at is None
            estados = [e.status for e in despesas[t.id]]
            assert estados.count("rejeitada") == 1 and set(estados) <= {"rejeitada", "aprovada"}
        # A fila é das viagens enviadas mais recentemente.
        decididas = por_status["aprovada"] + por_status["rejeitada"]
        assert (min(t.submitted_at for t in por_status["aguardando_aprovacao"])
                >= max(t.submitted_at for t in decididas))


def test_pode_rodar_de_novo_sem_duplicar():
    resultados, *_ = asyncio.run(_rodar([REFERENCIA, REFERENCIA, date(2027, 1, 10)], resetar_no_fim=True))
    assert all(r == resultados[0] for r in resultados)


def test_nenhum_dado_pessoal_real():
    _, users, _, _ = asyncio.run(_rodar([REFERENCIA]))
    assert all(u.email.endswith(".example.com") for u in users)
    assert all(seed_demo.cpf_valido(u.cpf) for u in users)
    assert len({u.cpf for u in users}) == len(users)


def test_geracao_e_deterministica():
    politicas = {t.id: seed_demo.regras_padrao(t.id) for t in seed_demo.TENANTS}
    a = seed_demo.gerar(REFERENCIA, politicas, AGORA)
    b = seed_demo.gerar(REFERENCIA, politicas, AGORA)
    assert [e["amount"] for e in a["expenses"]] == [e["amount"] for e in b["expenses"]]
    assert [u["cpf"] for u in a["users"]] == [u["cpf"] for u in b["users"]]
