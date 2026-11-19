"""M6/L9: aceitar convite só ativa empresa pendente e só semeia a política na ativação."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import InvitationConflict, hash_invitation_token
from app.db.postgres.models import (
    Base, ExpenseCategory, Invitation, InvitationStatus, ReimbursementPolicy, Tenant, User,
)
from app.infrastructure.invitations import SqlAlchemyInvitationRepository

TOKEN = "t" * 43


async def accept_on(tenant_status: str, *, policy_active: bool | None = None):
    """Cria a empresa no estado pedido, aceita o convite e devolve o que mudou."""
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = uuid4()
    result = {}
    async with sessions() as session:
        session.add(Tenant(id=tenant_id, name="Empresa", cnpj="12345678901234",
                           status=tenant_status))
        await session.flush()
        if policy_active is not None:
            session.add(ReimbursementPolicy(
                tenant_id=tenant_id, nome="Política da casa", versao=1,
                vigente_desde=datetime.now(timezone.utc).date(), ativa=policy_active,
            ))
        session.add(Invitation(
            tenant_id=tenant_id, email="novo@empresa.com", name="Novo",
            token_hash=hash_invitation_token(TOKEN),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=72),
            status=InvitationStatus.pending,
        ))
        await session.commit()
        try:
            await SqlAlchemyInvitationRepository(session).accept(
                hash_invitation_token(TOKEN), None, "senha-segura-1")
        except InvitationConflict as error:
            result["error"] = str(error)
            await session.rollback()
    async with sessions() as session:
        result["tenant"] = (await session.get(Tenant, tenant_id)).status
        result["users"] = (await session.scalar(select(func.count(User.id)))) or 0
        result["invitation"] = (await session.scalar(select(Invitation.status)))
        result["policies"] = (await session.scalar(
            select(func.count(ReimbursementPolicy.id)))) or 0
        result["active_policies"] = (await session.scalar(select(func.count(ReimbursementPolicy.id))
                                     .where(ReimbursementPolicy.ativa.is_(True)))) or 0
        result["categories"] = (await session.scalar(select(func.count(ExpenseCategory.id)))) or 0
    await engine.dispose()
    return result


def test_accepting_an_old_invitation_does_not_reactivate_a_suspended_tenant():
    result = asyncio.run(accept_on("suspenso"))
    assert "suspensa" in result["error"]
    assert result["tenant"] == "suspenso"
    assert result["users"] == 0
    # o convite não é queimado: vale quando a empresa for reativada
    assert result["invitation"] == InvitationStatus.pending


def test_pending_tenant_becomes_active_and_gets_the_default_policy():
    result = asyncio.run(accept_on("pendente"))
    assert "error" not in result
    assert result["tenant"] == "ativo" and result["users"] == 1
    assert result["active_policies"] == 1 and result["categories"] == 5


def test_invitation_in_an_active_tenant_does_not_recreate_a_deactivated_policy():
    result = asyncio.run(accept_on("ativo", policy_active=False))
    assert "error" not in result
    assert result["tenant"] == "ativo" and result["users"] == 1
    assert result["policies"] == 1 and result["active_policies"] == 0
    assert result["categories"] == 0


@pytest.mark.parametrize("status", ["ativo"])
def test_invitation_in_an_active_tenant_with_policy_keeps_status(status):
    result = asyncio.run(accept_on(status, policy_active=True))
    assert result["tenant"] == "ativo" and result["policies"] == 1
