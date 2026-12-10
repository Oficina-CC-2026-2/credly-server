import asyncio
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.db.seed_guard import ensure_strong_seed_password
from app.infrastructure.models import (
    Base,
    Expense,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.infrastructure.settings import get_settings
from app.modules.analytics.service import compute_and_save_forecasts_for_tenant
from app.modules.policies.default_policy import (
    get_default_category_id,
    seed_default_categories,
    seed_default_policy,
)

SEED_TENANT_A_ID = UUID("bc715849-43e7-4ffd-9a02-f1d886be6567")
SEED_TENANT_B_ID = UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a")

# 6 meses de histórico de viagens encerradas e aprovadas (S6-05)
DEMO_MONTHS: tuple[tuple[int, int], ...] = (
    (2026, 5),
    (2026, 6),
    (2026, 7),
    (2026, 8),
    (2026, 9),
    (2026, 10),
)

TENANT_A_MONTHLY_EXPENSES: tuple[dict[str, Decimal], ...] = (
    {
        "Hospedagem": Decimal("1200.00"),
        "Alimentação": Decimal("480.00"),
        "Transporte": Decimal("320.00"),
        "Combustível": Decimal("210.00"),
    },
    {
        "Hospedagem": Decimal("1350.00"),
        "Alimentação": Decimal("520.00"),
        "Transporte": Decimal("350.00"),
        "Combustível": Decimal("240.00"),
    },
    {
        "Hospedagem": Decimal("1420.00"),
        "Alimentação": Decimal("560.00"),
        "Transporte": Decimal("390.00"),
        "Combustível": Decimal("260.00"),
    },
    {
        "Hospedagem": Decimal("1500.00"),
        "Alimentação": Decimal("610.00"),
        "Transporte": Decimal("410.00"),
        "Combustível": Decimal("280.00"),
    },
    {
        "Hospedagem": Decimal("1650.00"),
        "Alimentação": Decimal("640.00"),
        "Transporte": Decimal("450.00"),
        "Combustível": Decimal("310.00"),
    },
    {
        "Hospedagem": Decimal("1800.00"),
        "Alimentação": Decimal("700.00"),
        "Transporte": Decimal("490.00"),
        "Combustível": Decimal("340.00"),
    },
)

TENANT_B_MONTHLY_EXPENSES: tuple[dict[str, Decimal], ...] = (
    {
        "Hospedagem": Decimal("900.00"),
        "Alimentação": Decimal("360.00"),
        "Transporte": Decimal("250.00"),
        "Outros": Decimal("120.00"),
    },
    {
        "Hospedagem": Decimal("950.00"),
        "Alimentação": Decimal("390.00"),
        "Transporte": Decimal("270.00"),
        "Outros": Decimal("140.00"),
    },
    {
        "Hospedagem": Decimal("1020.00"),
        "Alimentação": Decimal("410.00"),
        "Transporte": Decimal("290.00"),
        "Outros": Decimal("150.00"),
    },
    {
        "Hospedagem": Decimal("1100.00"),
        "Alimentação": Decimal("440.00"),
        "Transporte": Decimal("310.00"),
        "Outros": Decimal("165.00"),
    },
    {
        "Hospedagem": Decimal("1180.00"),
        "Alimentação": Decimal("470.00"),
        "Transporte": Decimal("340.00"),
        "Outros": Decimal("180.00"),
    },
    {
        "Hospedagem": Decimal("1260.00"),
        "Alimentação": Decimal("510.00"),
        "Transporte": Decimal("370.00"),
        "Outros": Decimal("200.00"),
    },
)


async def upsert_tenant(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    name: str,
    cnpj: str,
    status: str = "ativo",
) -> Tenant:
    tenant = await session.scalar(select(Tenant).where(Tenant.cnpj == cnpj))
    if tenant is None:
        tenant = Tenant(
            id=tenant_id,
            name=name,
            cnpj=cnpj,
            status=status,
            onboarding_completed=True,
        )
        session.add(tenant)
    else:
        tenant.name = name
        tenant.status = status
        tenant.onboarding_completed = True
    await session.flush()
    return tenant


async def upsert_user(
    session: AsyncSession,
    *,
    user_id: UUID,
    tenant_id: UUID | None,
    name: str,
    email: str,
    role: UserRole,
) -> User:
    query = select(User).where(
        User.tenant_id.is_(None) if tenant_id is None else User.tenant_id == tenant_id,
        func.lower(func.trim(User.email)) == email,
    )
    user = await session.scalar(query)
    if user is None:
        user = User(id=user_id, tenant_id=tenant_id, name=name, email=email)
        session.add(user)
    user.name = name
    user.email = email
    user.hashed_password = hash_password(get_settings().seed_password.get_secret_value())
    user.role = role
    user.is_active = True
    await session.flush()
    return user


# A política de demonstração vigora desde o primeiro dia do mês mais antigo dos dados semeados.
# Antes ela nascia com `vigente_desde = hoje`, e qualquer despesa datada antes disso (inclusive os
# lançamentos novos de um colaborador sobre o histórico de demonstração) dava 409 "sem política
# vigente".
DEMO_POLICY_START = date(DEMO_MONTHS[0][0], DEMO_MONTHS[0][1], 1)


async def upsert_policy_seed(
    session: AsyncSession, tenant_id: UUID, tenant_name: str | None = None
) -> ReimbursementPolicy:
    policy = await seed_default_policy(
        session, tenant_id, tenant_name=tenant_name, vigente_desde=DEMO_POLICY_START
    )
    # Banco semeado por uma versão anterior do seed: a política modelo (versão 1, nunca revisada por
    # um admin) ainda vigora só a partir do dia do seed. Recua para cobrir o histórico.
    if policy.versao == 1 and policy.vigente_desde > DEMO_POLICY_START:
        policy.vigente_desde = DEMO_POLICY_START
        await session.flush()
    return policy


# Colunas legadas `approval_status`/`closed_at`/`approved_at`: o fluxo real (close_trip e
# _apply_trip_decision) ainda as grava, espelhando `Trip.status`. A fonte da verdade é
# `Trip.status` + `submitted_at`/`decided_at`; o seed grava o mesmo espelho.
_LEGACY_APPROVAL_STATUS: dict[TripStatus, str] = {
    TripStatus.aberta: "pendente",
    TripStatus.aguardando_aprovacao: "aguardando_aprovacao",
    TripStatus.aprovada: "aprovada",
    TripStatus.rejeitada: "rejeitada",
}


async def upsert_trip(
    session: AsyncSession,
    *,
    trip_id: UUID,
    tenant_id: UUID,
    user_id: UUID,
    origin_city: str,
    start_date: date,
    end_date: date | None,
    status: TripStatus,
    submitted_at: datetime | None = None,
    decided_at: datetime | None = None,
    decided_by_user_id: UUID | None = None,
    rejection_reason: str | None = None,
) -> Trip:
    """Grava a viagem no modelo real do fluxo S5-07/S5-08/S5-14."""
    if status not in _LEGACY_APPROVAL_STATUS:
        raise ValueError(f"O seed só gera viagens no fluxo real, não {status.value!r}")
    trip = await session.get(Trip, trip_id)
    if trip is None:
        trip = Trip(id=trip_id, tenant_id=tenant_id, user_id=user_id)
        session.add(trip)
    trip.tenant_id = tenant_id
    trip.user_id = user_id
    trip.origin_city = origin_city
    trip.start_date = start_date
    trip.end_date = end_date
    trip.status = status
    trip.submitted_at = submitted_at
    trip.decided_at = decided_at
    trip.decided_by_user_id = decided_by_user_id
    trip.rejection_reason = rejection_reason
    trip.approval_status = _LEGACY_APPROVAL_STATUS[status]
    trip.closed_at = submitted_at
    trip.approved_at = decided_at if status == TripStatus.aprovada else None
    await session.flush()
    return trip


async def upsert_expense(
    session: AsyncSession,
    *,
    expense_id: UUID,
    tenant_id: UUID,
    trip_id: UUID,
    category_id: UUID,
    amount: Decimal,
    expense_date: date,
    status: str = "registrada",
    policy_status: str = "conforme",
    policy_reasons: Sequence[str] = (),
) -> Expense:
    expense = await session.get(Expense, expense_id)
    if expense is None:
        expense = Expense(
            id=expense_id,
            tenant_id=tenant_id,
            trip_id=trip_id,
            category_id=category_id,
            amount=amount,
            expense_date=expense_date,
        )
        session.add(expense)
    expense.tenant_id = tenant_id
    expense.trip_id = trip_id
    expense.category_id = category_id
    expense.amount = amount
    expense.expense_date = expense_date
    expense.status = status
    expense.has_receipt = True
    expense.policy_status = policy_status
    expense.policy_reasons = list(policy_reasons)
    await session.flush()
    return expense


def _expense_ids_for(
    tenant_id: UUID, trip_slug: str, category_name: str
) -> tuple[UUID, UUID]:
    return (
        uuid5(tenant_id, f"s7-exp-{trip_slug}-{category_name}"),
        get_default_category_id(tenant_id, category_name),
    )


async def _seed_extra_trip(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    slug: str,
    origin_city: str,
    start_date: date,
    end_date: date | None,
    status: TripStatus,
    expenses: Sequence[tuple[str, Decimal, str, str, Sequence[str]]],
    trip_id: UUID | None = None,
    submitted_at: datetime | None = None,
    decided_at: datetime | None = None,
    decided_by_user_id: UUID | None = None,
    rejection_reason: str | None = None,
) -> Trip:
    """Viagem aberta ou rejeitada da demonstração, com despesas.

    Cada despesa é `(categoria, valor, status da despesa, policy_status, motivos)`.
    O dia da despesa é o último dia da viagem (ou o primeiro, se estiver aberta).
    """
    trip = await upsert_trip(
        session,
        trip_id=trip_id or uuid5(tenant_id, f"s7-trip-{slug}"),
        tenant_id=tenant_id,
        user_id=user_id,
        origin_city=origin_city,
        start_date=start_date,
        end_date=end_date,
        status=status,
        submitted_at=submitted_at,
        decided_at=decided_at,
        decided_by_user_id=decided_by_user_id,
        rejection_reason=rejection_reason,
    )
    for category_name, amount, expense_status, policy_status, reasons in expenses:
        expense_id, category_id = _expense_ids_for(tenant_id, slug, category_name)
        await upsert_expense(
            session,
            expense_id=expense_id,
            tenant_id=tenant_id,
            trip_id=trip.id,
            category_id=category_id,
            amount=amount,
            expense_date=end_date or start_date,
            status=expense_status,
            policy_status=policy_status,
            policy_reasons=reasons,
        )
    return trip


async def _seed_six_months_history(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    approver_id: UUID,
    cities: tuple[str, ...],
    monthly_expenses: tuple[dict[str, Decimal], ...],
    approval_hours: tuple[int, ...],
    fixed_trip_ids: dict[tuple[int, int], UUID] | None = None,
) -> None:
    """Uma viagem aprovada por mês, com todas as despesas aprovadas pelo admin."""
    await seed_default_categories(session, tenant_id)
    fixed_map = fixed_trip_ids or {}

    for idx, (year, month) in enumerate(DEMO_MONTHS):
        trip_id = fixed_map.get(
            (year, month),
            uuid5(tenant_id, f"s6-05-trip-{year:04d}-{month:02d}"),
        )
        start_dt = date(year, month, 15)
        end_dt = date(year, month, 18)
        submitted_ts = datetime(year, month, 18, 18, 0, tzinfo=timezone.utc)
        decided_ts = submitted_ts + timedelta(hours=approval_hours[idx])

        trip = await upsert_trip(
            session,
            trip_id=trip_id,
            tenant_id=tenant_id,
            user_id=user_id,
            origin_city=cities[idx % len(cities)],
            start_date=start_dt,
            end_date=end_dt,
            status=TripStatus.aprovada,
            submitted_at=submitted_ts,
            decided_at=decided_ts,
            decided_by_user_id=approver_id,
        )

        for day_offset, (category_name, amount) in enumerate(
            monthly_expenses[idx].items()
        ):
            cat_id = get_default_category_id(tenant_id, category_name)
            exp_id = uuid5(
                tenant_id,
                f"s6-05-exp-{year:04d}-{month:02d}-{category_name}",
            )
            await upsert_expense(
                session,
                expense_id=exp_id,
                tenant_id=tenant_id,
                trip_id=trip.id,
                category_id=cat_id,
                amount=amount,
                expense_date=date(year, month, min(15 + day_offset, 18)),
                status="aprovada",
            )


async def _seed_pending_approval_trips(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    specs: Sequence[tuple[str, str, date, date, dict[str, Decimal]]],
    alerts: dict[tuple[str, str], str] | None = None,
) -> None:
    """Viagens enviadas e ainda sem decisão (`aguardando_aprovacao`), despesas `registrada`.

    `alerts` marca `(slug, categoria)` com `policy_status="alerta"` e o motivo informado,
    para a fila do gestor mostrar também uma viagem não conforme.
    """
    alert_by_expense = alerts or {}
    for slug, city, start_dt, end_dt, cat_amounts in specs:
        trip_id = uuid5(tenant_id, f"s6-06-pending-{slug}")
        submitted_ts = datetime(
            end_dt.year, end_dt.month, end_dt.day, 17, 30, tzinfo=timezone.utc
        )
        trip = await upsert_trip(
            session,
            trip_id=trip_id,
            tenant_id=tenant_id,
            user_id=user_id,
            origin_city=city,
            start_date=start_dt,
            end_date=end_dt,
            status=TripStatus.aguardando_aprovacao,
            submitted_at=submitted_ts,
        )
        for category_name, amount in cat_amounts.items():
            cat_id = get_default_category_id(tenant_id, category_name)
            exp_id = uuid5(tenant_id, f"s6-06-pending-exp-{slug}-{category_name}")
            alert = alert_by_expense.get((slug, category_name))
            await upsert_expense(
                session,
                expense_id=exp_id,
                tenant_id=tenant_id,
                trip_id=trip.id,
                category_id=cat_id,
                amount=amount,
                expense_date=end_dt,
                policy_status="alerta" if alert else "conforme",
                policy_reasons=(alert,) if alert else (),
            )


async def seed_demo_data(session: AsyncSession) -> None:
    """Popula os 2 tenants de demonstração com usuários, política e 6 meses de histórico (S6-05)."""
    await upsert_user(
        session,
        user_id=UUID("00000000-0000-0000-0000-000000000001"),
        tenant_id=None,
        name="Super Admin",
        email="admin@credly.com",
        role=UserRole.super_admin,
    )

    tenant_a = await upsert_tenant(
        session,
        tenant_id=SEED_TENANT_A_ID,
        name="Empresa A",
        cnpj="11111111111111",
    )

    tenant_b = await upsert_tenant(
        session,
        tenant_id=SEED_TENANT_B_ID,
        name="Empresa B",
        cnpj="22222222222222",
    )

    users = (
        (
            UUID("00000000-0000-0000-0000-000000000101"),
            tenant_a.id,
            "Admin A",
            "admin@empresaa.com",
            UserRole.admin,
        ),
        (
            UUID("00000000-0000-0000-0000-000000000102"),
            tenant_a.id,
            "Financeiro A",
            "financeiro@empresaa.com",
            UserRole.financeiro,
        ),
        (
            UUID("00000000-0000-0000-0000-000000000103"),
            tenant_a.id,
            "Colaborador A",
            "colaborador@empresaa.com",
            UserRole.colaborador,
        ),
        (
            UUID("00000000-0000-0000-0000-000000000201"),
            tenant_b.id,
            "Admin B",
            "admin@empresab.com",
            UserRole.admin,
        ),
        (
            UUID("00000000-0000-0000-0000-000000000202"),
            tenant_b.id,
            "Financeiro B",
            "financeiro@empresab.com",
            UserRole.financeiro,
        ),
        (
            UUID("00000000-0000-0000-0000-000000000203"),
            tenant_b.id,
            "Colaborador B",
            "colaborador@empresab.com",
            UserRole.colaborador,
        ),
    )
    seeded_users = {}
    for user_id, tenant_id, name, email, role in users:
        seeded_users[email] = await upsert_user(
            session,
            user_id=user_id,
            tenant_id=tenant_id,
            name=name,
            email=email,
            role=role,
        )

    await upsert_policy_seed(session, tenant_a.id, tenant_a.name)
    await upsert_policy_seed(session, tenant_b.id, tenant_b.name)

    admin_a = seeded_users["admin@empresaa.com"]
    admin_b = seeded_users["admin@empresab.com"]
    colaborador_a = seeded_users["colaborador@empresaa.com"]
    colaborador_b = seeded_users["colaborador@empresab.com"]

    # S6-05: 6 meses de viagens aprovadas para Empresa A e Empresa B
    await _seed_six_months_history(
        session,
        tenant_id=tenant_a.id,
        user_id=colaborador_a.id,
        approver_id=admin_a.id,
        cities=(
            "Curitiba",
            "Rio de Janeiro",
            "Porto Alegre",
            "Brasília",
            "Campinas",
            "Florianópolis",
        ),
        monthly_expenses=TENANT_A_MONTHLY_EXPENSES,
        approval_hours=(4, 6, 8, 12, 5, 7),
    )
    await _seed_six_months_history(
        session,
        tenant_id=tenant_b.id,
        user_id=colaborador_b.id,
        approver_id=admin_b.id,
        cities=(
            "Recife",
            "Salvador",
            "Fortaleza",
            "Goiânia",
            "Belo Horizonte",
            "Vitória",
        ),
        monthly_expenses=TENANT_B_MONTHLY_EXPENSES,
        approval_hours=(10, 14, 12, 16, 8, 12),
        fixed_trip_ids={(2026, 9): UUID("40000000-0000-0000-0000-000000000002")},
    )

    # S6-06: viagens enviadas aguardando aprovação do gestor (fila do Kanban)
    await _seed_pending_approval_trips(
        session,
        tenant_id=tenant_a.id,
        user_id=colaborador_a.id,
        alerts={
            ("nov-02", "Hospedagem"): "Hospedagem: R$ 640,00 acima do limite de R$ 350,00",
        },
        specs=(
            (
                "nov-01",
                "Joinville",
                date(2026, 10, 22),
                date(2026, 10, 24),
                {
                    "Hospedagem": Decimal("890.00"),
                    "Alimentação": Decimal("310.00"),
                    "Transporte": Decimal("185.00"),
                },
            ),
            (
                "nov-02",
                "Ribeirão Preto",
                date(2026, 10, 26),
                date(2026, 10, 28),
                {
                    "Hospedagem": Decimal("640.00"),
                    "Alimentação": Decimal("245.00"),
                    "Combustível": Decimal("190.00"),
                },
            ),
        ),
    )
    await _seed_pending_approval_trips(
        session,
        tenant_id=tenant_b.id,
        user_id=colaborador_b.id,
        specs=(
            (
                "nov-01",
                "Manaus",
                date(2026, 10, 23),
                date(2026, 10, 26),
                {
                    "Hospedagem": Decimal("980.00"),
                    "Alimentação": Decimal("340.00"),
                    "Transporte": Decimal("260.00"),
                },
            ),
        ),
    )

    # Viagens abertas (colaborador ainda registrando despesas). A de Empresa A é a viagem
    # de S4-01; a de Empresa B é a de setembro do histórico acima (40000000-...-0002).
    await _seed_extra_trip(
        session,
        tenant_id=tenant_a.id,
        user_id=colaborador_a.id,
        slug="aberta-sp",
        trip_id=UUID("40000000-0000-0000-0000-000000000001"),
        origin_city="São Paulo",
        start_date=date(2026, 10, 10),
        end_date=None,
        status=TripStatus.aberta,
        expenses=(
            ("Alimentação", Decimal("85.00"), "registrada", "conforme", ()),
            ("Transporte", Decimal("62.40"), "registrada", "conforme", ()),
        ),
    )
    await _seed_extra_trip(
        session,
        tenant_id=tenant_b.id,
        user_id=colaborador_b.id,
        slug="aberta-bh",
        origin_city="Belo Horizonte",
        start_date=date(2026, 10, 12),
        end_date=None,
        status=TripStatus.aberta,
        expenses=(
            ("Alimentação", Decimal("72.50"), "registrada", "conforme", ()),
            ("Outros", Decimal("38.00"), "registrada", "conforme", ()),
        ),
    )

    # Viagens rejeitadas pelo admin: a despesa recusada e o motivo ficam na viagem, as demais
    # despesas decididas na análise ficam `aprovada`. O colaborador pode reabri-la (S7).
    await _seed_extra_trip(
        session,
        tenant_id=tenant_a.id,
        user_id=colaborador_a.id,
        slug="rejeitada-londrina",
        origin_city="Londrina",
        start_date=date(2026, 10, 5),
        end_date=date(2026, 10, 7),
        status=TripStatus.rejeitada,
        submitted_at=datetime(2026, 10, 7, 17, 10, tzinfo=timezone.utc),
        decided_at=datetime(2026, 10, 8, 13, 40, tzinfo=timezone.utc),
        decided_by_user_id=admin_a.id,
        rejection_reason=(
            "Hospedagem acima do limite sem justificativa. "
            "Anexe a nota correta e envie a viagem de novo."
        ),
        expenses=(
            (
                "Hospedagem", Decimal("780.00"), "rejeitada", "alerta",
                ("Hospedagem: R$ 780,00 acima do limite de R$ 350,00",),
            ),
            ("Alimentação", Decimal("260.00"), "aprovada", "conforme", ()),
            ("Transporte", Decimal("140.00"), "aprovada", "conforme", ()),
        ),
    )
    await _seed_extra_trip(
        session,
        tenant_id=tenant_b.id,
        user_id=colaborador_b.id,
        slug="rejeitada-natal",
        origin_city="Natal",
        start_date=date(2026, 10, 6),
        end_date=date(2026, 10, 8),
        status=TripStatus.rejeitada,
        submitted_at=datetime(2026, 10, 8, 16, 20, tzinfo=timezone.utc),
        decided_at=datetime(2026, 10, 9, 10, 5, tzinfo=timezone.utc),
        decided_by_user_id=admin_b.id,
        rejection_reason="Transporte sem comprovante legível. Reenvie a nota e submeta de novo.",
        expenses=(
            (
                "Transporte", Decimal("410.00"), "rejeitada", "alerta",
                ("Transporte: R$ 410,00 acima do limite de R$ 150,00",),
            ),
            ("Hospedagem", Decimal("560.00"), "aprovada", "conforme", ()),
            ("Alimentação", Decimal("190.00"), "aprovada", "conforme", ()),
        ),
    )

    # Previsão inicial por categoria (Módulo Preditivo) salva no Postgres
    await compute_and_save_forecasts_for_tenant(
        session,
        tenant_a.id,
        reference_month=date(2026, 10, 1),
        window_months=6,
        horizon_months=3,
    )
    await compute_and_save_forecasts_for_tenant(
        session,
        tenant_b.id,
        reference_month=date(2026, 10, 1),
        window_months=6,
        horizon_months=3,
    )


class _SyncAsyncSessionAdapter:
    """Adaptador síncrono para executar `seed_demo_data` em SQLite sem loop de eventos."""

    def __init__(self, sync_session: Session) -> None:
        self._s = sync_session

    def add(self, instance: object) -> None:
        self._s.add(instance)

    async def scalar(self, *args, **kwargs):
        return self._s.scalar(*args, **kwargs)

    async def scalars(self, *args, **kwargs):
        return self._s.scalars(*args, **kwargs)

    async def execute(self, *args, **kwargs):
        return self._s.execute(*args, **kwargs)

    async def get(self, *args, **kwargs):
        return self._s.get(*args, **kwargs)

    async def flush(self) -> None:
        self._s.flush()

    async def commit(self) -> None:
        self._s.commit()


def _seed_sqlite_sync(sync_database_url: str) -> None:
    engine = create_engine(sync_database_url, hide_parameters=True)
    Base.metadata.create_all(engine)
    with Session(engine) as sync_session:
        adapter = _SyncAsyncSessionAdapter(sync_session)
        coro = seed_demo_data(adapter)  # type: ignore[arg-type]
        try:
            coro.send(None)
        except StopIteration:
            pass
        sync_session.commit()
    engine.dispose()
    print("Database seeded successfully (safe to run again).")


def _ensure_seed_password_allowed(settings) -> None:
    """S6-07: em produção só semeia com CREDLY_SEED_PASSWORD explícita e forte."""
    ensure_strong_seed_password(settings)


async def seed():
    settings = get_settings()
    _ensure_seed_password_allowed(settings)
    if "sqlite" in settings.async_database_url:
        _seed_sqlite_sync(settings.sync_database_url)
        return

    engine = create_async_engine(settings.async_database_url, hide_parameters=True)
    async with AsyncSession(engine) as session:
        await seed_demo_data(session)
        await session.commit()

    await engine.dispose()
    print("Database seeded successfully (safe to run again).")


if __name__ == "__main__":
    current_settings = get_settings()
    _ensure_seed_password_allowed(current_settings)
    if "sqlite" in current_settings.async_database_url:
        _seed_sqlite_sync(current_settings.sync_database_url)
    else:
        asyncio.run(seed())
