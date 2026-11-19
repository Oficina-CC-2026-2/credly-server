"""Papel `financeiro`: convite, PATCH, importação CSV e leitura de todas as viagens do tenant."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import hash_invitation_token
from app.application.users import UserManagementService
from app.db.mongo.collections import InMemoryApprovalAuditCollection
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Invitation, InvitationStatus, Tenant, Trip, TripStatus,
    User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.invitations import SqlAlchemyInvitationRepository
from app.infrastructure.security import hash_password
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import get_approval_audit_collection_dep, session as trips_session
from app.presentation.http.users import get_user_management_service, router as users_router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
ADMIN_ID = UUID("a0000000-0000-0000-0000-000000000001")
FIN_ID = UUID("f0000000-0000-0000-0000-000000000001")
COLAB_1 = UUID("c0000000-0000-0000-0000-000000000001")
COLAB_2 = UUID("c0000000-0000-0000-0000-000000000002")
OTHER_TENANT_USER = UUID("b0000000-0000-0000-0000-000000000001")
CATEGORY_ID = UUID("ca000000-0000-0000-0000-000000000001")


class FakeInvitations:
    def __init__(self):
        self.calls = []

    async def issue(self, tenant_id, email, role, name=None):
        self.calls.append((tenant_id, email, role, name))
        return SimpleNamespace(id=uuid4(), email=email, role=role,
                               expires_at=datetime.now(timezone.utc))


async def database():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return engine, sessions


def user(user_id, tenant_id, name, role):
    return User(id=user_id, tenant_id=tenant_id, name=name, email=f"{name.lower()}@empresa.com",
                hashed_password=hash_password("senha-boa-1"), role=role)


# ----------------------------------------------------------------- gestão de usuários


def users_client(sessions, invitations, caller):
    app = FastAPI()
    app.include_router(users_router)

    async def service_override():
        async with sessions() as session:
            yield UserManagementService(SqlAlchemyUserManagementRepository(session), invitations)

    async def caller_override():
        return caller

    app.dependency_overrides[get_user_management_service] = service_override
    app.dependency_overrides[get_current_user] = caller_override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_admin_invites_patches_and_lists_financeiro_with_the_real_role():
    async def scenario():
        engine, sessions = await database()
        async with sessions() as db:
            db.add(Tenant(id=TENANT_A, name="A", cnpj="11111111111111", status="ativo"))
            await db.flush()
            db.add_all([user(COLAB_1, TENANT_A, "Colab", UserRole.colaborador),
                        user(FIN_ID, TENANT_A, "Fin", UserRole.financeiro),
                        user(ADMIN_ID, TENANT_A, "Adm", UserRole.admin)])
            await db.commit()
        invitations = FakeInvitations()
        admin = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
        async with users_client(sessions, invitations, admin) as client:
            invited = await client.post("/users", json={"email": "nova@empresa.com",
                                                        "role": "financeiro"})
            assert invited.status_code == 201
            assert invited.json()["role"] == "financeiro"
            assert invitations.calls == [(TENANT_A, "nova@empresa.com", "financeiro", None)]

            listed = {u["name"]: u["role"] for u in (await client.get("/users")).json()}
            assert listed == {"Colab": "user", "Fin": "financeiro", "Adm": "admin"}

            promoted = await client.patch(f"/users/{COLAB_1}", json={"role": "financeiro"})
            assert promoted.status_code == 200 and promoted.json()["role"] == "financeiro"
            # PATCH role=user rebaixa o financeiro e devolve o papel já como "user"
            demoted = await client.patch(f"/users/{FIN_ID}", json={"role": "user"})
            assert demoted.json()["role"] == "user"
            renamed = await client.patch(f"/users/{COLAB_1}", json={"name": "Renomeado"})
            assert renamed.json()["role"] == "financeiro"  # trocar o nome não mexe no papel

            invalid = await client.post("/users", json={"email": "x@empresa.com",
                                                        "role": "super_admin"})
            assert invalid.status_code == 422
            assert (await client.patch(f"/users/{COLAB_1}", json={"role": "gestor"})).status_code == 422
        async with sessions() as db:
            assert (await db.get(User, COLAB_1)).role == UserRole.financeiro
            assert (await db.get(User, FIN_ID)).role == UserRole.colaborador
        await engine.dispose()

    asyncio.run(scenario())


def test_csv_import_accepts_financeiro_and_the_colaborador_alias():
    async def scenario():
        engine, sessions = await database()
        invitations = FakeInvitations()
        admin = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
        csv = ("nome,email,role\n"
               "Fabio Fin,fabio@empresa.com,financeiro\n"
               "Carla Colab,carla@empresa.com,colaborador\n"
               "Ana Admin,ana@empresa.com,admin\n"
               "Gil Gestor,gil@empresa.com,gestor\n").encode()
        async with users_client(sessions, invitations, admin) as client:
            response = await client.post("/users/import", files={"file": ("u.csv", csv, "text/csv")})
        assert response.status_code == 200
        body = response.json()
        assert {r["email"]: r["role"] for r in body["accepted"]} == {
            "fabio@empresa.com": "financeiro", "carla@empresa.com": "user",
            "ana@empresa.com": "admin",
        }
        assert [(r["email"], r["reasons"]) for r in body["rejected"]] == [
            ("gil@empresa.com",
             ["Role 'gestor' inválida. Roles permitidas: admin, financeiro, user"]),
        ]
        assert sorted(role for *_, role, _ in invitations.calls) == [
            "admin", "colaborador", "financeiro",
        ]
        await engine.dispose()

    asyncio.run(scenario())


def test_accepting_a_financeiro_invitation_creates_a_financeiro_user():
    async def scenario():
        engine, sessions = await database()
        raw = "f" * 43
        async with sessions() as db:
            db.add(Tenant(id=TENANT_A, name="A", cnpj="11111111111111", status="ativo"))
            await db.flush()
            db.add(Invitation(
                tenant_id=TENANT_A, email="fin@empresa.com", role=UserRole.financeiro,
                token_hash=hash_invitation_token(raw), status=InvitationStatus.pending,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))
            await db.commit()
            created = await SqlAlchemyInvitationRepository(db).accept(
                hash_invitation_token(raw), "Fabio", "senha-segura"
            )
            assert created.role == UserRole.financeiro
        await engine.dispose()

    asyncio.run(scenario())


# ------------------------------------------------------------------------- viagens


async def trips_scenario(caller):
    engine, sessions = await database()
    trip_ids = {key: uuid4() for key in ("colab1", "colab2", "other_tenant", "pending")}
    async with sessions() as db:
        db.add_all([Tenant(id=TENANT_A, name="A", cnpj="11111111111111", status="ativo"),
                    Tenant(id=TENANT_B, name="B", cnpj="22222222222222", status="ativo")])
        await db.flush()
        db.add_all([
            user(ADMIN_ID, TENANT_A, "Adm", UserRole.admin),
            user(FIN_ID, TENANT_A, "Fin", UserRole.financeiro),
            user(COLAB_1, TENANT_A, "Colab1", UserRole.colaborador),
            user(COLAB_2, TENANT_A, "Colab2", UserRole.colaborador),
            user(OTHER_TENANT_USER, TENANT_B, "Outro", UserRole.colaborador),
            ExpenseCategory(id=CATEGORY_ID, tenant_id=TENANT_A, name="Alimentação", active=True),
        ])
        await db.flush()
        for key, owner, tenant, state in (
            ("colab1", COLAB_1, TENANT_A, TripStatus.aberta),
            ("colab2", COLAB_2, TENANT_A, TripStatus.aprovada),
            ("pending", COLAB_1, TENANT_A, TripStatus.aguardando_aprovacao),
            ("other_tenant", OTHER_TENANT_USER, TENANT_B, TripStatus.aberta),
        ):
            db.add(Trip(id=trip_ids[key], tenant_id=tenant, user_id=owner, origin_city=key,
                        start_date=date(2026, 11, 1),
                        end_date=None if state == TripStatus.aberta else date(2026, 11, 3),
                        status=state))
        await db.flush()
        db.add(Expense(id=uuid4(), tenant_id=TENANT_A, trip_id=trip_ids["colab2"],
                       category_id=CATEGORY_ID, amount=Decimal("25.00"),
                       expense_date=date(2026, 11, 2), status="registrada", policy_reasons=[]))
        await db.commit()

    current = {"user": caller}
    audit = InMemoryApprovalAuditCollection()
    app = create_app()

    async def session_override():
        async with sessions() as db:
            yield db

    async def user_override():
        return current["user"]

    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[trips_session] = session_override
    app.dependency_overrides[get_approval_audit_collection_dep] = lambda: audit
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, client, current, trip_ids, audit


def test_financeiro_reads_every_trip_of_the_tenant_but_cannot_decide():
    async def scenario():
        fin = AuthenticatedUser(id=FIN_ID, tenant_id=TENANT_A, role="financeiro")
        engine, client, current, trips, audit = await trips_scenario(fin)

        listed = await client.get("/trips")
        assert listed.status_code == 200
        assert {t["origin_city"] for t in listed.json()["items"]} == {"colab1", "colab2", "pending"}
        assert listed.json()["total"] == 3  # nada do outro tenant

        detail = await client.get(f"/trips/{trips['colab2']}")
        assert detail.status_code == 200
        assert len(detail.json()["expenses"]) == 1
        assert (await client.get(f"/trips/{trips['colab1']}")).status_code == 200
        assert (await client.get(f"/trips/{trips['other_tenant']}")).status_code == 404

        assert (await client.post(f"/trips/{trips['pending']}/approve")).status_code == 403
        rejected = await client.post(f"/trips/{trips['pending']}/reject", json={"reason": "x"})
        assert rejected.status_code == 403
        batch = await client.post("/approvals/trips/approve",
                                  json={"trip_ids": [str(trips["pending"])]})
        assert batch.status_code == 403
        assert (await client.get("/approvals/trips")).status_code == 403
        assert audit.logs == []
        await client.aclose()
        await engine.dispose()

    asyncio.run(scenario())


def test_colaborador_still_sees_only_own_trips_and_admin_sees_all():
    async def scenario():
        colab = AuthenticatedUser(id=COLAB_2, tenant_id=TENANT_A, role="colaborador")
        engine, client, current, trips, _ = await trips_scenario(colab)
        own = await client.get("/trips")
        assert {t["origin_city"] for t in own.json()["items"]} == {"colab2"}
        assert (await client.get(f"/trips/{trips['colab1']}")).status_code == 404

        current["user"] = AuthenticatedUser(id=ADMIN_ID, tenant_id=TENANT_A, role="admin")
        assert (await client.get("/trips")).json()["total"] == 3
        await client.aclose()
        await engine.dispose()

    asyncio.run(scenario())
