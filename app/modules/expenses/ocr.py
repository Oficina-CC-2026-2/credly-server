"""Persistência de resultado OCR normalizado, chamada pelo worker (S5-03)."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import MongoReceiptOcrCollection, get_receipt_ocr_collection
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, ReceiptOcrStatus, Trip, TripStatus
from app.db.session import async_session_factory


Confidence = Annotated[Decimal, Field(ge=0, le=1)]
_confidence = TypeAdapter(Confidence)


class OcrExtraction(BaseModel):
    """Campos normalizados. Campos que o extrator não conseguiu ler ficam nulos."""

    model_config = ConfigDict(extra="forbid")

    amount: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)] | None = None
    category_id: UUID | None = None
    expense_date: date | None = None
    confidence: Confidence | None = None


class ReceiptOcrResult(BaseModel):
    """Entrada interna. O worker fornece a chave que efetivamente processou."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    receipt_id: UUID
    object_key: str = Field(min_length=1, max_length=1024)
    ocr_text: str = Field(repr=False)
    llm_response: dict[str, JsonValue] = Field(repr=False)
    extraction: OcrExtraction


async def _active_category(db: AsyncSession, tenant_id: UUID, category_id: UUID | None) -> UUID | None:
    if category_id is None:
        return None
    return await db.scalar(
        select(ExpenseCategory.id).where(
            ExpenseCategory.id == category_id,
            ExpenseCategory.tenant_id == tenant_id,
            ExpenseCategory.active.is_(True),
        )
    )


async def persist_receipt_ocr(
    result: ReceiptOcrResult,
    *,
    minimum_confidence: Decimal,
    sessions: async_sessionmaker[AsyncSession] = async_session_factory,
    collection: MongoReceiptOcrCollection | None = None,
) -> Literal["persisted", "already_persisted", "ignored"]:
    """Vincula o documento Mongo e confirma as mudanças SQL em uma transação."""
    threshold = _confidence.validate_python(minimum_confidence)
    token = tenant_context.set(str(result.tenant_id))
    try:
        async with sessions.begin() as db:
            rows = await db.execute(
                select(Trip, Expense, Receipt)
                .select_from(Receipt)
                .join(Receipt.expense)
                .join(Expense.trip)
                .where(
                    Receipt.id == result.receipt_id,
                    Receipt.tenant_id == result.tenant_id,
                    Expense.tenant_id == result.tenant_id,
                    Trip.tenant_id == result.tenant_id,
                    Receipt.object_key == result.object_key,
                )
                .with_for_update(of=(Trip, Expense, Receipt))
            )
            row = rows.one_or_none()
            if row is None:
                return "ignored"
            trip, expense, receipt = row
            if receipt.mongo_ref_id is not None:
                return "already_persisted"
            if receipt.ocr_status not in (ReceiptOcrStatus.pendente, ReceiptOcrStatus.processando):
                return "ignored"

            category_id = await _active_category(db, result.tenant_id, result.extraction.category_id)
            extraction = result.extraction.model_copy(update={"category_id": category_id})
            store = collection if collection is not None else get_receipt_ocr_collection()
            expense_snapshot = {
                "amount": str(expense.amount),
                "category_id": str(expense.category_id),
                "expense_date": expense.expense_date.isoformat(),
            }
            document = await store.record(
                tenant_id=result.tenant_id,
                expense_id=expense.id,
                receipt_id=receipt.id,
                object_key=receipt.object_key,
                ocr_text=result.ocr_text,
                llm_response=result.llm_response,
                extraction=extraction.model_dump(mode="json"),
                minimum_confidence=threshold,
                expense_snapshot=expense_snapshot,
            )
            canonical = OcrExtraction.model_validate(document["extraction"])
            threshold = _confidence.validate_python(document["minimum_confidence"])
            receipt.mongo_ref_id = document["_id"]
            receipt.ocr_status = ReceiptOcrStatus.concluido

            if expense.status == "registrada":
                category_id = await _active_category(db, result.tenant_id, canonical.category_id)
                can_apply = (
                    trip.status == TripStatus.aberta
                    and document["expense_snapshot"] == expense_snapshot
                    and canonical.amount is not None
                    and category_id is not None
                    and canonical.confidence is not None
                    and canonical.confidence >= threshold
                )
                if can_apply:
                    expense.amount = canonical.amount
                    expense.category_id = category_id
                    expense.status = "validado"
                else:
                    expense.status = "revisar"
            return "persisted"
    finally:
        tenant_context.reset(token)
