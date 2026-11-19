"""Cenário compartilhado dos testes de viagens (SQLite em memória, auditoria e e-mail em memória)."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.notifications import ApprovalNotifier
from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Tenant, Trip, TripStatus, User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.notifications import InMemoryNotificationStore
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.notifications import get_approval_notifier
from app.presentation.http.trips import get_approval_audit_collection_dep, session as trips_session

TENANT_A = UUID("a1111111-1111-1111-1111-111111111111")
TENANT_B = UUID("b2222222-2222-2222-2222-222222222222")
ADMIN_ID = UUID("d4444444-4444-4444-4444-444444444444")
ADMIN2_ID = UUID("e5555555-5555-5555-5555-555555555555")
FIN_ID = UUID("f0000000-0000-0000-0000-000000000001")
COLAB_ID = UUID("c3333333-3333-3333-3333-333333333333")
COLAB2_ID = UUID("c3333333-3333-3333-3333-333333333334")
OTHER_TENANT_USER = UUID("b0000000-0000-0000-0000-000000000001")
CATEGORY_ID = UUID("f6666666-6666-6666-6666-666666666666")

ADMIN = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
ADMIN2 = AuthenticatedUser(id=ADMIN2_ID, tenant_id=TENANT_A, role="admin")
FINANCEIRO = AuthenticatedUser(id=FIN_ID, tenant_id=TENANT_A, role="financeiro")
COLAB = AuthenticatedUser(id=COLAB_ID, tenant_id=TENANT_A, role="colaborador")
COLAB2 = AuthenticatedUser(id=COLAB2_ID, tenant_id=TENANT_A, role="colaborador")
OTHER_TENANT_ADMIN = AuthenticatedUser(id=uuid4(), tenant_id=TENANT_B, role="admin")


class CapturingSender:
    def __init__(self):
        self.sent = []

    async def send(self, *, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


@dataclass
class Scenario:
    engine: object
    sessions: object
    client: AsyncClient
    current: dict
    audit: InMemoryApprovalAuditCollection
    mail: CapturingSender
    store: InMemoryNotificationStore
    trips: dict[str, UUID] = field(default_factory=dict)
    expenses: dict[str, UUID] = field(default_factory=dict)
    app: object = None

    def act_as(self, user: AuthenticatedUser) -> None:
        self.current["user"] = user

    async def close(self) -> None:
        await self.client.aclose()
        await self.engine.dispose()


def trip_spec(owner=COLAB_ID, status=TripStatus.aguardando_aprovacao, **extra):
    """Valores padrão de uma viagem; ``status`` aberta deixa end_date nulo (check do banco)."""
    spec = {"owner": owner, "status": status, "tenant": TENANT_A, "city": "Brasília",
            "start_date": date(2026, 11, 1), "expenses": [("registrada", "conforme", "25.00")]}
    spec.update(extra)
    if "end_date" not in spec:
        spec["end_date"] = (
            None if status == TripStatus.aberta else spec["start_date"] + timedelta(days=2)
        )
    return spec


async def build_scenario(caller: AuthenticatedUser = ADMIN, trips: dict | None = None) -> Scenario:
    """``trips``: chave -> trip_spec(...). ``expenses`` é lista de (status, policy_status, valor)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scenario_trips: dict[str, UUID] = {}
    scenario_expenses: dict[str, UUID] = {}

    async with sessions() as db:
        db.add_all([Tenant(id=TENANT_A, name="Tenant A", cnpj="11222333000181", status="ativo"),
                    Tenant(id=TENANT_B, name="Tenant B", cnpj="45723174000110", status="ativo")])
        await db.flush()
        for user_id, tenant_id, name, role in (
            (ADMIN_ID, TENANT_A, "Gestor Ana", UserRole.admin),
            (ADMIN2_ID, TENANT_A, "Gestor Beto", UserRole.admin),
            (FIN_ID, TENANT_A, "Financeiro Fabi", UserRole.financeiro),
            (COLAB_ID, TENANT_A, "Colaborador Um", UserRole.colaborador),
            (COLAB2_ID, TENANT_A, "Colaborador Dois", UserRole.colaborador),
            (OTHER_TENANT_USER, TENANT_B, "Outro", UserRole.colaborador),
        ):
            db.add(User(id=user_id, tenant_id=tenant_id, name=name,
                        email=f"{user_id}@example.com", hashed_password="hash", role=role))
        db.add(ExpenseCategory(id=CATEGORY_ID, tenant_id=TENANT_A, name="Alimentação", active=True))
        await db.flush()
        for key, spec in (trips or {}).items():
            trip_id = uuid4()
            scenario_trips[key] = trip_id
            fields = {k: v for k, v in spec.items()
                      if k not in {"owner", "status", "tenant", "city", "expenses"}}
            db.add(Trip(id=trip_id, tenant_id=spec["tenant"], user_id=spec["owner"],
                        origin_city=spec["city"], status=spec["status"], **fields))
        await db.flush()
        for key, spec in (trips or {}).items():
            for index, (status, policy_status, amount) in enumerate(spec["expenses"]):
                expense_id = uuid4()
                scenario_expenses[f"{key}:{index}"] = expense_id
                db.add(Expense(id=expense_id, tenant_id=spec["tenant"], trip_id=scenario_trips[key],
                               category_id=CATEGORY_ID, amount=Decimal(amount),
                               expense_date=date(2026, 11, 2), status=status,
                               policy_status=policy_status, policy_reasons=[]))
        await db.commit()

    current = {"user": caller}
    audit = InMemoryApprovalAuditCollection()
    mail = CapturingSender()
    store = InMemoryNotificationStore()
    app = create_app()

    async def user_override():
        return current["user"]

    async def session_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
    app.dependency_overrides[get_approval_notifier] = lambda: ApprovalNotifier(store, mail)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return Scenario(engine, sessions, client, current, audit, mail, store,
                    scenario_trips, scenario_expenses, app)


def utc(year, month, day, hour=12) -> datetime:
    return datetime(year, month, day, hour, tzinfo=timezone.utc)
