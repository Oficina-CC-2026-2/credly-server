from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.invitations import CreatedInvitation, InvitationService


class UserManagementError(Exception):
    pass


class UserAlreadyExists(UserManagementError):
    pass


class ManagedUserNotFound(UserManagementError):
    pass


class InvalidManagedRole(UserManagementError):
    pass


MANAGED_ROLES = frozenset({"admin", "financeiro", "colaborador"})


class UserRepository(Protocol):
    async def find_by_email(self, tenant_id: UUID, email: str): ...
    async def list_by_tenant(self, tenant_id: UUID): ...
    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict): ...
    async def deactivate(self, tenant_id: UUID, user_id: UUID): ...


@dataclass
class UserManagementService:
    repository: UserRepository
    invitations: InvitationService

    @staticmethod
    def validate_role(role: str) -> None:
        if role not in MANAGED_ROLES:
            raise InvalidManagedRole("Role inválida para usuário de tenant")

    async def invite(self, tenant_id: UUID, email: str, role: str) -> CreatedInvitation:
        self.validate_role(role)
        normalized = email.strip().lower()
        if await self.repository.find_by_email(tenant_id, normalized) is not None:
            raise UserAlreadyExists("Já existe um usuário com este e-mail no tenant")
        return await self.invitations.issue(tenant_id, normalized, role)

    async def list(self, tenant_id: UUID):
        return await self.repository.list_by_tenant(tenant_id)

    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict):
        if "role" in changes:
            self.validate_role(changes["role"])
        return await self.repository.update(tenant_id, user_id, changes)

    async def deactivate(self, tenant_id: UUID, user_id: UUID):
        return await self.repository.deactivate(tenant_id, user_id)
