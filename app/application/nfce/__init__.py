"""Use case that reads the NFC-e QR code before falling back to OCR (S5-11)."""

from app.application.nfce.expense_fields import suggested_expense_fields
from app.application.nfce.extract_invoice import (
    ExtractInvoice,
    ExtractionSource,
    FallbackReason,
    InvoiceExtraction,
)
from app.application.nfce.ports import (
    InvoiceNotFoundError,
    OcrInvoiceExtractor,
    QrCodeReader,
    SefazPortal,
    SefazUnavailableError,
    UnexpectedPageLayoutError,
)

__all__ = [
    "ExtractInvoice",
    "ExtractionSource",
    "FallbackReason",
    "InvoiceExtraction",
    "InvoiceNotFoundError",
    "OcrInvoiceExtractor",
    "QrCodeReader",
    "SefazPortal",
    "SefazUnavailableError",
    "UnexpectedPageLayoutError",
    "suggested_expense_fields",
]
