"""Armazenamento de notas falso para os testes que registram despesa com comprovante.

O registro da despesa lê o arquivo no armazenamento (``fetch_verified_receipt``, o mesmo caminho
verificado do envio de notas) para calcular o SHA-256 (antifraude). Sem ``contents``, o conteúdo de
cada chave é a própria chave: arquivos distintos por padrão. Este falso não confere magic bytes;
a conferência em si é testada em ``test_receipt_content_verification.py``.
"""
from hashlib import sha256
from uuid import UUID

from app.core.object_storage import ReceiptContent, detect_receipt_mime


def receipt_content(data: bytes) -> ReceiptContent:
    """O que ``S3ReceiptStorage.fetch_verified_receipt`` devolve para ``data`` (o worker de OCR lê por ele)."""
    return ReceiptContent(
        data=data,
        mime_type=detect_receipt_mime(data) or "image/jpeg",
        sha256=sha256(data).hexdigest(),
        size_bytes=len(data),
    )


class FakeReceiptStorage:
    def __init__(self, contents: dict[str, bytes] | None = None) -> None:
        self.contents = contents if contents is not None else {}
        self.reads: list[str] = []

    def fetch_verified_receipt(
        self, tenant_id: UUID, object_key: str, timeout: float = 10.0
    ) -> ReceiptContent:
        assert object_key.startswith(f"{tenant_id}/receipts/")
        self.reads.append(object_key)
        data = self.contents.get(object_key, object_key.encode())
        return ReceiptContent(
            data=data,
            mime_type="image/jpeg",
            sha256=sha256(data).hexdigest(),
            size_bytes=len(data),
        )

    def download_receipt(self, tenant_id: UUID, object_key: str, timeout: float = 10.0) -> bytes:
        return self.fetch_verified_receipt(tenant_id, object_key, timeout).data
