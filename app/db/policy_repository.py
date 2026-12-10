from datetime import date
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.domain.clock import today_sao_paulo
from app.db.postgres.models import (
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
)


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
            if constraint_name == "uq_reimbursement_policy_tenant_version":
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Esta versão de política já existe para o tenant",
                ) from exc
            raise

    async def list_policies(self, tenant_id: UUID) -> list[ReimbursementPolicy]:
        result = await self.session.execute(
            select(ReimbursementPolicy)
            .where(ReimbursementPolicy.tenant_id == tenant_id)
            .order_by(
                ReimbursementPolicy.vigente_desde.desc(),
                ReimbursementPolicy.versao.desc(),
            )
        )
        return list(result.scalars().all())

    async def get_policy(self, policy_id: UUID, tenant_id: UUID) -> ReimbursementPolicy:
        policy = await self.session.scalar(
            select(ReimbursementPolicy).options(
                selectinload(ReimbursementPolicy.rules)
            ).where(
                ReimbursementPolicy.id == policy_id,
                ReimbursementPolicy.tenant_id == tenant_id,
            )
        )
        if policy is None:
            raise self._not_found()
        return policy

    async def get_category_name(
        self, category_id: UUID, tenant_id: UUID
    ) -> str | None:
        return await self.session.scalar(
            select(ExpenseCategory.name).where(
                ExpenseCategory.id == category_id,
                ExpenseCategory.tenant_id == tenant_id,
            )
        )

    async def get_effective_policy(
        self, tenant_id: UUID, expense_date: date
    ) -> ReimbursementPolicy:
        newer = aliased(ReimbursementPolicy)
        has_successor = exists(
            select(newer.id).where(
                newer.tenant_id == ReimbursementPolicy.tenant_id,
                newer.versao > ReimbursementPolicy.versao,
            )
        )
        policy = await self.session.scalar(
            select(ReimbursementPolicy)
            .options(selectinload(ReimbursementPolicy.rules))
            .where(
                ReimbursementPolicy.tenant_id == tenant_id,
                ReimbursementPolicy.vigente_desde <= expense_date,
                or_(ReimbursementPolicy.ativa.is_(True), has_successor),
            )
            .order_by(
                ReimbursementPolicy.vigente_desde.desc(),
                ReimbursementPolicy.versao.desc(),
            )
            .limit(1)
        )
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

    async def _locked_policy(
        self, policy_id: UUID, tenant_id: UUID
    ) -> ReimbursementPolicy:
        policy = await self.session.scalar(
            select(ReimbursementPolicy)
            .options(selectinload(ReimbursementPolicy.rules))
            .where(
                ReimbursementPolicy.id == policy_id,
                ReimbursementPolicy.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if policy is None:
            raise self._not_found()
        return policy

    async def _is_historical(self, policy: ReimbursementPolicy) -> bool:
        later = await self.session.scalar(
            select(ReimbursementPolicy.id).where(
                ReimbursementPolicy.tenant_id == policy.tenant_id,
                ReimbursementPolicy.versao > policy.versao,
            ).limit(1)
        )
        return later is not None

    async def _clone_active_policy(
        self, policy: ReimbursementPolicy, changes: dict[str, Any]
    ) -> tuple[ReimbursementPolicy, dict[UUID, PolicyRule]]:
        values = dict(changes)
        effective_from = values.pop(
            "vigente_desde", max(today_sao_paulo(), policy.vigente_desde)
        )
        values.pop("versao", None)
        values.pop("ativa", None)
        if effective_from < policy.vigente_desde:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "vigente_desde não pode ser anterior à versão vigente",
            )

        max_version = await self.session.scalar(
            select(func.max(ReimbursementPolicy.versao)).where(
                ReimbursementPolicy.tenant_id == policy.tenant_id
            )
        )
        policy.ativa = False
        await self.session.flush()

        new_policy = ReimbursementPolicy(
            tenant_id=policy.tenant_id,
            nome=values.get("nome", policy.nome),
            versao=(max_version or policy.versao) + 1,
            vigente_desde=effective_from,
            ativa=True,
        )
        self.session.add(new_policy)
        await self.session.flush()

        rule_map: dict[UUID, PolicyRule] = {}
        for old_rule in policy.rules:
            new_rule = PolicyRule(
                policy_id=new_policy.id,
                category_id=old_rule.category_id,
                tipo=old_rule.tipo,
                valor=old_rule.valor,
                unidade=old_rule.unidade,
            )
            self.session.add(new_rule)
            rule_map[old_rule.id] = new_rule
        await self.session.flush()
        return new_policy, rule_map

    async def update_policy(
        self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]
    ) -> ReimbursementPolicy:
        policy = await self._locked_policy(policy_id, tenant_id)
        if policy.ativa and values.get("ativa") is False:
            policy.ativa = False
            await self._commit()
            await self.session.refresh(policy)
            return policy
        if policy.ativa:
            new_policy, _ = await self._clone_active_policy(policy, values)
            await self._commit()
            await self.session.refresh(new_policy)
            return new_policy

        if await self._is_historical(policy):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Versões históricas são imutáveis",
            )
        for key, value in values.items():
            if key not in {"versao", "ativa"}:
                setattr(policy, key, value)
        await self._commit()
        await self.session.refresh(policy)
        return policy

    async def delete_policy(self, policy_id: UUID, tenant_id: UUID) -> None:
        policy = await self._locked_policy(policy_id, tenant_id)
        if policy.ativa or await self._is_historical(policy):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Políticas vigentes ou históricas não podem ser excluídas",
            )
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
        rule = await self.session.scalar(
            select(PolicyRule).where(
                PolicyRule.id == rule_id,
                PolicyRule.policy_id == policy_id,
            )
        )
        if rule is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Regra não encontrada")
        return rule

    @staticmethod
    def _normalize_rule(values: dict[str, Any], current: PolicyRule | None = None) -> dict[str, Any]:
        normalized = dict(values)
        rule_type = normalized.get("tipo", current.tipo if current else None)
        value = normalized.get("valor", current.valor if current else None)
        if rule_type == PolicyRuleType.categoria_nao_reembolsavel:
            if "valor" in normalized and normalized["valor"] is not None:
                raise HTTPException(422, "Categoria não reembolsável não aceita valor")
            normalized["valor"] = None
        elif value is None:
            raise HTTPException(422, "Esta regra exige um valor positivo")
        return normalized

    async def create_rule(
        self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]
    ) -> PolicyRule:
        policy = await self._locked_policy(policy_id, tenant_id)
        values = self._normalize_rule(values)
        if await self.get_category_name(values["category_id"], tenant_id) is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Categoria não pertence ao tenant",
            )
        if policy.ativa:
            new_policy, _ = await self._clone_active_policy(policy, {})
            rule = PolicyRule(policy_id=new_policy.id, **values)
        elif await self._is_historical(policy):
            raise HTTPException(status.HTTP_409_CONFLICT, "Versões históricas são imutáveis")
        else:
            rule = PolicyRule(policy_id=policy.id, **values)
        self.session.add(rule)
        await self._commit()
        await self.session.refresh(rule)
        return rule

    async def update_rule(
        self,
        policy_id: UUID,
        rule_id: UUID,
        tenant_id: UUID,
        values: dict[str, Any],
    ) -> PolicyRule:
        policy = await self._locked_policy(policy_id, tenant_id)
        old_rule = next((rule for rule in policy.rules if rule.id == rule_id), None)
        if old_rule is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Regra não encontrada")
        values = self._normalize_rule(values, old_rule)
        if (
            "category_id" in values
            and await self.get_category_name(values["category_id"], tenant_id) is None
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Categoria não pertence ao tenant",
            )
        if policy.ativa:
            _, rule_map = await self._clone_active_policy(policy, {})
            target = rule_map[old_rule.id]
        elif await self._is_historical(policy):
            raise HTTPException(status.HTTP_409_CONFLICT, "Versões históricas são imutáveis")
        else:
            target = old_rule
        for key, value in values.items():
            setattr(target, key, value)
        await self._commit()
        await self.session.refresh(target)
        return target

    async def delete_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID
    ) -> UUID:
        policy = await self._locked_policy(policy_id, tenant_id)
        old_rule = next((rule for rule in policy.rules if rule.id == rule_id), None)
        if old_rule is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Regra não encontrada")
        if policy.ativa:
            _, rule_map = await self._clone_active_policy(policy, {})
            target = rule_map[old_rule.id]
        elif await self._is_historical(policy):
            raise HTTPException(status.HTTP_409_CONFLICT, "Versões históricas são imutáveis")
        else:
            target = old_rule
        affected_policy_id = target.policy_id
        await self.session.delete(target)
        await self._commit()
        return affected_policy_id
