from app.application.nfce import ExtractInvoice, OcrInvoiceExtractor
from app.infrastructure.nfce.opencv_qr_code_reader import OpenCvQrCodeReader
from app.infrastructure.nfce.state_portal import HttpGetter
from app.infrastructure.nfce.state_portals import create_state_portals


def create_extract_invoice(
    ocr_extractor: OcrInvoiceExtractor,
    *,
    http_client: HttpGetter | None = None,
) -> ExtractInvoice:
    """Connect the concrete adapters of the NFC-e QR code reading.

    Receipts from every Brazilian state are queried at the portal of their own
    state. `ocr_extractor` is the existing OCR extraction (S5-01), used whenever
    the QR code cannot provide the invoice data.
    """
    return ExtractInvoice(
        qr_code_reader=OpenCvQrCodeReader(),
        sefaz_portals=create_state_portals(http_client),
        ocr_extractor=ocr_extractor,
    )
