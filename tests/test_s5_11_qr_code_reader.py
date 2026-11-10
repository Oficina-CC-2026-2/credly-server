import struct
import zlib

import cv2
import numpy as np
import pytest

from app.infrastructure.nfce.opencv_qr_code_reader import OpenCvQrCodeReader

NFCE_QR_CODE = (
    "http://www.fazenda.df.gov.br/nfce/qrcode"
    "?p=53250919257042000130650050000386229000386617|2|1|1|AB12CD34"
)
PROMOTION_QR_CODE = "https://example.com/promocao"


def qr_code_image(content: str, scale: int = 8) -> np.ndarray:
    encoded = cv2.QRCodeEncoder.create().encode(content)
    return cv2.resize(encoded, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)


def on_white_page(*codes: np.ndarray, margin: int = 80) -> np.ndarray:
    height = max(code.shape[0] for code in codes) + 2 * margin
    width = sum(code.shape[1] for code in codes) + margin * (len(codes) + 1)
    page = np.full((height, width), 255, dtype=np.uint8)
    left = margin
    for code in codes:
        page[margin : margin + code.shape[0], left : left + code.shape[1]] = code
        left += code.shape[1] + margin
    return page


def png(image: np.ndarray) -> bytes:
    encoded, buffer = cv2.imencode(".png", image)
    assert encoded
    return buffer.tobytes()


def test_qr_code_content_is_read() -> None:
    image = png(on_white_page(qr_code_image(NFCE_QR_CODE)))

    assert OpenCvQrCodeReader().read(image) == NFCE_QR_CODE


def test_rotated_receipt_photo_is_read() -> None:
    page = on_white_page(qr_code_image(NFCE_QR_CODE))
    image = png(cv2.rotate(page, cv2.ROTATE_90_CLOCKWISE))

    assert OpenCvQrCodeReader().read(image) == NFCE_QR_CODE


def test_large_photo_is_read() -> None:
    page = on_white_page(qr_code_image(NFCE_QR_CODE, scale=30), margin=1600)

    assert max(page.shape) > 4000
    assert OpenCvQrCodeReader().read(png(page)) == NFCE_QR_CODE


def test_very_large_photo_within_the_limit_is_read() -> None:
    page = on_white_page(qr_code_image(NFCE_QR_CODE, scale=40), margin=2700)

    assert max(page.shape) > 6000
    assert page.shape[0] * page.shape[1] < 50_000_000
    assert OpenCvQrCodeReader().read(png(page)) == NFCE_QR_CODE


def test_invoice_qr_code_is_preferred_over_other_qr_codes() -> None:
    image = png(
        on_white_page(qr_code_image(PROMOTION_QR_CODE), qr_code_image(NFCE_QR_CODE))
    )

    assert OpenCvQrCodeReader().read(image) == NFCE_QR_CODE


def test_other_qr_code_is_returned_when_there_is_no_invoice_qr_code() -> None:
    image = png(on_white_page(qr_code_image(PROMOTION_QR_CODE)))

    assert OpenCvQrCodeReader().read(image) == PROMOTION_QR_CODE


def test_receipt_without_qr_code_returns_none() -> None:
    page = np.full((400, 600), 255, dtype=np.uint8)
    cv2.putText(page, "VALOR 10,00", (40, 200), cv2.FONT_HERSHEY_SIMPLEX, 2, 0, 3)

    assert OpenCvQrCodeReader().read(png(page)) is None


def png_header_only(width: int, height: int) -> bytes:
    """Tiny PNG that claims huge dimensions: decoding it would exhaust memory."""
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    chunk = b"IHDR" + header
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(header))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk))
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def jpeg_header_only(width: int, height: int) -> bytes:
    """Tiny JPEG start with an EXIF segment and a frame that claims huge dimensions."""
    exif = b"\xff\xe1" + struct.pack(">H", 10) + b"Exif\x00\x00\x00\x00"
    frame = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + exif + frame + b"\xff\xd9"


@pytest.mark.parametrize(
    "image",
    [
        png_header_only(30000, 30000),
        jpeg_header_only(30000, 30000),
        png_header_only(0, 100),
    ],
)
def test_image_too_large_to_decode_is_never_decoded(
    image: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoded: list[bytes] = []
    real_imdecode = cv2.imdecode

    def recording_imdecode(buffer: np.ndarray, flags: int) -> np.ndarray | None:
        decoded.append(buffer.tobytes())
        return real_imdecode(buffer, flags)

    monkeypatch.setattr(cv2, "imdecode", recording_imdecode)

    assert OpenCvQrCodeReader().read(image) is None
    assert decoded == []


def test_file_larger_than_limit_is_not_read() -> None:
    page = png(on_white_page(qr_code_image(NFCE_QR_CODE)))
    padded = page + b"\x00" * (25 * 1024 * 1024)

    assert OpenCvQrCodeReader().read(padded) is None


def test_format_other_than_jpeg_or_png_is_not_decoded() -> None:
    encoded, bmp = cv2.imencode(".bmp", on_white_page(qr_code_image(NFCE_QR_CODE)))
    assert encoded

    assert OpenCvQrCodeReader().read(bmp.tobytes()) is None


def test_jpeg_receipt_photo_is_read() -> None:
    encoded, jpeg = cv2.imencode(".jpg", on_white_page(qr_code_image(NFCE_QR_CODE)))
    assert encoded

    assert OpenCvQrCodeReader().read(jpeg.tobytes()) == NFCE_QR_CODE


def test_bytes_that_are_not_an_image_return_none() -> None:
    assert OpenCvQrCodeReader().read(b"not an image") is None
    assert OpenCvQrCodeReader().read(b"") is None
