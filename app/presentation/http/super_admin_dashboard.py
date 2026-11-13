"""Métricas agregadas exclusivas do Super Admin (S6-16)."""

from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import String, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.middleware.tenant_context import super_admin_context
from app.db.postgres.models import Receipt, Tenant, Trip
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session


class MonthTrips(BaseModel):
    month: str = Field(pattern=r"^\d{4}-\d{2}$", examples=["2026-11"])
    count: int = Field(ge=0)


class SuperAdminDashboard(BaseModel):
    active_tenants: int = Field(ge=0, description="Tenants com status ativo no momento da consulta.")
    failed_receipts: int = Field(
        ge=0, description="Notas atualmente com OCR falhou/erro. Cada nota conta uma vez, sem filtro de período."
    )
    trips_by_month: list[MonthTrips] = Field(
        description="Seis meses incluindo o atual em UTC, pela data de início da viagem. Inclui meses sem viagens."
    )
    generated_at: datetime


router = APIRouter(prefix="/super-admin", tags=["Dashboard Super Admin"])


@router.get("/dashboard", response_model=SuperAdminDashboard, responses={
    401: {"description": "Autenticação necessária."},
    403: {"description": "Apenas super_admin pode consultar agregados globais."},
})
async def dashboard(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(session)],
) -> SuperAdminDashboard:
    if user.role != "super_admin":
        raise HTTPException(403, "Apenas super admin")
    now = datetime.now(timezone.utc)
    current = now.year * 12 + now.month - 1
    months = [date(index // 12, index % 12 + 1, 1) for index in range(current - 5, current + 1)]
    end = date((current + 1) // 12, (current + 1) % 12 + 1, 1)
    month = func.extract("month", Trip.start_date)
    year = func.extract("year", Trip.start_date)
    token = super_admin_context.set(True)
    try:
        active = await db.scalar(select(func.count(Tenant.id)).where(
            Tenant.status == "ativo"
        ).execution_options(credly_rls_bypass=True))
        failed = await db.scalar(select(func.count(Receipt.id)).where(
            Receipt.ocr_status.cast(String).in_(["falhou", "erro"])
        ).execution_options(credly_rls_bypass=True))
        rows = (await db.execute(
            select(year, month, func.count(Trip.id))
            .where(Trip.start_date >= months[0], Trip.start_date < end)
            .group_by(year, month)
            .execution_options(credly_rls_bypass=True)
        )).all()
    finally:
        super_admin_context.reset(token)

    counts = {(int(y), int(m)): count for y, m, count in rows}
    return SuperAdminDashboard(
        active_tenants=active or 0, failed_receipts=failed or 0,
        trips_by_month=[
            MonthTrips(month=item.strftime("%Y-%m"), count=counts.get((item.year, item.month), 0))
            for item in months
        ],
        generated_at=now,
    )
