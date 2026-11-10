"""Fields suggested for the expense from an invoice read at SEFAZ (S5-11)."""

from datetime import date, datetime
from decimal import Decimal

from app.application.nfce import suggested_expense_fields
from app.domain.nfce import ConsumerInvoice, InvoiceIssuer, InvoiceItem


def make_invoice(total: str = "170.43", issued_at: datetime | None = None) -> ConsumerInvoice:
    return ConsumerInvoice(
        access_key="53250919257042000130650050000386229000386617",
        state="DF",
        number="38622",
        series="5",
        issued_at=issued_at,
        issuer=InvoiceIssuer(cnpj="19257042000130", name="POSTO MODELO LTDA"),
        items=(
            InvoiceItem(
                description="GASOLINA COMUM",
                quantity=Decimal("39.0100"),
                unit="L",
                unit_price=Decimal("4.37"),
                total=Decimal("170.43"),
            ),
        ),
        total=Decimal(total),
    )


def test_invoice_total_and_issue_date_become_the_suggested_expense() -> None:
    invoice = make_invoice(issued_at=datetime(2025, 9, 19, 14, 32, 7))

    fields = suggested_expense_fields(invoice)

    assert fields == {
        "amount": Decimal("170.43"),
        "category_id": None,
        "expense_date": date(2025, 9, 19),
        "confidence": Decimal("1"),
    }


def test_invoice_without_trusted_issue_date_suggests_no_date() -> None:
    fields = suggested_expense_fields(make_invoice(issued_at=None))

    assert fields["expense_date"] is None
    assert fields["amount"] == Decimal("170.43")


def test_invoice_with_nothing_to_pay_suggests_no_amount() -> None:
    fields = suggested_expense_fields(make_invoice(total="0.00"))

    assert fields["amount"] is None
