from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.users import ManagedUserNotFound
from app.db.postgres.models import User, UserRole


class SqlAlchemyUserManagementRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find_by_email(self, tenant_id: UUID, email: str) -> User | None:
        return await self.session.scalar(
            select(User).where(
                User.tenant_id == tenant_id,
                User.email == email,
            )
        )

    async def list_by_tenant(self, tenant_id: UUID) -> list[User]:
        result = await self.session.scalars(
            select(User).where(User.tenant_id == tenant_id).order_by(User.name, User.id)
        )
        return list(result.all())

    async def _locked(self, tenant_id: UUID, user_id: UUID) -> User:
        user = await self.session.scalar(
            select(User).where(
                User.id == user_id,
                User.tenant_id == tenant_id,
            ).with_for_update()
        )
        if user is None:
            raise ManagedUserNotFound("Usuário não encontrado")
        return user

    async def update(self, tenant_id: UUID, user_id: UUID, changes: dict) -> User:
        user = await self._locked(tenant_id, user_id)
        for field, value in changes.items():
            setattr(user, field, UserRole(value) if field == "role" else value)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def deactivate(self, tenant_id: UUID, user_id: UUID) -> User:
        user = await self._locked(tenant_id, user_id)
        user.is_active = False
        await self.session.commit()
        await self.session.refresh(user)
        return user
