import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from app.domain.nfce.access_key import InvalidAccessKeyError, NfceAccessKey

MAX_PARAMETER_LENGTH = 512

# The `p` parameter only carries the access key, numbers, hexadecimal hashes
# and, in newer QR code versions, base64 signatures.
_PARAMETER = re.compile(r"[0-9A-Za-z.|+/=_-]+")


class InvalidQrCodeError(ValueError):
    """Raised when a QR code does not carry a usable NFC-e query."""


def _extract_parameter(content: str) -> str:
    """Return the value of `p`, decoded exactly once.

    The query is split by hand because `parse_qs` turns `+` into a space,
    which would corrupt base64 signatures.
    """
    try:
        query = urlsplit(content).query
    except ValueError:
        raise InvalidQrCodeError("QR code has a malformed address") from None
    for pair in query.split("&"):
        name, separator, value = pair.partition("=")
        if separator and name == "p":
            return unquote(value)

    # Some readers return only the value of `p`, without the URL.
    if "?" not in content and "|" in unquote(content):
        return unquote(content)

    raise InvalidQrCodeError("QR code has no NFC-e query parameter")


@dataclass(frozen=True, slots=True)
class NfceQrCode:
    """NFC-e query read from the QR code printed on the receipt.

    Only the validated `p` parameter is kept. The address in the QR code is
    discarded on purpose: its content comes from whoever sent the image, so
    the query must always go to the official address of the state.
    """

    access_key: NfceAccessKey
    parameter: str

    @classmethod
    def parse(cls, content: str) -> "NfceQrCode":
        content = content.strip()
        if not content:
            raise InvalidQrCodeError("QR code is empty")

        parameter = _extract_parameter(content)
        if len(parameter) > MAX_PARAMETER_LENGTH:
            raise InvalidQrCodeError("QR code query parameter is too long")
        if not _PARAMETER.fullmatch(parameter):
            raise InvalidQrCodeError("QR code query parameter has invalid characters")

        fields = parameter.split("|")
        if len(fields) < 2:
            raise InvalidQrCodeError("QR code query parameter is incomplete")

        try:
            access_key = NfceAccessKey.parse(fields[0])
        except InvalidAccessKeyError as error:
            raise InvalidQrCodeError(str(error)) from error

        return cls(access_key=access_key, parameter=parameter)
