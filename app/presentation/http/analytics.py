"""Endpoints HTTP do Dashboard do Gestor (S6-06) e Módulo Preditivo (Sprint 6)."""
from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.middleware.tenant_context import tenant_context
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.modules.analytics.service import (
    compute_and_save_forecasts_for_tenant,
    get_manager_dashboard,
)
from app.presentation.http.dependencies import get_current_user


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
    by_category: list[MonthlyCategoryAmountItem]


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
    predictions: list[CategoryPredictionPoint]


class ManagerDashboardResponse(BaseModel):
    tenant_id: UUID
    total_spent: Decimal
    spending_by_category: list[CategorySpendingItem]
    spending_by_month: list[MonthlySpendingItem]
    pending_approval_count: int
    pending_approval_trips: list[PendingApprovalTripItem]
    average_approval_time_hours: float
    approved_trips_count: int
    forecasts: list[ForecastRecordResponse]
    forecast_by_category: list[CategoryForecastSummaryResponse]


class RecalculateForecastsRequest(BaseModel):
    window_months: int = Field(default=6, ge=1, le=24)
    horizon_months: int = Field(default=3, ge=1, le=12)
    reference_month: date | None = None


async def get_analytics_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    session_maker = getattr(request.app.state, "sessions", None) or async_session_factory
    async with session_maker() as session:
        yield session


async def require_manager_user(
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AsyncGenerator[AuthenticatedUser, None]:
    if current_user.tenant_id is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Acesso restrito a gestores vinculados a um tenant",
        )
    if current_user.role not in ("admin", "financeiro"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Operação permitida apenas para gestores (admin ou financeiro)",
        )
    token = tenant_context.set(str(current_user.tenant_id))
    try:
        yield current_user
    finally:
        tenant_context.reset(token)


ManagerUser = Annotated[AuthenticatedUser, Depends(require_manager_user)]
AnalyticsSession = Annotated[AsyncSession, Depends(get_analytics_session)]

router = APIRouter(prefix="/analytics", tags=["Analytics e Dashboard Preditivo"])


@router.get("/dashboard", response_model=ManagerDashboardResponse)
async def read_manager_dashboard(
    user: ManagerUser,
    session: AnalyticsSession,
    months: int = Query(default=6, ge=1, le=24),
    horizon_months: int = Query(default=3, ge=1, le=12),
) -> ManagerDashboardResponse:
    assert user.tenant_id is not None
    data = await get_manager_dashboard(
        session,
        user.tenant_id,
        months=months,
        horizon_months=horizon_months,
    )
    return ManagerDashboardResponse(**data)


@router.get("/forecasts", response_model=list[CategoryForecastSummaryResponse])
async def list_category_forecasts(
    user: ManagerUser,
    session: AnalyticsSession,
    months: int = Query(default=6, ge=1, le=24),
    horizon_months: int = Query(default=3, ge=1, le=12),
) -> list[CategoryForecastSummaryResponse]:
    assert user.tenant_id is not None
    data = await get_manager_dashboard(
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
)
async def recalculate_category_forecasts(
    user: ManagerUser,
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
    data = await get_manager_dashboard(
        session,
        user.tenant_id,
        months=req.window_months,
        horizon_months=req.horizon_months,
    )
    return ManagerDashboardResponse(**data)
