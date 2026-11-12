import pytest

from app.domain.nfce import InvalidAccessKeyError, NfceAccessKey

# Access keys printed on real NFC-e issued in the Distrito Federal.
REAL_DF_ACCESS_KEYS = [
    "53230205901688000102650020002174981849639893",
    "53250919257042000130650050000386229000386617",
    "53230828868264000180650020001611571352321498",
    "53220443706645000157650020000166361610102299",
]


def with_check_digit(first_43_digits: str) -> str:
    """Build a key with a valid check digit (modulo 11, weights 2..9)."""
    weights = [2, 3, 4, 5, 6, 7, 8, 9] * 6
    total = sum(
        int(digit) * weight
        for digit, weight in zip(reversed(first_43_digits), weights)
    )
    remainder = total % 11
    check_digit = 0 if remainder in (0, 1) else 11 - remainder
    return f"{first_43_digits}{check_digit}"


@pytest.mark.parametrize("value", REAL_DF_ACCESS_KEYS)
def test_real_df_access_keys_are_valid(value: str) -> None:
    access_key = NfceAccessKey.parse(value)

    assert access_key.digits == value
    assert access_key.state == "DF"


def test_access_key_exposes_issuer_series_and_number() -> None:
    access_key = NfceAccessKey.parse("53250919257042000130650050000386229000386617")

    assert access_key.issuer_cnpj == "19257042000130"
    assert access_key.series == "5"
    assert access_key.number == "38622"


def test_access_key_exposes_issue_year_and_month() -> None:
    access_key = NfceAccessKey.parse("53220443706645000157650020000166361610102299")

    assert access_key.issue_year == 2022
    assert access_key.issue_month == 4


def test_access_key_with_impossible_issue_month_is_rejected() -> None:
    value = with_check_digit("5325131925704200013065005000038622900038661")

    with pytest.raises(InvalidAccessKeyError):
        NfceAccessKey.parse(value)


def test_access_key_accepts_digits_grouped_by_spaces() -> None:
    access_key = NfceAccessKey.parse(
        "5325 0919 2570 4200 0130 6500 5000 0386 2290 0038 6617"
    )

    assert access_key.digits == "53250919257042000130650050000386229000386617"


def test_access_key_with_wrong_check_digit_is_rejected() -> None:
    with pytest.raises(InvalidAccessKeyError):
        NfceAccessKey.parse("53250919257042000130650050000386229000386610")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "5325091925704200013065005000038622900038661",
        "532509192570420001306500500003862290003866171",
        "5325091925704200013065005000038622900038661A",
    ],
)
def test_access_key_without_44_digits_is_rejected(value: str) -> None:
    with pytest.raises(InvalidAccessKeyError):
        NfceAccessKey.parse(value)


def test_access_key_with_unknown_state_is_rejected() -> None:
    value = with_check_digit("9925091925704200013065005000038622900038661")

    with pytest.raises(InvalidAccessKeyError):
        NfceAccessKey.parse(value)


def test_access_key_of_another_invoice_model_is_rejected() -> None:
    value = with_check_digit("5325091925704200013055005000038622900038661")

    with pytest.raises(InvalidAccessKeyError):
        NfceAccessKey.parse(value)


def test_access_key_from_another_state_keeps_its_state() -> None:
    value = with_check_digit("3525091925704200013065005000038622900038661")

    assert NfceAccessKey.parse(value).state == "SP"
