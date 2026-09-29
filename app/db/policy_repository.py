from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.postgres.models import PolicyRule, ReimbursementPolicy


class PolicyRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _not_found() -> HTTPException:
        return HTTPException(status.HTTP_404_NOT_FOUND, "Política não encontrada")

    async def _commit(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            cause = getattr(exc.orig, "__cause__", None)
            constraint_name = (
                getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                or getattr(exc.orig, "constraint_name", None)
                or getattr(cause, "constraint_name", None)
            )
            if constraint_name == "uq_reimbursement_policy_one_active_per_tenant":
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "O tenant já possui uma política ativa",
                ) from exc
            raise

    async def list_policies(self, tenant_id: UUID) -> list[ReimbursementPolicy]:
        result = await self.session.execute(
            select(ReimbursementPolicy)
            .where(ReimbursementPolicy.tenant_id == tenant_id)
            .order_by(ReimbursementPolicy.nome, ReimbursementPolicy.versao.desc())
        )
        return list(result.scalars().all())

    async def get_policy(self, policy_id: UUID, tenant_id: UUID) -> ReimbursementPolicy:
        result = await self.session.execute(
            select(ReimbursementPolicy).where(
                ReimbursementPolicy.id == policy_id,
                ReimbursementPolicy.tenant_id == tenant_id,
            )
        )
        policy = result.scalar_one_or_none()
        if policy is None:
            raise self._not_found()
        return policy

    async def create_policy(
        self, tenant_id: UUID, values: dict[str, Any]
    ) -> ReimbursementPolicy:
        policy = ReimbursementPolicy(tenant_id=tenant_id, **values)
        self.session.add(policy)
        await self._commit()
        await self.session.refresh(policy)
        return policy

    async def update_policy(
        self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]
    ) -> ReimbursementPolicy:
        policy = await self.get_policy(policy_id, tenant_id)
        for key, value in values.items():
            setattr(policy, key, value)
        await self._commit()
        await self.session.refresh(policy)
        return policy

    async def delete_policy(self, policy_id: UUID, tenant_id: UUID) -> None:
        policy = await self.get_policy(policy_id, tenant_id)
        await self.session.delete(policy)
        await self.session.commit()

    async def list_rules(self, policy_id: UUID, tenant_id: UUID) -> list[PolicyRule]:
        await self.get_policy(policy_id, tenant_id)
        result = await self.session.execute(
            select(PolicyRule)
            .where(PolicyRule.policy_id == policy_id)
            .order_by(PolicyRule.tipo, PolicyRule.category_id)
        )
        return list(result.scalars().all())

    async def get_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID
    ) -> PolicyRule:
        await self.get_policy(policy_id, tenant_id)
        result = await self.session.execute(
            select(PolicyRule).where(
                PolicyRule.id == rule_id,
                PolicyRule.policy_id == policy_id,
            )
        )
        rule = result.scalar_one_or_none()
        if rule is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Regra não encontrada")
        return rule

    async def create_rule(
        self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]
    ) -> PolicyRule:
        await self.get_policy(policy_id, tenant_id)
        rule = PolicyRule(policy_id=policy_id, **values)
        self.session.add(rule)
        await self.session.commit()
        await self.session.refresh(rule)
        return rule

    async def update_rule(
        self,
        policy_id: UUID,
        rule_id: UUID,
        tenant_id: UUID,
        values: dict[str, Any],
    ) -> PolicyRule:
        rule = await self.get_rule(policy_id, rule_id, tenant_id)
        for key, value in values.items():
            setattr(rule, key, value)
        await self.session.commit()
        await self.session.refresh(rule)
        return rule

    async def delete_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID
    ) -> None:
        rule = await self.get_rule(policy_id, rule_id, tenant_id)
        await self.session.delete(rule)
        await self.session.commit()
