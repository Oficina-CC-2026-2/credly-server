"""Exportação dos dados pessoais do titular (LGPD, art. 18, II e V).

O próprio usuário baixa os dados dele; o admin do tenant baixa os de um usuário do
tenant, a pedido do titular. As duas formas ficam na auditoria de privacidade.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.data_export import DataExportService, ExportSourceUnavailable, SubjectNotFound
from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.privacy_audit import get_privacy_audit_collection
from app.domain.auth import AuthenticatedUser
from app.infrastructure.data_export import SqlAlchemyDataExportSource
from app.infrastructure.notifications import notification_store_for
from app.infrastructure.subject_documents import subject_documents_for
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_session

router = APIRouter(prefix="/privacy", tags=["Privacidade (LGPD)"])


async def require_tenant_member(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AsyncGenerator[AuthenticatedUser, None]:
    if user.tenant_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "A exportação exige um usuário de empresa")
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)


async def require_tenant_admin(
    user: Annotated[AuthenticatedUser, Depends(require_tenant_member)],
) -> AuthenticatedUser:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Apenas admin do tenant pode exportar dados de outro usuário")
    return user


Member = Annotated[AuthenticatedUser, Depends(require_tenant_member)]
Admin = Annotated[AuthenticatedUser, Depends(require_tenant_admin)]
Session = Annotated[AsyncSession, Depends(get_user_session)]


def get_export_service(request: Request, session: Session) -> DataExportService:
    settings = request.app.state.settings
    return DataExportService(
        source=SqlAlchemyDataExportSource(session),
        notifications=notification_store_for(settings),
        privacy_audit=get_privacy_audit_collection(settings),
        documents=subject_documents_for(settings),
    )


Service = Annotated[DataExportService, Depends(get_export_service)]

_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "Token ausente, inválido ou expirado."},
    403: {"description": "Identidade sem empresa, ou (na rota do admin) usuário que não é admin."},
}


async def _download(
    service: DataExportService, *, tenant_id: UUID, user_id: UUID, actor_id: UUID, reason: str | None,
) -> JSONResponse:
    try:
        document = await service.export(
            tenant_id=tenant_id, user_id=user_id, actor_id=actor_id, reason=reason,
        )
    except SubjectNotFound as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    except ExportSourceUnavailable:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Não foi possível ler todos os dados do titular agora; tente de novo em instantes",
        ) from None
    return JSONResponse(
        document,
        headers={
            "Content-Disposition": f'attachment; filename="credly-dados-{user_id}.json"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/me/export",
    summary="Baixar os meus dados pessoais (LGPD)",
    description=(
        "Devolve em JSON, para download, tudo o que o Credly guarda sobre o usuário "
        "autenticado: perfil (inclui CPF, telefone e chave PIX), convites, viagens, despesas "
        "com as referências dos comprovantes (chave, SHA-256, chave de acesso da NFC-e) e o texto "
        "lido pelo OCR de cada um, notificações, as decisões que tomou como aprovador e a trilha "
        "de auditoria sobre ele (aprovação, privacidade e políticas que alterou). A chave "
        "`nao_incluido` lista o que fica de fora e por quê. Cada "
        "exportação é registrada na auditoria de privacidade (sem o conteúdo); se o registro "
        "falhar, nada é devolvido."
    ),
    responses=_RESPONSES,
)
async def export_my_data(user: Member, service: Service) -> JSONResponse:
    return await _download(
        service, tenant_id=user.tenant_id, user_id=user.id, actor_id=user.id, reason=None,
    )


@router.get(
    "/users/{user_id}/export",
    summary="Baixar os dados pessoais de um usuário do tenant, a pedido dele (LGPD)",
    description=(
        "Só admin do tenant. Mesmo documento da exportação do próprio titular, de um usuário "
        "da empresa do admin (inclusive desativado ou já anonimizado). `motivo` fica na "
        "auditoria de privacidade, junto com quem pediu."
    ),
    responses={**_RESPONSES, 404: {"description": "Usuário não existe neste tenant."}},
)
async def export_user_data(
    user_id: UUID,
    admin: Admin,
    service: Service,
    motivo: Annotated[str | None, Query(max_length=500, description="Ex.: protocolo do pedido do titular")] = None,
) -> JSONResponse:
    reason = motivo.strip() if motivo and motivo.strip() else None
    return await _download(
        service, tenant_id=admin.tenant_id, user_id=user_id, actor_id=admin.id, reason=reason,
    )
