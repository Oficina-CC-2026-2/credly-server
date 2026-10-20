from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.middleware.tenant_context import tenant_context
from app.domain.auth import AuthenticatedUser
from app.modules.expenses.service import ExpenseRegistrationService, RegisterExpenseInput
from app.db.postgres.models import Trip, TripStatus
from app.presentation.http.dependencies import get_current_user

router = APIRouter(prefix="/trips", tags=["Despesas"])


class ExpenseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category_id: UUID
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    expense_date: date
    idempotency_key: UUID
    object_key: str | None = Field(default=None, max_length=1024)

    @field_validator("amount")
    @classmethod
    def require_cents(cls, value: Decimal) -> Decimal:
        if value.as_tuple().exponent < -2:
            raise ValueError("O valor aceita no máximo duas casas decimais")
        return value


class ExpenseOut(BaseModel):
    id: UUID
    trip_id: UUID
    category_id: UUID
    amount: Decimal
    expense_date: date
    status: str
    policy_status: Literal["conforme", "alerta", "violacao"]
    policy_reasons: list[str]
    ocr_status: Literal["pendente"] | None
    idempotency_key: UUID


class OpenTripOut(BaseModel):
    id: UUID
    origin_city: str
    start_date: date
    status: Literal["aberta"]


async def session(request: Request):
    if request.app.state.sessions is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Banco indisponível")
    async with request.app.state.sessions() as db:
        yield db


async def collaborator(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    if user.role != "colaborador" or user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas colaborador do tenant")
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)


@router.post("/{trip_id}/expenses", response_model=ExpenseOut, status_code=201)
async def create_expense(
    trip_id: UUID,
    body: ExpenseCreate,
    response: Response,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(collaborator)],
    db: Annotated[AsyncSession, Depends(session)],
):
    if body.object_key is not None:
        try:
            request.app.state.receipt_storage.create_receipt_read_url(
                user.tenant_id, body.object_key
            )
        except ValueError:
            raise HTTPException(422, "Chave de nota inválida") from None
    expense, replayed = await ExpenseRegistrationService(db).register(
        user.tenant_id,
        user.id,
        RegisterExpenseInput(
            trip_id=trip_id,
            category_id=body.category_id,
            amount=body.amount,
            expense_date=body.expense_date,
            idempotency_key=body.idempotency_key,
            object_key=body.object_key,
        ),
    )
    if replayed:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotency-Replayed"] = "true"
    return ExpenseOut(
        id=expense.id,
        trip_id=expense.trip_id,
        category_id=expense.category_id,
        amount=expense.amount,
        expense_date=expense.expense_date,
        status=expense.status,
        policy_status=expense.policy_status,
        policy_reasons=expense.policy_reasons or [],
        ocr_status="pendente" if expense.has_receipt else None,
        idempotency_key=expense.idempotency_key,
    )


@router.get("", response_model=list[OpenTripOut])
async def list_open_trips(
    user: Annotated[AuthenticatedUser, Depends(collaborator)],
    db: Annotated[AsyncSession, Depends(session)],
):
    trips = (await db.scalars(
        select(Trip).where(
            Trip.tenant_id == user.tenant_id,
            Trip.user_id == user.id,
            Trip.status == TripStatus.aberta,
        ).order_by(Trip.start_date.desc())
    )).all()
    return trips
