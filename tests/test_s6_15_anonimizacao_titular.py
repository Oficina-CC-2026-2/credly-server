"""S6-15 · Exclusão de dados a pedido do titular.

Admin anonimiza nome, e-mail e CPF de um usuário desligado; valores e
categorias das despesas ficam para relatório; a ação vai para a auditoria.
"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.users import (
    ANONYMIZED_NAME,
    ManagedUserNotFound,
    UserAlreadyAnonymized,
    UserManagementService,
    UserStillActive,
    anonymized_email,
)
from app.db.mongo.privacy_audit import InMemoryPrivacyAuditCollection
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Invitation, InvitationStatus, Tenant, Trip, TripStatus,
    User, UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.infrastructure.security import hash_password, verify_password
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_management_service, router

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
ADMIN_A = UUID("aaaaaaaa-0000-0000-0000-00000000000a")
NOME, EMAIL, CPF = "Maria Exemplo", "maria@empresa-a.com", "52998224725"


class FalhaNaAuditoria(InMemoryPrivacyAuditCollection):
    async def record(self, **fields):
        raise ConnectionError("Mongo fora do ar")


async def _banco():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}
    async with sessions() as s:
        s.add_all([Tenant(id=TENANT_A, name="A", cnpj="11222333000181"),
                   Tenant(id=TENANT_B, name="B", cnpj="11444777000161")])
        await s.flush()
        senha = hash_password("senha-antiga")
        titular = User(tenant_id=TENANT_A, name=NOME, email=EMAIL, cpf=CPF, phone="61999990000",
                       pix_key=CPF, pix_key_type="cpf", department="Comercial",
                       hashed_password=senha, role=UserRole.colaborador, is_active=False)
        ativo = User(tenant_id=TENANT_A, name="Ativo", email="ativo@empresa-a.com", cpf="11144477735",
                     hashed_password=senha, role=UserRole.colaborador, is_active=True)
        outro = User(tenant_id=TENANT_B, name="Joana B", email="joana@empresa-b.com", cpf="39053344705",
                     hashed_password=senha, role=UserRole.colaborador, is_active=False)
        s.add_all([titular, ativo, outro])
        await s.flush()
        categoria = ExpenseCategory(tenant_id=TENANT_A, name="Hospedagem")
        s.add(categoria)
        await s.flush()
        viagem = Trip(tenant_id=TENANT_A, user_id=titular.id, origin_city="Brasília",
                      start_date=date(2026, 9, 1), end_date=date(2026, 9, 3),
                      status=TripStatus.encerrada)
        s.add(viagem)
        await s.flush()
        despesa = Expense(tenant_id=TENANT_A, trip_id=viagem.id, category_id=categoria.id,
                          amount=Decimal("320.50"), expense_date=date(2026, 9, 1),
                          status="registrada", policy_status="conforme", policy_reasons=[])
        s.add(despesa)
        s.add(Invitation(tenant_id=TENANT_A, email=EMAIL, name=NOME, role=UserRole.colaborador,
                         token_hash="a" * 64, status=InvitationStatus.pending,
                         expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
        await s.commit()
        ids.update(titular=titular.id, ativo=ativo.id, outro=outro.id,
                   despesa=despesa.id, categoria=categoria.id, viagem=viagem.id)
    return engine, sessions, ids


def _service(session, audit):
    return UserManagementService(SqlAlchemyUserManagementRepository(session), invitations=None,
                                 privacy_audit=audit)


def test_anonimiza_dados_pessoais_e_mantem_despesas_para_relatorio():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        async with sessions() as s:
            await _service(s, audit).anonymize(TENANT_A, ids["titular"], ADMIN_A, reason="pedido 42")
        async with sessions() as s:
            u = await s.get(User, ids["titular"])
            despesa = await s.get(Expense, ids["despesa"])
            viagem = await s.get(Trip, ids["viagem"])
            convite = await s.scalar(select(Invitation))
        await engine.dispose()

        assert u.name == ANONYMIZED_NAME
        assert u.email == anonymized_email(ids["titular"])
        assert u.cpf is u.phone is u.pix_key is u.pix_key_type is None
        assert u.is_active is False
        assert not verify_password("senha-antiga", u.hashed_password)
        assert u.department is None and u.manager_id is None and u.tenant_id == TENANT_A
        # despesas e viagem ficam para relatório
        assert despesa.amount == Decimal("320.50") and despesa.category_id == ids["categoria"]
        assert viagem.user_id == ids["titular"] and viagem.status == TripStatus.encerrada
        # convite também trazia nome e e-mail
        assert convite.email == u.email and convite.name is None
        assert convite.status == InvitationStatus.revoked
        # auditoria registrada, sem o dado apagado
        (log,) = audit.logs
        assert log["action"] == "anonimizacao_titular" and log["reason"] == "pedido 42"
        assert log["user_id"] == str(ADMIN_A) and log["tenant_id"] == str(TENANT_A)
        assert log["resource_id"] == str(ids["titular"])
        assert log["depois"]["convites_anonimizados"] == 1
        texto = repr(log)
        assert NOME not in texto and EMAIL not in texto and CPF not in texto
    asyncio.run(cenario())


@pytest.mark.parametrize("alvo, tenant, erro", [
    ("ativo", TENANT_A, UserStillActive),       # precisa estar desligado
    ("outro", TENANT_A, ManagedUserNotFound),   # cross-tenant: admin de A não acha usuário de B
])
def test_recusa_usuario_ativo_e_de_outro_tenant(alvo, tenant, erro):
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        async with sessions() as s:
            with pytest.raises(erro):
                await _service(s, audit).anonymize(tenant, ids[alvo], ADMIN_A)
        async with sessions() as s:
            u = await s.get(User, ids[alvo])
        await engine.dispose()
        assert u.cpf is not None and "anonimizado" not in u.email
        assert audit.logs == []
    asyncio.run(cenario())


def test_nao_anonimiza_duas_vezes():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        async with sessions() as s:
            await _service(s, audit).anonymize(TENANT_A, ids["titular"], ADMIN_A)
        async with sessions() as s:
            with pytest.raises(UserAlreadyAnonymized):
                await _service(s, audit).anonymize(TENANT_A, ids["titular"], ADMIN_A)
        await engine.dispose()
        assert len(audit.logs) == 1
    asyncio.run(cenario())


def test_sem_auditoria_nada_e_apagado():
    async def cenario():
        engine, sessions, ids = await _banco()
        async with sessions() as s:
            with pytest.raises(ConnectionError):
                await _service(s, FalhaNaAuditoria()).anonymize(TENANT_A, ids["titular"], ADMIN_A)
        async with sessions() as s:
            u = await s.get(User, ids["titular"])
        await engine.dispose()
        assert (u.name, u.email, u.cpf) == (NOME, EMAIL, CPF)
    asyncio.run(cenario())


def test_http_admin_do_tenant_do_token_e_isolamento():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        app = FastAPI()
        app.include_router(router)
        papel = {"role": "colaborador", "tenant": TENANT_A}

        async def usuario_logado():
            return AuthenticatedUser(id=ADMIN_A, tenant_id=papel["tenant"], role=papel["role"])

        async def service_override():
            async with sessions() as s:
                yield _service(s, audit)

        app.dependency_overrides[get_current_user] = usuario_logado
        app.dependency_overrides[get_user_management_service] = service_override
        url = f"/users/{ids['titular']}/anonymize"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            negado = await c.post(url)
            papel["role"] = "admin"
            papel["tenant"] = TENANT_B
            outro_tenant = await c.post(url)
            papel["tenant"] = TENANT_A
            com_tenant_no_body = await c.post(url, json={"tenant_id": str(TENANT_B)})
            ativo = await c.post(f"/users/{ids['ativo']}/anonymize")
            ok = await c.post(url, json={"motivo": "pedido do titular"})
            de_novo = await c.post(url)
        await engine.dispose()

        assert negado.status_code == 403
        assert outro_tenant.status_code == 404
        assert com_tenant_no_body.status_code == 422
        assert ativo.status_code == 409
        assert ok.status_code == 200
        assert ok.json()["name"] == ANONYMIZED_NAME and ok.json()["is_active"] is False
        assert de_novo.status_code == 409
        assert len(audit.logs) == 1 and audit.logs[0]["reason"] == "pedido do titular"
    asyncio.run(cenario())
