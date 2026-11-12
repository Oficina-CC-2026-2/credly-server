import pytest

from app.domain.nfce import InvalidQrCodeError, NfceQrCode

ACCESS_KEY = "53250919257042000130650050000386229000386617"
ONLINE_PARAMETER = f"{ACCESS_KEY}|2|1|1|8AF8F9DF345BCE5BDB7F7253FF5994A4AD6E1077"


def test_online_qr_code_keeps_access_key_and_parameter() -> None:
    qr_code = NfceQrCode.parse(
        f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ONLINE_PARAMETER}"
    )

    assert qr_code.access_key.digits == ACCESS_KEY
    assert qr_code.access_key.state == "DF"
    assert qr_code.parameter == ONLINE_PARAMETER


def test_encoded_separators_are_decoded() -> None:
    qr_code = NfceQrCode.parse(
        "http://www.fazenda.df.gov.br/nfce/qrcode"
        f"?p={ACCESS_KEY}%7C2%7C1%7C1%7CABCDEF01"
    )

    assert qr_code.parameter == f"{ACCESS_KEY}|2|1|1|ABCDEF01"


def test_contingency_qr_code_is_accepted() -> None:
    parameter = f"{ACCESS_KEY}|2|1|14|50.00|35507435466737525a4f|1|8AF8F9DF"

    qr_code = NfceQrCode.parse(f"http://www.fazenda.df.gov.br/nfce/qrcode?p={parameter}")

    assert qr_code.parameter == parameter


def test_plus_sign_in_signature_is_not_turned_into_space() -> None:
    parameter = f"{ACCESS_KEY}|3|1|AB+CD/EF=="

    qr_code = NfceQrCode.parse(f"https://www.fazenda.df.gov.br/nfce/qrcode?p={parameter}")

    assert qr_code.parameter == parameter


def test_other_query_parameters_are_ignored() -> None:
    qr_code = NfceQrCode.parse(
        "http://www.fazenda.df.gov.br/nfce/qrcode"
        f"?utm=x&p={ONLINE_PARAMETER}&other=y"
    )

    assert qr_code.parameter == ONLINE_PARAMETER


def test_bare_parameter_without_url_is_accepted() -> None:
    assert NfceQrCode.parse(ONLINE_PARAMETER).parameter == ONLINE_PARAMETER


@pytest.mark.parametrize(
    "content",
    [
        "",
        "   ",
        "https://example.com/promotion",
        f"http://www.fazenda.df.gov.br/nfce/qrcode?q={ONLINE_PARAMETER}",
        f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ACCESS_KEY}",
        f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ACCESS_KEY}|2|<script>",
        f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ACCESS_KEY}%262%261",
        f"http://www.fazenda.df.gov.br/nfce/qrcode?p={ACCESS_KEY}|2|{'A' * 600}",
    ],
)
def test_content_without_usable_nfce_query_is_rejected(content: str) -> None:
    with pytest.raises(InvalidQrCodeError):
        NfceQrCode.parse(content)


def test_malformed_address_is_reported_as_invalid_qr_code() -> None:
    with pytest.raises(InvalidQrCodeError):
        NfceQrCode.parse(f"http://[::1/nfce/qrcode?p={ONLINE_PARAMETER}")


def test_invalid_access_key_inside_qr_code_is_reported_as_invalid_qr_code() -> None:
    wrong_check_digit = ACCESS_KEY[:-1] + "0"

    with pytest.raises(InvalidQrCodeError):
        NfceQrCode.parse(
            f"http://www.fazenda.df.gov.br/nfce/qrcode?p={wrong_check_digit}|2|1|1|AB"
        )
