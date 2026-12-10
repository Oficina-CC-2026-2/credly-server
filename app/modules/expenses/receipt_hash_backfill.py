"""Preenche o SHA-256 dos comprovantes anteriores à detecção de arquivo repetido (pós-migração).

    python -m app.modules.expenses.receipt_hash_backfill               # simulação: só relata
    python -m app.modules.expenses.receipt_hash_backfill --execute     # grava

Por que existe: a coluna ``receipt.content_sha256`` nasceu nula. Sem o hash, um arquivo novo com os
mesmos bytes de um comprovante antigo passava (201 em vez de 409). A rotina percorre os comprovantes
sem hash, lê cada objeto no armazenamento (mesma conferência de ``fetch_verified_receipt``, mas sem
apagar nada), calcula o SHA-256 no servidor e grava.

- Idempotente e retomável: só olha ``content_sha256 IS NULL``; confirma a cada lote (``--batch-size``)
  e o que já foi gravado não volta. Pode parar (Ctrl+C, falha do armazenamento) e rodar de novo.
  ``--limit`` limita quantos comprovantes uma execução processa; ``--tenant`` restringe a uma empresa.
- Nunca apaga, recusa nem altera despesa. Objeto ausente, conteúdo que não bate com a extensão ou
  acima do limite de tamanho ficam como estão (sem hash) e entram no relatório para decisão humana.
- Arquivo repetido entre comprovantes que já existem: a restrição única
  ``uq_receipt_tenant_content_sha256`` permite UM hash por empresa. O comprovante mais antigo
  (``created_at``, depois ``id``) fica com o hash e passa a barrar novos envios do mesmo arquivo; os
  repetidos ficam sem hash e as DUAS despesas ganham o alerta ``duplicidade_arquivo`` (mesmo formato
  dos outros alertas de duplicidade: o aprovador vê e a despesa sai do lote automático). Se uma das
  despesas sair (excluída ou com nota trocada), o alerta da outra some sozinho e a próxima execução
  grava o hash que sobrou.
- Roda sob RLS, empresa por empresa (``app.current_tenant``), com a credencial ``api_user``.
- Só imprime contagens e ids de comprovante, nunca dado pessoal.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core import object_storage
from app.db.postgres.models import Expense, Receipt, Tenant
from app.modules.expenses import antifraud

logger = logging.getLogger("credly.maintenance")

DEFAULT_BATCH_SIZE = 50
# Armazenamento fora do ar: depois de tantas falhas seguidas a execução para (retomável) em vez de
# percorrer a base inteira registrando a mesma falha.
MAX_CONSECUTIVE_STORAGE_FAILURES = 5
MAX_IDS_IN_REPORT = 200


class _Storage:
    """O que a rotina usa do armazenamento (``S3ReceiptStorage`` e os falsos dos testes)."""

    def inspect_receipt(
        self, tenant_id: UUID, object_key: str, timeout: float = 30.0
    ) -> object_storage.ReceiptContent:  # pragma: no cover - contrato
        raise NotImplementedError


@dataclass
class TenantOutcome:
    tenant_id: str
    candidatos: int = 0
    gravados: int = 0
    duplicados: int = 0
    objeto_ausente: int = 0
    conteudo_invalido: int = 0
    falhas_armazenamento: int = 0
    alterados_durante_a_execucao: int = 0
    ids_duplicados: list[str] = field(default_factory=list)
    ids_objeto_ausente: list[str] = field(default_factory=list)
    ids_conteudo_invalido: list[str] = field(default_factory=list)

    def remember(self, bucket: list[str], receipt_id: UUID) -> None:
        if len(bucket) < MAX_IDS_IN_REPORT:
            bucket.append(str(receipt_id))


@dataclass
class BackfillReport:
    status: str  # "simulacao" | "executada" | "interrompida"
    dry_run: bool
    iniciada_em: str
    motivo_da_parada: str | None = None
    tenants: list[TenantOutcome] = field(default_factory=list)

    def total(self, name: str) -> int:
        return sum(getattr(item, name) for item in self.tenants)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "dry_run": self.dry_run,
            "iniciada_em": self.iniciada_em,
            "motivo_da_parada": self.motivo_da_parada,
            "candidatos": self.total("candidatos"),
            "gravados": self.total("gravados"),
            "duplicados": self.total("duplicados"),
            "objeto_ausente": self.total("objeto_ausente"),
            "conteudo_invalido": self.total("conteudo_invalido"),
            "falhas_armazenamento": self.total("falhas_armazenamento"),
            "alterados_durante_a_execucao": self.total("alterados_durante_a_execucao"),
            "empresas": [asdict(item) for item in self.tenants if item.candidatos],
        }


def _use_tenant(session: Session, tenant_id: UUID) -> None:
    """RLS (PostgreSQL): vale só para a transação atual, então repete a cada lote."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT set_config('app.current_tenant', :tenant, true)"), {"tenant": str(tenant_id)}
        )
        # Mesmo cadeado da detecção de duplicidade da API: o alerta não corre contra um registro novo.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"antifraude-duplicidade:{tenant_id}"},
        )


class ReceiptHashBackfill:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        storage: _Storage | Any,
        *,
        dry_run: bool = True,
        batch_size: int = DEFAULT_BATCH_SIZE,
        limit: int | None = None,
        tenant_id: UUID | None = None,
        tenant_ids: Callable[[], list[UUID]] | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size deve ser positivo")
        self.session_factory = session_factory
        self.storage = storage
        self.dry_run = dry_run
        self.batch_size = batch_size
        self.limit = limit
        self.only_tenant = tenant_id
        self._tenant_ids = tenant_ids or self._list_tenants
        self._budget = limit
        self._consecutive_storage_failures = 0
        self._stopped: str | None = None
        # Simulação: hashes que a execução real gravaria nesta passada (nada vai ao banco).
        self._claimed: dict[tuple[UUID, str], UUID] = {}

    # ------------------------------------------------------------------ execução

    def run(self) -> BackfillReport:
        report = BackfillReport(
            "simulacao" if self.dry_run else "executada", self.dry_run,
            datetime.now(timezone.utc).isoformat(),
        )
        for tenant_id in self._tenants():
            outcome = TenantOutcome(str(tenant_id))
            report.tenants.append(outcome)
            self._run_tenant(tenant_id, outcome)
            if self._stopped is not None:
                report.status = "interrompida"
                report.motivo_da_parada = self._stopped
                break
        logger.info(
            "Backfill do SHA-256 dos comprovantes (%s): %s candidatos, %s gravados, %s duplicados, "
            "%s ausentes, %s inválidos, %s falhas do armazenamento",
            report.status, report.total("candidatos"), report.total("gravados"),
            report.total("duplicados"), report.total("objeto_ausente"),
            report.total("conteudo_invalido"), report.total("falhas_armazenamento"),
        )
        return report

    def _tenants(self) -> list[UUID]:
        if self.only_tenant is not None:
            return [self.only_tenant]
        return self._tenant_ids()

    def _list_tenants(self) -> list[UUID]:
        with self.session_factory() as session:
            return list(session.scalars(select(Tenant.id).order_by(Tenant.id)))

    def _run_tenant(self, tenant_id: UUID, outcome: TenantOutcome) -> None:
        cursor: tuple[datetime, UUID] | None = None
        while self._stopped is None:
            budget_spent = self._budget is not None and self._budget <= 0
            size = 1 if budget_spent else (
                self.batch_size if self._budget is None else min(self.batch_size, self._budget)
            )
            with self.session_factory() as session:
                _use_tenant(session, tenant_id)
                query = (
                    select(Receipt)
                    .where(Receipt.tenant_id == tenant_id, Receipt.content_sha256.is_(None))
                    .order_by(Receipt.created_at, Receipt.id)
                    .limit(size)
                )
                if cursor is not None:
                    query = query.where(tuple_(Receipt.created_at, Receipt.id) > tuple_(*cursor))
                batch = list(session.scalars(query))
                if not batch:
                    session.rollback()
                    return
                if budget_spent:  # ainda há comprovante sem hash, mas o limite desta execução acabou
                    session.rollback()
                    self._stopped = "limite de comprovantes da execução atingido (rode de novo para continuar)"
                    return
                cursor = (batch[-1].created_at, batch[-1].id)
                outcome.candidatos += len(batch)
                if self._budget is not None:
                    self._budget -= len(batch)
                # Primeiro a leitura (rede, sem tocar no banco), depois a gravação do lote inteiro.
                listed = [(receipt.id, receipt.object_key) for receipt in batch]
                reads = [self._read(tenant_id, receipt, outcome) for receipt in batch]
                for (receipt_id, object_key), content in zip(listed, reads):
                    if content is not None:
                        self._apply(session, tenant_id, receipt_id, object_key, content.sha256, outcome)
                if self.dry_run:
                    session.rollback()
                else:
                    session.commit()
            if self._stopped is not None:
                return

    # ------------------------------------------------------------------ leitura

    def _read(self, tenant_id: UUID, receipt: Receipt, outcome: TenantOutcome):
        if self._stopped is not None:
            return None
        try:
            content = self.storage.inspect_receipt(tenant_id, receipt.object_key)
        except object_storage.ReceiptNotInStorage:
            outcome.objeto_ausente += 1
            outcome.remember(outcome.ids_objeto_ausente, receipt.id)
        except object_storage.InvalidReceiptUpload:
            # Conteúdo que não bate com a extensão, arquivo grande demais ou chave fora do padrão:
            # a rotina não decide o destino do arquivo, só registra.
            outcome.conteudo_invalido += 1
            outcome.remember(outcome.ids_conteudo_invalido, receipt.id)
        except (object_storage.ReceiptStorageError, OSError, TimeoutError):
            outcome.falhas_armazenamento += 1
            self._consecutive_storage_failures += 1
            if self._consecutive_storage_failures >= MAX_CONSECUTIVE_STORAGE_FAILURES:
                self._stopped = (
                    f"armazenamento indisponível ({MAX_CONSECUTIVE_STORAGE_FAILURES} falhas seguidas); "
                    "rode de novo quando voltar"
                )
        else:
            self._consecutive_storage_failures = 0
            return content
        return None

    # ------------------------------------------------------------------ gravação

    def _apply(
        self, session: Session, tenant_id: UUID, receipt_id: UUID, object_key_read: str,
        sha256: str, outcome: TenantOutcome,
    ) -> None:
        # Relê a linha com trava: a nota pode ter sido trocada (outro arquivo) ou ter ganhado hash
        # desde a leitura do objeto. O hash só vale para a chave que de fato foi lida.
        receipt = session.scalar(
            select(Receipt)
            .where(Receipt.tenant_id == tenant_id, Receipt.id == receipt_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            receipt is None
            or receipt.content_sha256 is not None
            or receipt.object_key != object_key_read
        ):
            outcome.alterados_durante_a_execucao += 1
            return

        owner = self._owner_of(session, tenant_id, sha256, receipt.id)
        if owner is None and not self.dry_run:
            try:
                with session.begin_nested():
                    receipt.content_sha256 = sha256
                    session.flush()
            except IntegrityError:
                # Um registro novo (ou outra execução) ficou com este hash no meio do caminho.
                session.refresh(receipt)
                owner = self._owner_of(session, tenant_id, sha256, receipt.id)
            else:
                outcome.gravados += 1
                return
        elif owner is None:
            claimed_by = self._claimed.setdefault((tenant_id, sha256), receipt.id)
            if claimed_by == receipt.id:
                outcome.gravados += 1  # simulação: seria gravado
                return
            # simulação: o primeiro desta passada seria o dono; este seria um repetido
            outcome.duplicados += 1
            outcome.remember(outcome.ids_duplicados, receipt.id)
            return

        if owner is None:  # pragma: no cover - o IntegrityError sem dono visível não deve acontecer
            outcome.alterados_durante_a_execucao += 1
            return
        outcome.duplicados += 1
        outcome.remember(outcome.ids_duplicados, receipt.id)
        if self.dry_run:
            return
        expense = self._expense_of(session, tenant_id, receipt.expense_id)
        owner_expense = self._expense_of(session, tenant_id, owner.expense_id)
        if expense is not None and owner_expense is not None:
            antifraud.flag_duplicate_file(receipt, expense, owner, owner_expense)

    @staticmethod
    def _owner_of(session: Session, tenant_id: UUID, sha256: str, exclude_id: UUID) -> Receipt | None:
        return session.scalar(
            select(Receipt).where(
                Receipt.tenant_id == tenant_id,
                Receipt.content_sha256 == sha256,
                Receipt.id != exclude_id,
            ).with_for_update()
        )

    @staticmethod
    def _expense_of(session: Session, tenant_id: UUID, expense_id: UUID) -> Expense | None:
        return session.scalar(
            select(Expense).where(Expense.tenant_id == tenant_id, Expense.id == expense_id)
        )


# ---------------------------------------------------------------------- entrada de linha de comando


def s3_storage_from_settings(settings):
    return object_storage.S3ReceiptStorage(
        endpoint=settings.object_storage_endpoint,
        internal_endpoint=settings.object_storage_internal_endpoint,
        access_key=settings.object_storage_access_key,
        secret_key=settings.object_storage_secret_key.get_secret_value(),
        bucket=settings.object_storage_bucket,
        region=settings.object_storage_region,
        expires_in=settings.receipt_url_ttl_seconds,
        max_size_bytes=settings.receipt_max_size_bytes,
    )


def backfill_receipt_hashes(
    *,
    dry_run: bool = True,
    batch_size: int = DEFAULT_BATCH_SIZE,
    limit: int | None = None,
    tenant_id: UUID | None = None,
    settings=None,
    session_factory: Callable[[], Session] | None = None,
    storage: Any = None,
    tenant_ids: Callable[[], list[UUID]] | None = None,
) -> dict[str, Any]:
    """Executa a rotina com as credenciais da aplicação (``api_user`` + RLS) e devolve o relatório."""
    from app.db.session import create_rls_sync_engine
    from app.infrastructure.settings import get_settings

    app_settings = settings or get_settings()
    engine = None
    if session_factory is None:
        engine = create_rls_sync_engine(app_settings, hide_parameters=True)
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        runner = ReceiptHashBackfill(
            session_factory,
            storage or s3_storage_from_settings(app_settings),
            dry_run=dry_run, batch_size=batch_size, limit=limit, tenant_id=tenant_id,
            tenant_ids=tenant_ids,
        )
        return runner.run().as_dict()
    finally:
        if engine is not None:
            engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                      help="só relata o que seria gravado (padrão)")
    mode.add_argument("--execute", dest="dry_run", action="store_false",
                      help="grava o SHA-256 e os alertas de duplicidade")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help="comprovantes por transação (padrão %(default)s)")
    parser.add_argument("--limit", type=int, default=None,
                        help="máximo de comprovantes nesta execução (rode de novo para continuar)")
    parser.add_argument("--tenant", type=UUID, default=None, help="só esta empresa (id do tenant)")
    args = parser.parse_args(argv)
    if args.batch_size < 1 or (args.limit is not None and args.limit < 1):
        parser.error("--batch-size e --limit devem ser positivos")
    report = backfill_receipt_hashes(
        dry_run=args.dry_run, batch_size=args.batch_size, limit=args.limit, tenant_id=args.tenant,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["status"] == "interrompida":
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
