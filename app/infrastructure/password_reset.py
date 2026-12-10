import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.notifications import EmailSender
from app.application.password_reset import ResetDelivery, ResetTarget
from app.db.postgres.models import PasswordResetToken, Tenant, User
from app.infrastructure.notifications import email_sender_for
from app.infrastructure.security import hash_password
from app.infrastructure.settings import Settings

logger = logging.getLogger("credly.notifications")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class SqlAlchemyPasswordResetRepository:
    """Sessão da aplicação (papel ``api_user``, sujeita ao RLS). O fluxo é anônimo e procura o
    e-mail em todos os tenants: essa busca passa por ``credly_reset_find_targets``, função
    SECURITY DEFINER estreita (migração u9f4a7c1d2e8). Cada gravação declara o tenant do alvo e
    a leitura do token usa a policy por token de ``password_reset_token``.
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def _set_local(self, key: str, value: str) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            await self.session.execute(
                text("SELECT set_config(:key, :value, true)"), {"key": key, "value": value},
            )

    async def find_targets(self, email: str) -> list[ResetTarget]:
        if self.session.get_bind().dialect.name == "postgresql":
            result = await self.session.execute(
                text("SELECT tenant_id, user_id, email, tenant_name "
                     "FROM public.credly_reset_find_targets(:email)"),
                {"email": email},
            )
            return [ResetTarget(tenant_id=t, user_id=u, email=e, tenant_name=n)
                    for t, u, e, n in result.all()]
        rows = await self.session.execute(
            select(User.tenant_id, User.id, User.email, Tenant.name)
            .join(Tenant, Tenant.id == User.tenant_id)
            .where(
                func.lower(func.trim(User.email)) == email,
                User.is_active.is_(True),
                Tenant.status != "suspenso",
            )
            .order_by(User.tenant_id)
        )
        return [ResetTarget(tenant_id=t, user_id=u, email=e, tenant_name=n)
                for t, u, e, n in rows.all()]

    async def issue(
        self, target: ResetTarget, token_hash: str, expires_at: datetime,
        min_interval: timedelta,
    ) -> bool:
        await self._set_local("app.current_tenant", str(target.tenant_id))
        now = datetime.now(timezone.utc)
        pending = (await self.session.scalars(
            select(PasswordResetToken)
            .where(PasswordResetToken.tenant_id == target.tenant_id,
                   PasswordResetToken.user_id == target.user_id,
                   PasswordResetToken.used_at.is_(None))
            .order_by(PasswordResetToken.created_at.desc())
        )).all()
        newest = next(
            (t for t in pending if _aware(t.expires_at) > now), None
        )
        if newest is not None and now - _aware(newest.created_at) < min_interval:
            await self.session.rollback()
            return False
        # Links já emitidos continuam válidos até expirar ou serem usados (`consume` queima
        # todos os pendentes da conta). Revogar aqui deixaria qualquer um que souber o e-mail
        # invalidar, a cada minuto, o link que a vítima está prestes a abrir; o cooldown e o
        # limiter por IP e e-mail já contêm o volume.
        self.session.add(PasswordResetToken(
            tenant_id=target.tenant_id, user_id=target.user_id,
            token_hash=token_hash, expires_at=expires_at,
        ))
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            return False
        return True

    async def consume(self, token_hash: str, new_password: str) -> bool:
        await self._set_local("app.current_password_reset_token", token_hash)
        token = await self.session.scalar(
            select(PasswordResetToken)
            .where(PasswordResetToken.token_hash == token_hash)
            .with_for_update()
        )
        now = datetime.now(timezone.utc)
        if token is None or token.used_at is not None or _aware(token.expires_at) <= now:
            await self.session.rollback()
            return False
        await self._set_local("app.current_tenant", str(token.tenant_id))
        user = await self.session.scalar(
            select(User)
            .where(User.id == token.user_id, User.tenant_id == token.tenant_id)
            .with_for_update()
        )
        if user is None or not user.is_active:
            await self.session.rollback()
            return False
        user.hashed_password = await asyncio.to_thread(hash_password, new_password)
        # Quem roubou a sessão não a mantém: tokens emitidos antes da troca deixam de valer.
        user.token_version = (user.token_version or 0) + 1
        await self.session.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.tenant_id == token.tenant_id,
                   PasswordResetToken.user_id == token.user_id,
                   PasswordResetToken.used_at.is_(None))
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )
        try:
            await self.session.commit()
        except SQLAlchemyError:
            await self.session.rollback()
            raise
        return True


class EmailPasswordResetNotifier:
    SUBJECT = "[Credly] Redefinição de senha"

    def __init__(self, sender: EmailSender) -> None:
        self.sender = sender

    async def send_reset(self, delivery: ResetDelivery) -> None:
        body = (
            "Olá,\n\n"
            f"Recebemos um pedido para redefinir a senha da sua conta no Credly "
            f"({delivery.tenant_name}). Para escolher uma nova senha, abra o link abaixo:\n\n"
            f"{delivery.reset_url}\n\n"
            f"O link vale por {delivery.ttl_minutes} minutos e só pode ser usado uma vez.\n\n"
            "Se você não pediu a redefinição, ignore esta mensagem: a sua senha atual continua valendo."
        )
        try:
            await self.sender.send(to=delivery.email, subject=self.SUBJECT, body=body)
        except Exception as exc:
            # Nem o endereço nem o link no log: a exceção pode carregar o destinatário.
            logger.error("Falha ao enviar e-mail de redefinição de senha (%s)", type(exc).__name__)


def password_reset_notifier_for(settings: Settings) -> EmailPasswordResetNotifier:
    return EmailPasswordResetNotifier(email_sender_for(settings))
