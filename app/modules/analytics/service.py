"""Serviços do Módulo Preditivo e Dashboard do Gestor (Sprint 6)."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.db.postgres.models import (
    CategorySpendForecast,
    Expense,
    ExpenseCategory,
    Tenant,
    Trip,
    TripStatus,
    User,
)

TWO_PLACES = Decimal("0.01")
FORECAST_METHOD = "weighted_moving_average"


def _approved_trip_filter():
    """Select approved trips eligible for spend history and forecasts.

    The approval workflow's source of truth is Trip.status. The second
    branch keeps the demo/legacy rows created before S5-07/S5-08 migrated to
    the lifecycle status values; real workflow rows never use encerrada
    after a decision.
    """
    return or_(
        Trip.status == TripStatus.aprovada,
        and_(
            Trip.status == TripStatus.encerrada,
            Trip.approval_status == "aprovada",
        ),
    )


def _effective_approval_state(trip: Trip) -> str:
    """Return the workflow state, with a read-only compatibility fallback."""
    if trip.status == TripStatus.encerrada:
        return trip.approval_status
    return trip.status.value


def _approval_timestamps(trip: Trip) -> tuple[datetime | None, datetime | None]:
    """Return submission and decision instants from the workflow source of truth."""
    if trip.status == TripStatus.encerrada:
        return trip.submitted_at or trip.closed_at, trip.decided_at or trip.approved_at
    return trip.submitted_at, trip.decided_at


def _to_decimal(value: Decimal | float | int | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def add_months(base_date: date, offset: int) -> date:
    """Retorna o primeiro dia do mês deslocado por `offset` meses."""
    month_index = (base_date.year * 12 + (base_date.month - 1)) + offset
    year, month_zero = divmod(month_index, 12)
    return date(year, month_zero + 1, 1)


def calculate_weighted_moving_average(
    monthly_values: Sequence[Decimal | float | int],
    weights: Sequence[int] | None = None,
) -> Decimal:
    """Calcula a média móvel ponderada (pesos lineares crescentes 1..N).

    Os valores devem estar em ordem cronológica (do mês mais antigo ao mais recente),
    de modo que o mês mais recente receba o maior peso.
    """
    if not monthly_values:
        return Decimal("0.00")

    decimals = [_to_decimal(v) for v in monthly_values]
    n = len(decimals)
    active_weights = list(weights) if weights is not None else list(range(1, n + 1))
    if len(active_weights) != n:
        raise ValueError("O número de pesos deve corresponder ao número de períodos.")

    weight_sum = sum(active_weights)
    if weight_sum <= 0:
        return Decimal("0.00")

    weighted_total = sum(
        val * Decimal(weight) for val, weight in zip(decimals, active_weights)
    )
    return (weighted_total / Decimal(weight_sum)).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )


def forecast_weighted_moving_average_series(
    monthly_values: Sequence[Decimal | float | int],
    *,
    window_months: int = 6,
    horizon_months: int = 3,
) -> list[Decimal]:
    """Gera a previsão para os próximos `horizon_months` meses com média móvel ponderada."""
    if window_months <= 0:
        raise ValueError("window_months deve ser maior que zero.")
    if horizon_months <= 0:
        return []

    history = [_to_decimal(v) for v in monthly_values]
    if len(history) < window_months:
        history = [Decimal("0.00")] * (window_months - len(history)) + history
    else:
        history = history[-window_months:]

    predictions: list[Decimal] = []
    rolling = list(history)
    for _ in range(horizon_months):
        window = rolling[-window_months:]
        next_val = calculate_weighted_moving_average(window)
        predictions.append(next_val)
        rolling.append(next_val)
    return predictions


def _forecast_record_id(tenant_id: UUID, category_id: UUID, forecast_month: date) -> UUID:
    return uuid5(
        tenant_id,
        f"forecast:{category_id}:{forecast_month.isoformat()}",
    )


def _resolve_reference_month(
    expense_dates: Sequence[date],
    reference_month: date | None,
) -> date:
    if reference_month is not None:
        return date(reference_month.year, reference_month.month, 1)
    if expense_dates:
        latest = max(expense_dates)
        return date(latest.year, latest.month, 1)
    today = date.today()
    return date(today.year, today.month, 1)


async def compute_and_save_forecasts_for_tenant(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    reference_month: date | None = None,
    window_months: int = 6,
    horizon_months: int = 3,
) -> list[CategorySpendForecast]:
    """Calcula a previsão por categoria via média móvel ponderada e salva no Postgres."""
    categories = (
        await session.scalars(
            select(ExpenseCategory)
            .where(
                ExpenseCategory.tenant_id == tenant_id,
                ExpenseCategory.active.is_(True),
            )
            .order_by(ExpenseCategory.name.asc())
        )
    ).all()

    rows = (
        await session.execute(
            select(Expense.category_id, Expense.amount, Expense.expense_date)
            .join(
                Trip,
                (Trip.id == Expense.trip_id) & (Trip.tenant_id == Expense.tenant_id),
            )
            .where(
                Expense.tenant_id == tenant_id,
                _approved_trip_filter(),
            )
        )
    ).all()

    ref_month = _resolve_reference_month(
        [r.expense_date for r in rows], reference_month
    )
    window_month_list = [
        add_months(ref_month, -(window_months - 1 - idx))
        for idx in range(window_months)
    ]
    window_set = set(window_month_list)

    totals_by_cat_month: dict[UUID, dict[date, Decimal]] = defaultdict(
        lambda: defaultdict(lambda: Decimal("0.00"))
    )
    for cat_id, amount, exp_date in rows:
        m_date = date(exp_date.year, exp_date.month, 1)
        if m_date in window_set:
            totals_by_cat_month[cat_id][m_date] += _to_decimal(amount)

    now = datetime.now(timezone.utc)
    saved_forecasts: list[CategorySpendForecast] = []

    for category in categories:
        monthly_series = [
            totals_by_cat_month[category.id][m_date]
            for m_date in window_month_list
        ]
        predictions = forecast_weighted_moving_average_series(
            monthly_series,
            window_months=window_months,
            horizon_months=horizon_months,
        )

        for step_idx, predicted_amount in enumerate(predictions, start=1):
            target_month = add_months(ref_month, step_idx)
            existing = await session.scalar(
                select(CategorySpendForecast).where(
                    CategorySpendForecast.tenant_id == tenant_id,
                    CategorySpendForecast.category_id == category.id,
                    CategorySpendForecast.forecast_month == target_month,
                )
            )
            if existing is None:
                existing = CategorySpendForecast(
                    id=_forecast_record_id(tenant_id, category.id, target_month),
                    tenant_id=tenant_id,
                    category_id=category.id,
                    category_name=category.name,
                    forecast_month=target_month,
                    predicted_amount=predicted_amount,
                    method=FORECAST_METHOD,
                    window_months=window_months,
                    calculated_at=now,
                )
                session.add(existing)
            else:
                existing.category_name = category.name
                existing.predicted_amount = predicted_amount
                existing.method = FORECAST_METHOD
                existing.window_months = window_months
                existing.calculated_at = now
            saved_forecasts.append(existing)

    await session.flush()
    return saved_forecasts


def compute_and_save_forecasts_sync(
    session: Session,
    tenant_id: UUID | None = None,
    *,
    reference_month: date | None = None,
    window_months: int = 6,
    horizon_months: int = 3,
) -> list[CategorySpendForecast]:
    """Versão síncrona usada pelo job do Celery Beat para calcular e persistir previsões."""
    if tenant_id is not None:
        tenant_ids = [tenant_id]
    else:
        tenant_ids = list(
            session.scalars(
                select(Tenant.id).where(Tenant.status != "suspenso")
            ).all()
        )

    all_saved: list[CategorySpendForecast] = []
    now = datetime.now(timezone.utc)

    for t_id in tenant_ids:
        categories = session.scalars(
            select(ExpenseCategory)
            .where(
                ExpenseCategory.tenant_id == t_id,
                ExpenseCategory.active.is_(True),
            )
            .order_by(ExpenseCategory.name.asc())
        ).all()

        rows = session.execute(
            select(Expense.category_id, Expense.amount, Expense.expense_date)
            .join(
                Trip,
                (Trip.id == Expense.trip_id) & (Trip.tenant_id == Expense.tenant_id),
            )
            .where(
                Expense.tenant_id == t_id,
                _approved_trip_filter(),
            )
        ).all()

        ref_month = _resolve_reference_month(
            [r.expense_date for r in rows], reference_month
        )
        window_month_list = [
            add_months(ref_month, -(window_months - 1 - idx))
            for idx in range(window_months)
        ]
        window_set = set(window_month_list)

        totals_by_cat_month: dict[UUID, dict[date, Decimal]] = defaultdict(
            lambda: defaultdict(lambda: Decimal("0.00"))
        )
        for cat_id, amount, exp_date in rows:
            m_date = date(exp_date.year, exp_date.month, 1)
            if m_date in window_set:
                totals_by_cat_month[cat_id][m_date] += _to_decimal(amount)

        for category in categories:
            monthly_series = [
                totals_by_cat_month[category.id][m_date]
                for m_date in window_month_list
            ]
            predictions = forecast_weighted_moving_average_series(
                monthly_series,
                window_months=window_months,
                horizon_months=horizon_months,
            )

            for step_idx, predicted_amount in enumerate(predictions, start=1):
                target_month = add_months(ref_month, step_idx)
                existing = session.scalar(
                    select(CategorySpendForecast).where(
                        CategorySpendForecast.tenant_id == t_id,
                        CategorySpendForecast.category_id == category.id,
                        CategorySpendForecast.forecast_month == target_month,
                    )
                )
                if existing is None:
                    existing = CategorySpendForecast(
                        id=_forecast_record_id(t_id, category.id, target_month),
                        tenant_id=t_id,
                        category_id=category.id,
                        category_name=category.name,
                        forecast_month=target_month,
                        predicted_amount=predicted_amount,
                        method=FORECAST_METHOD,
                        window_months=window_months,
                        calculated_at=now,
                    )
                    session.add(existing)
                else:
                    existing.category_name = category.name
                    existing.predicted_amount = predicted_amount
                    existing.method = FORECAST_METHOD
                    existing.window_months = window_months
                    existing.calculated_at = now
                all_saved.append(existing)

    session.flush()
    return all_saved


async def get_manager_dashboard(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    months: int = 6,
    horizon_months: int = 3,
) -> dict[str, Any]:
    """Retorna os indicadores do Dashboard do Gestor (S6-06) + Previsão (Preditivo) do tenant."""
    categories = (
        await session.scalars(
            select(ExpenseCategory)
            .where(ExpenseCategory.tenant_id == tenant_id)
            .order_by(ExpenseCategory.name.asc())
        )
    ).all()
    cat_map = {c.id: c.name for c in categories}

    expense_rows = (
        await session.execute(
            select(
                Expense.id,
                Expense.category_id,
                Expense.amount,
                Expense.expense_date,
                Expense.trip_id,
                Trip.status,
            )
            .join(
                Trip,
                (Trip.id == Expense.trip_id) & (Trip.tenant_id == Expense.tenant_id),
            )
            .where(
                Expense.tenant_id == tenant_id,
                _approved_trip_filter(),
            )
        )
    ).all()

    ref_month = _resolve_reference_month(
        [r.expense_date for r in expense_rows], None
    )
    window_months = [
        add_months(ref_month, -(months - 1 - idx))
        for idx in range(months)
    ]
    window_set = set(window_months)

    category_totals: dict[UUID, Decimal] = {c.id: Decimal("0.00") for c in categories}
    category_counts: dict[UUID, int] = {c.id: 0 for c in categories}
    monthly_cat_totals: dict[date, dict[UUID, Decimal]] = {
        m: {c.id: Decimal("0.00") for c in categories}
        for m in window_months
    }
    monthly_expense_counts: dict[date, int] = {m: 0 for m in window_months}

    for _exp_id, cat_id, amount, exp_date, _trip_id, _status in expense_rows:
        m_date = date(exp_date.year, exp_date.month, 1)
        if m_date not in window_set:
            continue
        dec_amount = _to_decimal(amount)
        category_totals[cat_id] = category_totals.get(cat_id, Decimal("0.00")) + dec_amount
        category_counts[cat_id] = category_counts.get(cat_id, 0) + 1
        monthly_expense_counts[m_date] += 1
        monthly_cat_totals[m_date][cat_id] = (
            monthly_cat_totals[m_date].get(cat_id, Decimal("0.00")) + dec_amount
        )

    total_spent = sum(category_totals.values(), Decimal("0.00")).quantize(
        TWO_PLACES, rounding=ROUND_HALF_UP
    )

    spending_by_category = []
    for cat in categories:
        cat_total = category_totals.get(cat.id, Decimal("0.00")).quantize(
            TWO_PLACES, rounding=ROUND_HALF_UP
        )
        pct = (
            float((cat_total * Decimal("100") / total_spent).quantize(TWO_PLACES, rounding=ROUND_HALF_UP))
            if total_spent > Decimal("0.00")
            else 0.0
        )
        spending_by_category.append(
            {
                "category_id": cat.id,
                "category_name": cat.name,
                "total_amount": cat_total,
                "percentage": pct,
                "expense_count": category_counts.get(cat.id, 0),
            }
        )
    spending_by_category.sort(key=lambda item: item["total_amount"], reverse=True)

    spending_by_month = []
    for m_date in window_months:
        by_cat_items = []
        month_total = Decimal("0.00")
        for cat in categories:
            val = monthly_cat_totals[m_date].get(cat.id, Decimal("0.00")).quantize(
                TWO_PLACES, rounding=ROUND_HALF_UP
            )
            month_total += val
            by_cat_items.append(
                {
                    "category_id": cat.id,
                    "category_name": cat.name,
                    "total_amount": val,
                }
            )
        spending_by_month.append(
            {
                "month": m_date.strftime("%Y-%m"),
                "total_amount": month_total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
                "by_category": by_cat_items,
                "expense_count": monthly_expense_counts[m_date],
            }
        )

    # Viagens do tenant para métricas de aprovação (S6-06)
    trips = (
        await session.scalars(
            select(Trip)
            .where(Trip.tenant_id == tenant_id)
            .order_by(Trip.start_date.desc(), Trip.id.asc())
        )
    ).all()

    users = (
        await session.scalars(
            select(User).where(User.tenant_id == tenant_id)
        )
    ).all()
    user_map = {u.id: u.name for u in users}

    all_trip_expenses = (
        await session.execute(
            select(Expense.trip_id, Expense.amount).where(Expense.tenant_id == tenant_id)
        )
    ).all()
    trip_totals: dict[UUID, Decimal] = defaultdict(lambda: Decimal("0.00"))
    trip_exp_counts: dict[UUID, int] = defaultdict(int)
    for t_id, amount in all_trip_expenses:
        trip_totals[t_id] += _to_decimal(amount)
        trip_exp_counts[t_id] += 1

    pending_trips_list = []
    approval_durations_hours: list[float] = []
    approved_trips_count = 0

    for trip in trips:
        approval_state = _effective_approval_state(trip)
        submitted_at, decided_at = _approval_timestamps(trip)
        if approval_state == "aguardando_aprovacao":
            pending_trips_list.append(
                {
                    "trip_id": trip.id,
                    "user_id": trip.user_id,
                    "user_name": user_map.get(trip.user_id, "Colaborador"),
                    "origin_city": trip.origin_city,
                    "start_date": trip.start_date,
                    "end_date": trip.end_date,
                    "closed_at": submitted_at,
                    "total_amount": trip_totals[trip.id].quantize(
                        TWO_PLACES, rounding=ROUND_HALF_UP
                    ),
                    "expense_count": trip_exp_counts[trip.id],
                }
            )
        elif approval_state == "aprovada":
            approved_trips_count += 1
            if submitted_at is not None and decided_at is not None:
                delta_seconds = (decided_at - submitted_at).total_seconds()
                if delta_seconds >= 0:
                    approval_durations_hours.append(delta_seconds / 3600.0)

    avg_approval_hours = (
        round(sum(approval_durations_hours) / len(approval_durations_hours), 2)
        if approval_durations_hours
        else 0.0
    )

    # Previsões salvas no Postgres (calcula e persiste se ainda não houver registros)
    forecasts = list(
        (
            await session.scalars(
                select(CategorySpendForecast)
                .where(CategorySpendForecast.tenant_id == tenant_id)
                .order_by(
                    CategorySpendForecast.forecast_month.asc(),
                    CategorySpendForecast.category_name.asc(),
                )
            )
        ).all()
    )
    if not forecasts and categories:
        forecasts = await compute_and_save_forecasts_for_tenant(
            session,
            tenant_id,
            reference_month=ref_month,
            window_months=months,
            horizon_months=horizon_months,
        )
        await session.commit()

    forecasts_by_cat_map: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    for f in forecasts:
        forecasts_by_cat_map[f.category_id].append(
            {
                "id": f.id,
                "category_id": f.category_id,
                "category_name": f.category_name,
                "forecast_month": f.forecast_month,
                "month": f.forecast_month.strftime("%Y-%m"),
                "predicted_amount": _to_decimal(f.predicted_amount).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                ),
                "method": f.method,
                "window_months": f.window_months,
                "calculated_at": f.calculated_at,
            }
        )

    forecast_by_category = []
    for cat in categories:
        cat_preds = sorted(
            forecasts_by_cat_map.get(cat.id, []),
            key=lambda item: item["forecast_month"],
        )
        hist_avg = (
            category_totals.get(cat.id, Decimal("0.00")) / Decimal(max(months, 1))
        ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        next_month_pred = (
            cat_preds[0]["predicted_amount"] if cat_preds else Decimal("0.00")
        )
        forecast_by_category.append(
            {
                "category_id": cat.id,
                "category_name": cat_map.get(cat.id, cat.name),
                "historical_monthly_average": hist_avg,
                "next_month_predicted_amount": next_month_pred,
                "method": FORECAST_METHOD,
                "window_months": months,
                "predictions": [
                    {
                        "month": p["month"],
                        "forecast_month": p["forecast_month"],
                        "predicted_amount": p["predicted_amount"],
                    }
                    for p in cat_preds
                ],
            }
        )

    forecast_by_category.sort(
        key=lambda item: item["next_month_predicted_amount"], reverse=True
    )

    return {
        "tenant_id": tenant_id,
        "total_spent": total_spent,
        "spending_by_category": spending_by_category,
        "spending_by_month": spending_by_month,
        "pending_approval_count": len(pending_trips_list),
        "pending_approval_trips": pending_trips_list,
        "average_approval_time_hours": avg_approval_hours,
        "approved_trips_count": approved_trips_count,
        "forecasts": [
            {
                "id": f.id,
                "category_id": f.category_id,
                "category_name": f.category_name,
                "forecast_month": f.forecast_month,
                "month": f.forecast_month.strftime("%Y-%m"),
                "predicted_amount": _to_decimal(f.predicted_amount).quantize(
                    TWO_PLACES, rounding=ROUND_HALF_UP
                ),
                "method": f.method,
                "window_months": f.window_months,
                "calculated_at": f.calculated_at,
            }
            for f in forecasts
        ],
        "forecast_by_category": forecast_by_category,
    }
