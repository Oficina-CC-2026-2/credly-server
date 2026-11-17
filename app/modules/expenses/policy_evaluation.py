"""Avaliação dos valores finais do OCR e da correção manual (S5-06)."""

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import Expense, ExpenseCategory
from app.modules.policies.engine import ExpenseInput, evaluate
from app.modules.policies.service import policy_input_from


async def revalidate_expense(db: AsyncSession, expense: Expense) -> None:
    category = await db.scalar(select(ExpenseCategory).where(
        ExpenseCategory.id == expense.category_id,
        ExpenseCategory.tenant_id == expense.tenant_id,
    ))
    if category is None:
        raise HTTPException(422, "Categoria inválida")

    try:
        policy = await PolicyRepository(db).get_effective_policy(expense.tenant_id, expense.expense_date)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        raise HTTPException(409, "Não há política vigente para a data da despesa") from None

    others = (await db.scalars(
        select(Expense)
        .options(selectinload(Expense.category))
        .where(
            Expense.trip_id == expense.trip_id,
            Expense.tenant_id == expense.tenant_id,
            Expense.id != expense.id,
        )
    )).all()
    current = ExpenseInput(
        category_id=expense.category_id, category_name=category.name, amount=expense.amount,
        expense_date=expense.expense_date, has_receipt=expense.has_receipt,
    )
    previous = [
        ExpenseInput(
            category_id=item.category_id, category_name=item.category.name,
            amount=item.amount, expense_date=item.expense_date, has_receipt=item.has_receipt,
        )
        for item in others
    ]
    result = evaluate(current, previous, policy_input_from(policy))
    expense.policy_status = result.status.value
    expense.policy_reasons = list(result.reasons)
