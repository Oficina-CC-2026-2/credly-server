from urllib.parse import urlsplit

import pytest

from app.application.nfce import InvoiceNotFoundError
from app.domain.nfce import NfceQrCode
from app.infrastructure.nfce.safe_http_client import HttpResponse
from app.infrastructure.nfce.state_portals import (
    HTTP_ONLY_STATES,
    STATE_PORTAL_ADDRESSES,
    create_state_portals,
)

BRAZILIAN_STATES = {
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT", "PA",
    "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
}
STATE_CODES = {
    "RO": "11", "AC": "12", "AM": "13", "RR": "14", "PA": "15", "AP": "16", "TO": "17",
    "MA": "21", "PI": "22", "CE": "23", "RN": "24", "PB": "25", "PE": "26", "AL": "27",
    "SE": "28", "BA": "29", "MG": "31", "ES": "32", "RJ": "33", "SP": "35", "PR": "41",
    "SC": "42", "RS": "43", "MS": "50", "MT": "51", "GO": "52", "DF": "53",
}


def with_check_digit(first_43_digits: str) -> str:
    weights = [2, 3, 4, 5, 6, 7, 8, 9] * 6
    total = sum(int(d) * w for d, w in zip(reversed(first_43_digits), weights))
    remainder = total % 11
    return f"{first_43_digits}{0 if remainder in (0, 1) else 11 - remainder}"


class RecordingHttpClient:
    def __init__(self) -> None:
        self.requested_urls: list[str] = []

    def get(self, url: str) -> HttpResponse:
        self.requested_urls.append(url)
        return HttpResponse(status=404, text="", url=url)


def test_every_brazilian_state_has_a_portal() -> None:
    assert set(create_state_portals()) == BRAZILIAN_STATES


@pytest.mark.parametrize("state", sorted(BRAZILIAN_STATES))
def test_state_hosts_belong_to_that_state_government(state: str) -> None:
    address = STATE_PORTAL_ADDRESSES[state]
    state_domain = f".{state.lower()}.gov.br"

    assert address.allowed_hosts
    for host in address.allowed_hosts:
        assert f".{host}".endswith(state_domain)
    query_host = urlsplit(address.query_url).hostname or ""
    assert any(
        query_host == host or query_host.endswith(f".{host}")
        for host in address.allowed_hosts
    )
    assert urlsplit(address.query_url).scheme in ("http", "https")


@pytest.mark.parametrize("state", sorted(BRAZILIAN_STATES))
def test_receipt_is_queried_at_its_own_state_portal_with_only_the_qr_code_parameter(
    state: str,
) -> None:
    access_key = with_check_digit(
        f"{STATE_CODES[state]}2405" "10657770000165" "65" "001" "000164214" "1" "41160100"
    )
    qr_code = NfceQrCode.parse(f"https://attacker.example/qrcode?p={access_key}|2|1|1|AB12")
    http_client = RecordingHttpClient()

    with pytest.raises(InvoiceNotFoundError):
        create_state_portals(http_client)[state].fetch_invoice(qr_code)

    requested = urlsplit(http_client.requested_urls[0])
    assert requested.hostname != "attacker.example"
    assert requested.hostname.endswith(f".{state.lower()}.gov.br")
    assert requested.query == f"p={access_key}%7C2%7C1%7C1%7CAB12"


@pytest.mark.parametrize(
    ("state", "expected_start"),
    [
        ("DF", "https://ww1.receita.fazenda.df.gov.br/DecVisualizador/Nfce/qrcode?p="),
        ("SP", "https://www.nfce.fazenda.sp.gov.br/qrcode?p="),
        ("RS", "https://www.sefaz.rs.gov.br/NFCE/NFCE-COM.aspx?p="),
        ("PR", "https://www.fazenda.pr.gov.br/nfce/qrcode?p="),
        ("BA", "http://nfe.sefaz.ba.gov.br/servicos/nfce/qrcode.aspx?p="),
        ("MS", "http://www.dfe.ms.gov.br/nfce/qrcode?p="),
        ("RJ", "https://consultadfe.fazenda.rj.gov.br/consultaNFCe/QRCode?p="),
    ],
)
def test_official_qr_code_addresses_seen_on_real_receipts(
    state: str, expected_start: str
) -> None:
    access_key = with_check_digit(
        f"{STATE_CODES[state]}2405" "10657770000165" "65" "001" "000164214" "1" "41160100"
    )
    http_client = RecordingHttpClient()

    with pytest.raises(InvoiceNotFoundError):
        create_state_portals(http_client)[state].fetch_invoice(
            NfceQrCode.parse(f"{access_key}|2|1|1|AB12")
        )

    assert http_client.requested_urls[0].startswith(expected_start)


def test_only_the_documented_states_are_still_queried_over_plain_http() -> None:
    """17 portais usavam http://; os que respondem com certificado válido passaram para https.

    Os que ficaram (certificado inválido ou redirecionamento de volta para http) estão em
    HTTP_ONLY_STATES, com o motivo no módulo: sair dessa lista exige verificar o portal de novo.
    """
    over_http = {
        state for state, address in STATE_PORTAL_ADDRESSES.items()
        if urlsplit(address.query_url).scheme == "http"
    }

    assert over_http == HTTP_ONLY_STATES
    assert HTTP_ONLY_STATES <= BRAZILIAN_STATES
    assert {"AL", "ES", "MT", "PB", "PE", "PI", "PR", "RO"}.isdisjoint(over_http)
