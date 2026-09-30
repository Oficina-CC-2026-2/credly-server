# Implementa o CRUD de usuários com isolamento de tenant (tenant_id tirado do token, nunca do payload). Reutiliza a lógica de convite da S3-02 para a criação.
import uuid
from typing import List, Optional
from app.domain.entities.user import User

class CreateUserUseCase:
    def __init__(self, user_repo, invite_use_case):
        self.user_repo = user_repo
        self.invite_use_case = invite_use_case

    def execute(self, current_user, email: str, role: str) -> dict:
        # 1. Regra: Admin não pode criar super_admin
        User.validate_role(role)

        # 2. Regra: E-mail único
        existing_user = self.user_repo.get_by_email(email)
        if existing_user:
            raise ValueError("Já existe um usuário cadastrado com este e-mail.")

        # 3. Reuso do fluxo da S3-02: Dispara o convite usando o tenant_id do Admin logado
        invite = self.invite_use_case.execute(current_user, email=email, role=role)

        return {
            "message": "Usuário cadastrado com sucesso. Convite enviado por e-mail!",
            "email": email,
            "role": role,
            "tenant_id": current_user.tenant_id,  # Garante isolamento
            "invite_token": invite.token if hasattr(invite, 'token') else None
        }

class ListUsersUseCase:
    def __init__(self, user_repo):
        self.user_repo = user_repo

    def execute(self, current_user) -> List[User]:
        # Filtro automático: busca APENAS usuários do mesmo tenant_id do Admin
        return self.user_repo.get_all_by_tenant(current_user.tenant_id)

class UpdateUserUseCase:
    def __init__(self, user_repo):
        self.user_repo = user_repo

    def execute(self, current_user, user_id: str, name: Optional[str], role: Optional[str]) -> User:
        user = self.user_repo.get_by_id(user_id)
        if not user or user.tenant_id != current_user.tenant_id:
            raise PermissionError("Usuário não encontrado ou não pertence ao seu tenant.")

        if role:
            User.validate_role(role)
            user.role = role

        if name:
            user.name = name

        return self.user_repo.save(user)

class DeactivateUserUseCase:
    def __init__(self, user_repo):
        self.user_repo = user_repo

    def execute(self, current_user, user_id: str) -> dict:
        user = self.user_repo.get_by_id(user_id)
        # Teste de isolamento cross-tenant: nega se for de outro tenant
        if not user or user.tenant_id != current_user.tenant_id:
            raise PermissionError("Acesso negado: Usuário pertence a outro tenant.")

        user.is_active = False
        self.user_repo.save(user)
        return {"message": "Usuário desativado com sucesso."}