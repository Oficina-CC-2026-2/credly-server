from datetime import date
from typing import Any, Protocol
from uuid import UUID

from app.modules.policies.engine import (
    ExpenseInput,
    PolicyInput,
    RuleInput,
    RuleType,
    evaluate,
)


class VersionedPolicyRepository(Protocol):
    async def update_policy(self, policy_id: UUID, tenant_id: UUID, values: dict[str, Any]): ...
    async def get_effective_policy(self, tenant_id: UUID, expense_date: date): ...


class PolicyVersionService:
    def __init__(self, repository: VersionedPolicyRepository):
        self.repository = repository

    async def edit_active_policy(
        self, policy_id: UUID, tenant_id: UUID, changes: dict[str, Any]
    ):
        return await self.repository.update_policy(policy_id, tenant_id, changes)

    async def policy_for_expense_date(self, tenant_id: UUID, expense_date: date):
        return await self.repository.get_effective_policy(tenant_id, expense_date)

    async def evaluate_expense(
        self,
        tenant_id: UUID,
        expense: ExpenseInput,
        trip_expenses: tuple[ExpenseInput, ...] | list[ExpenseInput],
    ):
        persisted = await self.policy_for_expense_date(tenant_id, expense.expense_date)
        policy = PolicyInput(tuple(
            RuleInput(
                category_id=rule.category_id,
                tipo=RuleType(rule.tipo.value),
                valor=rule.valor,
            )
            for rule in persisted.rules
        ))
        return evaluate(expense, trip_expenses, policy)
