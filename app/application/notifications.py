"""Notificações do fluxo de aprovação (S4-07, S5-12 e S5-15).

Eventos cobertos:
- viagem enviada para aprovação (S5-07) → admins do tenant, in-app e e-mail;
- viagem aprovada ou rejeitada (S5-08) → dono da viagem, in-app e e-mail;
- despesa aprovada ou rejeitada (S5-08) → dono da viagem, só in-app
  (e-mail por despesa geraria spam na aprovação em lote da S5-14).

Toda mensagem de viagem leva o resumo consolidado por categoria.
Esta camada não conhece FastAPI, SQLAlchemy nem Mongo: recebe snapshots
prontos e fala com as portas ``NotificationStore`` e ``EmailSender``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID, uuid4

logger = logging.getLogger("credly.notifications")


class NotificationKind:
    trip_submitted = "viagem_enviada"
    trip_approved = "viagem_aprovada"
    trip_rejected = "viagem_rejeitada"
    expense_approved = "despesa_aprovada"
    expense_rejected = "despesa_rejeitada"
    payment_paid = "pagamento_realizado"
    payment_failed = "pagamento_falhou"


@dataclass(frozen=True)
class Recipient:
    id: UUID
    name: str
    email: str


@dataclass(frozen=True)
class CategoryLine:
    name: str
    total: Decimal
    count: int


@dataclass(frozen=True)
class TripSnapshot:
    id: UUID
    tenant_id: UUID
    owner: Recipient
    origin_city: str
    start_date: date
    end_date: date | None
    total: Decimal
    categories: list[CategoryLine] = field(default_factory=list)


@dataclass(frozen=True)
class ExpenseSnapshot:
    id: UUID
    trip_id: UUID
    tenant_id: UUID
    owner: Recipient
    category_name: str
    amount: Decimal
    expense_date: date


@dataclass(frozen=True)
class PaymentSnapshot:
    trip_id: UUID
    batch_id: UUID
    tenant_id: UUID
    owner: Recipient
    origin_city: str
    amount: Decimal


class NotificationStore(Protocol):
    async def add_many(self, notifications: list[dict[str, Any]]) -> None: ...

    async def list_for_user(
        self, *, tenant_id: UUID, user_id: UUID, unread_only: bool, skip: int, limit: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Devolve (itens, total do filtro, total de não lidas)."""
        ...

    async def mark_read(self, *, tenant_id: UUID, user_id: UUID, notification_id: str) -> bool: ...

    async def mark_all_read(self, *, tenant_id: UUID, user_id: UUID) -> int: ...


class EmailSender(Protocol):
    async def send(self, *, to: str, subject: str, body: str) -> None: ...


def format_brl(value: Decimal | float | int) -> str:
    """1234.5 → 'R$ 1.234,50'."""
    amount = Decimal(str(value)).quantize(Decimal("0.01"))
    sign = "-" if amount < 0 else ""
    integer, _, cents = f"{abs(amount):,.2f}".partition(".")
    return f"{sign}R$ {integer.replace(',', '.')},{cents}"


def _format_date(value: date | None) -> str:
    return value.strftime("%d/%m/%Y") if value else "—"


def _period(trip: TripSnapshot) -> str:
    return f"{_format_date(trip.start_date)} a {_format_date(trip.end_date)}"


def category_summary_text(trip: TripSnapshot) -> str:
    if not trip.categories:
        return "- Nenhuma despesa registrada"
    lines = [
        f"- {line.name}: {format_brl(line.total)} ({line.count} "
        f"{'despesa' if line.count == 1 else 'despesas'})"
        for line in trip.categories
    ]
    lines.append(f"Total: {format_brl(trip.total)}")
    return "\n".join(lines)


def _summary_data(trip: TripSnapshot) -> dict[str, Any]:
    return {
        "trip_id": str(trip.id),
        "origin_city": trip.origin_city,
        "start_date": trip.start_date.isoformat(),
        "end_date": trip.end_date.isoformat() if trip.end_date else None,
        "total": str(trip.total),
        "totals_by_category": [
            {"category_name": line.name, "total": str(line.total), "expense_count": line.count}
            for line in trip.categories
        ],
    }


def _notification(
    *, tenant_id: UUID, user_id: UUID, kind: str, title: str, body: str, data: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "tenant_id": str(tenant_id),
        "user_id": str(user_id),
        "kind": kind,
        "title": title,
        "body": body,
        "data": data,
        "read_at": None,
        "created_at": datetime.now(timezone.utc),
    }


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    body: str


class ApprovalNotifier:
    """Gera e entrega as notificações; falhas são registradas e nunca propagadas."""

    def __init__(self, store: NotificationStore, email_sender: EmailSender) -> None:
        self.store = store
        self.email_sender = email_sender

    # ------------------------------------------------------------------ eventos

    async def trip_submitted(self, trip: TripSnapshot, approvers: list[Recipient]) -> None:
        recipients = [r for r in approvers if r.id != trip.owner.id]
        if not recipients:
            logger.warning("Viagem %s enviada sem aprovador disponível no tenant", trip.id)
            return
        title = "Viagem aguardando aprovação"
        body = (
            f"{trip.owner.name} enviou a viagem de {trip.origin_city} "
            f"({_period(trip)}) para aprovação.\n\n"
            f"Resumo por categoria:\n{category_summary_text(trip)}"
        )
        data = _summary_data(trip)
        await self._save([
            _notification(
                tenant_id=trip.tenant_id, user_id=r.id,
                kind=NotificationKind.trip_submitted, title=title, body=body, data=data,
            )
            for r in recipients
        ])
        await self._email([
            OutgoingEmail(
                to=r.email,
                subject=f"[Credly] {title}: {trip.origin_city}",
                body=f"Olá, {r.name}.\n\n{body}\n\nAcesse o painel do Credly para decidir.",
            )
            for r in recipients
        ])

    async def trip_decided(
        self, trip: TripSnapshot, *, approved: bool, reason: str | None, decided_by: str
    ) -> None:
        verb = "aprovada" if approved else "rejeitada"
        title = f"Viagem {verb}"
        lines = [f"Sua viagem de {trip.origin_city} ({_period(trip)}) foi {verb} por {decided_by}."]
        if reason:
            lines.append(f"Motivo: {reason}")
        lines.append(f"\nResumo por categoria:\n{category_summary_text(trip)}")
        body = "\n".join(lines)
        data = {**_summary_data(trip), "decision": verb, "reason": reason}
        await self._save([
            _notification(
                tenant_id=trip.tenant_id, user_id=trip.owner.id,
                kind=NotificationKind.trip_approved if approved else NotificationKind.trip_rejected,
                title=title, body=body, data=data,
            )
        ])
        await self._email([
            OutgoingEmail(
                to=trip.owner.email,
                subject=f"[Credly] {title}: {trip.origin_city}",
                body=f"Olá, {trip.owner.name}.\n\n{body}",
            )
        ])

    async def expense_decided(
        self, expense: ExpenseSnapshot, *, approved: bool, reason: str | None
    ) -> None:
        verb = "aprovada" if approved else "rejeitada"
        body = (
            f"A despesa de {format_brl(expense.amount)} em {expense.category_name} "
            f"({_format_date(expense.expense_date)}) foi {verb}."
        )
        if reason:
            body += f"\nMotivo: {reason}"
        await self._save([
            _notification(
                tenant_id=expense.tenant_id, user_id=expense.owner.id,
                kind=NotificationKind.expense_approved if approved else NotificationKind.expense_rejected,
                title=f"Despesa {verb}", body=body,
                data={
                    "trip_id": str(expense.trip_id),
                    "expense_id": str(expense.id),
                    "amount": str(expense.amount),
                    "category_name": expense.category_name,
                    "decision": verb,
                    "reason": reason,
                },
            )
        ])

    async def payment_updated(
        self,
        payment: PaymentSnapshot,
        *,
        paid: bool,
        reference: str | None = None,
        reason: str | None = None,
    ) -> None:
        if paid:
            title = "Pagamento realizado"
            body = (
                f"O reembolso de {format_brl(payment.amount)} da viagem de "
                f"{payment.origin_city} foi pago. Referência: {reference}."
            )
            kind = NotificationKind.payment_paid
        else:
            title = "Falha no pagamento"
            body = (
                f"O pagamento do reembolso de {format_brl(payment.amount)} da viagem de "
                f"{payment.origin_city} falhou. Motivo: {reason}."
            )
            kind = NotificationKind.payment_failed
        data = {
            "trip_id": str(payment.trip_id),
            "batch_id": str(payment.batch_id),
            "amount": str(payment.amount),
            "payment_status": "paga" if paid else "falhou",
            "payment_reference": reference,
            "failure_reason": reason,
        }
        await self._save([
            _notification(
                tenant_id=payment.tenant_id,
                user_id=payment.owner.id,
                kind=kind,
                title=title,
                body=body,
                data=data,
            )
        ])
        await self._email([
            OutgoingEmail(
                to=payment.owner.email,
                subject=f"[Credly] {title}: {payment.origin_city}",
                body=f"Olá, {payment.owner.name}.\n\n{body}",
            )
        ])

    # ---------------------------------------------------------------- entrega

    async def _save(self, notifications: list[dict[str, Any]]) -> None:
        try:
            await self.store.add_many(notifications)
        except Exception:
            logger.exception("Falha ao gravar %d notificação(ões) in-app", len(notifications))

    async def _email(self, emails: list[OutgoingEmail]) -> None:
        for email in emails:
            try:
                await self.email_sender.send(to=email.to, subject=email.subject, body=email.body)
            except Exception:
                # Sem o endereço no log (S6-03: dado pessoal).
                logger.exception("Falha ao enviar e-mail de notificação: %s", email.subject)
