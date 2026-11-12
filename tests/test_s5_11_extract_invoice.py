from decimal import Decimal

import pytest

from app.application.nfce import (
    ExtractInvoice,
    ExtractionSource,
    FallbackReason,
    InvoiceNotFoundError,
    SefazUnavailableError,
    UnexpectedPageLayoutError,
)
from app.domain.nfce import (
    ConsumerInvoice,
    InvoiceIssuer,
    InvoiceItem,
    NfceQrCode,
)

DF_ACCESS_KEY = "53250919257042000130650050000386229000386617"
DF_QR_CODE = f"http://www.fazenda.df.gov.br/nfce/qrcode?p={DF_ACCESS_KEY}|2|1|1|AB12"
# Same issuer and numbers, issued in Sao Paulo (state code 35).
SP_ACCESS_KEY = "35250919257042000130650050000386229000386619"
SP_QR_CODE = f"https://www.nfce.fazenda.sp.gov.br/qrcode?p={SP_ACCESS_KEY}|2|1|1|AB12"
IMAGE = b"receipt image bytes"
OCR_RESULT = {"amount": "12.34", "confidence": 0.7}


def make_invoice(
    access_key: str = DF_ACCESS_KEY,
    issuer_cnpj: str = "19257042000130",
) -> ConsumerInvoice:
    return ConsumerInvoice(
        access_key=access_key,
        state="DF",
        number="38622",
        series="5",
        issued_at=None,
        issuer=InvoiceIssuer(cnpj=issuer_cnpj, name="POSTO MODELO LTDA"),
        items=(
            InvoiceItem(
                description="GASOLINA COMUM",
                quantity=Decimal("39.0100"),
                unit="L",
                unit_price=Decimal("4.37"),
                total=Decimal("170.43"),
            ),
        ),
        total=Decimal("170.43"),
    )


class FakeQrCodeReader:
    def __init__(self, content: str | None = None, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.images: list[bytes] = []

    def read(self, image: bytes) -> str | None:
        self.images.append(image)
        if self.error:
            raise self.error
        return self.content


class FakeSefazPortal:
    def __init__(
        self,
        invoice: ConsumerInvoice | None = None,
        error: Exception | None = None,
    ) -> None:
        self.invoice = invoice
        self.error = error
        self.queries: list[NfceQrCode] = []

    def fetch_invoice(self, qr_code: NfceQrCode) -> ConsumerInvoice:
        self.queries.append(qr_code)
        if self.error:
            raise self.error
        assert self.invoice is not None
        return self.invoice


class FakeOcrExtractor:
    """Callable like `extract_text` from the S5-01 OCR worker."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.images: list[bytes] = []

    def __call__(self, image: bytes) -> object:
        self.images.append(image)
        if self.error:
            raise self.error
        return OCR_RESULT


def build_use_case(
    reader: FakeQrCodeReader,
    portal: FakeSefazPortal | None = None,
    ocr: FakeOcrExtractor | None = None,
) -> tuple[ExtractInvoice, FakeSefazPortal, FakeOcrExtractor]:
    portal = portal or FakeSefazPortal(invoice=make_invoice())
    ocr = ocr or FakeOcrExtractor()
    return ExtractInvoice(reader, {"DF": portal}, ocr), portal, ocr


def test_qr_code_data_is_used_without_running_ocr() -> None:
    use_case, portal, ocr = build_use_case(FakeQrCodeReader(DF_QR_CODE))

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.QR_CODE
    assert extraction.invoice == make_invoice()
    assert extraction.fallback_reason is None
    assert extraction.access_key == DF_ACCESS_KEY
    assert extraction.state == "DF"
    assert portal.queries[0].parameter == f"{DF_ACCESS_KEY}|2|1|1|AB12"
    assert ocr.images == []


def test_receipt_without_qr_code_goes_to_ocr() -> None:
    use_case, portal, ocr = build_use_case(FakeQrCodeReader(None))

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.QR_CODE_NOT_FOUND
    assert extraction.ocr_result == OCR_RESULT
    assert extraction.invoice is None
    assert ocr.images == [IMAGE]
    assert portal.queries == []


def test_qr_code_that_is_not_an_nfce_goes_to_ocr() -> None:
    use_case, portal, ocr = build_use_case(
        FakeQrCodeReader("https://example.com/promotion")
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.INVALID_QR_CODE
    assert ocr.images == [IMAGE]
    assert portal.queries == []


def test_state_without_portal_goes_to_ocr() -> None:
    use_case, portal, ocr = build_use_case(FakeQrCodeReader(SP_QR_CODE))

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.STATE_NOT_COVERED
    assert extraction.state == "SP"
    assert extraction.access_key == SP_ACCESS_KEY
    assert ocr.images == [IMAGE]
    assert portal.queries == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SefazUnavailableError("timeout"), FallbackReason.SEFAZ_UNAVAILABLE),
        (InvoiceNotFoundError("missing"), FallbackReason.INVOICE_NOT_FOUND),
        (UnexpectedPageLayoutError("no items"), FallbackReason.UNEXPECTED_PAGE_LAYOUT),
        (RuntimeError("bug in the portal adapter"), FallbackReason.UNEXPECTED_ERROR),
    ],
)
def test_portal_failure_goes_to_ocr(error: Exception, reason: FallbackReason) -> None:
    use_case, _, ocr = build_use_case(
        FakeQrCodeReader(DF_QR_CODE), portal=FakeSefazPortal(error=error)
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == reason
    assert extraction.ocr_result == OCR_RESULT
    assert ocr.images == [IMAGE]


class PortalTimeoutError(SefazUnavailableError):
    """A more specific failure an adapter may raise."""


def test_specific_portal_failure_keeps_its_reason() -> None:
    use_case, _, _ = build_use_case(
        FakeQrCodeReader(DF_QR_CODE),
        portal=FakeSefazPortal(error=PortalTimeoutError("read timed out")),
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.fallback_reason == FallbackReason.SEFAZ_UNAVAILABLE


def test_known_portal_failure_keeps_access_key_and_state() -> None:
    use_case, _, _ = build_use_case(
        FakeQrCodeReader(DF_QR_CODE),
        portal=FakeSefazPortal(error=SefazUnavailableError("timeout")),
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.access_key == DF_ACCESS_KEY
    assert extraction.state == "DF"


@pytest.mark.parametrize(
    "invoice",
    [
        make_invoice(access_key="53250919257042000130650050000386229000386625"),
        make_invoice(issuer_cnpj="11111111000111"),
    ],
)
def test_portal_page_of_another_invoice_goes_to_ocr(invoice: ConsumerInvoice) -> None:
    use_case, _, ocr = build_use_case(
        FakeQrCodeReader(DF_QR_CODE), portal=FakeSefazPortal(invoice=invoice)
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.UNEXPECTED_PAGE_LAYOUT
    assert extraction.invoice is None
    assert ocr.images == [IMAGE]


def test_unexpected_reader_failure_goes_to_ocr() -> None:
    use_case, _, ocr = build_use_case(
        FakeQrCodeReader(error=RuntimeError("decoder crashed"))
    )

    extraction = use_case.execute(IMAGE)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.UNEXPECTED_ERROR
    assert ocr.images == [IMAGE]


def test_ocr_failure_is_raised_once_without_retrying_ocr() -> None:
    ocr = FakeOcrExtractor(error=RuntimeError("tesseract failed"))
    use_case, _, _ = build_use_case(FakeQrCodeReader(None), ocr=ocr)

    with pytest.raises(RuntimeError, match="tesseract failed"):
        use_case.execute(IMAGE)

    assert ocr.images == [IMAGE]
