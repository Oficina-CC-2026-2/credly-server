from dataclasses import dataclass, field
from uuid import UUID


@dataclass(frozen=True)
class AuthUser:
    id: UUID
    tenant_id: UUID | None
    role: str
    is_active: bool
    password_hash: str = field(repr=False)
    token_version: int = 0


@dataclass(frozen=True)
class AuthenticatedUser:
    """Identity from a validated token, without password or database state."""
    id: UUID
    tenant_id: UUID | None
    role: str
    token_version: int = 0
    session_id: str | None = None
