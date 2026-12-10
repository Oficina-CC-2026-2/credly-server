import secrets
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.users import (
    ANONYMIZED_NAME,
    LastActiveAdmin,
    ManagedUserNotFound,
    UserAlreadyAnonymized,
    UserStillActive,
    anonymized_email,
    is_anonymized,
)
from app.db.postgres.models import Invitation, InvitationStatus, User, UserRole
from app.infrastructure.security import hash_password


def _revoke_sessions(user: User) -> None:
    """Invalida access e refresh tokens já emitidos para o usuário (ver User.token_version)."""
    user.token_version = (user.token_version or 0) + 1


def apply_user_anonymization(user: User) -> str:
    """Troca os dados pessoais do usuário pelos valores anônimos (S6-15). Devolve o e-mail antigo.

    Fonte única do que a anonimização apaga, usada pelo pedido do titular (API) e pela
    retenção (app/modules/retention). Não faz commit nem mexe nos convites.
    """
    old_email = user.email
    user.name = ANONYMIZED_NAME
    user.email = anonymized_email(user.id)
    user.cpf = None
    user.phone = None
    user.pix_key = None
    user.pix_key_type = None
    user.department = None
    user.manager_id = None
    # Senha aleatória descartada: a conta não volta a ser acessível.
    user.hashed_password = hash_password(secrets.token_urlsafe(32))
    _revoke_sessions(user)
    return old_email


def invitation_anonymization_statements(tenant_id: UUID, old_email: str, new_email: str):
    """Os dois UPDATEs que anonimizam os convites do titular: dados pessoais e revogação dos pendentes."""
    scrub = (
        update(Invitation)
        .where(
            Invitation.tenant_id == tenant_id,
            func.lower(Invitation.email) == old_email.lower(),
        )
        .values(email=new_email, name=None)
        .execution_options(synchronize_session=False)
    )
    revoke = (
        update(Invitation)
        .where(
            Invitation.tenant_id == tenant_id,
            Invitation.email == new_email,
            Invitation.status == InvitationStatus.pending,
        )
        .values(status=InvitationStatus.revoked)
        .execution_options(synchronize_session=False)
    )
    return scrub, revoke


class SqlAlchemyUserManagementRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find_by_email(self, tenant_id: UUID, email: str) -> User | None:
        return await self.session.scalar(
            select(User).where(
                User.tenant_id == tenant_id,
                User.email == email,
            )
        )

    async def list_by_tenant(self, tenant_id: UUID) -> list[User]:
        result = await self.session.scalars(
            select(User).where(User.tenant_id == tenant_id).order_by(User.name, User.id)
        )
        return list(result.all())

    async def _locked(self, tenant_id: UUID, user_id: UUID) -> User:
        user = await self.session.scalar(
            select(User).where(
                User.id == user_id,
                User.tenant_id == tenant_id,
            ).with_for_update()
        )
        if user is None:
            raise ManagedUserNotFound("Usuário não encontrado")
        return user

    async def _refuse_if_last_admin(self, tenant_id: UUID, user_id: UUID) -> None:
        """Recusa tirar o único admin ativo do tenant (desativar ou rebaixar).

        Trava todos os admins ativos, em ordem de id, antes de ler o alvo: dois admins
        que se desativam ao mesmo tempo se serializam, e um deles vê o outro já inativo.
        """
        admins = list(await self.session.scalars(
            select(User.id)
            .where(User.tenant_id == tenant_id, User.role == UserRole.admin,
                   User.is_active.is_(True))
            .order_by(User.id)
            .with_for_update()
        ))
        if admins == [user_id]:
            await self.session.rollback()  # libera os locks
            raise LastActiveAdmin(
                "O tenant precisa de ao menos um admin ativo; "
                "promova outro usuário a admin antes"
            )

    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict) -> User:
        if "role" in changes and UserRole(changes["role"]) != UserRole.admin:
            await self._refuse_if_last_admin(tenant_id, user_id)
        user = await self._locked(tenant_id, user_id)
        for field, value in changes.items():
            if field == "role" and UserRole(value) != user.role:
                _revoke_sessions(user)  # o papel vai nas claims: tokens antigos deixam de valer
            setattr(user, field, UserRole(value) if field == "role" else value)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def deactivate(self, tenant_id: UUID, user_id: UUID) -> User:
        await self._refuse_if_last_admin(tenant_id, user_id)
        user = await self._locked(tenant_id, user_id)
        user.is_active = False
        user.deactivated_at = datetime.now(timezone.utc)
        _revoke_sessions(user)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def anonymize(self, tenant_id: UUID, user_id: UUID) -> tuple[User, int]:
        """S6-15: troca os dados pessoais do usuário e dos convites dele.

        Não faz commit: o serviço grava a auditoria e só então chama commit().
        Devolve o usuário e quantos convites foram anonimizados.
        """
        user = await self._locked(tenant_id, user_id)
        if user.is_active:
            raise UserStillActive("Desative o usuário antes de anonimizar os dados")
        if is_anonymized(user):
            raise UserAlreadyAnonymized("Os dados deste usuário já foram anonimizados")

        old_email = apply_user_anonymization(user)

        # Convites guardam e-mail e nome do titular.
        scrub, revoke = invitation_anonymization_statements(tenant_id, old_email, user.email)
        result = await self.session.execute(scrub)
        await self.session.execute(revoke)
        await self.session.flush()
        return user, result.rowcount or 0

    async def commit(self) -> None:
        await self.session.commit()
