from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from typing import Protocol
from uuid import UUID


class InvitationError(Exception):
    pass


class InvitationNotFound(InvitationError):
    pass


class InvitationExpired(InvitationError):
    pass


class InvitationAlreadyUsed(InvitationError):
    pass


class InvitationConflict(InvitationError):
    pass


@dataclass(frozen=True)
class CreatedInvitation:
    id: UUID
    tenant_id: UUID
    email: str
    role: str
    expires_at: datetime
    raw_token: str


class InvitationRepository(Protocol):
    async def issue(
        self, tenant_id: UUID, email: str, role: str, token_hash: str,
        expires_at: datetime, name: str | None = None,
    ): ...
    async def accept(self, token_hash: str, name: str | None, password: str): ...


class InvitationNotifier(Protocol):
    async def send_invitation(self, email: str, acceptance_url: str) -> None: ...


def hash_invitation_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


class InvitationService:
    def __init__(self, repository: InvitationRepository, notifier: InvitationNotifier,
                 acceptance_base_url: str, ttl_hours: int = 72):
        self.repository = repository
        self.notifier = notifier
        self.acceptance_base_url = acceptance_base_url.rstrip("/")
        self.ttl_hours = ttl_hours

    async def issue(
        self, tenant_id: UUID, email: str, role: str = "admin", name: str | None = None,
    ) -> CreatedInvitation:
        normalized_email = email.strip().lower()
        raw_token = token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(hours=self.ttl_hours)
        invitation = await self.repository.issue(
            tenant_id, normalized_email, role, hash_invitation_token(raw_token), expires_at,
            name=name.strip() if name else None,
        )
        await self.notifier.send_invitation(
            normalized_email, f"{self.acceptance_base_url}?token={raw_token}"
        )
        return CreatedInvitation(invitation.id, invitation.tenant_id, invitation.email,
                                 invitation.role.value, invitation.expires_at, raw_token)

    async def resend(self, tenant_id: UUID, email: str, role: str = "admin") -> CreatedInvitation:
        return await self.issue(tenant_id, email, role)

    async def accept(self, token: str, name: str | None, password: str):
        return await self.repository.accept(
            hash_invitation_token(token), name.strip() if name else None, password
        )
