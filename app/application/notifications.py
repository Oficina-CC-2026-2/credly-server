"""Notificação de encerramento de viagem para o Admin do tenant (S4-07)."""
import logging
from typing import Any

logger = logging.getLogger("credly.notifications")


class NotifyAdminTripClosedUseCase:
    """Prepara e registra o resumo consolidado do encerramento da viagem para o Admin do tenant."""

    def __init__(self, notification_service: Any = None) -> None:
        self.notification_service = notification_service

    def execute(
        self,
        tenant_id: str,
        trip_data: dict[str, Any],
        user_name: str | None = None,
    ) -> dict[str, Any]:
        totals = trip_data.get("totals_by_category", {})
        total_general = trip_data.get("total_general", 0.0)
        violations_count = trip_data.get("violations_count", 0)

        # Monta o resumo formatado
        summary_lines = []
        if isinstance(totals, dict):
            summary_lines = [f"- {str(cat).capitalize()}: R$ {float(val):.2f}" for cat, val in totals.items()]
        elif isinstance(totals, list):
            summary_lines = [
                f"- {item.get('category_name', str(item.get('category_id')))}: R$ {float(item.get('total', 0.0)):.2f}"
                for item in totals
            ]
        summary_text = "\n".join(summary_lines) if summary_lines else "- Nenhuma despesa registrada"

        user_label = user_name or trip_data.get("user_id", "Colaborador")
        message = (
            f"\n✈️ [NOTIFICAÇÃO ADMIN - ENCERRAMENTO DE VIAGEM]\n"
            f"Tenant: {tenant_id}\n"
            f"Colaborador: {user_label}\n"
            f"Viagem ID: {trip_data.get('id')}\n"
            f"Origem: {trip_data.get('origin_city')}\n"
            f"--- Resumo por Categoria ---\n"
            f"{summary_text}\n"
            f"TOTAL GERAL: R$ {float(total_general):.2f}\n"
            f"Despesas com Alerta/Violação: {violations_count}\n"
            f"==========================================\n"
        )

        logger.info(message)

        if self.notification_service is not None:
            try:
                self.notification_service.send(tenant_id=tenant_id, message=message)
            except Exception as exc:
                logger.warning("Falha ao despachar notificação externa: %s", exc)

        return {"status": "notified", "tenant_id": tenant_id}
