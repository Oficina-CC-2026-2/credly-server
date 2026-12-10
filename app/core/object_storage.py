"""Small S3-compatible presigner used by MinIO in development."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import logging
import re
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
import urllib.error
import urllib.request
from uuid import UUID, uuid4


logger = logging.getLogger("credly.receipts")

ALLOWED_RECEIPT_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "application/pdf": "pdf",
}

CONTENT_MISMATCH_MESSAGE = "Conteúdo do arquivo não corresponde ao formato declarado"


class InvalidReceiptUpload(ValueError):
    pass


class ReceiptNotInStorage(InvalidReceiptUpload):
    """O objeto da nota não existe no armazenamento (nunca enviado ou já apagado)."""


def detect_receipt_mime(content: bytes) -> str | None:
    """Tipo real do arquivo pelos magic bytes, ou None se não for JPEG, PNG nem PDF.

    Olha só o início do conteúdo; a extensão da chave e o Content-Type declarado não
    entram: quem compara é o chamador.
    """
    detected: str | None = None
    try:
        import filetype

        kind = filetype.guess(content)
        if kind is not None:
            detected = kind.mime
    except ImportError:
        pass
    if detected is None:
        if content.startswith(b"\xff\xd8\xff"):
            detected = "image/jpeg"
        elif content.startswith(b"\x89PNG\r\n\x1a\n"):
            detected = "image/png"
        elif content.startswith(b"%PDF-"):
            detected = "application/pdf"
    return detected if detected in ALLOWED_RECEIPT_TYPES else None


@dataclass(frozen=True)
class ReceiptContent:
    """Arquivo lido do armazenamento e já conferido (magic bytes x extensão da chave)."""

    # Bytes da nota são dado pessoal: ficam fora do repr() para não vazar em logs de erro.
    data: bytes = field(repr=False)
    mime_type: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class PresignedRequest:
    # URLs and keys identify private receipt objects and may be personal data.
    # Keep them out of repr() so accidental exception/debug logging redacts them.
    url: str = field(repr=False)
    object_key: str = field(repr=False)
    expires_in: int
    headers: dict[str, str]


class ReceiptStorageError(RuntimeError):
    """Falha ao falar com o armazenamento (rede, 5xx, credenciais); nunca carrega URL ou chave."""


def _validated_endpoint(endpoint: str):
    parsed = urlsplit(endpoint.rstrip("/"))
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid object storage endpoint")
    return parsed


class S3ReceiptStorage:
    """Create SigV4 URLs without proxying private receipt bytes through the API.

    ``endpoint`` é o endereço que o navegador/app enxerga (vai nas URLs pré-assinadas).
    ``internal_endpoint`` é o endereço que o próprio servidor enxerga (ex.: ``minio:9000``
    dentro do compose) e é usado nas chamadas feitas pela API: conferir e apagar objetos.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str = "us-east-1",
        expires_in: int = 300,
        max_size_bytes: int = 10 * 1024 * 1024,
        internal_endpoint: str | None = None,
    ) -> None:
        parsed = _validated_endpoint(endpoint)
        internal = _validated_endpoint(internal_endpoint) if internal_endpoint else parsed
        if not access_key or not secret_key or not bucket:
            raise ValueError("Object storage credentials and bucket are required")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("Invalid object storage bucket")
        if not 1 <= expires_in <= 900:
            raise ValueError("Receipt URL expiration must be between 1 and 900 seconds")
        if max_size_bytes <= 0:
            raise ValueError("Receipt maximum size must be positive")
        self.endpoint = endpoint.rstrip("/")
        self.host = parsed.netloc
        self.internal_endpoint = (internal_endpoint or endpoint).rstrip("/")
        self.internal_host = internal.netloc
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.region = region
        self.expires_in = expires_in
        self.max_size_bytes = max_size_bytes

    def create_receipt_upload(
        self,
        tenant_id: UUID,
        *,
        content_type: str,
        size_bytes: int,
        object_id: UUID | None = None,
    ) -> PresignedRequest:
        normalized_type = content_type.strip().lower()
        extension = ALLOWED_RECEIPT_TYPES.get(normalized_type)
        if extension is None:
            raise InvalidReceiptUpload("Formato inválido. Envie JPEG, PNG ou PDF")
        if size_bytes <= 0 or size_bytes > self.max_size_bytes:
            raise InvalidReceiptUpload(
                f"O arquivo deve ter no máximo {self.max_size_bytes // (1024 * 1024)} MB"
            )
        key = f"{tenant_id}/receipts/{object_id or uuid4()}.{extension}"
        headers = {"content-length": str(size_bytes), "content-type": normalized_type}
        return PresignedRequest(
            url=self._presign("PUT", key, headers=headers),
            object_key=key,
            expires_in=self.expires_in,
            headers={"Content-Length": str(size_bytes), "Content-Type": normalized_type},
        )

    def create_receipt_read_url(self, tenant_id: UUID, object_key: str) -> PresignedRequest:
        expected_key = re.compile(
            rf"^{re.escape(str(tenant_id))}/receipts/"
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
            r"\.(?:jpg|png|pdf)$"
        )
        if expected_key.fullmatch(object_key) is None:
            raise InvalidReceiptUpload("Chave de nota inválida para este tenant")
        return PresignedRequest(
            url=self._presign("GET", object_key),
            object_key=object_key,
            expires_in=self.expires_in,
            headers={},
        )

    def _check_own_key(self, tenant_id: UUID, object_key: str) -> None:
        if not object_key.startswith(f"{tenant_id}/receipts/") or ".." in object_key:
            raise InvalidReceiptUpload("Chave de nota inválida para este tenant")

    def _internal_request(
        self,
        method: str,
        object_key: str,
        timeout: float,
        *,
        ok_statuses: tuple[int, ...],
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> int:
        """Chamada assinada do servidor ao armazenamento; devolve o status HTTP.

        Só 2xx e os ``ok_statuses`` (ex.: 404 numa conferência) voltam como status; o
        resto vira ReceiptStorageError sem URL nem chave na mensagem. Com ``body`` (PUT), o
        tamanho e o Content-Type entram na assinatura, como nas URLs de envio do app.
        """
        if body is None:
            url = self._presign(method, object_key, internal=True)
            request = urllib.request.Request(url, method=method)
        else:
            signed = {"content-length": str(len(body)), "content-type": content_type or ""}
            url = self._presign(method, object_key, headers=signed, internal=True)
            request = urllib.request.Request(
                url, data=body, method=method, headers={"Content-Type": content_type or ""}
            )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            if exc.code in ok_statuses:
                return exc.code
            raise ReceiptStorageError(f"Armazenamento respondeu {exc.code} a {method}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ReceiptStorageError(
                f"Armazenamento indisponível ({type(exc).__name__}) em {method}"
            ) from None

    def receipt_exists(self, tenant_id: UUID, object_key: str, timeout: float = 5.0) -> bool:
        """HEAD no objeto: True se existe, False se não; ReceiptStorageError se o storage falhar."""
        self._check_own_key(tenant_id, object_key)
        return self._internal_request("HEAD", object_key, timeout, ok_statuses=(404,)) != 404

    def delete_receipt(self, tenant_id: UUID, object_key: str, timeout: float = 10.0) -> None:
        """Apaga o objeto. Objeto já ausente conta como apagado (DELETE é idempotente)."""
        self._check_own_key(tenant_id, object_key)
        self._internal_request("DELETE", object_key, timeout, ok_statuses=(404,))

    def upload_receipt(
        self,
        tenant_id: UUID,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "image/jpeg",
        timeout: float = 15.0,
    ) -> None:
        """PUT do servidor ao armazenamento (usado pelo seed de demonstração).

        Mesmas regras do envio do app: só chave do próprio tenant, tipo permitido e tamanho
        dentro do limite. Aqui o servidor tem os bytes em mãos, então confere também o
        conteúdo (magic bytes) contra o tipo declarado e contra a extensão da chave antes de
        enviar; nada que não bata chega ao armazenamento. Sobrescreve o objeto se já existir
        (PUT é idempotente).
        """
        self._check_own_key(tenant_id, object_key)
        normalized_type = content_type.strip().lower()
        if normalized_type not in ALLOWED_RECEIPT_TYPES:
            raise InvalidReceiptUpload("Formato inválido. Envie JPEG, PNG ou PDF")
        if not data or len(data) > self.max_size_bytes:
            raise InvalidReceiptUpload(
                f"O arquivo deve ter no máximo {self.max_size_bytes // (1024 * 1024)} MB"
            )
        extension = object_key.rsplit(".", 1)[-1].lower()
        if (
            detect_receipt_mime(data) != normalized_type
            or ALLOWED_RECEIPT_TYPES[normalized_type] != extension
        ):
            raise InvalidReceiptUpload(CONTENT_MISMATCH_MESSAGE)
        self._internal_request(
            "PUT", object_key, timeout, ok_statuses=(), body=data, content_type=normalized_type
        )

    def _internal_read(self, object_key: str, timeout: float) -> bytes:
        """GET assinado do servidor ao armazenamento; lê no máximo ``max_size_bytes + 1`` bytes.

        O byte a mais deixa o chamador distinguir "dentro do limite" de "passou do limite"
        sem baixar um objeto gigante inteiro. 404 vira ReceiptNotInStorage; qualquer outra
        falha vira ReceiptStorageError, sem URL nem chave na mensagem.
        """
        url = self._presign("GET", object_key, internal=True)
        request = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(self.max_size_bytes + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ReceiptNotInStorage("Nota não encontrada no armazenamento") from None
            raise ReceiptStorageError(f"Armazenamento respondeu {exc.code} a GET") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ReceiptStorageError(
                f"Armazenamento indisponível ({type(exc).__name__}) em GET"
            ) from None

    def fetch_verified_receipt(
        self, tenant_id: UUID, object_key: str, timeout: float = 10.0
    ) -> ReceiptContent:
        """Lê o arquivo, confere o conteúdo e calcula o SHA-256 no servidor.

        A URL pré-assinada de envio só garante o Content-Type e o tamanho que o cliente
        declarou; o conteúdo vem do cliente. Aqui os bytes lidos são conferidos (magic
        bytes x extensão da chave, que nasce do tipo declarado) e são esses mesmos bytes
        que o chamador usa, sem janela entre conferir e usar. Se não bater, ou se passar
        do tamanho máximo, o objeto é apagado do armazenamento e levanta
        InvalidReceiptUpload (se o apagamento falhar, ReceiptStorageError: o arquivo
        recusado não pode ficar passando por tratado).
        """
        self._check_own_key(tenant_id, object_key)
        expected_extension = object_key.rsplit(".", 1)[-1].lower()
        if expected_extension not in ALLOWED_RECEIPT_TYPES.values():
            raise InvalidReceiptUpload("Chave de nota inválida para este tenant")
        data = self._internal_read(object_key, timeout)
        detected = detect_receipt_mime(data)
        if (
            len(data) > self.max_size_bytes
            or detected is None
            or ALLOWED_RECEIPT_TYPES[detected] != expected_extension
        ):
            logger.warning("Nota recusada: conteúdo não bate com o formato declarado; objeto removido")
            self.delete_receipt(tenant_id, object_key)
            if len(data) > self.max_size_bytes:
                raise InvalidReceiptUpload(
                    f"O arquivo deve ter no máximo {self.max_size_bytes // (1024 * 1024)} MB"
                )
            raise InvalidReceiptUpload(CONTENT_MISMATCH_MESSAGE)
        return ReceiptContent(
            data=data,
            mime_type=detected,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )

    def inspect_receipt(
        self, tenant_id: UUID, object_key: str, timeout: float = 30.0
    ) -> ReceiptContent:
        """Mesma conferência de ``fetch_verified_receipt``, mas SEM apagar nada do armazenamento.

        Serve à manutenção (preencher o SHA-256 de notas antigas): ela lê o que já está guardado
        e nunca decide o destino do arquivo. Chave de outro tenant ou de formato desconhecido,
        conteúdo que não bate com a extensão e arquivo acima do limite levantam
        ``InvalidReceiptUpload`` e o objeto fica onde está; objeto ausente levanta
        ``ReceiptNotInStorage``; falha do armazenamento, ``ReceiptStorageError``.
        """
        self._check_own_key(tenant_id, object_key)
        expected_extension = object_key.rsplit(".", 1)[-1].lower()
        if expected_extension not in ALLOWED_RECEIPT_TYPES.values():
            raise InvalidReceiptUpload("Chave de nota inválida para este tenant")
        data = self._internal_read(object_key, timeout)
        if len(data) > self.max_size_bytes:
            raise InvalidReceiptUpload(
                f"O arquivo deve ter no máximo {self.max_size_bytes // (1024 * 1024)} MB"
            )
        detected = detect_receipt_mime(data)
        if detected is None or ALLOWED_RECEIPT_TYPES[detected] != expected_extension:
            raise InvalidReceiptUpload(CONTENT_MISMATCH_MESSAGE)
        return ReceiptContent(
            data=data,
            mime_type=detected,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )

    def download_receipt(self, tenant_id: UUID, object_key: str, timeout: float = 10.0) -> bytes:
        """Bytes da nota para o OCR. Passa por ``fetch_verified_receipt``: nada que não seja
        JPEG, PNG ou PDF de verdade chega ao OCR (nem fica no armazenamento)."""
        return self.fetch_verified_receipt(tenant_id, object_key, timeout=timeout).data

    def verify_receipt_content(
        self, tenant_id: UUID, object_key: str, *, client: Any | None = None
    ) -> str:
        """Confere o tipo REAL do arquivo pelos 2 primeiros KB (magic bytes), sem apagar nada.

        Verificação barata e sem efeito colateral; devolve o MIME detectado ou levanta
        InvalidReceiptUpload. O caminho que recusa e remove o objeto é
        ``fetch_verified_receipt`` (usado pelo OCR e por ``POST /uploads/receipts/confirm``).
        A chamada parte do servidor, então usa o endereço interno do armazenamento.
        """
        import httpx

        self.create_receipt_read_url(tenant_id, object_key)  # valida tenant e formato da chave
        expected_extension = object_key.rsplit(".", 1)[-1].lower()

        http = client or httpx.Client(timeout=10)
        try:
            response = http.get(
                self._presign("GET", object_key, internal=True), headers={"Range": "bytes=0-2047"}
            )
        finally:
            if client is None:
                http.close()

        if response.status_code not in (200, 206):
            raise ReceiptNotInStorage("Nota não encontrada no armazenamento")

        detected_mime = detect_receipt_mime(response.content)
        if detected_mime is None or ALLOWED_RECEIPT_TYPES[detected_mime] != expected_extension:
            raise InvalidReceiptUpload(CONTENT_MISMATCH_MESSAGE)
        return detected_mime

    def _presign(
        self,
        method: str,
        object_key: str,
        *,
        headers: dict[str, str] | None = None,
        now: datetime | None = None,
        internal: bool = False,
    ) -> str:
        endpoint, host = (
            (self.internal_endpoint, self.internal_host) if internal else (self.endpoint, self.host)
        )
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        date_stamp = instant.strftime("%Y%m%d")
        amz_date = instant.strftime("%Y%m%dT%H%M%SZ")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        signed = {"host": host, **(headers or {})}
        signed_headers = ";".join(sorted(signed))
        canonical_headers = "".join(
            f"{name}:{' '.join(value.strip().split())}\n"
            for name, value in sorted(signed.items())
        )
        query = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(self.expires_in),
            "X-Amz-SignedHeaders": signed_headers,
        }
        canonical_query = urlencode(sorted(query.items()), quote_via=quote, safe="~")
        canonical_uri = f"/{quote(self.bucket, safe='-_.~')}/{quote(object_key, safe='/-_.~')}"
        canonical_request = "\n".join(
            [method, canonical_uri, canonical_query, canonical_headers, signed_headers, "UNSIGNED-PAYLOAD"]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        signature = hmac.new(
            self._signing_key(date_stamp), string_to_sign.encode(), hashlib.sha256
        ).hexdigest()
        return f"{endpoint}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"

    def _signing_key(self, date_stamp: str) -> bytes:
        date_key = hmac.new(f"AWS4{self.secret_key}".encode(), date_stamp.encode(), hashlib.sha256).digest()
        region_key = hmac.new(date_key, self.region.encode(), hashlib.sha256).digest()
        service_key = hmac.new(region_key, b"s3", hashlib.sha256).digest()
        return hmac.new(service_key, b"aws4_request", hashlib.sha256).digest()
