import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from uuid import UUID

from app.core.object_storage import InvalidReceiptUpload, ReceiptStorageError, S3ReceiptStorage
from app.domain.auth import AuthenticatedUser
from app.presentation.http.auth import ErrorResponse
from app.presentation.http.dependencies import get_current_user


router = APIRouter(prefix="/uploads/receipts", tags=["Upload de notas"])


class ReceiptUploadRequest(BaseModel):
    content_type: str = Field(examples=["image/jpeg"])
    size_bytes: int = Field(gt=0, examples=[2457600])
    idempotency_key: UUID | None = Field(
        default=None,
        description="Reutilize a chave da operação offline para receber a mesma object_key.",
    )
    model_config = ConfigDict(
        json_schema_extra={"example": {"content_type": "image/jpeg", "size_bytes": 2457600}}
    )


KEY_EXAMPLE = "bc715849-43e7-4ffd-9a02-f1d886be6567/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg"


class ReceiptUploadResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "upload_url": "https://storage.example.test/credly-receipts/" + KEY_EXAMPLE + "?X-Amz-Signature=...",
        "object_key": KEY_EXAMPLE,
        "expires_in": 300,
        "required_headers": {"Content-Type": "image/jpeg"},
    }]})

    upload_url: str
    object_key: str
    expires_in: int
    required_headers: dict[str, str]


class ReceiptReadResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "read_url": "https://storage.example.test/credly-receipts/" + KEY_EXAMPLE + "?X-Amz-Signature=...",
        "object_key": KEY_EXAMPLE,
        "expires_in": 300,
    }]})

    read_url: str
    object_key: str
    expires_in: int


class ReceiptReadRequest(BaseModel):
    # Keep the private key in the JSON body. Access logs record paths, so it
    # must never be a path or query parameter.
    model_config = ConfigDict(json_schema_extra={"examples": [{"object_key": KEY_EXAMPLE}]})

    object_key: str = Field(examples=[KEY_EXAMPLE])


def _error(description: str, detail: str) -> dict:
    return {
        "model": ErrorResponse,
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}},
    }


UNAUTHORIZED = _error("Token ausente, inválido ou expirado.", "Não autenticado")


async def storage(request: Request) -> S3ReceiptStorage:
    return request.app.state.receipt_storage


def tenant_id(user: AuthenticatedUser):
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Usuário sem tenant")
    return user.tenant_id


@router.post(
    "",
    response_model=ReceiptUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Gerar URL de envio da nota",
    description="Devolve uma URL pré-assinada (PUT, expira em 5 min) e a chave do objeto, "
    "sempre com o prefixo `{tenant_id}/`. Aceita JPEG, PNG e PDF até 10 MB.",
    responses={
        401: UNAUTHORIZED,
        403: _error("Apenas colaboradores do tenant enviam notas.", "Apenas colaboradores enviam notas"),
        422: _error("Tipo de arquivo ou tamanho inválido.", "Formato inválido. Envie JPEG, PNG ou PDF"),
    },
)
async def create_receipt_upload(
    body: ReceiptUploadRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    receipt_storage: Annotated[S3ReceiptStorage, Depends(storage)],
) -> ReceiptUploadResponse:
    if user.role != "colaborador":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas colaboradores enviam notas")
    try:
        result = receipt_storage.create_receipt_upload(
            tenant_id(user),
            content_type=body.content_type,
            size_bytes=body.size_bytes,
            object_id=body.idempotency_key,
        )
    except InvalidReceiptUpload as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    return ReceiptUploadResponse(
        upload_url=result.url,
        object_key=result.object_key,
        expires_in=result.expires_in,
        required_headers=result.headers,
    )


@router.post(
    "/read",
    response_model=ReceiptReadResponse,
    summary="Gerar URL de leitura da nota",
    description="A chave vai no corpo, nunca na URL. Chave de outro tenant, ou de objeto que não "
    "existe no armazenamento (nunca enviado ou já apagado com a despesa), devolve 404.",
    responses={
        401: UNAUTHORIZED,
        403: _error("Usuário sem tenant (Super Admin).", "Usuário sem tenant"),
        404: _error(
            "A chave não pertence ao tenant do token ou o objeto não existe.", "Nota não encontrada"
        ),
        503: _error("Armazenamento de notas indisponível.", "Armazenamento de notas indisponível"),
    },
)
async def create_receipt_read_url(
    body: ReceiptReadRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    receipt_storage: Annotated[S3ReceiptStorage, Depends(storage)],
) -> ReceiptReadResponse:
    try:
        result = receipt_storage.create_receipt_read_url(tenant_id(user), body.object_key)
    except InvalidReceiptUpload:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada") from None
    # Só entrega URL de objeto que existe (apagado com a despesa, ou nunca enviado).
    try:
        exists = await asyncio.to_thread(
            receipt_storage.receipt_exists, tenant_id(user), body.object_key
        )
    except ReceiptStorageError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Armazenamento de notas indisponível"
        ) from None
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada")
    return ReceiptReadResponse(
        read_url=result.url, object_key=result.object_key, expires_in=result.expires_in
    )
