# Define a entidade pura do convite na camada de domínio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

@dataclass
class Invite:
    id: Optional[str]
    email: str
    tenant_id: str
    role: str
    token: str
    expires_at: datetime
    status: str = "pending"  # pending, accepted, expired