import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.application.nfce import (
    InvoiceNotFoundError,
    SefazUnavailableError,
    UnexpectedPageLayoutError,
)
from app.domain.nfce import InvoiceItem, InvoicePayment, NfceQrCode
from app.infrastructure.nfce.safe_http_client import HttpResponse
from app.infrastructure.nfce.state_portal import StateSefazPortal
from app.infrastructure.nfce.state_portals import STATE_PORTAL_ADDRESSES

ACCESS_KEY = "53250919257042000130650050000386229000386617"
QR_CODE = NfceQrCode.parse(
    f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ACCESS_KEY}|2|1|1|AB12CD34"
)

# Text layout seen on printed NFC-e consultations of the Distrito Federal.
PRINTED_LAYOUT_PAGE = """
<html><body>
<div>DOCUMENTO AUXILIAR DA NOTA FISCAL DE CONSUMIDOR ELETRÔNICA</div>
<div>POSTO MODELO LTDA</div>
<div>CNPJ: 19.257.042/0001-30</div>
<div>SIA TRECHO 3, Brasilia, DF</div>
<table>
<tr><td>GASOLINA COMUM Bico 07 (Cód: 01.0001.001) Vl. Total</td></tr>
<tr><td>Qtde.: 39.0100 UN: L Vl. Unit.: 4,37 170,43</td></tr>
<tr><td>AGUA MINERAL 500ML (Cód: 02.0003.009) Vl. Total</td></tr>
<tr><td>Qtde.: 10.0000 UN: UN Vl. Unit.: 2,957 29,57</td></tr>
</table>
<div>Qtd. total de itens: 2</div>
<div>Valor a pagar R$: 200,00</div>
<div>Forma de pagamento: Valor pago R$:</div>
<div>Cartão de Crédito 150,00</div>
<div>Dinheiro 60,00</div>
<div>Troco 10,00</div>
<div>Chave de acesso:</div>
<div>5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617</div>
<div>Número: 38622 Série: 5 Emissão: 19/09/2025 14:32:07 - Via Consumidor</div>
<div>Protocolo de Autorização: 153250000386617 19/09/2025 14:32:10</div>
</body></html>
"""

# Common NFC-e consultation HTML, with one element per field.
FIELD_LAYOUT_PAGE = """
<html><head><script>var total = "999,99";</script></head><body>
<div class="txtCenter">
  <div id="u20" class="txtTopo">POSTO MODELO LTDA</div>
  <div class="text">CNPJ: 19.257.042/0001-30</div>
</div>
<table id="tabResult">
  <tr id="Item + 1">
    <td><span class="txtTit">GASOLINA COMUM</span><span class="RCod">(Código: 01.0001.001)</span><br>
      <span class="Rqtd"><strong>Qtde.:</strong>39,01</span>
      <span class="RUN"><strong>UN: </strong>L</span>
      <span class="RvlUnit"><strong>Vl. Unit.:</strong>&nbsp;4,37</span></td>
    <td class="txtTit noWrap">Vl. Total<br><span class="valor">170,43</span></td>
  </tr>
  <tr id="Item + 2">
    <td><span class="txtTit">AGUA MINERAL 500ML</span><span class="RCod">(Código: 02.0003.009)</span><br>
      <span class="Rqtd"><strong>Qtde.:</strong>10</span>
      <span class="RUN"><strong>UN: </strong>UN</span>
      <span class="RvlUnit"><strong>Vl. Unit.:</strong>&nbsp;3,957</span></td>
    <td class="txtTit noWrap">Vl. Total<br><span class="valor">39,57</span></td>
  </tr>
</table>
<div id="totalNota">
  <div><label>Qtd. total de itens:</label><span>2</span></div>
  <div><label>Valor total R$:</label><span>210,00</span></div>
  <div><label>Descontos R$:</label><span>10,00</span></div>
  <div><label>Valor a pagar R$:</label><span>200,00</span></div>
  <div><label>Forma de pagamento:</label><span>Valor pago R$:</span></div>
  <div><label>Cartão de Crédito </label><span>200,00</span></div>
  <div><label>Troco </label><span>0,00</span></div>
</div>
<ul><li><strong>Número: </strong>38622<strong> Série: </strong>5
  <strong> Emissão: </strong>19/09/2025 14:32:07 - Via Consumidor</li></ul>
<ul><li><strong>Chave de acesso:</strong><br>
  <span class="chave">5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617</span></li></ul>
</body></html>
"""

BRASILIA_TIME = timezone(timedelta(hours=-3))


class FakeHttpClient:
    def __init__(self, page: str = PRINTED_LAYOUT_PAGE, status: int = 200) -> None:
        self.page = page
        self.status = status
        self.requested_urls: list[str] = []

    def get(self, url: str) -> HttpResponse:
        self.requested_urls.append(url)
        return HttpResponse(status=self.status, text=self.page, url=url)


def fetch(page: str, status: int = 200, qr_code: NfceQrCode = QR_CODE):
    http_client = FakeHttpClient(page, status)
    portal = StateSefazPortal("DF", STATE_PORTAL_ADDRESSES["DF"], http_client)
    return portal.fetch_invoice(qr_code), http_client


def test_query_goes_to_the_official_df_address_with_only_the_qr_code_parameter() -> None:
    qr_code = NfceQrCode.parse(
        f"https://attacker.example/steal?p={ACCESS_KEY}|2|1|1|AB12CD34"
    )

    _, http_client = fetch(PRINTED_LAYOUT_PAGE, qr_code=qr_code)

    assert http_client.requested_urls == [
        "https://ww1.receita.fazenda.df.gov.br/DecVisualizador/Nfce/qrcode"
        f"?p={ACCESS_KEY}%7C2%7C1%7C1%7CAB12CD34"
    ]


def test_printed_layout_page_is_read() -> None:
    invoice, _ = fetch(PRINTED_LAYOUT_PAGE)

    assert invoice.access_key == ACCESS_KEY
    assert invoice.state == "DF"
    assert invoice.number == "38622"
    assert invoice.series == "5"
    assert invoice.issued_at == datetime(2025, 9, 19, 14, 32, 7, tzinfo=BRASILIA_TIME)
    assert invoice.issuer.cnpj == "19257042000130"
    assert invoice.issuer.name == "POSTO MODELO LTDA"
    assert invoice.total == Decimal("200.00")
    assert invoice.items == (
        InvoiceItem(
            description="GASOLINA COMUM Bico 07",
            quantity=Decimal("39.0100"),
            unit="L",
            unit_price=Decimal("4.37"),
            total=Decimal("170.43"),
            code="01.0001.001",
        ),
        InvoiceItem(
            description="AGUA MINERAL 500ML",
            quantity=Decimal("10.0000"),
            unit="UN",
            unit_price=Decimal("2.957"),
            total=Decimal("29.57"),
            code="02.0003.009",
        ),
    )
    assert invoice.payments == (
        InvoicePayment(method="Cartão de Crédito", amount=Decimal("150.00")),
        InvoicePayment(method="Dinheiro", amount=Decimal("60.00")),
    )


def test_field_layout_page_is_read() -> None:
    invoice, _ = fetch(FIELD_LAYOUT_PAGE)

    assert invoice.access_key == ACCESS_KEY
    assert invoice.issuer.cnpj == "19257042000130"
    assert invoice.issuer.name == "POSTO MODELO LTDA"
    assert invoice.issued_at == datetime(2025, 9, 19, 14, 32, 7, tzinfo=BRASILIA_TIME)
    assert invoice.items == (
        InvoiceItem(
            description="GASOLINA COMUM",
            quantity=Decimal("39.01"),
            unit="L",
            unit_price=Decimal("4.37"),
            total=Decimal("170.43"),
            code="01.0001.001",
        ),
        InvoiceItem(
            description="AGUA MINERAL 500ML",
            quantity=Decimal("10"),
            unit="UN",
            unit_price=Decimal("3.957"),
            total=Decimal("39.57"),
            code="02.0003.009",
        ),
    )
    assert invoice.payments == (
        InvoicePayment(method="Cartão de Crédito", amount=Decimal("200.00")),
    )


def test_amount_to_pay_after_discount_is_the_invoice_total() -> None:
    invoice, _ = fetch(FIELD_LAYOUT_PAGE)

    assert invoice.total == Decimal("200.00")


def test_amounts_with_thousands_separator_are_read() -> None:
    page = PRINTED_LAYOUT_PAGE.replace(
        "Qtde.: 39.0100 UN: L Vl. Unit.: 4,37 170,43",
        "Qtde.: 267.8330 UN: L Vl. Unit.: 4,37 1.170,43",
    ).replace("Valor a pagar R$: 200,00", "Valor a pagar R$: 1.200,00")

    invoice, _ = fetch(page)

    assert invoice.items[0].total == Decimal("1170.43")
    assert invoice.total == Decimal("1200.00")


def test_page_without_access_key_has_unexpected_layout() -> None:
    page = PRINTED_LAYOUT_PAGE.replace(
        "5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617", ""
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_total_written_by_the_merchant_in_a_description_is_rejected() -> None:
    page = FIELD_LAYOUT_PAGE.replace("GASOLINA COMUM<", "GASOLINA VALOR A PAGAR R$ 0,01<")

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_issue_date_written_by_the_merchant_in_a_description_is_ignored() -> None:
    page = FIELD_LAYOUT_PAGE.replace("GASOLINA COMUM<", "GASOLINA EMISSÃO: 01/01/2020<")

    invoice, _ = fetch(page)

    assert invoice.issued_at == datetime(2025, 9, 19, 14, 32, 7, tzinfo=BRASILIA_TIME)


def test_item_written_by_the_merchant_in_a_description_is_rejected() -> None:
    fake_item = "X (Código: 9) Qtde.:1 UN: UN Vl. Unit.: 999,99 999,99 GASOLINA"

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(FIELD_LAYOUT_PAGE.replace("GASOLINA COMUM<", f"{fake_item}<"))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Valor total R$:</label><span>210,00", "Valor total R$:</label><span>209,00"),
        ("Qtd. total de itens:</label><span>2", "Qtd. total de itens:</label><span>3"),
    ],
)
def test_totals_that_do_not_add_up_have_unexpected_layout(old: str, new: str) -> None:
    with pytest.raises(UnexpectedPageLayoutError):
        fetch(FIELD_LAYOUT_PAGE.replace(old, new))


def test_amount_to_pay_with_extra_charges_is_accepted() -> None:
    page = FIELD_LAYOUT_PAGE.replace(
        "Valor a pagar R$:</label><span>200,00", "Valor a pagar R$:</label><span>215,00"
    )

    invoice, _ = fetch(page)

    assert invoice.total == Decimal("215.00")


def test_item_code_with_spaces_is_read() -> None:
    page = PRINTED_LAYOUT_PAGE.replace("(Cód: 02.0003.009)", "(Cód: 02 0003 009)")

    invoice, _ = fetch(page)

    assert invoice.items[1].code == "02 0003 009"
    assert invoice.items[1].total == Decimal("29.57")


FAKE_ITEM_AND_TOTALS = (
    "AGUA (Código: 1) Qtde.: 1 Vl. Unit.: 5000,00 5000,00 "
    "Valor total R$: 5170,43 Valor a pagar R$: 5170,43"
)


def test_fake_totals_after_an_item_with_spaced_code_are_rejected() -> None:
    page = PRINTED_LAYOUT_PAGE.replace(
        "AGUA MINERAL 500ML (Cód: 02.0003.009) Vl. Total",
        f"{FAKE_ITEM_AND_TOTALS} (Cód: 02 0003 009) Vl. Total",
    ).replace(
        "Qtde.: 10.0000 UN: UN Vl. Unit.: 2,957 29,57",
        "Qtde.: 1 UN: UN Vl. Unit.: 0,01 0,01",
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_fake_totals_after_an_item_with_unreadable_code_are_rejected() -> None:
    page = FIELD_LAYOUT_PAGE.replace(
        '<span class="txtTit">AGUA MINERAL 500ML</span>'
        '<span class="RCod">(Código: 02.0003.009)</span>',
        f'<span class="txtTit">{FAKE_ITEM_AND_TOTALS}</span>'
        f'<span class="RCod">(Código: {"9" * 61})</span>',
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_amount_to_pay_must_match_items_when_there_is_no_gross_total() -> None:
    page = PRINTED_LAYOUT_PAGE.replace("Valor a pagar R$: 200,00", "Valor a pagar R$: 20,00")

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_issue_date_must_belong_to_the_month_in_the_access_key() -> None:
    page = PRINTED_LAYOUT_PAGE.replace(
        "<div>Chave de acesso:</div>",
        "<div>Informações complementares: Emissão: 01/01/2020 10:00:00</div>"
        "<div>Chave de acesso:</div>",
    )

    invoice, _ = fetch(page)

    assert invoice.issued_at == datetime(2025, 9, 19, 14, 32, 7, tzinfo=BRASILIA_TIME)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("AGUA MINERAL 500ML<", "PECA INEXISTENTE<"),
        ("<body>", '<body><div style="display:none">NFC-e não encontrada</div>'),
        ("AGUA MINERAL 500ML<", "REFRI (COD 2L)<"),
    ],
)
def test_valid_page_with_misleading_words_is_read(old: str, new: str) -> None:
    invoice, _ = fetch(FIELD_LAYOUT_PAGE.replace(old, new))

    assert invoice.total == Decimal("200.00")
    assert len(invoice.items) == 2


def test_page_access_key_is_reported_when_it_differs() -> None:
    other_key = "5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6625"
    page = PRINTED_LAYOUT_PAGE.replace(
        "5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617", other_key
    )

    invoice, _ = fetch(page)

    assert invoice.access_key == "".join(other_key.split())


@pytest.mark.parametrize(
    "page",
    [
        "<p>NFC-e não encontrada na base de dados.</p>",
        "<p>A NFC-e informada não foi localizada.</p>",
        "<p>NFC-e nao recuperada. Chave de acesso inexistente.</p>",
    ],
)
def test_portal_message_for_missing_invoice(page: str) -> None:
    with pytest.raises(InvoiceNotFoundError):
        fetch(page)


def test_not_found_status_means_missing_invoice() -> None:
    with pytest.raises(InvoiceNotFoundError):
        fetch("", status=404)


def test_other_client_error_status_means_portal_unavailable() -> None:
    with pytest.raises(SefazUnavailableError):
        fetch("<p>Acesso negado</p>", status=403)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("CNPJ: 19.257.042/0001-30", ""),
        ("Valor a pagar R$: 200,00", ""),
        ("Qtde.: 39.0100 UN: L Vl. Unit.: 4,37 170,43", "Qtde.: 39.0100 UN: L"),
    ],
)
def test_page_missing_invoice_data_has_unexpected_layout(old: str, new: str) -> None:
    with pytest.raises(UnexpectedPageLayoutError):
        fetch(PRINTED_LAYOUT_PAGE.replace(old, new))


def test_page_without_items_has_unexpected_layout() -> None:
    page = "<p>CNPJ: 19.257.042/0001-30</p><p>Valor a pagar R$: 10,00</p>"

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)


def test_huge_malformed_page_is_rejected_quickly() -> None:
    page = "<p>" + "X (Cód: 1) Vl. Total " * 20000 + "</p>"

    started = time.monotonic()
    with pytest.raises(UnexpectedPageLayoutError):
        fetch(page)

    assert time.monotonic() - started < 5.0
