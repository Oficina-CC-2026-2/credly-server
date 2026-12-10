"""Exportação dos dados pessoais do titular (LGPD, art. 18, II e V).

Monta um único documento JSON com tudo o que o Credly guarda sobre a pessoa:
perfil, convites, viagens, despesas, comprovantes (referências do arquivo e o
texto lido pelo OCR, não o arquivo), notificações, as decisões que ela tomou como
aprovadora e as trilhas de auditoria sobre ela. Cada
exportação vai para a auditoria de privacidade, que registra quem pediu, o motivo
e quantos itens saíram, nunca o conteúdo.

Esta camada não conhece FastAPI nem SQLAlchemy: lê pelas portas ``DataExportSource``
e ``NotificationStore`` e grava pela porta ``PrivacyAudit``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol, Sequence
from uuid import UUID

from app.application.notifications import NotificationStore

EXPORT_FORMAT = "credly-exportacao-titular"
EXPORT_VERSION = 1
AUDIT_ACTION = "exportacao_titular"
NOTIFICATIONS_PAGE = 100
NOTIFICATIONS_CAP = 10_000
# Teto de registros de auditoria por origem (aprovação, privacidade, políticas).
AUDIT_CAP = 5_000

NOT_INCLUDED = [
    "Arquivos das notas fiscais (imagem ou PDF): só as referências (chave de armazenamento, SHA-256 e "
    "chave de acesso da NFC-e); os arquivos saem por URL pré-assinada (POST /uploads/receipts/read).",
    "Logs da aplicação e trilhas de auditoria que não dizem respeito ao titular: ficam sob "
    "responsabilidade do encarregado (DPO) e seguem o prazo de retenção do mapa de dados.",
    "Sinais internos de risco e antifraude calculados sobre as despesas: não são dados informados pelo "
    "titular e o colaborador não os recebe na API; o encarregado (DPO) decide o que informar.",
    "Hash da senha e controles internos de sessão: não são dados do titular para portabilidade.",
]


class DataExportSource(Protocol):
    async def load(self, tenant_id: UUID, user_id: UUID) -> dict[str, Any] | None:
        """Dados do titular (perfil, convites, viagens, decisões) ou None se não houver no tenant."""
        ...


class SubjectDocuments(Protocol):
    """Dados do titular guardados fora do PostgreSQL (MongoDB)."""

    async def receipt_ocr(self, tenant_id: UUID, receipt_ids: Sequence[UUID]) -> dict[str, dict[str, Any]]:
        """Resultado do OCR por ``receipt_id`` (texto lido, resposta do leitor e extração)."""
        ...

    async def audit_trail(
        self, tenant_id: UUID, user_id: UUID, resource_ids: Sequence[UUID]
    ) -> tuple[list[dict[str, Any]], bool]:
        """Registros de auditoria sobre o titular (e feitos por ele), do mais recente ao mais antigo, e
        se o teto ``AUDIT_CAP`` cortou alguma origem."""
        ...


class PrivacyAudit(Protocol):
    async def record(self, **fields: Any) -> dict[str, Any]: ...


class SubjectNotFound(Exception):
    pass


class ExportSourceUnavailable(Exception):
    """O MongoDB não respondeu: a exportação não sai incompleta, é pedida de novo."""


def jsonable(value: Any) -> Any:
    """UUID, Decimal, datas e enums viram tipos primitivos de JSON; o resto passa como está."""
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    if isinstance(value, Enum):
        return jsonable(value.value)
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _count(data: dict[str, Any]) -> dict[str, int]:
    trips = data.get("viagens", [])
    expenses = [expense for trip in trips for expense in trip.get("despesas", [])]
    return {
        "convites": len(data.get("convites", [])),
        "viagens": len(trips),
        "despesas": len(expenses),
        "comprovantes": sum(1 for expense in expenses if expense.get("comprovante")),
        "decisoes_como_aprovador": len(data.get("decisoes_como_aprovador", [])),
        "notificacoes": len(data.get("notificacoes", [])),
        "textos_ocr": sum(
            1 for expense in expenses if (expense.get("comprovante") or {}).get("ocr")
        ),
        "registros_de_auditoria": len(data.get("trilha_de_auditoria", [])),
    }


@dataclass
class DataExportService:
    source: DataExportSource
    notifications: NotificationStore
    privacy_audit: PrivacyAudit
    documents: SubjectDocuments | None = None

    async def _attach_documents(self, tenant_id: UUID, user_id: UUID, data: dict[str, Any]) -> bool:
        """Junta o texto do OCR de cada comprovante e devolve se a trilha de auditoria foi cortada.

        Lê a trilha ANTES de registrar esta exportação: ela aparece na próxima, não nesta.
        """
        if self.documents is None:
            data["trilha_de_auditoria"] = []
            return False
        trips = data.get("viagens", [])
        expenses = [expense for trip in trips for expense in trip.get("despesas", [])]
        receipts = [expense["comprovante"] for expense in expenses if expense.get("comprovante")]
        ocr = await self.documents.receipt_ocr(tenant_id, [receipt["id"] for receipt in receipts])
        for receipt in receipts:
            receipt["ocr"] = ocr.get(str(receipt["id"]))
        resources = [trip["id"] for trip in trips] + [expense["id"] for expense in expenses]
        trail, truncated = await self.documents.audit_trail(tenant_id, user_id, resources)
        data["trilha_de_auditoria"] = trail
        return truncated

    async def _notifications(self, tenant_id: UUID, user_id: UUID) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        total = 0
        while len(items) < NOTIFICATIONS_CAP:
            page, total, _unread = await self.notifications.list_for_user(
                tenant_id=tenant_id, user_id=user_id, unread_only=False,
                skip=len(items), limit=NOTIFICATIONS_PAGE,
            )
            if not page:
                break
            items.extend(page)
            if len(items) >= total:
                break
        exported = [
            {
                "id": item.get("id"), "tipo": item.get("kind"), "titulo": item.get("title"),
                "mensagem": item.get("body"), "dados": item.get("data") or {},
                "criada_em": item.get("created_at"), "lida_em": item.get("read_at"),
            }
            for item in items
        ]
        return exported, total > len(items)

    async def export(
        self, *, tenant_id: UUID, user_id: UUID, actor_id: UUID, reason: str | None = None,
    ) -> dict[str, Any]:
        """Documento do titular. A auditoria é gravada antes: sem registro, nada sai."""
        data = await self.source.load(tenant_id, user_id)
        if data is None:
            raise SubjectNotFound("Usuário não encontrado")
        audit_truncated = await self._attach_documents(tenant_id, user_id, data)
        notifications, truncated = await self._notifications(tenant_id, user_id)
        document = {
            "formato": EXPORT_FORMAT,
            "versao": EXPORT_VERSION,
            "gerado_em": datetime.now(timezone.utc),
            "titular": data["titular"],
            "convites": data.get("convites", []),
            "viagens": data.get("viagens", []),
            "decisoes_como_aprovador": data.get("decisoes_como_aprovador", []),
            "notificacoes": notifications,
            "notificacoes_truncadas": truncated,
            "trilha_de_auditoria": data["trilha_de_auditoria"],
            "trilha_de_auditoria_truncada": audit_truncated,
            "nao_incluido": NOT_INCLUDED,
        }
        await self.privacy_audit.record(
            user_id=actor_id,
            tenant_id=tenant_id,
            resource_type="user",
            resource_id=user_id,
            action=AUDIT_ACTION,
            reason=reason,
            antes={},
            # Só contagens: o registro não pode guardar o dado exportado.
            depois={"titular_proprio": actor_id == user_id, "itens": _count(document)},
        )
        return jsonable(document)
