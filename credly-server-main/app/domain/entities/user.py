# Define a entidade do Usuário e garante que só os papéis admin e user (ou colaborador) possam ser atribuídos (bloqueando super_admin).
from dataclasses import dataclass
from typing import Optional

@dataclass
class User:
    id: Optional[str]
    email: str
    name: str
    tenant_id: str
    role: str  # "admin" ou "user"
    is_active: bool = True

    @staticmethod
    def validate_role(role: str):
        allowed_roles = ["admin", "user", "colaborador"]
        if role not in allowed_roles:
            raise ValueError(f"Papel inválido '{role}'. Admin só pode atribuir 'admin' ou 'user'.")