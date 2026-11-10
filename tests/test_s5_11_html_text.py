from app.infrastructure.nfce.html_text import html_to_text


def test_block_elements_become_lines_and_inline_elements_stay_together() -> None:
    html = (
        "<div><span>GASOLINA</span> <span>(Código: 1)</span></div>"
        "<table><tr><td>Qtde.:</td><td>39.0100</td></tr></table>"
    )

    assert html_to_text(html, max_chars=1000) == "GASOLINA (Código: 1)\nQtde.:\n39.0100"


def test_scripts_and_styles_are_not_text() -> None:
    html = (
        "<html><head><style>.x { color: red }</style>"
        "<script>var total = '999,99';</script></head>"
        "<body><p>Valor a pagar R$: 10,00</p></body></html>"
    )

    assert html_to_text(html, max_chars=1000) == "Valor a pagar R$: 10,00"


def test_entities_are_decoded_and_spaces_collapsed() -> None:
    html = "<p>Cart&atilde;o   de\n Cr&eacute;dito &amp; D&eacute;bito</p>"

    assert html_to_text(html, max_chars=1000) == "Cartão de Crédito & Débito"


def test_line_breaks_split_text() -> None:
    assert html_to_text("CNPJ:<br>19.257.042/0001-30", max_chars=1000) == (
        "CNPJ:\n19.257.042/0001-30"
    )


def test_text_is_capped() -> None:
    assert html_to_text("<p>abcdefghij</p>", max_chars=4) == "abcd"
