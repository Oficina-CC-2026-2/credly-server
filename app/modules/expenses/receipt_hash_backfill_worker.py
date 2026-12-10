"""Tarefa do Celery para o backfill do SHA-256 dos comprovantes (``receipt_hash_backfill``).

Não tem agendamento: é um passo pós-migração, disparado à mão. O comando de manutenção
(``python -m app.modules.expenses.receipt_hash_backfill``) faz o mesmo e é o caminho do runbook; a
tarefa serve a quem prefere enfileirar no worker (que já tem as credenciais do armazenamento):

    celery -A app.modules.ocr.worker:celery_app call receipts.backfill_content_sha256 \
        --kwargs='{"dry_run": false, "limit": 5000}'

O resultado (contagens e ids) sai no log do worker, em JSON.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.modules.expenses.receipt_hash_backfill import backfill_receipt_hashes
from app.modules.ocr.worker import celery_app

TASK_NAME = "receipts.backfill_content_sha256"
logger = logging.getLogger("credly.maintenance")


@celery_app.task(name=TASK_NAME)
def backfill_content_sha256(
    dry_run: bool = True, limit: int | None = None, tenant_id: str | None = None, batch_size: int = 50
) -> dict[str, Any]:
    """Preenche o SHA-256 dos comprovantes sem hash. Simulação por padrão (``dry_run=true``)."""
    report = backfill_receipt_hashes(
        dry_run=dry_run, limit=limit, batch_size=batch_size,
        tenant_id=UUID(tenant_id) if tenant_id else None,
    )
    logger.info(
        "backfill_content_sha256 %s: %s gravados, %s duplicados, %s ausentes, %s inválidos",
        report["status"], report["gravados"], report["duplicados"],
        report["objeto_ausente"], report["conteudo_invalido"],
    )
    return report
