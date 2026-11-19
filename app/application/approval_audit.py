"""Trilha de aprovação: desfaz, por compensação, o que foi gravado antes de a decisão falhar.

A auditoria vive no MongoDB e a decisão no PostgreSQL, então não há transação única. A decisão só
vale se a trilha foi gravada (a trilha vai antes do commit), mas se uma gravação seguinte ou o
commit falhar depois, as entradas anteriores ficariam órfãs: dizendo que alguém aprovou uma
viagem que continua pendente. ``RecordingAudit`` lembra o que gravou e, na falha, acrescenta uma
entrada ``<ação>_revertida`` para cada uma (a trilha é só de acréscimo, nada é apagado).
"""
import logging
from typing import Any

logger = logging.getLogger("credly.audit")

REVERTED_REASON = "Decisão não efetivada: a aprovação em lote ou o commit falhou; nada foi alterado"


class RecordingAudit:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._written: list[dict[str, Any]] = []

    async def record(self, **fields: Any) -> dict[str, Any]:
        document = await self._inner.record(**fields)
        self._written.append(dict(fields))
        return document

    async def compensate(self) -> None:
        """Melhor esforço: se o MongoDB seguir fora do ar, registra no log quais entradas sobraram."""
        written, self._written = self._written, []
        for fields in reversed(written):
            extra = {"batch_id": fields["batch_id"]} if "batch_id" in fields else {}
            try:
                await self._inner.record(
                    user_id=fields["user_id"],
                    tenant_id=fields["tenant_id"],
                    resource_type=fields["resource_type"],
                    resource_id=fields["resource_id"],
                    action=f"{fields['action']}_revertida",
                    reason=REVERTED_REASON,
                    antes=fields["depois"],
                    depois=fields["antes"],
                    **extra,
                )
            except Exception:
                logger.error(
                    "Entrada de auditoria órfã sem compensação (%s %s, %s)",
                    fields["resource_type"], fields["resource_id"], fields["action"],
                )
