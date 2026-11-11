import logging
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.invitations import (
    InvitationAlreadyUsed, InvitationConflict, InvitationExpired, InvitationNotFound,
)
from app.db.postgres.models import Invitation, InvitationStatus, Tenant, User, UserRole
from app.infrastructure.security import hash_password
from app.modules.policies.default_policy import seed_default_policy
from app.infrastructure.settings import get_settings

logger = logging.getLogger("credly.notifications")


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


class ConsoleInvitationNotifier:
    async def send_invitation(self, email: str, acceptance_url: str) -> None:
        # S6-03: o link carrega o token do convite; só pode ir para o log em desenvolvimento.
        if get_settings().environment == "development":
            logger.warning("[DEV NOTIFICATION] Convite enviado para %s: %s", email, acceptance_url)
        else:
            logger.info("Convite registrado para %s (link omitido do log)", _mask_email(email))


class SqlAlchemyInvitationRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _set_local(self, key: str, value: str) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            await self.session.execute(
                text("SELECT set_config(:key, :value, true)"),
                {"key": key, "value": value},
            )

    async def issue(
        self, tenant_id: UUID, email: str, role: str, token_hash: str,
        expires_at: datetime, name: str | None = None,
    ) -> Invitation:
        await self._set_local("app.current_tenant", str(tenant_id))
        await self.session.execute(
            update(Invitation).where(
                Invitation.tenant_id == tenant_id,
                Invitation.email == email,
                Invitation.status == InvitationStatus.pending,
            ).values(status=InvitationStatus.revoked)
        )
        invitation = Invitation(tenant_id=tenant_id, email=email, name=name,
                                role=UserRole(role),
                                token_hash=token_hash, expires_at=expires_at,
                                status=InvitationStatus.pending)
        self.session.add(invitation)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise InvitationConflict("Não foi possível emitir o convite") from exc
        await self.session.refresh(invitation)
        return invitation

    async def accept(self, token_hash: str, name: str | None, password: str) -> User:
        await self._set_local("app.current_invitation_token", token_hash)
        invitation = await self.session.scalar(
            select(Invitation).where(Invitation.token_hash == token_hash).with_for_update()
        )
        if invitation is None:
            raise InvitationNotFound("Convite inválido")
        if invitation.status != InvitationStatus.pending:
            raise InvitationAlreadyUsed("Convite já utilizado ou substituído; solicite um reenvio")
        now = datetime.now(timezone.utc)
        expires_at = invitation.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if now >= expires_at:
            invitation.status = InvitationStatus.expired
            await self.session.commit()
            raise InvitationExpired("Convite expirado; solicite um reenvio")

        await self._set_local("app.current_tenant", str(invitation.tenant_id))
        tenant = await self.session.get(Tenant, invitation.tenant_id)
        if tenant is None:
            raise InvitationNotFound("Tenant do convite não encontrado")
        resolved_name = invitation.name or (name.strip() if name else "")
        if not resolved_name:
            raise InvitationConflict("Nome é obrigatório para aceitar o convite")
        user = User(tenant_id=invitation.tenant_id, name=resolved_name, email=invitation.email,
                    hashed_password=hash_password(password), role=invitation.role,
                    is_active=True)
        self.session.add(user)
        tenant.status = "ativo"
        invitation.status = InvitationStatus.accepted
        invitation.accepted_at = now
        await seed_default_policy(self.session, tenant.id, tenant.name)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise InvitationConflict("Já existe um usuário para este convite") from exc
        await self.session.refresh(user)
        return user
