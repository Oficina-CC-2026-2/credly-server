import asyncio
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from app.core.security import hash_password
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


async def upsert_policy_seed(
    session: AsyncSession, tenant_id: UUID, tenant_name: str | None = None
) -> ReimbursementPolicy:
    return await seed_default_policy(session, tenant_id, tenant_name=tenant_name)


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
    approval_status: str = "pendente",
    closed_at: datetime | None = None,
    approved_at: datetime | None = None,
) -> Trip:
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
    trip.approval_status = approval_status
    trip.closed_at = closed_at
    trip.approved_at = approved_at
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
    policy_status: str = "conforme",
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
    expense.status = "registrada"
    expense.has_receipt = True
    expense.policy_status = policy_status
    expense.policy_reasons = []
    await session.flush()
    return expense


async def _seed_six_months_history(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    cities: tuple[str, ...],
    monthly_expenses: tuple[dict[str, Decimal], ...],
    approval_hours: tuple[int, ...],
    fixed_trip_ids: dict[tuple[int, int], UUID] | None = None,
) -> None:
    await seed_default_categories(session, tenant_id)
    fixed_map = fixed_trip_ids or {}

    for idx, (year, month) in enumerate(DEMO_MONTHS):
        trip_id = fixed_map.get(
            (year, month),
            uuid5(tenant_id, f"s6-05-trip-{year:04d}-{month:02d}"),
        )
        start_dt = date(year, month, 15)
        end_dt = date(year, month, 18)
        closed_ts = datetime(year, month, 18, 18, 0, tzinfo=timezone.utc)
        approved_ts = closed_ts + timedelta(hours=approval_hours[idx])

        trip = await upsert_trip(
            session,
            trip_id=trip_id,
            tenant_id=tenant_id,
            user_id=user_id,
            origin_city=cities[idx % len(cities)],
            start_date=start_dt,
            end_date=end_dt,
            status=TripStatus.encerrada,
            approval_status="aprovada",
            closed_at=closed_ts,
            approved_at=approved_ts,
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
            )


async def _seed_pending_approval_trips(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    specs: Sequence[tuple[str, str, date, date, dict[str, Decimal]]],
) -> None:
    for slug, city, start_dt, end_dt, cat_amounts in specs:
        trip_id = uuid5(tenant_id, f"s6-06-pending-{slug}")
        closed_ts = datetime(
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
            status=TripStatus.encerrada,
            approval_status="aguardando_aprovacao",
            closed_at=closed_ts,
            approved_at=None,
        )
        for category_name, amount in cat_amounts.items():
            cat_id = get_default_category_id(tenant_id, category_name)
            exp_id = uuid5(tenant_id, f"s6-06-pending-exp-{slug}-{category_name}")
            await upsert_expense(
                session,
                expense_id=exp_id,
                tenant_id=tenant_id,
                trip_id=trip.id,
                category_id=cat_id,
                amount=amount,
                expense_date=end_dt,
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
        tenant_id=UUID("bc715849-43e7-4ffd-9a02-f1d886be6567"),
        name="Empresa A",
        cnpj="11111111111111",
    )

    tenant_b = await upsert_tenant(
        session,
        tenant_id=UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a"),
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

    # Viagens base de S4-01 preservadas
    await upsert_trip(
        session,
        trip_id=UUID("40000000-0000-0000-0000-000000000001"),
        tenant_id=tenant_a.id,
        user_id=seeded_users["colaborador@empresaa.com"].id,
        origin_city="São Paulo",
        start_date=date(2026, 10, 10),
        end_date=None,
        status=TripStatus.aberta,
        approval_status="pendente",
    )
    await upsert_trip(
        session,
        trip_id=UUID("40000000-0000-0000-0000-000000000002"),
        tenant_id=tenant_b.id,
        user_id=seeded_users["colaborador@empresab.com"].id,
        origin_city="Belo Horizonte",
        start_date=date(2026, 9, 15),
        end_date=date(2026, 9, 18),
        status=TripStatus.encerrada,
        approval_status="aprovada",
        closed_at=datetime(2026, 9, 18, 18, 0, tzinfo=timezone.utc),
        approved_at=datetime(2026, 9, 19, 2, 0, tzinfo=timezone.utc),
    )

    # S6-05: 6 meses de viagens encerradas e aprovadas para Empresa A e Empresa B
    await _seed_six_months_history(
        session,
        tenant_id=tenant_a.id,
        user_id=seeded_users["colaborador@empresaa.com"].id,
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
        user_id=seeded_users["colaborador@empresab.com"].id,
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

    # S6-06: Viagens encerradas aguardando aprovação do gestor
    await _seed_pending_approval_trips(
        session,
        tenant_id=tenant_a.id,
        user_id=seeded_users["colaborador@empresaa.com"].id,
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
        user_id=seeded_users["colaborador@empresab.com"].id,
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
    """S6-07: recusa semear com senha fraca quando o ambiente é produção."""
    password = settings.seed_password.get_secret_value()
    if settings.environment == "production" and (
        password == "123456" or len(password) < 12
    ):
        raise SystemExit(
            "Configure CREDLY_SEED_PASSWORD com 12+ caracteres para semear em produção."
        )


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
