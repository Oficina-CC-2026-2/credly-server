import logging
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.invitations import (
    InvitationAlreadyUsed, InvitationConflict, InvitationExpired, InvitationNotFound,
)
from app.application.notifications import EmailSender
from app.db.postgres.models import Invitation, InvitationStatus, Tenant, User, UserRole
from app.infrastructure.notifications import email_sender_for
from app.infrastructure.security import hash_password
from app.modules.policies.default_policy import seed_default_policy
from app.infrastructure.settings import Settings, get_settings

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


class EmailInvitationNotifier:
    """Entrega o convite pelo mesmo remetente das notificações de aprovação.

    Com ``CREDLY_SMTP_HOST`` o e-mail sai por SMTP; sem ele, o remetente de console
    registra o envio (em development com o link, nos demais ambientes sem ele).
    A falha de entrega não desfaz o convite, que já foi gravado: o admin pode
    reenviar por ``POST /invites/{id}/resend``.
    """

    SUBJECT = "[Credly] Você foi convidado para o Credly"

    def __init__(self, sender: EmailSender) -> None:
        self.sender = sender

    async def send_invitation(self, email: str, acceptance_url: str) -> None:
        body = (
            "Olá,\n\n"
            "Você foi convidado para acessar o Credly. Para ativar a conta e definir "
            "a sua senha, abra o link abaixo:\n\n"
            f"{acceptance_url}\n\n"
            "O link é de uso único e expira. Se ele deixar de funcionar, peça um novo "
            "convite ao administrador da sua empresa.\n\n"
            "Se você não esperava este convite, ignore esta mensagem."
        )
        try:
            await self.sender.send(to=email, subject=self.SUBJECT, body=body)
        except Exception as exc:
            # Sem o endereço nem a exceção completa no log: ela pode carregar o destinatário.
            logger.error("Falha ao enviar e-mail de convite (%s)", type(exc).__name__)


def invitation_notifier_for(settings: Settings) -> EmailInvitationNotifier:
    return EmailInvitationNotifier(email_sender_for(settings))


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
            await self.session.flush()
            # Relê antes do commit: o tenant vai em `set_config(..., true)`, que vale só até o
            # fim da transação, e depois dele a policy RLS esconderia a linha recém-gravada.
            await self.session.refresh(invitation)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise InvitationConflict("Não foi possível emitir o convite") from exc
        return invitation

    async def list_by_tenant(self, tenant_id: UUID) -> list[Invitation]:
        await self._set_local("app.current_tenant", str(tenant_id))
        rows = await self.session.scalars(
            select(Invitation)
            .where(Invitation.tenant_id == tenant_id,
                   Invitation.status != InvitationStatus.revoked)
            .order_by(Invitation.created_at.desc(), Invitation.id)
        )
        return list(rows.all())

    async def get(self, tenant_id: UUID, invitation_id: UUID) -> Invitation | None:
        await self._set_local("app.current_tenant", str(tenant_id))
        return await self.session.scalar(
            select(Invitation).where(Invitation.id == invitation_id,
                                     Invitation.tenant_id == tenant_id)
        )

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
            # A policy de escrita de `invitation` exige o tenant; a de leitura aceitou só o token.
            await self._set_local("app.current_tenant", str(invitation.tenant_id))
            invitation.status = InvitationStatus.expired
            await self.session.commit()
            raise InvitationExpired("Convite expirado; solicite um reenvio")

        await self._set_local("app.current_tenant", str(invitation.tenant_id))
        tenant = await self.session.get(Tenant, invitation.tenant_id)
        if tenant is None:
            raise InvitationNotFound("Tenant do convite não encontrado")
        if tenant.status == "suspenso":
            # Convite antigo (72 h) não desfaz a suspensão decidida pelo super admin.
            raise InvitationConflict("Empresa suspensa; o convite não pode ser aceito")
        resolved_name = invitation.name or (name.strip() if name else "")
        if not resolved_name:
            raise InvitationConflict("Nome é obrigatório para aceitar o convite")
        user = User(tenant_id=invitation.tenant_id, name=resolved_name, email=invitation.email,
                    hashed_password=hash_password(password), role=invitation.role,
                    is_active=True)
        self.session.add(user)
        first_activation = tenant.status == "pendente"
        if first_activation:
            tenant.status = "ativo"
        invitation.status = InvitationStatus.accepted
        invitation.accepted_at = now
        if first_activation:
            # Política e categorias padrão só na ativação da empresa: nos convites seguintes
            # recriá-las desfaria a desativação deliberada feita pelo admin.
            await seed_default_policy(self.session, tenant.id, tenant.name)
        try:
            await self.session.flush()
            await self.session.refresh(user)  # antes do commit, como em `issue`
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise InvitationConflict("Já existe um usuário para este convite") from exc
        return user
