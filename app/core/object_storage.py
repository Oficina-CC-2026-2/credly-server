"""Small S3-compatible presigner used by MinIO in development."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4


ALLOWED_RECEIPT_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "application/pdf": "pdf",
}


class InvalidReceiptUpload(ValueError):
    pass


class ReceiptStorageError(RuntimeError):
    """Object storage could not complete an operation (never carries the URL)."""


@dataclass(frozen=True)
class PresignedRequest:
    # URLs and keys identify private receipt objects and may be personal data.
    # Keep them out of repr() so accidental exception/debug logging redacts them.
    url: str = field(repr=False)
    object_key: str = field(repr=False)
    expires_in: int
    headers: dict[str, str]


class S3ReceiptStorage:
    """Create SigV4 URLs without proxying private receipt bytes through the API."""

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
        timeout: float = 5.0,
    ) -> None:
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
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.region = region
        self.expires_in = expires_in
        self.max_size_bytes = max_size_bytes
        self.timeout = timeout

    def create_receipt_upload(
        self, tenant_id: UUID, *, content_type: str, size_bytes: int
    ) -> PresignedRequest:
        normalized_type = content_type.strip().lower()
        extension = ALLOWED_RECEIPT_TYPES.get(normalized_type)
        if extension is None:
            raise InvalidReceiptUpload("Formato inválido. Envie JPEG, PNG ou PDF")
        if size_bytes <= 0 or size_bytes > self.max_size_bytes:
            raise InvalidReceiptUpload(
                f"O arquivo deve ter no máximo {self.max_size_bytes // (1024 * 1024)} MB"
            )
        key = f"{tenant_id}/receipts/{uuid4()}.{extension}"
        headers = {"content-length": str(size_bytes), "content-type": normalized_type}
        return PresignedRequest(
            url=self._presign("PUT", key, headers=headers),
            object_key=key,
            expires_in=self.expires_in,
            headers={"Content-Length": str(size_bytes), "Content-Type": normalized_type},
        )

    def create_receipt_read_url(self, tenant_id: UUID, object_key: str) -> PresignedRequest:
        self._ensure_tenant_key(tenant_id, object_key)
        return PresignedRequest(
            url=self._presign("GET", object_key),
            object_key=object_key,
            expires_in=self.expires_in,
            headers={},
        )

    def delete_receipt(self, tenant_id: UUID, object_key: str) -> None:
        """Delete a receipt object (S4-05). A missing object counts as deleted."""
        self._ensure_tenant_key(tenant_id, object_key)
        status = self._send(Request(self._presign("DELETE", object_key), method="DELETE"))
        if status == 404 or 200 <= status < 300:
            return
        raise ReceiptStorageError(f"Falha ao remover a nota (HTTP {status})")

    def _send(self, request: Request) -> int:
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return response.status
        except HTTPError as exc:
            return exc.code
        except (URLError, OSError):
            # The exception text may echo the presigned URL; never chain it.
            raise ReceiptStorageError("Armazenamento de notas indisponível") from None

    @staticmethod
    def _ensure_tenant_key(tenant_id: UUID, object_key: str) -> None:
        expected_key = re.compile(
            rf"^{re.escape(str(tenant_id))}/receipts/"
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
            r"\.(?:jpg|png|pdf)$"
        )
        if expected_key.fullmatch(object_key) is None:
            raise InvalidReceiptUpload("Chave de nota inválida para este tenant")

    def _presign(
        self,
        method: str,
        object_key: str,
        *,
        headers: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> str:
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        date_stamp = instant.strftime("%Y%m%d")
        amz_date = instant.strftime("%Y%m%dT%H%M%SZ")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        signed = {"host": self.host, **(headers or {})}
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
        return f"{self.endpoint}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"

    def _signing_key(self, date_stamp: str) -> bytes:
        date_key = hmac.new(f"AWS4{self.secret_key}".encode(), date_stamp.encode(), hashlib.sha256).digest()
        region_key = hmac.new(date_key, self.region.encode(), hashlib.sha256).digest()
        service_key = hmac.new(region_key, b"s3", hashlib.sha256).digest()
        return hmac.new(service_key, b"aws4_request", hashlib.sha256).digest()
