from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class InvoiceIssuer:
    cnpj: str
    name: str | None = None


@dataclass(frozen=True, slots=True)
class InvoiceItem:
    description: str
    quantity: Decimal
    unit: str | None
    unit_price: Decimal
    total: Decimal
    code: str | None = None


@dataclass(frozen=True, slots=True)
class InvoicePayment:
    method: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class ConsumerInvoice:
    """Structured data of an NFC-e as published by the state tax authority."""

    access_key: str
    state: str
    number: str
    series: str
    issued_at: datetime | None
    issuer: InvoiceIssuer
    items: tuple[InvoiceItem, ...]
    total: Decimal
    payments: tuple[InvoicePayment, ...] = ()
