"""Recuperação de senha por e-mail (token de uso único, só o hash fica no banco)."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import Protocol
from uuid import UUID

# Evita que alguém use o formulário para inundar a caixa de outra pessoa.
MIN_SECONDS_BETWEEN_REQUESTS = 60


class InvalidResetToken(Exception):
    """Token inexistente, já usado ou expirado."""


@dataclass(frozen=True)
class ResetTarget:
    tenant_id: UUID
    user_id: UUID
    email: str
    tenant_name: str


@dataclass(frozen=True)
class ResetDelivery:
    email: str
    tenant_name: str
    reset_url: str
    ttl_minutes: int


class PasswordResetRepository(Protocol):
    async def find_targets(self, email: str) -> list[ResetTarget]: ...
    async def issue(
        self, target: ResetTarget, token_hash: str, expires_at: datetime,
        min_interval: timedelta,
    ) -> bool: ...
    async def consume(self, token_hash: str, new_password: str) -> bool: ...


class PasswordResetNotifier(Protocol):
    async def send_reset(self, delivery: ResetDelivery) -> None: ...


def hash_reset_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


class PasswordResetService:
    def __init__(self, repository: PasswordResetRepository, notifier: PasswordResetNotifier,
                 reset_base_url: str, ttl_minutes: int = 60):
        self.repository = repository
        self.notifier = notifier
        self.reset_base_url = reset_base_url.rstrip("/")
        self.ttl = timedelta(minutes=ttl_minutes)

    async def prepare(self, email: str) -> list[ResetDelivery]:
        """Grava um token por conta ativa com este e-mail e devolve os envios pendentes.

        O mesmo e-mail pode existir em mais de um tenant; cada conta recebe o seu
        link. Nunca falha por e-mail desconhecido: o chamador responde igual nos
        dois casos.
        """
        deliveries: list[ResetDelivery] = []
        expires_at = datetime.now(timezone.utc) + self.ttl
        for target in await self.repository.find_targets(email.strip().lower()):
            raw_token = token_urlsafe(32)
            stored = await self.repository.issue(
                target, hash_reset_token(raw_token), expires_at,
                timedelta(seconds=MIN_SECONDS_BETWEEN_REQUESTS),
            )
            if stored:
                deliveries.append(ResetDelivery(
                    email=target.email, tenant_name=target.tenant_name,
                    reset_url=f"{self.reset_base_url}?token={raw_token}",
                    ttl_minutes=int(self.ttl.total_seconds() // 60),
                ))
        return deliveries

    async def deliver(self, deliveries: list[ResetDelivery]) -> None:
        for delivery in deliveries:
            await self.notifier.send_reset(delivery)

    async def reset(self, token: str, new_password: str) -> None:
        if not await self.repository.consume(hash_reset_token(token.strip()), new_password):
            raise InvalidResetToken("Token inválido ou expirado")
