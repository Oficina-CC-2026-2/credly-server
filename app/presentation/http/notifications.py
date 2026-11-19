"""S5-12 · Notificações in-app do usuário autenticado.

O escopo (tenant_id e user_id) vem sempre do access token: cada usuário só
lê e marca as próprias notificações.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.application.notifications import ApprovalNotifier, EmailSender, NotificationStore
from app.domain.auth import AuthenticatedUser
from app.infrastructure.notifications import email_sender_for, notification_store_for
from app.infrastructure.settings import get_settings
from app.presentation.http.dependencies import get_current_user


def get_notification_store() -> NotificationStore:
    return notification_store_for(get_settings())


def get_email_sender() -> EmailSender:
    return email_sender_for(get_settings())


def get_approval_notifier(
    store: Annotated[NotificationStore, Depends(get_notification_store)],
    sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> ApprovalNotifier:
    return ApprovalNotifier(store, sender)


Store = Annotated[NotificationStore, Depends(get_notification_store)]


async def require_tenant_member(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUser:
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Notificações exigem um tenant")
    return user


Member = Annotated[AuthenticatedUser, Depends(require_tenant_member)]


class NotificationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "id": "6f1c1f0e-7c55-4c7e-9a43-2c1b5f0f7a11",
        "kind": "viagem_rejeitada",
        "title": "Viagem rejeitada",
        "body": "Sua viagem de Brasília (01/11/2026 a 03/11/2026) foi rejeitada por Gestor.\n"
        "Motivo: Falta comprovante\n\nResumo por categoria:\n"
        "- Alimentação: R$ 120,00 (3 despesas)\nTotal: R$ 120,00",
        "data": {"trip_id": "a1b2c3d4-0000-0000-0000-000000000000", "decision": "rejeitada"},
        "read": False,
        "created_at": "2026-11-17T18:30:00Z",
    }]})

    id: str
    kind: str
    title: str
    body: str
    data: dict[str, Any] = Field(default_factory=dict)
    read: bool
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int
    unread_count: int


class MarkAllReadResponse(BaseModel):
    updated: int


def _to_response(doc: dict[str, Any]) -> NotificationResponse:
    return NotificationResponse(
        id=doc["id"],
        kind=doc["kind"],
        title=doc["title"],
        body=doc["body"],
        data=doc.get("data") or {},
        read=doc.get("read_at") is not None,
        created_at=doc["created_at"],
    )


router = APIRouter(prefix="/notifications", tags=["Notificações"])

_UNAUTHORIZED = {401: {"description": "Token ausente, inválido ou expirado."}}


@router.get(
    "",
    response_model=NotificationListResponse,
    summary="Listar minhas notificações",
    description="Mais recentes primeiro. `unread_count` sempre conta todas as não lidas.",
    responses=_UNAUTHORIZED,
)
async def list_notifications(
    user: Member,
    store: Store,
    unread_only: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> NotificationListResponse:
    items, total, unread = await store.list_for_user(
        tenant_id=user.tenant_id,
        user_id=user.id,
        unread_only=unread_only,
        skip=(page - 1) * page_size,
        limit=page_size,
    )
    return NotificationListResponse(
        items=[_to_response(doc) for doc in items],
        page=page,
        page_size=page_size,
        total=total,
        unread_count=unread,
    )


@router.post(
    "/read-all",
    response_model=MarkAllReadResponse,
    summary="Marcar todas como lidas",
    responses=_UNAUTHORIZED,
)
async def mark_all_read(user: Member, store: Store) -> MarkAllReadResponse:
    updated = await store.mark_all_read(tenant_id=user.tenant_id, user_id=user.id)
    return MarkAllReadResponse(updated=updated)


@router.post(
    "/{notification_id}/read",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    summary="Marcar notificação como lida",
    responses={**_UNAUTHORIZED, 404: {"description": "Notificação inexistente ou de outro usuário."}},
)
async def mark_read(notification_id: UUID, user: Member, store: Store) -> None:
    found = await store.mark_read(
        tenant_id=user.tenant_id, user_id=user.id, notification_id=str(notification_id)
    )
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notificação não encontrada")
