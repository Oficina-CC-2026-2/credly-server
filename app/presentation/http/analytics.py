"""Endpoints HTTP do Dashboard do Gestor (S6-06) e Módulo Preditivo (Sprint 6)."""
from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.middleware.tenant_context import tenant_context
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.domain.clock import local_date
from app.modules.analytics.dashboard import (
    MAX_MONTHS,
    InvalidPeriod,
    build_manager_dashboard,
    resolve_period,
)
from app.modules.analytics.service import (
    compute_and_save_forecasts_for_tenant,
    get_manager_dashboard as get_predictive_dashboard,
)
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trip_schemas import UNAUTHORIZED, _error
from app.presentation.http.trips import session as trips_session

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


# --- S6-06 Dashboard Models (Artur) ---
class DashboardPeriod(BaseModel):
    start: str
    end: str
    timezone: str


class DashboardCategoryTotal(BaseModel):
    category_id: UUID
    category_name: str
    amount: Decimal
    expense_count: int


class DashboardMonthTotal(BaseModel):
    month: str
    amount: Decimal
    expense_count: int


class DashboardPendingTrip(BaseModel):
    trip_id: UUID
    user_id: UUID | None = None
    user_name: str
    origin_city: str
    start_date: date | None = None
    end_date: date | None = None
    submitted_at: datetime | None = None
    waiting_seconds: int | None = None
    amount: Decimal


class DashboardPending(BaseModel):
    count: int
    amount: Decimal
    oldest: list[DashboardPendingTrip] = Field(default_factory=list)


class DashboardMonthApprovalTime(BaseModel):
    month: str
    average_seconds: int | None = None
    decided_trips: int = 0


class DashboardApprovalTime(BaseModel):
    average_seconds: int | None = None
    decided_trips: int = 0
    by_month: list[DashboardMonthApprovalTime] = Field(default_factory=list)


# --- S6-13 Predictive Dashboard Models (Lucas) ---
class CategorySpendingItem(BaseModel):
    category_id: UUID
    category_name: str
    total_amount: Decimal
    percentage: float
    expense_count: int


class MonthlyCategoryAmountItem(BaseModel):
    category_id: UUID
    category_name: str
    total_amount: Decimal


class MonthlySpendingItem(BaseModel):
    month: str
    total_amount: Decimal
    by_category: list[MonthlyCategoryAmountItem] = Field(default_factory=list)
    expense_count: int = 0


class PendingApprovalTripItem(BaseModel):
    trip_id: UUID
    user_id: UUID
    user_name: str
    origin_city: str
    start_date: date
    end_date: date | None
    closed_at: datetime | None
    total_amount: Decimal
    expense_count: int


class ForecastRecordResponse(BaseModel):
    id: UUID
    category_id: UUID
    category_name: str
    forecast_month: date
    month: str
    predicted_amount: Decimal
    method: str
    window_months: int
    calculated_at: datetime


class CategoryPredictionPoint(BaseModel):
    month: str
    forecast_month: date
    predicted_amount: Decimal


class CategoryForecastSummaryResponse(BaseModel):
    category_id: UUID
    category_name: str
    historical_monthly_average: Decimal
    next_month_predicted_amount: Decimal
    method: str
    window_months: int
    predictions: list[CategoryPredictionPoint] = Field(default_factory=list)


# Unified Dashboard Response
class ManagerDashboardResponse(BaseModel):
    # Artur's S6-06 fields
    period: DashboardPeriod | None = None
    currency: str = "BRL"
    amount: Decimal | None = None
    expense_count: int | None = None
    by_category: list[DashboardCategoryTotal] = Field(default_factory=list)
    by_month: list[DashboardMonthTotal] = Field(default_factory=list)
    pending_approval: DashboardPending | None = None
    approval_time: DashboardApprovalTime | None = None

    # Lucas's S6-06/S6-13 fields
    tenant_id: UUID | None = None
    total_spent: Decimal | None = None
    spending_by_category: list[CategorySpendingItem] = Field(default_factory=list)
    spending_by_month: list[MonthlySpendingItem] = Field(default_factory=list)
    pending_approval_count: int | None = None
    pending_approval_trips: list[PendingApprovalTripItem] = Field(default_factory=list)
    average_approval_time_hours: float | None = None
    approved_trips_count: int | None = None
    forecasts: list[ForecastRecordResponse] = Field(default_factory=list)
    forecast_by_category: list[CategoryForecastSummaryResponse] = Field(default_factory=list)


class RecalculateForecastsRequest(BaseModel):
    window_months: int = Field(default=6, ge=1, le=24)
    horizon_months: int = Field(default=3, ge=1, le=12)
    reference_month: date | None = None


async def get_analytics_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    # Mesma sessão com RLS das viagens (ver trips.session); nunca o engine do lifespan.
    session_maker = getattr(request.app.state, "tenant_sessions", None) or async_session_factory
    async with session_maker() as session:
        yield session


async def require_manager(
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AsyncGenerator[AuthenticatedUser, None]:
    if current_user.tenant_id is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Apenas admin e financeiro veem o dashboard",
        )
    if current_user.role not in ("admin", "financeiro"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Apenas admin e financeiro veem o dashboard",
        )
    token = tenant_context.set(str(current_user.tenant_id))
    try:
        yield current_user
    finally:
        tenant_context.reset(token)


Manager = Annotated[AuthenticatedUser, Depends(require_manager)]


async def require_forecast_admin(user: Manager) -> AuthenticatedUser:
    """Recalcular grava previsões do tenant: `financeiro` é só leitura (como em /trips)."""
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas admin recalcula as previsões")
    return user


ForecastAdmin = Annotated[AuthenticatedUser, Depends(require_forecast_admin)]
AnalyticsSession = Annotated[AsyncSession, Depends(trips_session)]

router = APIRouter(prefix="/analytics", tags=["Dashboard do Gestor e Módulo Preditivo"])


def _month(value: date) -> str:
    return value.strftime("%Y-%m")


@router.get(
    "/dashboard",
    response_model=ManagerDashboardResponse,
    summary="Dashboard do Gestor",
    description=(
        "Gastos por categoria e por mês, viagens aguardando aprovação, tempo médio de "
        "decisão e projeções preditivas, sempre do tenant do token. Admin e Financeiro."
    ),
    responses={
        401: UNAUTHORIZED,
        403: _error(
            "Super Admin, tenant suspenso ou perfil sem acesso ao dashboard.",
            "Apenas admin e financeiro veem o dashboard",
        ),
        422: _error(
            "Mês inválido, `from` depois de `to` ou intervalo acima do limite.",
            "O mês inicial deve ser igual ou anterior ao final",
        ),
    },
)
async def read_manager_dashboard(
    user: Manager,
    session: AnalyticsSession,
    first: Annotated[str | None, Query(alias="from", pattern=MONTH_PATTERN)] = None,
    last: Annotated[str | None, Query(alias="to", pattern=MONTH_PATTERN)] = None,
    months: int = Query(default=6, ge=1, le=24),
    horizon_months: int = Query(default=3, ge=1, le=12),
) -> ManagerDashboardResponse:
    assert user.tenant_id is not None
    now = datetime.now(timezone.utc)

    if first is not None or last is not None:
        try:
            period = resolve_period(first, last, now)
        except InvalidPeriod as error:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from None
        dashboard = await build_manager_dashboard(session, user.tenant_id, period, now)
        return ManagerDashboardResponse(
            period=DashboardPeriod(
                start=_month(period.first_month),
                end=_month(period.last_month),
                timezone="America/Sao_Paulo",
            ),
            currency="BRL",
            amount=dashboard.amount,
            expense_count=dashboard.expense_count,
            by_category=[DashboardCategoryTotal(**vars(item)) for item in dashboard.by_category],
            by_month=[
                DashboardMonthTotal(
                    month=_month(item.month),
                    amount=item.amount,
                    expense_count=item.expense_count,
                )
                for item in dashboard.by_month
            ],
            pending_approval=DashboardPending(
                count=dashboard.pending_count,
                amount=dashboard.pending_amount,
                oldest=[DashboardPendingTrip(**vars(item)) for item in dashboard.oldest_pending],
            ),
            approval_time=DashboardApprovalTime(
                average_seconds=dashboard.average_approval_seconds,
                decided_trips=dashboard.decided_trips,
                by_month=[
                    DashboardMonthApprovalTime(
                        month=_month(item.month),
                        average_seconds=item.average_seconds,
                        decided_trips=item.decided_trips,
                    )
                    for item in dashboard.approval_by_month
                ],
            ),
            tenant_id=user.tenant_id,
        )

    # Chamada padrão (sem filtro from/to explícito): calcula dados analíticos e preditivos
    data = await get_predictive_dashboard(
        session,
        user.tenant_id,
        months=months,
        horizon_months=horizon_months,
    )
    return _unified_dashboard(data, now)


def _unified_dashboard(data: dict, now: datetime) -> ManagerDashboardResponse:
    """Popula também os campos do formato S6-06 a partir dos dados preditivos agregados."""
    by_category_totals = [
        DashboardCategoryTotal(
            category_id=cat["category_id"],
            category_name=cat["category_name"],
            amount=cat["total_amount"],
            expense_count=cat["expense_count"],
        )
        for cat in data.get("spending_by_category", [])
    ]
    by_month_totals = [
        DashboardMonthTotal(
            month=m["month"],
            amount=m["total_amount"],
            expense_count=m.get("expense_count", 0),
        )
        for m in data.get("spending_by_month", [])
    ]
    oldest_pending_trips = [
        DashboardPendingTrip(
            trip_id=t["trip_id"],
            user_id=t.get("user_id"),
            user_name=t.get("user_name", "Colaborador"),
            origin_city=t.get("origin_city", ""),
            start_date=t.get("start_date"),
            end_date=t.get("end_date"),
            submitted_at=t.get("closed_at"),
            waiting_seconds=int(t.get("waiting_seconds", 0)) if t.get("waiting_seconds") else None,
            amount=t.get("total_amount", Decimal("0.00")),
        )
        for t in data.get("pending_approval_trips", [])
    ]

    total_amount = data.get("total_spent", Decimal("0.00"))
    total_expenses = sum(item.expense_count for item in by_category_totals)
    pending_amount = sum((t.amount for t in oldest_pending_trips), Decimal("0.00"))

    data.update({
        "period": DashboardPeriod(
            start=by_month_totals[0].month if by_month_totals else _month(local_date(now)),
            end=by_month_totals[-1].month if by_month_totals else _month(local_date(now)),
            timezone="America/Sao_Paulo",
        ),
        "currency": "BRL",
        "amount": total_amount,
        "expense_count": total_expenses,
        "by_category": by_category_totals,
        "by_month": by_month_totals,
        "pending_approval": DashboardPending(
            count=data.get("pending_approval_count", len(oldest_pending_trips)),
            amount=pending_amount,
            oldest=oldest_pending_trips,
        ),
        "approval_time": DashboardApprovalTime(
            average_seconds=int(data.get("average_approval_time_hours", 0) * 3600)
            if data.get("average_approval_time_hours")
            else None,
            decided_trips=data.get("approved_trips_count", 0),
            by_month=[],
        ),
    })

    return ManagerDashboardResponse(**data)


@router.get("/forecasts", response_model=list[CategoryForecastSummaryResponse])
async def list_category_forecasts(
    user: Manager,
    session: AnalyticsSession,
    months: int = Query(default=6, ge=1, le=24),
    horizon_months: int = Query(default=3, ge=1, le=12),
) -> list[CategoryForecastSummaryResponse]:
    assert user.tenant_id is not None
    data = await get_predictive_dashboard(
        session,
        user.tenant_id,
        months=months,
        horizon_months=horizon_months,
    )
    return [CategoryForecastSummaryResponse(**item) for item in data["forecast_by_category"]]


@router.post(
    "/forecasts/recalculate",
    response_model=ManagerDashboardResponse,
    status_code=status.HTTP_200_OK,
    responses={
        401: UNAUTHORIZED,
        403: _error("Apenas admin recalcula (financeiro é só leitura).",
                    "Apenas admin recalcula as previsões"),
    },
)
async def recalculate_category_forecasts(
    user: ForecastAdmin,
    session: AnalyticsSession,
    body: RecalculateForecastsRequest | None = None,
) -> ManagerDashboardResponse:
    assert user.tenant_id is not None
    req = body or RecalculateForecastsRequest()
    await compute_and_save_forecasts_for_tenant(
        session,
        user.tenant_id,
        reference_month=req.reference_month,
        window_months=req.window_months,
        horizon_months=req.horizon_months,
    )
    await session.commit()
    data = await get_predictive_dashboard(
        session,
        user.tenant_id,
        months=req.window_months,
        horizon_months=req.horizon_months,
    )
    return _unified_dashboard(data, datetime.now(timezone.utc))
