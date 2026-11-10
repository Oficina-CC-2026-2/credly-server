import logging
from collections.abc import Iterator

import cv2
import numpy as np

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
MAX_IMAGE_SIDE = 4000
SMALL_IMAGE_SIDE = 1600

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8"
_JPEG_FRAME_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})

# Words found in the address of NFC-e QR codes. They let the reader prefer the
# invoice QR code when the receipt also prints another one.
_NFCE_MARKERS = ("nfce", "fazenda", "sefaz")


class OpenCvQrCodeReader:
    """Read QR codes from receipt photos with OpenCV.

    A few preprocessing variants are tried, because photos of crumpled or
    tilted receipts often fail on the first attempt. Only JPEG and PNG photos
    are decoded, and only after their header shows a reasonable size: a small
    file can claim billions of pixels and exhaust memory once decoded.
    """

    def read(self, image: bytes) -> str | None:
        if not image or len(image) > MAX_IMAGE_BYTES:
            return None

        size = _image_size(image)
        if size is None:
            logger.info("Receipt image is not a readable JPEG or PNG")
            return None
        width, height = size
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
            logger.info("Receipt image is too large to decode: %sx%s", width, height)
            return None

        try:
            pixels = cv2.imdecode(
                np.frombuffer(image, dtype=np.uint8), _decode_flag(max(width, height))
            )
        except cv2.error:
            pixels = None
        if pixels is None:
            logger.info("Receipt image could not be decoded")
            return None

        first_content: str | None = None
        for variant in _variants(pixels):
            for content in _decode(variant):
                if _looks_like_nfce(content):
                    return content
                first_content = first_content or content
        return first_content


def _decode_flag(largest_side: int) -> int:
    """Decode large photos at a reduced scale, since they are shrunk anyway.

    The reduction stops while the image keeps at least three quarters of the
    working size, so small QR codes stay readable. It saves most memory on
    JPEG, which is decoded directly at the smaller scale.
    """
    for factor, flag in ((8, cv2.IMREAD_REDUCED_COLOR_8), (4, cv2.IMREAD_REDUCED_COLOR_4), (2, cv2.IMREAD_REDUCED_COLOR_2)):
        if largest_side / factor >= MAX_IMAGE_SIDE * 0.75:
            return flag
    return cv2.IMREAD_COLOR


def _image_size(image: bytes) -> tuple[int, int] | None:
    """Width and height read from the PNG or JPEG header, without decoding."""
    if image.startswith(_PNG_SIGNATURE) and image[12:16] == b"IHDR" and len(image) >= 24:
        return int.from_bytes(image[16:20], "big"), int.from_bytes(image[20:24], "big")
    if image.startswith(_JPEG_SIGNATURE):
        return _jpeg_size(image)
    return None


def _jpeg_size(image: bytes) -> tuple[int, int] | None:
    position = 2
    while position + 4 <= len(image):
        if image[position] != 0xFF:
            return None
        marker = image[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        if marker in _JPEG_STANDALONE_MARKERS:
            position += 2
            continue
        if marker in (0xD9, 0xDA):
            return None
        length = int.from_bytes(image[position + 2 : position + 4], "big")
        if length < 2:
            return None
        if marker in _JPEG_FRAME_MARKERS:
            if position + 9 > len(image):
                return None
            height = int.from_bytes(image[position + 5 : position + 7], "big")
            width = int.from_bytes(image[position + 7 : position + 9], "big")
            return width, height
        position += 2 + length
    return None


def _variants(pixels: np.ndarray) -> Iterator[np.ndarray]:
    largest_side = max(pixels.shape[:2])
    if largest_side > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / largest_side
        pixels = cv2.resize(pixels, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        largest_side = MAX_IMAGE_SIDE

    gray = cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY)
    yield gray

    if largest_side < SMALL_IMAGE_SIDE:
        scale = SMALL_IMAGE_SIDE / largest_side
        yield cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    yield binary


def _decode(pixels: np.ndarray) -> list[str]:
    detector = cv2.QRCodeDetector()
    try:
        found, contents, _, _ = detector.detectAndDecodeMulti(pixels)
        if found and any(contents):
            return [content for content in contents if content]
        content, _, _ = detector.detectAndDecode(pixels)
    except cv2.error:
        return []
    return [content] if content else []


def _looks_like_nfce(content: str) -> bool:
    lowered = content.lower()
    return any(marker in lowered for marker in _NFCE_MARKERS)
