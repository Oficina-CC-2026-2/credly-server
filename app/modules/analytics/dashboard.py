"""Indicadores do Dashboard do Gestor (S6-06).

Gastos (`amount`, `by_category`, `by_month`) contam só despesas não rejeitadas de
viagens aprovadas, o mesmo critério do formato preditivo (sem from/to); viagens
abertas, aguardando aprovação ou rejeitadas ficam de fora. O valor das viagens
aguardando aprovação aparece separado, em `pending_approval`.
Não há moeda no modelo: todos os valores são BRL.
O tempo médio vai do envio da viagem (S5-07) à decisão (S5-08, aprovação ou
rejeição); viagens sem os dois instantes, decididas antes da S6-06, ficam fora.
Meses de colunas `timestamptz` são resolvidos em America/Sao_Paulo.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import extract, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.postgres.models import Expense, ExpenseCategory, Trip, TripStatus, User

TIMEZONE = ZoneInfo("America/Sao_Paulo")
DEFAULT_MONTHS = 6
MAX_MONTHS = 24
OLDEST_PENDING_LIMIT = 5
CENT = Decimal("0.01")


class InvalidPeriod(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    first_month: date
    last_month: date

    @property
    def months(self) -> list[date]:
        months, current = [], self.first_month
        while current <= self.last_month:
            months.append(current)
            current = _add_months(current, 1)
        return months

    @property
    def end_exclusive(self) -> date:
        return _add_months(self.last_month, 1)


@dataclass
class CategoryTotal:
    category_id: UUID
    category_name: str
    amount: Decimal
    expense_count: int


@dataclass
class MonthTotal:
    month: date
    amount: Decimal = Decimal("0.00")
    expense_count: int = 0


@dataclass
class PendingTrip:
    trip_id: UUID
    user_id: UUID
    user_name: str
    origin_city: str
    end_date: date | None
    submitted_at: datetime | None
    waiting_seconds: int | None
    amount: Decimal


@dataclass
class MonthApprovalTime:
    month: date
    average_seconds: int | None = None
    decided_trips: int = 0


@dataclass
class ManagerDashboard:
    period: Period
    amount: Decimal
    expense_count: int
    by_category: list[CategoryTotal]
    by_month: list[MonthTotal]
    pending_count: int
    pending_amount: Decimal
    oldest_pending: list[PendingTrip]
    average_approval_seconds: int | None
    decided_trips: int
    approval_by_month: list[MonthApprovalTime] = field(default_factory=list)


def _add_months(month: date, count: int) -> date:
    index = month.year * 12 + month.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def _parse_month(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m").date()
    except ValueError:
        raise InvalidPeriod("Use o formato AAAA-MM") from None


def _as_utc(value: datetime) -> datetime:
    # O SQLite dos testes devolve datetimes sem fuso; o Postgres, com fuso.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _local_month(value: datetime) -> date:
    return _as_utc(value).astimezone(TIMEZONE).date().replace(day=1)


def resolve_period(first: str | None, last: str | None, now: datetime) -> Period:
    """Período em meses fechados; o padrão são os últimos 6 meses até o mês atual."""
    last_month = _parse_month(last) if last else _local_month(now)
    first_month = _parse_month(first) if first else _add_months(last_month, -(DEFAULT_MONTHS - 1))
    if first_month > last_month:
        raise InvalidPeriod("O mês inicial deve ser igual ou anterior ao final")
    if len(Period(first_month, last_month).months) > MAX_MONTHS:
        raise InvalidPeriod(f"O intervalo máximo é de {MAX_MONTHS} meses")
    return Period(first_month, last_month)


def _counted_expenses(tenant_id: UUID):
    """Gasto aprovado: despesas não rejeitadas de viagens `aprovada` (mesmo critério do formato preditivo)."""
    return (
        Expense.tenant_id == tenant_id,
        Expense.status != "rejeitada",
        Trip.status == TripStatus.aprovada,
    )


def _pending_expenses(tenant_id: UUID):
    """Valor em análise: despesas não rejeitadas de viagens `aguardando_aprovacao`."""
    return (
        Expense.tenant_id == tenant_id,
        Expense.status != "rejeitada",
        Trip.status == TripStatus.aguardando_aprovacao,
    )


def _money(value: Decimal | float | int | None) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT)


async def build_manager_dashboard(
    db: AsyncSession, tenant_id: UUID, period: Period, now: datetime
) -> ManagerDashboard:
    in_period = (
        Expense.expense_date >= period.first_month,
        Expense.expense_date < period.end_exclusive,
    )
    counted = select().select_from(Expense).join(Trip, Trip.id == Expense.trip_id)

    category_rows = (await db.execute(
        counted.add_columns(
            ExpenseCategory.id, ExpenseCategory.name,
            func.sum(Expense.amount), func.count(Expense.id),
        )
        .join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
        .where(*_counted_expenses(tenant_id), *in_period)
        .group_by(ExpenseCategory.id, ExpenseCategory.name)
    )).all()
    by_category = sorted(
        (CategoryTotal(cid, name, _money(total), count) for cid, name, total, count in category_rows),
        key=lambda item: (-item.amount, item.category_name),
    )

    year, month = extract("year", Expense.expense_date), extract("month", Expense.expense_date)
    month_rows = (await db.execute(
        counted.add_columns(year, month, func.sum(Expense.amount), func.count(Expense.id))
        .where(*_counted_expenses(tenant_id), *in_period)
        .group_by(year, month)
    )).all()
    by_month = {m: MonthTotal(m) for m in period.months}
    for row_year, row_month, total, count in month_rows:
        key = date(int(row_year), int(row_month), 1)
        by_month[key] = MonthTotal(key, _money(total), count)

    pending_filter = (Trip.tenant_id == tenant_id, Trip.status == TripStatus.aguardando_aprovacao)
    pending_count = await db.scalar(select(func.count(Trip.id)).where(*pending_filter)) or 0
    pending_amounts = dict((await db.execute(
        counted.add_columns(Trip.id, func.sum(Expense.amount))
        .where(*_pending_expenses(tenant_id))
        .group_by(Trip.id)
    )).all())
    oldest_rows = (await db.execute(
        select(Trip, User.name)
        .join(User, User.id == Trip.user_id)
        .where(*pending_filter)
        .order_by(Trip.submitted_at.asc().nulls_first(), Trip.end_date.asc(), Trip.created_at.asc())
        .limit(OLDEST_PENDING_LIMIT)
    )).all()
    oldest_pending = [
        PendingTrip(
            trip_id=trip.id, user_id=trip.user_id, user_name=name, origin_city=trip.origin_city,
            end_date=trip.end_date, submitted_at=trip.submitted_at,
            waiting_seconds=(
                max(0, int((now - _as_utc(trip.submitted_at)).total_seconds()))
                if trip.submitted_at is not None else None
            ),
            amount=_money(pending_amounts.get(trip.id)),
        )
        for trip, name in oldest_rows
    ]

    decided_rows = (await db.execute(
        select(Trip.submitted_at, Trip.decided_at).where(
            Trip.tenant_id == tenant_id,
            Trip.status.in_((TripStatus.aprovada, TripStatus.rejeitada)),
            Trip.submitted_at.is_not(None),
            Trip.decided_at.is_not(None),
        )
    )).all()
    durations: dict[date, list[float]] = {m: [] for m in period.months}
    for submitted_at, decided_at in decided_rows:
        decided_month = _local_month(decided_at)
        if decided_month in durations:
            seconds = (_as_utc(decided_at) - _as_utc(submitted_at)).total_seconds()
            durations[decided_month].append(max(0.0, seconds))
    all_durations = [seconds for values in durations.values() for seconds in values]

    def average(values: list[float]) -> int | None:
        return round(sum(values) / len(values)) if values else None

    return ManagerDashboard(
        period=period,
        amount=_money(sum((item.amount for item in by_category), Decimal(0))),
        expense_count=sum(item.expense_count for item in by_category),
        by_category=by_category,
        by_month=[by_month[m] for m in period.months],
        pending_count=pending_count,
        pending_amount=_money(sum(pending_amounts.values(), Decimal(0))),
        oldest_pending=oldest_pending,
        average_approval_seconds=average(all_durations),
        decided_trips=len(all_durations),
        approval_by_month=[
            MonthApprovalTime(m, average(values), len(values)) for m, values in durations.items()
        ],
    )
