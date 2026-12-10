import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from uuid import UUID

from app.core.middleware.tenant_context import tenant_context
from app.core.object_storage import (
    InvalidReceiptUpload,
    ReceiptNotInStorage,
    ReceiptStorageError,
    S3ReceiptStorage,
)
from app.db.postgres.models import Expense, Receipt, Trip
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.presentation.http.auth import ErrorResponse
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.receipt_ownership import (
    new_receipt_object_id,
    object_key_belongs_to,
    receipt_owner_secret,
)


router = APIRouter(prefix="/uploads/receipts", tags=["Upload de notas"])


class ReceiptUploadRequest(BaseModel):
    content_type: str = Field(examples=["image/jpeg"])
    size_bytes: int = Field(gt=0, examples=[2457600])
    idempotency_key: UUID | None = Field(
        default=None,
        description="Reutilize a chave da operação offline para receber a mesma object_key. "
        "A chave vale por colaborador: outro colaborador com a mesma chave recebe outra "
        "object_key, nunca a sua.",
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


class ReceiptConfirmRequest(BaseModel):
    # Mesma regra da leitura: a chave vai no corpo, nunca no caminho nem na query.
    model_config = ConfigDict(json_schema_extra={"examples": [{"object_key": KEY_EXAMPLE}]})

    object_key: str = Field(examples=[KEY_EXAMPLE])


class ReceiptConfirmResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "object_key": KEY_EXAMPLE,
        "content_type": "image/jpeg",
        "size_bytes": 2457600,
    }]})

    object_key: str
    content_type: str = Field(description="Tipo real do arquivo, detectado pelo conteúdo.")
    size_bytes: int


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


async def tenant_user(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
):
    """Usuário autenticado com o tenant no contexto da requisição (o RLS do banco lê dele)."""
    token = tenant_context.set(str(user.tenant_id) if user.tenant_id else None)
    try:
        yield user
    finally:
        tenant_context.reset(token)


async def session(request: Request):
    # Mesma sessão com RLS das rotas de viagens (engine de app.db.session, SET ROLE api_user);
    # os testes injetam outro factory em `app.state.tenant_sessions`.
    session_maker = getattr(request.app.state, "tenant_sessions", None) or async_session_factory
    async with session_maker() as s:
        yield s


# Papéis que leem a nota de qualquer colaborador do tenant. O colaborador só lê as próprias.
TENANT_WIDE_RECEIPT_READERS = frozenset({"admin", "financeiro"})


async def receipt_owner_id(db: AsyncSession, tenant: UUID, object_key: str) -> UUID | None:
    """Dono (user_id da viagem) do comprovante com essa chave; None se nenhum comprovante a usa."""
    return await db.scalar(
        select(Trip.user_id)
        .select_from(Receipt)
        .join(Expense, and_(Expense.tenant_id == Receipt.tenant_id, Expense.id == Receipt.expense_id))
        .join(Trip, and_(Trip.tenant_id == Expense.tenant_id, Trip.id == Expense.trip_id))
        .where(Receipt.tenant_id == tenant, Receipt.object_key == object_key)
    )


def may_read_receipt(user: AuthenticatedUser, owner_id: UUID | None) -> bool:
    if owner_id is None:
        return False
    if user.role in TENANT_WIDE_RECEIPT_READERS:
        return True
    return user.role == "colaborador" and owner_id == user.id


@router.post(
    "",
    response_model=ReceiptUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Gerar URL de envio da nota",
    description="Devolve uma URL pré-assinada (PUT, expira em 5 min) e a chave do objeto, "
    "sempre com o prefixo `{tenant_id}/`. Aceita JPEG, PNG e PDF até 10 MB. A URL só trava o "
    "tipo e o tamanho declarados: depois do `PUT`, chame `POST /uploads/receipts/confirm` para "
    "o servidor conferir o conteúdo. A chave do objeto pertence ao colaborador que a pediu: o "
    "servidor a assina com o `user_id` do token, então repetir a mesma `idempotency_key` devolve "
    "a mesma `object_key` só para o mesmo colaborador, e ninguém vincula a uma despesa a chave "
    "emitida para outro. Use sempre a `object_key` devolvida; não a monte no app.",
    responses={
        401: UNAUTHORIZED,
        403: _error("Apenas colaboradores do tenant enviam notas.", "Apenas colaboradores enviam notas"),
        422: _error("Tipo de arquivo ou tamanho inválido.", "Formato inválido. Envie JPEG, PNG ou PDF"),
    },
)
async def create_receipt_upload(
    body: ReceiptUploadRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    receipt_storage: Annotated[S3ReceiptStorage, Depends(storage)],
) -> ReceiptUploadResponse:
    if user.role != "colaborador":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas colaboradores enviam notas")
    tenant = tenant_id(user)
    try:
        result = receipt_storage.create_receipt_upload(
            tenant,
            content_type=body.content_type,
            size_bytes=body.size_bytes,
            # O objeto nasce com o dono (user_id do token) assinado dentro do UUID: a mesma
            # idempotency_key de outro colaborador resulta em outra chave (receipt_ownership.py).
            object_id=new_receipt_object_id(
                receipt_owner_secret(request), tenant, user.id, body.idempotency_key
            ),
        )
    except InvalidReceiptUpload as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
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
    description="A chave vai no corpo, nunca na URL. O colaborador só lê as notas das próprias "
    "viagens; admin e financeiro do tenant leem as do tenant. Chave de outro tenant, de nota de "
    "outro colaborador, sem nota vinculada ou de objeto que não existe no armazenamento "
    "(nunca enviado ou já apagado com a despesa) devolve 404, sem distinguir o motivo.",
    responses={
        401: UNAUTHORIZED,
        403: _error("Usuário sem tenant (Super Admin).", "Usuário sem tenant"),
        404: _error(
            "A chave não pertence ao tenant do token, a nota é de outro colaborador, não há nota "
            "vinculada à chave ou o objeto não existe.",
            "Nota não encontrada",
        ),
        503: _error("Armazenamento de notas indisponível.", "Armazenamento de notas indisponível"),
    },
)
async def create_receipt_read_url(
    body: ReceiptReadRequest,
    user: Annotated[AuthenticatedUser, Depends(tenant_user)],
    receipt_storage: Annotated[S3ReceiptStorage, Depends(storage)],
    db: Annotated[AsyncSession, Depends(session)],
) -> ReceiptReadResponse:
    tenant = tenant_id(user)
    try:
        result = receipt_storage.create_receipt_read_url(tenant, body.object_key)
    except InvalidReceiptUpload:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada") from None
    # Dono primeiro: quem não pode ver a nota recebe o mesmo 404 de quem pede nota inexistente,
    # sem consultar o armazenamento.
    if not may_read_receipt(user, await receipt_owner_id(db, tenant, body.object_key)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada")
    # Só entrega URL de objeto que existe (apagado com a despesa, ou nunca enviado).
    try:
        exists = await asyncio.to_thread(receipt_storage.receipt_exists, tenant, body.object_key)
    except ReceiptStorageError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Armazenamento de notas indisponível"
        ) from None
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada")
    return ReceiptReadResponse(
        read_url=result.url, object_key=result.object_key, expires_in=result.expires_in
    )


@router.post(
    "/confirm",
    response_model=ReceiptConfirmResponse,
    summary="Confirmar o envio da nota",
    description="Chame depois do `PUT` na URL pré-assinada e antes de registrar a despesa. A URL "
    "pré-assinada só garante o tipo e o tamanho declarados; aqui o servidor lê o arquivo e "
    "confere o conteúdo (JPEG, PNG ou PDF de verdade, pelos magic bytes) contra o tipo "
    "declarado no envio. Se não bater, o objeto é apagado do armazenamento e a resposta é 422. "
    "Se já houver comprovante com essa chave, só o dono confirma; o servidor grava o SHA-256 "
    "do arquivo nele. Sem comprovante, só confirma quem recebeu a chave em `POST /uploads/receipts` "
    "(a de outro colaborador, ou uma chave antiga, devolve 404 sem tocar no armazenamento). "
    "Só colaboradores.",
    responses={
        401: UNAUTHORIZED,
        403: _error("Apenas colaboradores do tenant enviam notas.", "Apenas colaboradores enviam notas"),
        404: _error(
            "A chave não pertence ao tenant do token, é de outro colaborador (com ou sem "
            "comprovante), é anterior à assinatura por colaborador ou o objeto não existe no "
            "armazenamento.",
            "Nota não encontrada",
        ),
        422: _error(
            "O conteúdo não bate com o tipo declarado (o objeto foi apagado) ou passa do limite.",
            "Conteúdo do arquivo não corresponde ao formato declarado",
        ),
        503: _error("Armazenamento de notas indisponível.", "Armazenamento de notas indisponível"),
    },
)
async def confirm_receipt_upload(
    body: ReceiptConfirmRequest,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(tenant_user)],
    receipt_storage: Annotated[S3ReceiptStorage, Depends(storage)],
    db: Annotated[AsyncSession, Depends(session)],
) -> ReceiptConfirmResponse:
    if user.role != "colaborador":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas colaboradores enviam notas")
    tenant = tenant_id(user)
    try:
        receipt_storage.create_receipt_read_url(tenant, body.object_key)  # formato e tenant da chave
    except InvalidReceiptUpload:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada") from None
    owner_id = await receipt_owner_id(db, tenant, body.object_key)
    if owner_id is not None and owner_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada")
    # Objeto ainda sem comprovante: só quem recebeu a chave confirma (e portanto só ele
    # pode fazer o servidor apagar um arquivo inválido dela). Mesma resposta de objeto ausente.
    if owner_id is None and not object_key_belongs_to(
        receipt_owner_secret(request), tenant, user.id, body.object_key
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada")
    try:
        content = await asyncio.to_thread(
            receipt_storage.fetch_verified_receipt, tenant, body.object_key
        )
    except ReceiptNotInStorage:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nota não encontrada") from None
    except InvalidReceiptUpload as exc:
        # O objeto já foi apagado do armazenamento por fetch_verified_receipt.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except ReceiptStorageError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Armazenamento de notas indisponível"
        ) from None
    if owner_id is not None:
        await db.execute(
            update(Receipt)
            .where(Receipt.tenant_id == tenant, Receipt.object_key == body.object_key)
            .values(content_sha256=content.sha256)
        )
        await db.commit()
    return ReceiptConfirmResponse(
        object_key=body.object_key, content_type=content.mime_type, size_bytes=content.size_bytes
    )
