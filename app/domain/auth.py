from dataclasses import dataclass, field
from uuid import UUID


@dataclass(frozen=True)
class AuthUser:
    id: UUID
    tenant_id: UUID
    role: str
    is_active: bool
    password_hash: str = field(repr=False)
