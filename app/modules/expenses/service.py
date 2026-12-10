from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, ReceiptOcrStatus, Trip, TripStatus
from app.modules.ocr.worker import enqueue_receipt_ocr
from app.modules.policies.engine import ExpenseInput
from app.modules.policies.service import PolicyVersionService


@dataclass(frozen=True)
class RegisterExpenseInput:
    trip_id: UUID
    category_id: UUID
    amount: Decimal
    expense_date: date
    idempotency_key: UUID
    object_key: str | None


class ExpenseRegistrationService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def register(
        self, tenant_id: UUID, user_id: UUID, data: RegisterExpenseInput
    ) -> tuple[Expense, bool]:
        existing = await self._existing(tenant_id, user_id, data.idempotency_key)
        if existing is not None:
            return existing, True

        trip = await self.session.scalar(
            select(Trip).where(
                Trip.id == data.trip_id,
                Trip.tenant_id == tenant_id,
                Trip.user_id == user_id,
            )
        )
        if trip is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Viagem não encontrada")
        if trip.status != TripStatus.aberta:
            raise HTTPException(status.HTTP_409_CONFLICT, "A viagem está encerrada")
        if data.expense_date < trip.start_date:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A data da despesa é anterior ao início da viagem",
            )

        category = await self.session.scalar(
            select(ExpenseCategory).where(
                ExpenseCategory.id == data.category_id,
                ExpenseCategory.tenant_id == tenant_id,
                ExpenseCategory.active.is_(True),
            )
        )
        if category is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Categoria não encontrada")

        previous = list((await self.session.scalars(
            select(Expense)
            .options(selectinload(Expense.category))
            .where(Expense.tenant_id == tenant_id, Expense.trip_id == trip.id)
        )).all())
        policy = PolicyVersionService(PolicyRepository(self.session))
        evaluation = await policy.evaluate_expense(
            tenant_id,
            ExpenseInput(
                category.id, category.name, data.amount, data.expense_date,
                has_receipt=data.object_key is not None,
            ),
            [
                ExpenseInput(
                    item.category_id,
                    item.category.name,
                    item.amount,
                    item.expense_date,
                    item.has_receipt,
                )
                for item in previous
            ],
        )
        expense = Expense(
            tenant_id=tenant_id,
            trip_id=trip.id,
            category_id=category.id,
            amount=data.amount,
            expense_date=data.expense_date,
            status="registrada",
            has_receipt=data.object_key is not None,
            policy_status=evaluation.status.value,
            policy_reasons=list(evaluation.reasons),
            idempotency_key=data.idempotency_key,
        )
        self.session.add(expense)
        await self.session.flush()
        receipt = None
        if data.object_key is not None:
            receipt = Receipt(
                tenant_id=tenant_id,
                expense_id=expense.id,
                object_key=data.object_key,
                ocr_status=ReceiptOcrStatus.pendente,
            )
            self.session.add(receipt)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self._existing(tenant_id, user_id, data.idempotency_key)
            if existing is not None:
                return existing, True
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Chave de idempotência já utilizada"
            ) from exc
        if receipt is not None and receipt.ocr_status == ReceiptOcrStatus.pendente:
            enqueue_receipt_ocr(
                receipt.id,
                tenant_id=tenant_id,
                ocr_status=receipt.ocr_status,
            )
        return expense, False

    async def _existing(
        self, tenant_id: UUID, user_id: UUID, key: UUID
    ) -> Expense | None:
        return await self.session.scalar(
            select(Expense).join(Trip).where(
                Expense.tenant_id == tenant_id,
                Expense.idempotency_key == key,
                Trip.user_id == user_id,
            )
        )
