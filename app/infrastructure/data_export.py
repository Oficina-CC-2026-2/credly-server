"""Leitura, no PostgreSQL, dos dados pessoais de um titular (exportação LGPD)."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.postgres.models import (
    Expense,
    ExpenseCategory,
    ExpenseOcrCorrection,
    Invitation,
    Receipt,
    Trip,
    User,
)


def _enum(value: Any) -> Any:
    return getattr(value, "value", value)


class SqlAlchemyDataExportSource:
    """Tudo filtrado por tenant_id e user_id; o RLS da sessão é a segunda barreira."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def load(self, tenant_id: UUID, user_id: UUID) -> dict[str, Any] | None:
        user = await self.session.scalar(
            select(User).where(User.id == user_id, User.tenant_id == tenant_id)
        )
        if user is None:
            return None
        trips = await self._trips(tenant_id, user_id)
        return {
            "titular": self._profile(user),
            "convites": await self._invitations(tenant_id, user.email),
            "viagens": trips,
            "decisoes_como_aprovador": await self._decisions(tenant_id, user_id),
        }

    @staticmethod
    def _profile(user: User) -> dict[str, Any]:
        return {
            "id": user.id,
            "tenant_id": user.tenant_id,
            "nome": user.name,
            "email": user.email,
            "papel": _enum(user.role),
            "cpf": user.cpf,
            "telefone": user.phone,
            "chave_pix": user.pix_key,
            "tipo_chave_pix": user.pix_key_type,
            "departamento": user.department,
            "gestor_id": user.manager_id,
            "ativo": user.is_active,
            "criado_em": user.created_at,
            "desativado_em": user.deactivated_at,
        }

    async def _invitations(self, tenant_id: UUID, email: str) -> list[dict[str, Any]]:
        rows = await self.session.scalars(
            select(Invitation)
            .where(Invitation.tenant_id == tenant_id, func.lower(Invitation.email) == email.lower())
            .order_by(Invitation.created_at, Invitation.id)
        )
        return [
            {
                "id": invite.id, "email": invite.email, "nome": invite.name,
                "papel": _enum(invite.role), "situacao": _enum(invite.status),
                "criado_em": invite.created_at, "expira_em": invite.expires_at,
                "aceito_em": invite.accepted_at,
            }
            for invite in rows
        ]

    async def _trips(self, tenant_id: UUID, user_id: UUID) -> list[dict[str, Any]]:
        trips = list(await self.session.scalars(
            select(Trip)
            .where(Trip.tenant_id == tenant_id, Trip.user_id == user_id)
            .order_by(Trip.start_date, Trip.id)
        ))
        own_trips = select(Trip.id).where(Trip.tenant_id == tenant_id, Trip.user_id == user_id)

        expense_rows = (await self.session.execute(
            select(Expense, ExpenseCategory.name)
            .join(
                ExpenseCategory,
                (ExpenseCategory.tenant_id == Expense.tenant_id)
                & (ExpenseCategory.id == Expense.category_id),
            )
            .where(Expense.tenant_id == tenant_id, Expense.trip_id.in_(own_trips))
            .order_by(Expense.expense_date, Expense.id)
        )).all()
        expense_ids = [expense.id for expense, _ in expense_rows]

        receipts: dict[UUID, Receipt] = {}
        corrections: dict[UUID, list[ExpenseOcrCorrection]] = {}
        if expense_ids:
            for receipt in await self.session.scalars(
                select(Receipt).where(Receipt.tenant_id == tenant_id, Receipt.expense_id.in_(expense_ids))
            ):
                receipts[receipt.expense_id] = receipt
            for correction in await self.session.scalars(
                select(ExpenseOcrCorrection)
                .where(
                    ExpenseOcrCorrection.tenant_id == tenant_id,
                    ExpenseOcrCorrection.expense_id.in_(expense_ids),
                )
                .order_by(ExpenseOcrCorrection.corrected_at, ExpenseOcrCorrection.id)
            ):
                corrections.setdefault(correction.expense_id, []).append(correction)

        by_trip: dict[UUID, list[dict[str, Any]]] = {}
        for expense, category_name in expense_rows:
            receipt = receipts.get(expense.id)
            by_trip.setdefault(expense.trip_id, []).append({
                "id": expense.id,
                "categoria": category_name,
                "valor": expense.amount,
                "data": expense.expense_date,
                "situacao": expense.status,
                "avaliacao_da_politica": expense.policy_status,
                "motivos_da_politica": expense.policy_reasons or [],
                "tem_comprovante": expense.has_receipt,
                "cnpj_do_emitente": expense.issuer_cnpj,
                "comprovante": None if receipt is None else {
                    "id": receipt.id,
                    "chave_de_armazenamento": receipt.object_key,
                    "sha256": receipt.content_sha256,
                    "chave_de_acesso_nfce": receipt.nfce_access_key,
                    "leitura_ocr": _enum(receipt.ocr_status),
                    "referencia_ocr": receipt.mongo_ref_id,
                    "fonte_da_leitura": receipt.ocr_source,
                    "dados_lidos": {
                        "valor": receipt.ocr_extracted_amount,
                        "data": receipt.ocr_extracted_date,
                        "cnpj_do_emitente": receipt.issuer_cnpj,
                        "confianca": receipt.ocr_confidence,
                    },
                    "enviado_em": receipt.created_at,
                },
                "correcoes_ocr": [
                    {
                        "corrigido_em": item.corrected_at, "corrigido_por": item.corrected_by,
                        "antes": item.before_values, "depois": item.after_values,
                    }
                    for item in corrections.get(expense.id, [])
                ],
            })

        return [
            {
                "id": trip.id,
                "cidade_de_origem": trip.origin_city,
                "inicio": trip.start_date,
                "fim": trip.end_date,
                "situacao": _enum(trip.status),
                "criada_em": trip.created_at,
                "enviada_em": trip.submitted_at,
                "decidida_em": trip.decided_at,
                "decidida_por": trip.decided_by_user_id,
                "motivo_da_rejeicao": trip.rejection_reason,
                "despesas": by_trip.get(trip.id, []),
            }
            for trip in trips
        ]

    async def _decisions(self, tenant_id: UUID, user_id: UUID) -> list[dict[str, Any]]:
        rows = await self.session.scalars(
            select(Trip)
            .where(Trip.tenant_id == tenant_id, Trip.decided_by_user_id == user_id)
            .order_by(Trip.decided_at, Trip.id)
        )
        return [
            {
                "viagem_id": trip.id, "resultado": _enum(trip.status),
                "decidida_em": trip.decided_at, "motivo": trip.rejection_reason,
            }
            for trip in rows
        ]
