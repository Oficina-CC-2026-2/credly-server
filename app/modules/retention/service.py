"""Expurgo por prazo (LGPD): anonimiza ou apaga o que venceu, com dry-run e registro.

Regras:
- Sem ``policy.enabled`` nada acontece (nem consulta ao banco).
- Com ``policy.dry_run`` só conta e lista o que venceu; nada é alterado, nem a auditoria.
- Cada tipo de dado tem o próprio prazo em dias; 0 desliga o tipo.
- Cada execução trata no máximo ``batch_size`` itens por tipo e por tenant; o resto
  fica para a execução seguinte.
- Uma falha num tipo ou tenant não interrompe os demais: vai para o relatório.
- Cada tenant e tipo gera um registro na auditoria de privacidade (collection
  ``privacy_audit``) com prazo, data de corte, quantidade e ids (nunca o dado pessoal).

Tipos (nomes em ``policy.py``):
- usuarios_desativados: usuário desativado há mais de N dias tem os dados pessoais
  anonimizados (a mesma anonimização do pedido do titular, S6-15) e os convites dele também.
- comprovantes: nota de usuário desativado há mais de N dias: apaga o arquivo no
  armazenamento, o texto do OCR no MongoDB e o registro do comprovante. A despesa
  (valor, data, categoria) fica.
- tokens_expirados: tokens de recuperação de senha e convites vencidos há mais de N dias.
- auditoria / auditoria_privacidade / notificacoes: documentos do MongoDB mais antigos que N dias.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol
from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.application.users import ANONYMIZED_EMAIL_DOMAIN
from app.db.postgres.models import (
    Expense,
    Invitation,
    PasswordResetToken,
    Receipt,
    Tenant,
    Trip,
    User,
)
from app.infrastructure.users import apply_user_anonymization, invitation_anonymization_statements
from app.modules.retention import policy as kinds
from app.modules.retention.policy import RetentionPolicy
from app.modules.retention.stores import (
    APPROVAL_AUDIT,
    NOTIFICATIONS,
    POLICY_AUDIT,
    PRIVACY_AUDIT,
    SYSTEM_ACTOR,
    RetentionMongo,
)

logger = logging.getLogger("credly.retention")

MAX_IDS_IN_REPORT = 200
PLATFORM = "plataforma"  # "tenant" dos registros de coleções que não são por tenant


class ReceiptStorage(Protocol):
    def delete_receipt(self, tenant_id: UUID, object_key: str, timeout: float = 10.0) -> None: ...


@dataclass
class Outcome:
    """Resultado de um tipo de dado num tenant (ou na plataforma, para o MongoDB)."""

    tipo: str
    tenant_id: str
    prazo_dias: int
    corte: str
    candidatos: int = 0
    processados: int = 0
    falhas: int = 0
    ids: list[str] = field(default_factory=list)
    colecao: str | None = None  # só nos tipos do MongoDB (o tipo "auditoria" cobre duas collections)
    erro: str | None = None


@dataclass
class RetentionReport:
    status: str  # "desabilitada" | "simulacao" | "executada"
    dry_run: bool
    iniciada_em: str
    outcomes: list[Outcome] = field(default_factory=list)

    @property
    def total_processados(self) -> int:
        return sum(item.processados for item in self.outcomes)

    @property
    def total_candidatos(self) -> int:
        return sum(item.candidatos for item in self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "dry_run": self.dry_run,
            "iniciada_em": self.iniciada_em,
            "candidatos": self.total_candidatos,
            "processados": self.total_processados,
            "itens": [asdict(item) for item in self.outcomes],
        }


def _use_tenant(session: Session, tenant_id: UUID) -> None:
    """RLS (PostgreSQL): vale só para a transação atual, então repete depois de cada commit."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT set_config('app.current_tenant', :tenant, true)"), {"tenant": str(tenant_id)}
        )


class RetentionRunner:
    def __init__(
        self,
        policy: RetentionPolicy,
        session_factory: Callable[[], Session],
        storage: ReceiptStorage,
        mongo: RetentionMongo,
        *,
        now: datetime | None = None,
    ) -> None:
        self.policy = policy
        self.session_factory = session_factory
        self.storage = storage
        self.mongo = mongo
        self.now = now or datetime.now(timezone.utc)

    # ------------------------------------------------------------------ execução

    def run(self) -> RetentionReport:
        started = self.now.isoformat()
        if not self.policy.enabled:
            return RetentionReport("desabilitada", self.policy.dry_run, started)
        report = RetentionReport(
            "simulacao" if self.policy.dry_run else "executada", self.policy.dry_run, started
        )
        try:
            with self.session_factory() as session:
                tenant_ids = list(session.scalars(select(Tenant.id).order_by(Tenant.id)))
            for tenant_id in tenant_ids:
                for kind, handler in (
                    (kinds.USUARIOS_DESATIVADOS, self._anonymize_users),
                    (kinds.COMPROVANTES, self._purge_receipts),
                    (kinds.TOKENS_EXPIRADOS, self._purge_tokens),
                ):
                    days = self.policy.days_for(kind)
                    if days <= 0:
                        continue
                    outcome = self._outcome(kind, str(tenant_id), days)
                    self._guarded(outcome, lambda: self._in_tenant(tenant_id, handler, outcome))
                    self._record(report, outcome)
            for kind, collection, days in (
                (kinds.AUDITORIA, POLICY_AUDIT, self.policy.audit_days),
                (kinds.AUDITORIA, APPROVAL_AUDIT, self.policy.audit_days),
                (kinds.NOTIFICACOES, NOTIFICATIONS, self.policy.notification_days),
                (kinds.AUDITORIA_PRIVACIDADE, PRIVACY_AUDIT, self.policy.privacy_audit_days),
            ):
                if days <= 0:
                    continue
                outcome = self._outcome(kind, PLATFORM, days)
                outcome.colecao = collection[0]
                self._guarded(outcome, lambda: self._purge_mongo(outcome, collection))
                self._record(report, outcome)
        finally:
            self.mongo.close()
        logger.info(
            "Retenção %s: %s candidatos, %s processados, %s com falha",
            report.status, report.total_candidatos, report.total_processados,
            sum(item.falhas + (1 if item.erro else 0) for item in report.outcomes),
        )
        return report

    @staticmethod
    def _record(report: RetentionReport, outcome: Outcome) -> None:
        report.outcomes.append(outcome)
        if outcome.candidatos or outcome.erro:
            logger.info(
                "Retenção [%s] %s%s: candidatos=%s processados=%s falhas=%s%s",
                outcome.tipo, outcome.tenant_id, f"/{outcome.colecao}" if outcome.colecao else "",
                outcome.candidatos, outcome.processados, outcome.falhas,
                f" erro={outcome.erro}" if outcome.erro else "",
            )

    def _outcome(self, kind: str, tenant_id: str, days: int) -> Outcome:
        cutoff = self.now - timedelta(days=days)
        return Outcome(tipo=kind, tenant_id=tenant_id, prazo_dias=days, corte=cutoff.isoformat())

    def _cutoff(self, outcome: Outcome) -> datetime:
        return datetime.fromisoformat(outcome.corte)

    @staticmethod
    def _guarded(outcome: Outcome, action: Callable[[], None]) -> None:
        try:
            action()
        except Exception as error:  # uma falha não pode impedir os outros tipos e tenants
            outcome.erro = type(error).__name__
            logger.error("Retenção: falha em %s (%s): %s", outcome.tipo, outcome.tenant_id, outcome.erro)

    def _in_tenant(
        self, tenant_id: UUID, handler: Callable[[Session, UUID, Outcome], None], outcome: Outcome
    ) -> None:
        with self.session_factory() as session:
            _use_tenant(session, tenant_id)
            handler(session, tenant_id, outcome)

    def _finish(self, session: Session, tenant_id: UUID, outcome: Outcome, resource: str) -> None:
        """Grava o registro de auditoria e só então confirma a transação."""
        if self.policy.dry_run or not outcome.processados:
            session.rollback()
            return
        self.mongo.record_audit(
            user_id=SYSTEM_ACTOR,
            tenant_id=tenant_id,
            resource_type=resource,
            resource_id=tenant_id,
            action="expurgo_retencao",
            reason=f"retencao:{outcome.tipo}:{outcome.prazo_dias}d",
            antes={"prazo_dias": outcome.prazo_dias, "corte": outcome.corte, "candidatos": outcome.candidatos},
            depois={"processados": outcome.processados, "falhas": outcome.falhas, "ids": outcome.ids},
        )
        session.commit()

    @staticmethod
    def _remember(outcome: Outcome, identifier: UUID | str) -> None:
        if len(outcome.ids) < MAX_IDS_IN_REPORT:
            outcome.ids.append(str(identifier))

    # ------------------------------------------------------------ usuários

    def _anonymize_users(self, session: Session, tenant_id: UUID, outcome: Outcome) -> None:
        cutoff = self._cutoff(outcome)
        due = (
            User.tenant_id == tenant_id,
            User.is_active.is_(False),
            User.deactivated_at.is_not(None),
            User.deactivated_at < cutoff,
            ~User.email.like(f"%@{ANONYMIZED_EMAIL_DOMAIN}"),
        )
        outcome.candidatos = session.scalar(select(func.count()).select_from(User).where(*due)) or 0
        users = list(session.scalars(
            select(User).where(*due).order_by(User.deactivated_at, User.id).limit(self.policy.batch_size)
        ))
        for user in users:
            if self.policy.dry_run:
                self._remember(outcome, user.id)
                continue
            old_email = apply_user_anonymization(user)
            scrub, revoke = invitation_anonymization_statements(tenant_id, old_email, user.email)
            session.execute(scrub)
            session.execute(revoke)
            outcome.processados += 1
            self._remember(outcome, user.id)
        session.flush()
        self._finish(session, tenant_id, outcome, "user")

    # --------------------------------------------------------- comprovantes

    def _purge_receipts(self, session: Session, tenant_id: UUID, outcome: Outcome) -> None:
        cutoff = self._cutoff(outcome)
        due = (
            Receipt.tenant_id == tenant_id,
            User.is_active.is_(False),
            User.deactivated_at.is_not(None),
            User.deactivated_at < cutoff,
        )

        def joined(statement):
            return (
                statement
                .join(Expense, (Expense.tenant_id == Receipt.tenant_id) & (Expense.id == Receipt.expense_id))
                .join(Trip, (Trip.tenant_id == Expense.tenant_id) & (Trip.id == Expense.trip_id))
                .join(User, (User.tenant_id == Trip.tenant_id) & (User.id == Trip.user_id))
                .where(*due)
            )

        outcome.candidatos = session.scalar(joined(select(func.count(Receipt.id)).select_from(Receipt))) or 0
        receipts = list(session.scalars(
            joined(select(Receipt)).order_by(Receipt.created_at, Receipt.id).limit(self.policy.batch_size)
        ))
        for receipt in receipts:
            if self.policy.dry_run:
                self._remember(outcome, receipt.id)
                continue
            try:
                # Primeiro o que é irreversível e idempotente (arquivo e texto do OCR); a linha do
                # banco só sai depois. Se algo falhar, o comprovante continua listado e a próxima
                # execução tenta de novo.
                self.storage.delete_receipt(tenant_id, receipt.object_key)
                self.mongo.delete_receipt_ocr(str(tenant_id), str(receipt.id), receipt.mongo_ref_id)
            except Exception as error:  # armazenamento ou MongoDB fora do ar, chave inválida...
                outcome.falhas += 1
                logger.error("Retenção: comprovante não apagado (%s)", type(error).__name__)
                continue
            session.execute(delete(Receipt).where(Receipt.tenant_id == tenant_id, Receipt.id == receipt.id))
            outcome.processados += 1
            self._remember(outcome, receipt.id)
        self._finish(session, tenant_id, outcome, "comprovante")

    # --------------------------------------------------------------- tokens

    def _purge_tokens(self, session: Session, tenant_id: UUID, outcome: Outcome) -> None:
        cutoff = self._cutoff(outcome)
        for model, label in ((PasswordResetToken, "token_senha"), (Invitation, "convite")):
            due = (model.tenant_id == tenant_id, model.expires_at < cutoff)
            count = session.scalar(select(func.count()).select_from(model).where(*due)) or 0
            outcome.candidatos += count
            ids = list(session.scalars(select(model.id).where(*due).order_by(model.id).limit(self.policy.batch_size)))
            if self.policy.dry_run or not ids:
                for identifier in ids:
                    self._remember(outcome, f"{label}:{identifier}")
                continue
            session.execute(delete(model).where(model.tenant_id == tenant_id, model.id.in_(ids)))
            outcome.processados += len(ids)
            for identifier in ids:
                self._remember(outcome, f"{label}:{identifier}")
        self._finish(session, tenant_id, outcome, "token")

    # --------------------------------------------------------------- MongoDB

    def _purge_mongo(self, outcome: Outcome, collection: tuple[str, str]) -> None:
        cutoff = self._cutoff(outcome)
        outcome.candidatos = self.mongo.count_older_than(collection, cutoff)
        if self.policy.dry_run or not outcome.candidatos:
            return
        outcome.processados = self.mongo.delete_older_than(collection, cutoff)
        if outcome.processados:
            self.mongo.record_audit(
                user_id=SYSTEM_ACTOR,
                tenant_id=PLATFORM,
                resource_type=collection[0],
                resource_id=PLATFORM,
                action="expurgo_retencao",
                reason=f"retencao:{outcome.tipo}:{outcome.prazo_dias}d",
                antes={"prazo_dias": outcome.prazo_dias, "corte": outcome.corte, "candidatos": outcome.candidatos},
                depois={"processados": outcome.processados, "collection": collection[0]},
            )
