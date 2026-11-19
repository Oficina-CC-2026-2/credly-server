from datetime import date
from typing import Any, Protocol
from uuid import UUID

from app.db.mongo.collections import PolicyAuditCollection
from app.modules.policies.engine import (
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
    evaluate_with_rules,
)


def policy_input_from(persisted: Any) -> PolicyInput:
    """Converte a política persistida no formato do motor (S3-12 e S3-15)."""
    return PolicyInput(tuple(
        RuleInput(
            category_id=rule.category_id,
            tipo=RuleType(rule.tipo.value),
            valor=rule.valor,
            id=getattr(rule, "id", None),
        )
        for rule in persisted.rules
    ))


class VersionedPolicyRepository(Protocol):
    async def update_policy(self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]): ...
    async def get_effective_policy(self, tenant_id: UUID, expense_date: date): ...
    async def get_policy(self, policy_id: UUID, tenant_id: UUID): ...
    async def get_rule(self, policy_id: UUID, rule_id: UUID, tenant_id: UUID): ...
    async def create_rule(self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]): ...
    async def update_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID, values: dict[str, Any]
    ): ...
    async def delete_rule(self, policy_id: UUID, rule_id: UUID, tenant_id: UUID) -> UUID: ...


def policy_snapshot(policy: Any) -> dict[str, Any] | None:
    """Extrai um snapshot serializável do estado de uma política e suas regras."""
    if policy is None:
        return None
    rules_data = []
    rules = None
    # Inspeciona __dict__ para evitar disparar lazy-load assíncrono em objetos SQLAlchemy
    if isinstance(getattr(policy, "__dict__", None), dict) and "rules" in policy.__dict__:
        rules = policy.__dict__["rules"]
    elif not hasattr(policy, "_sa_instance_state"):
        rules = getattr(policy, "rules", None)

    if rules:
        for r in rules:
            tipo_val = getattr(r.tipo, "value", str(r.tipo)) if getattr(r, "tipo", None) else None
            rules_data.append({
                "id": getattr(r, "id", None),
                "category_id": getattr(r, "category_id", None),
                "tipo": tipo_val,
                "valor": getattr(r, "valor", None),
                "unidade": getattr(r, "unidade", "BRL"),
            })
    return {
        "id": getattr(policy, "id", None),
        "tenant_id": getattr(policy, "tenant_id", None),
        "nome": getattr(policy, "nome", None),
        "versao": getattr(policy, "versao", None),
        "vigente_desde": getattr(policy, "vigente_desde", None),
        "ativa": getattr(policy, "ativa", None),
        "rules": rules_data,
    }


def rule_snapshot(rule: Any) -> dict[str, Any] | None:
    if rule is None:
        return None
    tipo = getattr(rule, "tipo", None)
    return {
        "id": getattr(rule, "id", None),
        "policy_id": getattr(rule, "policy_id", None),
        "category_id": getattr(rule, "category_id", None),
        "tipo": getattr(tipo, "value", tipo),
        "valor": getattr(rule, "valor", None),
        "unidade": getattr(rule, "unidade", None),
    }


class PolicyVersionService:
    def __init__(
        self,
        repository: VersionedPolicyRepository,
        audit_collection: PolicyAuditCollection | None = None,
    ):
        self.repository = repository
        self.audit_collection = audit_collection

    async def _annotate_rule_version(self, rule: Any, tenant_id: UUID):
        policy = await self.repository.get_policy(rule.policy_id, tenant_id)
        # A response keeps the rule shape, while the HTTP layer exposes the
        # resulting policy version through X-Policy-Version.
        setattr(rule, "_policy_version", policy.versao)
        return rule

    async def _audit(
        self,
        *,
        user_id: UUID | str,
        tenant_id: UUID | str,
        policy_id: UUID | str,
        action: str,
        antes: dict[str, Any] | None = None,
        depois: dict[str, Any] | None = None,
    ) -> None:
        if self.audit_collection is not None:
            await self.audit_collection.record(
                user_id=user_id,
                tenant_id=tenant_id,
                policy_id=policy_id,
                action=action,
                antes=antes,
                depois=depois,
            )

    async def create_policy(
        self, tenant_id: UUID, user_id: UUID, values: dict[str, Any]
    ):
        created = await self.repository.create_policy(tenant_id, values)  # type: ignore[attr-defined]
        await self._audit(
            user_id=user_id,
            tenant_id=tenant_id,
            policy_id=created.id,
            action="criacao",
            antes=None,
            depois=policy_snapshot(created),
        )
        return created

    async def edit_active_policy(
        self,
        policy_id: UUID,
        tenant_id: UUID,
        changes: dict[str, Any],
        user_id: UUID | None = None,
    ):
        antes = None
        if hasattr(self.repository, "get_policy"):
            try:
                old_policy = await self.repository.get_policy(policy_id, tenant_id)
                antes = policy_snapshot(old_policy)
            except Exception:
                pass

        updated = await self.repository.update_policy(policy_id, tenant_id, changes)
        if hasattr(self.repository, "get_policy"):
            updated = await self.repository.get_policy(updated.id, tenant_id)

        if user_id is not None:
            action = "desativacao" if changes.get("ativa") is False else "edicao"
            await self._audit(
                user_id=user_id,
                tenant_id=tenant_id,
                policy_id=policy_id,
                action=action,
                antes=antes,
                depois=policy_snapshot(updated),
            )
        return updated

    async def delete_policy(
        self, policy_id: UUID, tenant_id: UUID, user_id: UUID | None = None
    ) -> None:
        antes = None
        if hasattr(self.repository, "get_policy"):
            try:
                old_policy = await self.repository.get_policy(policy_id, tenant_id)
                antes = policy_snapshot(old_policy)
            except Exception:
                pass

        await self.repository.delete_policy(policy_id, tenant_id)  # type: ignore[attr-defined]

        if user_id is not None:
            await self._audit(
                user_id=user_id,
                tenant_id=tenant_id,
                policy_id=policy_id,
                action="desativacao",
                antes=antes,
                depois=None,
            )

    async def deactivate_policy(
        self, policy_id: UUID, tenant_id: UUID, user_id: UUID
    ):
        return await self.edit_active_policy(
            policy_id, tenant_id, {"ativa": False}, user_id=user_id
        )

    async def create_rule(
        self, policy_id: UUID, tenant_id: UUID, user_id: UUID, values: dict[str, Any]
    ):
        created = await self.repository.create_rule(policy_id, tenant_id, values)
        created = await self._annotate_rule_version(created, tenant_id)
        await self._audit(
            user_id=user_id,
            tenant_id=tenant_id,
            policy_id=created.policy_id,
            action="regra_criacao",
            antes=None,
            depois=rule_snapshot(created),
        )
        return created

    async def update_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID,
        user_id: UUID, values: dict[str, Any],
    ):
        before_rule = await self.repository.get_rule(policy_id, rule_id, tenant_id)
        antes = rule_snapshot(before_rule)
        updated = await self.repository.update_rule(
            policy_id, rule_id, tenant_id, values
        )
        updated = await self._annotate_rule_version(updated, tenant_id)
        await self._audit(
            user_id=user_id,
            tenant_id=tenant_id,
            policy_id=updated.policy_id,
            action="regra_edicao",
            antes=antes,
            depois=rule_snapshot(updated),
        )
        return updated

    async def delete_rule(
        self, policy_id: UUID, rule_id: UUID, tenant_id: UUID, user_id: UUID
    ) -> tuple[UUID, int]:
        before_rule = await self.repository.get_rule(policy_id, rule_id, tenant_id)
        antes = rule_snapshot(before_rule)
        affected_policy_id = await self.repository.delete_rule(
            policy_id, rule_id, tenant_id
        )
        await self._audit(
            user_id=user_id,
            tenant_id=tenant_id,
            policy_id=affected_policy_id,
            action="regra_desativacao",
            antes=antes,
            depois=None,
        )
        resulting_policy = await self.repository.get_policy(affected_policy_id, tenant_id)
        return affected_policy_id, resulting_policy.versao

    async def policy_for_expense_date(self, tenant_id: UUID, expense_date: date):
        return await self.repository.get_effective_policy(tenant_id, expense_date)

    async def evaluate_expense(
        self,
        tenant_id: UUID,
        expense: ExpenseInput,
        trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    ):
        persisted = await self.policy_for_expense_date(tenant_id, expense.expense_date)
        return evaluate(expense, trip_expenses, policy_input_from(persisted))

    async def simulate(
        self,
        policy_id: UUID,
        tenant_id: UUID,
        expense: ExpenseInput,
        trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput] = (),
    ):
        """S3-15: avalia uma despesa hipotética sem gravar nem auditar nada."""
        persisted = await self.repository.get_policy(policy_id, tenant_id)
        return evaluate(expense, trip_expenses, policy_input_from(persisted))

    async def simulate_detailed(
        self,
        policy_id: UUID,
        tenant_id: UUID,
        expense: ExpenseInput,
        trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput] = (),
    ):
        """Como ``simulate``, mais o desfecho de cada regra aplicada (resultado, regras)."""
        persisted = await self.repository.get_policy(policy_id, tenant_id)
        return evaluate_with_rules(expense, trip_expenses, policy_input_from(persisted))
