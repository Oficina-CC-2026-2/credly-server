from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

from app.application.nfce.ports import (
    InvoiceNotFoundError,
    SefazUnavailableError,
    UnexpectedPageLayoutError,
)
from app.domain.nfce import ConsumerInvoice, NfceQrCode
from app.infrastructure.nfce.html_text import html_to_text
from app.infrastructure.nfce.invoice_page_parser import NOT_FOUND, parse_invoice_page
from app.infrastructure.nfce.safe_http_client import HttpResponse, SafeHttpClient

MAX_TEXT_CHARS = 200_000


@dataclass(frozen=True, slots=True)
class PortalAddress:
    """Official NFC-e QR code address of a state and the hosts it may use."""

    query_url: str
    allowed_hosts: tuple[str, ...]


class HttpGetter(Protocol):
    def get(self, url: str) -> HttpResponse: ...


class StateSefazPortal:
    """NFC-e consultation on the portal of one state tax authority (SEFAZ).

    The query always goes to the official address of the state with only the
    validated `p` parameter of the QR code, never to the address read from the
    QR code, and the HTTP client never leaves the hosts of that state.
    """

    def __init__(
        self,
        state: str,
        address: PortalAddress,
        http_client: HttpGetter | None = None,
    ) -> None:
        self.state = state
        self._address = address
        self._http_client = http_client or SafeHttpClient(address.allowed_hosts)

    def fetch_invoice(self, qr_code: NfceQrCode) -> ConsumerInvoice:
        url = f"{self._address.query_url}?{urlencode({'p': qr_code.parameter})}"
        response = self._http_client.get(url)

        if response.status == 404:
            raise InvoiceNotFoundError(f"SEFAZ-{self.state} has no such invoice")
        if response.status != 200:
            raise SefazUnavailableError(f"SEFAZ-{self.state} answered HTTP {response.status}")

        text = html_to_text(response.text, max_chars=MAX_TEXT_CHARS)
        try:
            return parse_invoice_page(text, qr_code, self.state)
        except UnexpectedPageLayoutError:
            # Only a page that is not an invoice may be an error message: a
            # valid invoice can mention "não encontrada" in hidden blocks or
            # product names written by the merchant.
            if NOT_FOUND.search(text):
                raise InvoiceNotFoundError(
                    f"SEFAZ-{self.state} did not find the invoice"
                ) from None
            raise
