"""Dashboard do Gestor (S6-06): GET /analytics/dashboard."""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from app.domain.auth import AuthenticatedUser
from app.modules.analytics.dashboard import (
    MAX_MONTHS,
    InvalidPeriod,
    build_manager_dashboard,
    resolve_period,
)
from app.presentation.http.trip_schemas import UNAUTHORIZED, _error
from app.presentation.http.trips import Session, TenantUser

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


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
    user_id: UUID
    user_name: str
    origin_city: str
    end_date: date | None
    submitted_at: datetime | None
    waiting_seconds: int | None
    amount: Decimal


class DashboardPending(BaseModel):
    count: int
    amount: Decimal
    oldest: list[DashboardPendingTrip]


class DashboardMonthApprovalTime(BaseModel):
    month: str
    average_seconds: int | None
    decided_trips: int


class DashboardApprovalTime(BaseModel):
    average_seconds: int | None
    decided_trips: int
    by_month: list[DashboardMonthApprovalTime]


class ManagerDashboardResponse(BaseModel):
    period: DashboardPeriod
    currency: str
    amount: Decimal
    expense_count: int
    by_category: list[DashboardCategoryTotal]
    by_month: list[DashboardMonthTotal]
    pending_approval: DashboardPending
    approval_time: DashboardApprovalTime


async def require_manager(user: TenantUser) -> AuthenticatedUser:
    if user.role not in ("admin", "financeiro"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas admin e financeiro veem o dashboard")
    return user


Manager = Annotated[AuthenticatedUser, Depends(require_manager)]

router = APIRouter(prefix="/analytics", tags=["Dashboard do Gestor"])


def _month(value: date) -> str:
    return value.strftime("%Y-%m")


@router.get(
    "/dashboard",
    response_model=ManagerDashboardResponse,
    summary="Dashboard do Gestor",
    description=(
        "Gastos por categoria e por mês, viagens aguardando aprovação e tempo médio de "
        "decisão, sempre do tenant do token. Período em meses fechados (`from`/`to`, "
        f"AAAA-MM), padrão dos últimos 6 meses, no máximo {MAX_MONTHS}. Gastos excluem "
        "despesas rejeitadas e despesas de viagens rejeitadas. Admin e Financeiro."
    ),
    responses={
        401: UNAUTHORIZED,
        403: _error("Super Admin, tenant suspenso ou perfil sem acesso ao dashboard.",
                    "Apenas admin e financeiro veem o dashboard"),
        422: _error("Mês inválido, `from` depois de `to` ou intervalo acima do limite.",
                    "O mês inicial deve ser igual ou anterior ao final"),
    },
)
async def get_manager_dashboard(
    user: Manager,
    db: Session,
    first: Annotated[str | None, Query(alias="from", pattern=MONTH_PATTERN)] = None,
    last: Annotated[str | None, Query(alias="to", pattern=MONTH_PATTERN)] = None,
) -> ManagerDashboardResponse:
    now = datetime.now(timezone.utc)
    try:
        period = resolve_period(first, last, now)
    except InvalidPeriod as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error)) from None
    dashboard = await build_manager_dashboard(db, user.tenant_id, period, now)
    return ManagerDashboardResponse(
        period=DashboardPeriod(
            start=_month(period.first_month), end=_month(period.last_month),
            timezone="America/Sao_Paulo",
        ),
        currency="BRL",
        amount=dashboard.amount,
        expense_count=dashboard.expense_count,
        by_category=[DashboardCategoryTotal(**vars(item)) for item in dashboard.by_category],
        by_month=[
            DashboardMonthTotal(month=_month(item.month), amount=item.amount,
                                expense_count=item.expense_count)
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
                DashboardMonthApprovalTime(month=_month(item.month),
                                           average_seconds=item.average_seconds,
                                           decided_trips=item.decided_trips)
                for item in dashboard.approval_by_month
            ],
        ),
    )
