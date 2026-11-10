from collections.abc import Callable
from typing import Protocol

from app.domain.nfce import ConsumerInvoice, NfceQrCode


class SefazUnavailableError(Exception):
    """The state portal could not be reached or answered with a failure."""


class InvoiceNotFoundError(Exception):
    """The state portal answered, but it has no such invoice."""


class UnexpectedPageLayoutError(Exception):
    """The state portal page does not have the expected invoice data."""


class QrCodeReader(Protocol):
    def read(self, image: bytes) -> str | None:
        """Return the content of the QR code in the image, if there is one."""
        ...


class SefazPortal(Protocol):
    def fetch_invoice(self, qr_code: NfceQrCode) -> ConsumerInvoice:
        """Query the invoice on the state portal.

        Raises SefazUnavailableError, InvoiceNotFoundError or
        UnexpectedPageLayoutError when the invoice cannot be read.
        """
        ...


OcrInvoiceExtractor = Callable[[bytes], object]
"""The existing OCR extraction, such as `extract_text` from the S5-01 worker."""
