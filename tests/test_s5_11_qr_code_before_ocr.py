"""Story S5-11: a receipt with QR code is read from SEFAZ; without it, OCR runs."""

from decimal import Decimal

import cv2
import numpy as np

from app.application.nfce import ExtractionSource, FallbackReason
from app.infrastructure.nfce.extract_invoice_factory import create_extract_invoice
from app.infrastructure.nfce.safe_http_client import HttpResponse

DF_ACCESS_KEY = "53250919257042000130650050000386229000386617"
DF_QR_CODE = f"http://www.fazenda.df.gov.br/nfce/qrcode?p={DF_ACCESS_KEY}|2|1|1|AB12CD34"
SP_QR_CODE = (
    "https://www.nfce.fazenda.sp.gov.br/qrcode"
    "?p=35250919257042000130650050000386229000386619|2|1|1|AB12CD34"
)
DF_PAGE = """
<div>POSTO MODELO LTDA</div>
<div>CNPJ: 19.257.042/0001-30</div>
<div>GASOLINA COMUM (Cód: 01.0001.001) Vl. Total</div>
<div>Qtde.: 39.0100 UN: L Vl. Unit.: 4,37 170,43</div>
<div>Valor a pagar R$: 170,43</div>
<div>Forma de pagamento: Valor pago R$:</div>
<div>Pix 170,43</div>
<div>Chave de acesso:</div>
<div>5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617</div>
<div>Número: 38622 Série: 5 Emissão: 19/09/2025 14:32:07</div>
"""
OCR_TEXT = "CUPOM FISCAL\nTOTAL R$ 170,40"


class FakeHttpClient:
    def __init__(self, page: str) -> None:
        self.page = page
        self.requested_urls: list[str] = []

    def get(self, url: str) -> HttpResponse:
        self.requested_urls.append(url)
        return HttpResponse(status=200, text=self.page, url=url)


class FakeOcrExtractor:
    """Stands in for `extract_text`, the Tesseract function of the S5-01 worker."""

    def __init__(self) -> None:
        self.images: list[bytes] = []

    def __call__(self, image: bytes) -> str:
        self.images.append(image)
        return OCR_TEXT


def receipt_photo(qr_code: str | None) -> bytes:
    page = np.full((900, 700), 255, dtype=np.uint8)
    cv2.putText(page, "CUPOM FISCAL", (60, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.5, 0, 3)
    if qr_code:
        code = cv2.QRCodeEncoder.create().encode(qr_code)
        code = cv2.resize(code, None, fx=7, fy=7, interpolation=cv2.INTER_NEAREST)
        page[200 : 200 + code.shape[0], 120 : 120 + code.shape[1]] = code
    encoded, buffer = cv2.imencode(".jpg", page)
    assert encoded
    return buffer.tobytes()


def test_receipt_with_qr_code_is_read_from_sefaz_without_ocr() -> None:
    http_client = FakeHttpClient(DF_PAGE)
    ocr = FakeOcrExtractor()
    extract_invoice = create_extract_invoice(ocr, http_client=http_client)

    extraction = extract_invoice.execute(receipt_photo(DF_QR_CODE))

    assert extraction.source == ExtractionSource.QR_CODE
    assert extraction.invoice is not None
    assert extraction.invoice.total == Decimal("170.43")
    assert extraction.invoice.issuer.cnpj == "19257042000130"
    assert http_client.requested_urls[0].startswith(
        "https://ww1.receita.fazenda.df.gov.br/DecVisualizador/Nfce/qrcode?p="
    )
    assert ocr.images == []


def test_receipt_without_qr_code_goes_to_ocr() -> None:
    http_client = FakeHttpClient(DF_PAGE)
    ocr = FakeOcrExtractor()
    photo = receipt_photo(None)

    extraction = create_extract_invoice(ocr, http_client=http_client).execute(photo)

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.QR_CODE_NOT_FOUND
    assert extraction.ocr_result == OCR_TEXT
    assert ocr.images == [photo]
    assert http_client.requested_urls == []


def test_receipt_from_another_state_is_read_from_that_state_portal() -> None:
    sp_page = DF_PAGE.replace(
        "5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617",
        "3525 0919 2570 4200 0130 6500 5000 0386 2290 0038 6619",
    )
    http_client = FakeHttpClient(sp_page)
    ocr = FakeOcrExtractor()

    extraction = create_extract_invoice(ocr, http_client=http_client).execute(
        receipt_photo(SP_QR_CODE)
    )

    assert extraction.source == ExtractionSource.QR_CODE
    assert extraction.state == "SP"
    assert extraction.invoice is not None
    assert extraction.invoice.total == Decimal("170.43")
    assert http_client.requested_urls[0].startswith(
        "https://www.nfce.fazenda.sp.gov.br/qrcode?p="
    )
    assert ocr.images == []


def test_unreadable_sefaz_page_goes_to_ocr() -> None:
    ocr = FakeOcrExtractor()
    extract_invoice = create_extract_invoice(
        ocr, http_client=FakeHttpClient("<p>Sistema em manutenção</p>")
    )

    extraction = extract_invoice.execute(receipt_photo(DF_QR_CODE))

    assert extraction.source == ExtractionSource.OCR
    assert extraction.fallback_reason == FallbackReason.UNEXPECTED_PAGE_LAYOUT
    assert extraction.access_key == DF_ACCESS_KEY
    assert len(ocr.images) == 1
