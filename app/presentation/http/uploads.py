from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from uuid import UUID

from app.core.object_storage import InvalidReceiptUpload, S3ReceiptStorage
from app.domain.auth import AuthenticatedUser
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


class ReceiptUploadResponse(BaseModel):
    upload_url: str
    object_key: str
    expires_in: int
    required_headers: dict[str, str]


class ReceiptReadResponse(BaseModel):
    read_url: str
    object_key: str
    expires_in: int


class ReceiptReadRequest(BaseModel):
    # Keep the private key in the JSON body. Access logs record paths, so it
    # must never be a path or query parameter.
    object_key: str = Field(examples=["tenant-uuid/receipts/receipt-uuid.jpg"])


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
    responses={401: {"description": "Token ausente ou inválido"}, 403: {"description": "Apenas colaborador do tenant"}, 422: {"description": "Tipo ou tamanho inválido"}},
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
    responses={401: {"description": "Token ausente ou inválido"}, 403: {"description": "Tenant inválido"}, 404: {"description": "Chave não pertence ao tenant"}},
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
    return ReceiptReadResponse(
        read_url=result.url, object_key=result.object_key, expires_in=result.expires_in
    )
