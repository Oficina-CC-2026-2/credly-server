"""Leitura de comprovantes em PDF (DANFE de hotel, recibo de aplicativo).

O upload aceita PDF, então o worker precisa ler PDF: primeiro o texto embutido (PDF gerado por
sistema tem o texto pronto e exato); se não houver, as páginas viram imagem e passam no OCR.

Limites contra arquivo malicioso ou gigante: tamanho máximo do arquivo, só as primeiras
páginas e resolução de rasterização limitada. O pdfium (pypdfium2) faz a leitura; nunca
registrar o conteúdo do PDF em log.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import io
from typing import Any

import pypdfium2 as pdfium

from app.domain.ocr_text import ocr_text_quality, reading_rank

PDF_MAGIC = b"%PDF-"
RASTER_DPI = 200
# Uma página de 14400 pt (limite do formato) a 200 dpi seria uma imagem de ~40000 px.
MAX_RASTER_SIDE_PX = 3000


class UnreadablePdfError(Exception):
    """PDF que não dá para ler, e tentar de novo não muda isso (corrompido, protegido, grande demais)."""


def is_pdf(data: bytes | bytearray) -> bool:
    return PDF_MAGIC in bytes(data[:1024])


class PdfReceipt:
    """PDF aberto e validado, com acesso ao texto embutido e às páginas rasterizadas."""

    def __init__(self, data: bytes, *, max_pages: int, max_bytes: int) -> None:
        if not data:
            raise UnreadablePdfError("PDF vazio")
        if len(data) > max_bytes:
            raise UnreadablePdfError(f"PDF acima do limite de {max_bytes} bytes")
        try:
            self._document: Any = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            # A mensagem do pdfium não traz conteúdo da nota, só o motivo (ex.: senha, formato).
            raise UnreadablePdfError("PDF corrompido ou protegido por senha") from exc
        try:
            total_pages = len(self._document)
        except pdfium.PdfiumError as exc:
            self._document.close()
            raise UnreadablePdfError("PDF sem páginas legíveis") from exc
        if total_pages < 1:
            self._document.close()
            raise UnreadablePdfError("PDF sem páginas")
        self.total_pages = total_pages
        self.pages_to_read = min(total_pages, max_pages)

    def close(self) -> None:
        self._document.close()

    def embedded_text(self) -> str:
        """Texto embutido das páginas lidas, uma página após a outra."""
        parts: list[str] = []
        for index in range(self.pages_to_read):
            page = self._document[index]
            try:
                text_page = page.get_textpage()
                try:
                    parts.append(text_page.get_text_bounded().replace("\r\n", "\n").replace("\r", "\n"))
                finally:
                    text_page.close()
            except pdfium.PdfiumError as exc:
                raise UnreadablePdfError("Falha ao ler o texto do PDF") from exc
            finally:
                page.close()
        return "\n\n".join(part.strip() for part in parts if part.strip())

    def page_png(self, index: int) -> bytes:
        """A página (0-based) rasterizada em PNG, a ~200 dpi e no máximo ``MAX_RASTER_SIDE_PX`` de lado."""
        page = self._document[index]
        try:
            width, height = page.get_size()
            scale = min(RASTER_DPI / 72, MAX_RASTER_SIDE_PX / max(width, height, 1.0))
            image = page.render(scale=scale).to_pil().convert("RGB")
        except pdfium.PdfiumError as exc:
            raise UnreadablePdfError("Falha ao rasterizar a página do PDF") from exc
        finally:
            page.close()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def page_images(self) -> Iterator[bytes]:
        for index in range(self.pages_to_read):
            yield self.page_png(index)


def open_pdf(data: bytes, *, max_pages: int, max_bytes: int) -> PdfReceipt:
    return PdfReceipt(data, max_pages=max_pages, max_bytes=max_bytes)


def read_pdf_text(pdf: PdfReceipt, ocr_image: Callable[[bytes], Any]) -> str:
    """Texto do PDF: o embutido quando já traz o total; senão o das páginas lidas pelo OCR.

    Se o OCR não achar nada melhor que o texto embutido, vale o embutido.
    """
    embedded = pdf.embedded_text()
    if ocr_text_quality(embedded) >= 2:
        return embedded

    scanned_pages = [str(ocr_image(png) or "").strip() for png in pdf.page_images()]
    scanned = "\n\n".join(page for page in scanned_pages if page)
    if not embedded.strip():
        return scanned
    if not scanned.strip():
        return embedded
    return scanned if reading_rank(scanned) > reading_rank(embedded) else embedded
