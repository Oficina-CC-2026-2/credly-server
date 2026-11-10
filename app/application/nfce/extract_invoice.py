import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from app.application.nfce.ports import (
    InvoiceNotFoundError,
    OcrInvoiceExtractor,
    QrCodeReader,
    SefazPortal,
    SefazUnavailableError,
    UnexpectedPageLayoutError,
)
from app.domain.nfce import ConsumerInvoice, InvalidQrCodeError, NfceQrCode

logger = logging.getLogger(__name__)


class ExtractionSource(StrEnum):
    QR_CODE = "qrcode"
    OCR = "ocr"


class FallbackReason(StrEnum):
    QR_CODE_NOT_FOUND = "qr_code_not_found"
    INVALID_QR_CODE = "invalid_qr_code"
    STATE_NOT_COVERED = "state_not_covered"
    SEFAZ_UNAVAILABLE = "sefaz_unavailable"
    INVOICE_NOT_FOUND = "invoice_not_found"
    UNEXPECTED_PAGE_LAYOUT = "unexpected_page_layout"
    UNEXPECTED_ERROR = "unexpected_error"


_PORTAL_FAILURES: dict[type[Exception], FallbackReason] = {
    SefazUnavailableError: FallbackReason.SEFAZ_UNAVAILABLE,
    InvoiceNotFoundError: FallbackReason.INVOICE_NOT_FOUND,
    UnexpectedPageLayoutError: FallbackReason.UNEXPECTED_PAGE_LAYOUT,
}


@dataclass(frozen=True, slots=True)
class InvoiceExtraction:
    """Extracted data and where it came from.

    `invoice` is filled when `source` is QR_CODE. `ocr_result` holds what the
    OCR extraction returned when `source` is OCR, and `fallback_reason` says
    why the QR code was not used.
    """

    source: ExtractionSource
    invoice: ConsumerInvoice | None = None
    ocr_result: object | None = None
    fallback_reason: FallbackReason | None = None
    access_key: str | None = None
    state: str | None = None


class _QrCodeUnusable(Exception):
    def __init__(self, reason: FallbackReason, qr_code: NfceQrCode | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.qr_code = qr_code


class ExtractInvoice:
    """Read the NFC-e data from the state portal before falling back to OCR.

    Any failure on the QR code path falls back to OCR. The OCR extraction runs
    at most once, and an error raised by it is left to its own retry policy.
    """

    def __init__(
        self,
        qr_code_reader: QrCodeReader,
        sefaz_portals: Mapping[str, SefazPortal],
        ocr_extractor: OcrInvoiceExtractor,
    ) -> None:
        self._qr_code_reader = qr_code_reader
        self._sefaz_portals = sefaz_portals
        self._ocr_extractor = ocr_extractor

    def execute(self, image: bytes) -> InvoiceExtraction:
        try:
            return self._extract_from_qr_code(image)
        except _QrCodeUnusable as unusable:
            reason, qr_code = unusable.reason, unusable.qr_code
        except Exception:
            logger.exception("NFC-e QR code extraction failed unexpectedly")
            reason, qr_code = FallbackReason.UNEXPECTED_ERROR, None

        logger.info("NFC-e extraction falling back to OCR: %s", reason.value)
        return InvoiceExtraction(
            source=ExtractionSource.OCR,
            ocr_result=self._ocr_extractor(image),
            fallback_reason=reason,
            access_key=qr_code.access_key.digits if qr_code else None,
            state=qr_code.access_key.state if qr_code else None,
        )

    def _extract_from_qr_code(self, image: bytes) -> InvoiceExtraction:
        content = self._qr_code_reader.read(image)
        if not content:
            raise _QrCodeUnusable(FallbackReason.QR_CODE_NOT_FOUND)

        try:
            qr_code = NfceQrCode.parse(content)
        except InvalidQrCodeError:
            raise _QrCodeUnusable(FallbackReason.INVALID_QR_CODE) from None

        portal = self._sefaz_portals.get(qr_code.access_key.state)
        if portal is None:
            raise _QrCodeUnusable(FallbackReason.STATE_NOT_COVERED, qr_code)

        try:
            invoice = portal.fetch_invoice(qr_code)
        except tuple(_PORTAL_FAILURES) as failure:
            logger.info("NFC-e portal failure: %s", failure)
            raise _QrCodeUnusable(_portal_failure_reason(failure), qr_code) from None

        if not _describes_qr_code_invoice(invoice, qr_code):
            logger.warning("NFC-e portal page does not match its QR code")
            raise _QrCodeUnusable(FallbackReason.UNEXPECTED_PAGE_LAYOUT, qr_code)

        return InvoiceExtraction(
            source=ExtractionSource.QR_CODE,
            invoice=invoice,
            access_key=qr_code.access_key.digits,
            state=qr_code.access_key.state,
        )


def _portal_failure_reason(failure: Exception) -> FallbackReason:
    for failure_type, reason in _PORTAL_FAILURES.items():
        if isinstance(failure, failure_type):
            return reason
    return FallbackReason.UNEXPECTED_ERROR


def _describes_qr_code_invoice(invoice: ConsumerInvoice, qr_code: NfceQrCode) -> bool:
    """The portal page must describe the invoice the QR code points to."""
    return (
        invoice.access_key == qr_code.access_key.digits
        and invoice.issuer.cnpj == qr_code.access_key.issuer_cnpj
    )
