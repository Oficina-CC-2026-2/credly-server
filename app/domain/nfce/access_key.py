import re
from dataclasses import dataclass

NFCE_MODEL = "65"

# IBGE state codes: the first two digits of an access key.
STATE_CODES: dict[str, str] = {
    "11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA",
    "16": "AP", "17": "TO", "21": "MA", "22": "PI", "23": "CE",
    "24": "RN", "25": "PB", "26": "PE", "27": "AL", "28": "SE",
    "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP",
    "41": "PR", "42": "SC", "43": "RS", "50": "MS", "51": "MT",
    "52": "GO", "53": "DF",
}

_FORTY_FOUR_DIGITS = re.compile(r"\d{44}")


class InvalidAccessKeyError(ValueError):
    """Raised when an access key is malformed or fails its check digit."""


def _check_digit(first_43_digits: str) -> str:
    """Modulo 11 check digit, weights cycling from 2 to 9 right to left."""
    total = 0
    weight = 2
    for digit in reversed(first_43_digits):
        total += int(digit) * weight
        weight = 2 if weight == 9 else weight + 1
    remainder = total % 11
    return "0" if remainder < 2 else str(11 - remainder)


@dataclass(frozen=True, slots=True)
class NfceAccessKey:
    """Validated 44-digit access key of an NFC-e.

    Layout: state(2) year and month(4) issuer CNPJ(14) model(2) series(3)
    number(9) emission type(1) random code(8) check digit(1).
    """

    digits: str
    state: str
    issue_year: int
    issue_month: int
    issuer_cnpj: str
    series: str
    number: str

    @classmethod
    def parse(cls, value: str) -> "NfceAccessKey":
        digits = "".join(value.split())
        if not _FORTY_FOUR_DIGITS.fullmatch(digits):
            raise InvalidAccessKeyError("access key must have exactly 44 digits")

        state = STATE_CODES.get(digits[0:2])
        if state is None:
            raise InvalidAccessKeyError("access key has an unknown state code")

        issue_month = int(digits[4:6])
        if not 1 <= issue_month <= 12:
            raise InvalidAccessKeyError("access key has an invalid issue month")

        if digits[20:22] != NFCE_MODEL:
            raise InvalidAccessKeyError("access key does not belong to an NFC-e")

        if _check_digit(digits[:43]) != digits[43]:
            raise InvalidAccessKeyError("access key check digit is invalid")

        return cls(
            digits=digits,
            state=state,
            issue_year=2000 + int(digits[2:4]),
            issue_month=issue_month,
            issuer_cnpj=digits[6:20],
            series=str(int(digits[22:25])),
            number=str(int(digits[25:34])),
        )
