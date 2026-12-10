"""Invoice pages from other states, built from public prints of real NFC-e."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.application.nfce import UnexpectedPageLayoutError
from app.domain.nfce import InvoiceItem, InvoicePayment, NfceQrCode
from app.infrastructure.nfce.safe_http_client import HttpResponse
from app.infrastructure.nfce.state_portals import create_state_portals

BRASILIA_TIME = timezone(timedelta(hours=-3))


class FakeHttpClient:
    def __init__(self, page: str) -> None:
        self.page = page
        self.requested_urls: list[str] = []

    def get(self, url: str) -> HttpResponse:
        self.requested_urls.append(url)
        return HttpResponse(status=200, text=self.page, url=url)


def fetch(access_key: str, page: str):
    qr_code = NfceQrCode.parse(f"{access_key}|2|1|1|AB12CD34")
    http_client = FakeHttpClient(page)
    portal = create_state_portals(http_client)[qr_code.access_key.state]
    return portal.fetch_invoice(qr_code), http_client


def standard_page(
    *,
    issuer: str,
    cnpj: str,
    items: list[tuple[str, str, str, str, str, str]],
    totals: list[tuple[str, str]],
    payments: list[tuple[str, str]],
    access_key: str,
    issued: str,
) -> str:
    """Page in the layout most SEFAZ portals share, one element per field."""
    rows = "".join(
        f'<tr><td><span class="txtTit">{description}</span>'
        f'<span class="RCod">(Código: {code} )</span><br>'
        f'<span class="Rqtd"><strong>Qtde.:</strong>{quantity}</span>'
        f'<span class="RUN"><strong>UN: </strong>{unit}</span>'
        f'<span class="RvlUnit"><strong>Vl. Unit.:</strong>&nbsp;&nbsp;{unit_price}</span></td>'
        f'<td class="txtTit noWrap">Vl. Total<br><span class="valor">{total}</span></td></tr>'
        for description, code, quantity, unit, unit_price, total in items
    )
    total_lines = "".join(
        f"<div><label>{label}</label><span>{value}</span></div>" for label, value in totals
    )
    payment_lines = "".join(
        f'<div><label class="tx">{method} </label><span>{value}</span></div>'
        for method, value in payments
    )
    grouped_key = " ".join(access_key[index : index + 4] for index in range(0, 44, 4))
    return f"""<html><body>
<div class="txtTopo">{issuer}</div><div>CNPJ: {cnpj}</div>
<table id="tabResult">{rows}</table>
<div id="totalNota">{total_lines}
<div><label>Forma de pagamento:</label><span>Valor pago R$:</span></div>
{payment_lines}<div><label>Troco</label><span>NaN</span></div></div>
<ul><li>Número: 1 Série: 1 Emissão: {issued} - Via Consumidor</li></ul>
<ul><li>Chave de acesso:<br><span class="chave">{grouped_key}</span></li></ul>
</body></html>"""


def test_mato_grosso_do_sul_page_is_read() -> None:
    access_key = "50251116045015000106650010009976391010492068"
    page = standard_page(
        issuer="RIBEIRO DE MENDONCA BASTON E CIA LTDA",
        cnpj="16.045.015/0001-06",
        items=[
            ("ARLA GRANEL", "2294", "13,311", "L", "4,99", "66,42"),
            ("DIESEL B S10 GRID Bico 09", "2221", "67,976", "L", "6,15", "418,05"),
        ],
        totals=[("Qtd. total de itens:", "2"), ("Valor a pagar R$:", "484,47")],
        payments=[("Cartão de Débito", "484,47")],
        access_key=access_key,
        issued="12/11/2025 08:15:00",
    )

    invoice, http_client = fetch(access_key, page)

    assert invoice.state == "MS"
    assert invoice.total == Decimal("484.47")
    assert invoice.issuer.cnpj == "16045015000106"
    assert [item.total for item in invoice.items] == [Decimal("66.42"), Decimal("418.05")]
    assert invoice.payments == (
        InvoicePayment(method="Cartão de Débito", amount=Decimal("484.47")),
    )
    assert http_client.requested_urls[0].startswith("http://www.dfe.ms.gov.br/nfce/qrcode?p=")


def test_parana_page_with_one_decimal_unit_price_and_slash_code_is_read() -> None:
    access_key = "41240510657770000165650010001642141411601004"
    page = standard_page(
        issuer="PANIFICADORA BBOCADO EIRELI",
        cnpj="10.657.770/0001-65",
        items=[("ALMOCO KG", "163/1", "0,38", "KG", "69,9", "26,56")],
        totals=[("Qtd. total de itens:", "1"), ("Valor a pagar R$:", "26,56")],
        payments=[("Pix", "26,56")],
        access_key=access_key,
        issued="10/05/2024 12:30:00",
    )

    invoice, http_client = fetch(access_key, page)

    assert invoice.items == (
        InvoiceItem(
            description="ALMOCO KG",
            quantity=Decimal("0.38"),
            unit="KG",
            unit_price=Decimal("69.9"),
            total=Decimal("26.56"),
            code="163/1",
        ),
    )
    assert invoice.issued_at == datetime(2024, 5, 10, 12, 30, tzinfo=BRASILIA_TIME)
    assert http_client.requested_urls[0].startswith("https://www.fazenda.pr.gov.br/nfce/qrcode?p=")


def test_santa_catarina_page_with_whole_unit_prices_is_read() -> None:
    access_key = "42240442366230000119650010000123451123456781"
    page = standard_page(
        issuer="Lavezzo Corporacoes Comerciais Ltda ME",
        cnpj="42.366.230/0001-19",
        items=[
            ("CAFE LEITE GD", "25500001", "1", "UN", "16", "16,00"),
            ("CLUB LIGHT CENTEIO", "25400005", "1", "UN", "30", "30,00"),
        ],
        totals=[("Qtd. total de itens:", "2"), ("Valor a pagar R$:", "46,00")],
        payments=[("Cartão de Crédito", "46,00")],
        access_key=access_key,
        issued="15/04/2024 19:02:11",
    )

    invoice, http_client = fetch(access_key, page)

    assert [item.unit_price for item in invoice.items] == [Decimal("16"), Decimal("30")]
    assert invoice.total == Decimal("46.00")
    assert http_client.requested_urls[0].startswith("https://sat.sef.sc.gov.br/nfce/consulta?p=")


def test_sao_paulo_page_with_long_code_and_precise_unit_price_is_read() -> None:
    access_key = "35260205825869000199650010000124381294281610"
    page = standard_page(
        issuer="AUTO POSTO VENTURINI LTDA",
        cnpj="05.825.869/0001-99",
        items=[
            ("ETANOL", "0992c3bd-f329-44d9-9168-ecb6d318c290", "22,372", "L",
             "4,4698730556", "100,00"),
        ],
        totals=[("Qtd. total de itens:", "1"), ("Valor a pagar R$:", "100,00")],
        payments=[("Dinheiro", "100,00")],
        access_key=access_key,
        issued="28/02/2026 20:10:00",
    )

    invoice, http_client = fetch(access_key, page)

    assert invoice.items[0].code == "0992c3bd-f329-44d9-9168-ecb6d318c290"
    assert invoice.items[0].unit_price == Decimal("4.4698730556")
    assert invoice.total == Decimal("100.00")
    assert http_client.requested_urls[0].startswith(
        "https://www.nfce.fazenda.sp.gov.br/qrcode?p="
    )


def test_discount_without_products_total_is_checked_against_items() -> None:
    access_key = "35260205825869000199650010000124381294281610"
    totals = [("Descontos R$:", "10,00"), ("Valor a pagar R$:", "140,00")]
    page = standard_page(
        issuer="AUTO POSTO VENTURINI LTDA",
        cnpj="05.825.869/0001-99",
        items=[
            ("ETANOL", "1", "20,00", "L", "5,00", "100,00"),
            ("OLEO", "2", "1", "UN", "50", "50,00"),
        ],
        totals=totals,
        payments=[("Dinheiro", "140,00")],
        access_key=access_key,
        issued="28/02/2026 20:10:00",
    )

    invoice, _ = fetch(access_key, page)

    assert invoice.total == Decimal("140.00")
    with pytest.raises(UnexpectedPageLayoutError):
        fetch(access_key, page.replace("140,00</span></div>\n<div><label>Forma", "120,00</span></div>\n<div><label>Forma"))


# Rio Grande do Sul also answers with the DANFE table layout.
RS_ACCESS_KEY = "43240617188823000195650010004274311205825277"
RS_DANFE_PAGE = """<html><body>
<div>SLG COM DE COMB MILENIUM LTDA</div>
<div>CNPJ: 17.188.823/0001-95 Inscrição Estadual: 1260087970</div>
<div>RUA SAO JOAO, 2670, MONSENHOR WOLSKI, SAO LUIZ GONZAGA, RS</div>
<div>DANFE NFC-e - Documento Auxiliar da Nota Fiscal Eletrônica para Consumidor Final</div>
<div>NFC-e não permite aproveitamento de crédito de ICMS</div>
<div>NFC-e nº: 427431 Série: 1 Data de Emissão: 22/06/2024 16:17:55</div>
<div>Consulte pela Chave de Acesso em https://www.sefaz.rs.gov.br/NFCE</div>
<div>CHAVE DE ACESSO</div>
<div>4324 0617 1888 2300 0195 6500 1000 4274 3112 0582 5277</div>
<div>Protocolo de Autorização: 243240297726491</div>
<div>CONSUMIDOR</div><div>CPF: 283.468.900-87 - CONSUMIDOR FINAL</div>
<table>
<tr><th>Código</th><th>Descrição</th><th>Qtde</th><th>Un</th><th>Vl Unit</th><th>Vl Total</th></tr>
<tr><td>GA</td><td>GA GASOLINA ADITIVADA DURAMAIS</td><td>33,389</td><td>LT</td><td>5,88</td><td>196,32</td></tr>
</table>
<div>Valor total R$ 196,32</div>
<div>Valor descontos R$ 0,32</div>
<div>FORMA PAGAMENTO VALOR PAGO R$</div>
<div>Dinheiro 196,00</div>
<div>Versão XSLT: 1.10</div>
</body></html>"""


def test_rio_grande_do_sul_danfe_table_page_is_read() -> None:
    invoice, http_client = fetch(RS_ACCESS_KEY, RS_DANFE_PAGE)

    assert invoice.access_key == RS_ACCESS_KEY
    assert invoice.issuer.cnpj == "17188823000195"
    assert invoice.issuer.name == "SLG COM DE COMB MILENIUM LTDA"
    assert invoice.issued_at == datetime(2024, 6, 22, 16, 17, 55, tzinfo=BRASILIA_TIME)
    assert invoice.items == (
        InvoiceItem(
            description="GA GASOLINA ADITIVADA DURAMAIS",
            quantity=Decimal("33.389"),
            unit="LT",
            unit_price=Decimal("5.88"),
            total=Decimal("196.32"),
            code="GA",
        ),
    )
    assert invoice.total == Decimal("196.00")
    assert invoice.payments == (InvoicePayment(method="Dinheiro", amount=Decimal("196.00")),)
    assert http_client.requested_urls[0].startswith(
        "https://www.sefaz.rs.gov.br/NFCE/NFCE-COM.aspx?p="
    )


def test_danfe_table_written_on_single_lines_is_read() -> None:
    page = RS_DANFE_PAGE.replace(
        "<tr><th>Código</th><th>Descrição</th><th>Qtde</th><th>Un</th><th>Vl Unit</th><th>Vl Total</th></tr>",
        "<p>Código Descrição Qtde Un Vl Unit Vl Total</p>",
    ).replace(
        "<tr><td>GA</td><td>GA GASOLINA ADITIVADA DURAMAIS</td><td>33,389</td><td>LT</td><td>5,88</td><td>196,32</td></tr>",
        "<p>GA GA GASOLINA ADITIVADA DURAMAIS 33,389 LT 5,88 196,32</p>",
    )

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert invoice.items[0].description == "GA GASOLINA ADITIVADA DURAMAIS"
    assert invoice.total == Decimal("196.00")


def test_danfe_table_with_several_items_is_read() -> None:
    page = RS_DANFE_PAGE.replace(
        "<td>5,88</td><td>196,32</td></tr>",
        "<td>5,28</td><td>176,32</td></tr>"
        "<tr><td>7891</td><td>AGUA MINERAL 500 ML</td><td>4</td><td>UN</td><td>5</td><td>20,00</td></tr>",
    )

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert [(item.code, item.description, item.total) for item in invoice.items] == [
        ("GA", "GA GASOLINA ADITIVADA DURAMAIS", Decimal("176.32")),
        ("7891", "AGUA MINERAL 500 ML", Decimal("20.00")),
    ]


def test_danfe_table_with_fake_row_and_total_in_a_description_is_rejected() -> None:
    page = RS_DANFE_PAGE.replace(
        "<td>GA GASOLINA ADITIVADA DURAMAIS</td>",
        "<td>FALSO 1 UN 10 10,00 Valor total R$ 10,00</td>",
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(RS_ACCESS_KEY, page)


SP_ACCESS_KEY = "35260205825869000199650010000124381294281610"


def sp_page(
    items: list[tuple[str, str, str, str, str, str]] | None = None,
    totals: list[tuple[str, str]] | None = None,
) -> str:
    return standard_page(
        issuer="AUTO POSTO VENTURINI LTDA",
        cnpj="05.825.869/0001-99",
        items=items or [("ETANOL", "1", "20,00", "L", "5,00", "100,00")],
        totals=totals or [("Qtd. total de itens:", "1"), ("Valor a pagar R$:", "100,00")],
        payments=[("Dinheiro", "100,00")],
        access_key=SP_ACCESS_KEY,
        issued="28/02/2026 20:10:00",
    )


def with_complementary_information(page: str, text: str) -> str:
    """Free text written by the merchant, printed after the payments."""
    return page.replace(
        "</body>", f"<div>Informações de interesse do contribuinte</div><div>{text}</div></body>"
    )


@pytest.mark.parametrize(
    "repeated_label",
    ["Valor a pagar R$: 1,00", "Descontos R$: 1,00", "Qtd. total de itens: 1"],
)
def test_total_label_repeated_in_a_description_is_rejected(repeated_label: str) -> None:
    totals = [
        ("Qtd. total de itens:", "1"),
        ("Descontos R$:", "0,00"),
        ("Valor a pagar R$:", "100,00"),
    ]
    page = sp_page(totals=totals).replace(
        '<span class="txtTit">ETANOL', f'<span class="txtTit">ETANOL {repeated_label}'
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(SP_ACCESS_KEY, page)


def test_totals_in_complementary_information_are_ignored_on_standard_pages() -> None:
    page = sp_page(totals=[("Valor total R$:", "100,00")])

    invoice, _ = fetch(
        SP_ACCESS_KEY,
        with_complementary_information(page, "Valor a pagar R$ 1,00 Descontos R$ 50,00"),
    )

    assert invoice.total == Decimal("100.00")


@pytest.mark.parametrize(
    "text",
    ["Valor a pagar R$ 99999,00", "Valor descontos R$ 100,00 Pix 5000,00"],
)
def test_totals_in_complementary_information_are_ignored_on_danfe_pages(text: str) -> None:
    invoice, _ = fetch(RS_ACCESS_KEY, with_complementary_information(RS_DANFE_PAGE, text))

    assert invoice.total == Decimal("196.00")
    assert invoice.payments == (InvoicePayment(method="Dinheiro", amount=Decimal("196.00")),)


def test_issue_date_in_complementary_information_is_ignored_on_danfe_pages() -> None:
    page = with_complementary_information(RS_DANFE_PAGE, "Emissão: 01/06/2024 00:00:01")

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert invoice.issued_at == datetime(2024, 6, 22, 16, 17, 55, tzinfo=BRASILIA_TIME)


def test_page_without_payment_section_is_rejected() -> None:
    page = RS_DANFE_PAGE.replace("FORMA PAGAMENTO VALOR PAGO R$", "")

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(RS_ACCESS_KEY, page)


def test_fake_row_in_a_danfe_description_cell_stays_in_the_description() -> None:
    page = RS_DANFE_PAGE.replace(
        "<td>GA GASOLINA ADITIVADA DURAMAIS</td>", "<td>BRINDE 1 UN 0 0,00 X GASOLINA</td>"
    )

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert [(item.code, item.description, item.total) for item in invoice.items] == [
        ("GA", "BRINDE 1 UN 0 0,00 X GASOLINA", Decimal("196.32")),
    ]


def test_fake_row_in_a_single_line_danfe_row_stays_in_the_description() -> None:
    page = RS_DANFE_PAGE.replace(
        "<tr><th>Código</th><th>Descrição</th><th>Qtde</th><th>Un</th><th>Vl Unit</th><th>Vl Total</th></tr>",
        "<p>Código Descrição Qtde Un Vl Unit Vl Total</p>",
    ).replace(
        "<tr><td>GA</td><td>GA GASOLINA ADITIVADA DURAMAIS</td><td>33,389</td><td>LT</td><td>5,88</td><td>196,32</td></tr>",
        "<p>GA BRINDE 1 UN 0 0,00 X GASOLINA 33,389 LT 5,88 196,32</p>",
    )

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert [(item.code, item.description) for item in invoice.items] == [
        ("GA", "BRINDE 1 UN 0 0,00 X GASOLINA"),
    ]


def test_danfe_product_code_with_spaces_is_read() -> None:
    page = RS_DANFE_PAGE.replace("<td>GA</td>", "<td>GA 01</td>")

    invoice, _ = fetch(RS_ACCESS_KEY, page)

    assert invoice.items[0].code == "GA 01"
    assert invoice.items[0].description == "GA GASOLINA ADITIVADA DURAMAIS"


@pytest.mark.parametrize(
    "items",
    [
        # zero-value item planted next to a real one
        [("BRINDE", "9", "1", "UN", "0", "0,00"), ("ETANOL", "1", "20,00", "L", "5,00", "100,00")],
        # quantity times unit price does not give the item total
        [("ETANOL", "1", "2", "L", "10", "100,00")],
        # dot used as decimal mark in a unit price
        [("ETANOL", "1", "20,00", "L", "5.00", "100,00")],
    ],
)
def test_items_that_are_not_consistent_are_rejected(
    items: list[tuple[str, str, str, str, str, str]],
) -> None:
    totals = [("Valor a pagar R$:", "100,00")]

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(SP_ACCESS_KEY, sp_page(items=items, totals=totals))


def test_danfe_unit_price_with_dot_decimal_mark_is_rejected() -> None:
    with pytest.raises(UnexpectedPageLayoutError):
        fetch(RS_ACCESS_KEY, RS_DANFE_PAGE.replace("<td>5,88</td>", "<td>5.88</td>"))


def test_units_with_digits_or_accents_are_read() -> None:
    page = sp_page(items=[("PISO", "1", "4", "M2", "25", "100,00")])
    danfe = RS_DANFE_PAGE.replace("<td>LT</td>", "<td>PÇ</td>")

    assert fetch(SP_ACCESS_KEY, page)[0].items[0].unit == "M2"
    assert fetch(RS_ACCESS_KEY, danfe)[0].items[0].unit == "PÇ"


def test_danfe_header_with_full_words_is_read() -> None:
    page = RS_DANFE_PAGE.replace("<th>Vl Unit</th><th>Vl Total</th>", "<th>Valor Unit</th><th>Valor Total</th>")

    assert fetch(RS_ACCESS_KEY, page)[0].total == Decimal("196.00")


@pytest.mark.parametrize(("count", "accepted"), [("1", True), ("2", False)])
def test_item_count_written_as_qtde_is_checked(count: str, accepted: bool) -> None:
    page = sp_page(totals=[("Qtde. total de itens:", count), ("Valor a pagar R$:", "100,00")])

    if accepted:
        assert fetch(SP_ACCESS_KEY, page)[0].total == Decimal("100.00")
    else:
        with pytest.raises(UnexpectedPageLayoutError):
            fetch(SP_ACCESS_KEY, page)


def test_absurd_item_count_is_rejected_without_crashing() -> None:
    page = sp_page(totals=[("Qtd. total de itens:", "9" * 5000), ("Valor a pagar R$:", "100,00")])

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(SP_ACCESS_KEY, page)


def test_danfe_table_that_does_not_add_up_is_rejected() -> None:
    page = RS_DANFE_PAGE.replace("Valor total R$ 196,32", "Valor total R$ 296,32")

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(RS_ACCESS_KEY, page)


def test_danfe_table_page_without_access_key_is_rejected() -> None:
    page = RS_DANFE_PAGE.replace(
        "4324 0617 1888 2300 0195 6500 1000 4274 3112 0582 5277", ""
    )

    with pytest.raises(UnexpectedPageLayoutError):
        fetch(RS_ACCESS_KEY, page)
