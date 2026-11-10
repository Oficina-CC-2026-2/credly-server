from decimal import Decimal

from app.domain.nfce import ConsumerInvoice

SEFAZ_CONFIDENCE = Decimal("1")


def suggested_expense_fields(invoice: ConsumerInvoice) -> dict[str, object]:
    """Expense fields suggested by an invoice read at SEFAZ (S5-11).

    The keys follow the normalized OCR extraction of S5-03. A field that the
    invoice cannot provide is None: the category is never on the invoice, the
    issue date is dropped when it does not match the access key, and an
    invoice with nothing to pay suggests no amount.
    """
    return {
        "amount": invoice.total if invoice.total > 0 else None,
        "category_id": None,
        "expense_date": invoice.issued_at.date() if invoice.issued_at else None,
        "confidence": SEFAZ_CONFIDENCE,
    }
