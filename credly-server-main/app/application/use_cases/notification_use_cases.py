# Prepara e envia o resumo consolidado do encerramento da viagem para o Admin do tenant.
import logging
from typing import Dict, Any

logger = logging.getLogger("credly.notifications")

class NotifyAdminTripClosedUseCase:
    def __init__(self, notification_service):
        self.notification_service = notification_service

    def execute(self, tenant_id: str, trip_data: Dict[str, Any], user_name: str):
        totals = trip_data.get("totals_by_category", {})
        total_general = trip_data.get("total_general", 0.0)
        violations_count = trip_data.get("violations_count", 0)

        # Monta o resumo formatado
        summary_lines = [f"- {cat.capitalize()}: R$ {val:.2f}" for cat, val in totals.items()]
        summary_text = "\n".join(summary_lines)

        message = (
            f"\n✈️ [NOTIFICAÇÃO ADMIN - ENCERRAMENTO DE VIAGEM]\n"
            f"Tenant: {tenant_id}\n"
            f"Colaborador: {user_name}\n"
            f"Viagem ID: {trip_data.get('id')}\n"
            f"Origem: {trip_data.get('origin_city')}\n"
            f"--- Resumo por Categoria ---\n"
            f"{summary_text}\n"
            f"TOTAL GERAL: R$ {total_general:.2f}\n"
            f"Despesas com Alerta/Violação: {violations_count}\n"
            f"==========================================\n"
        )

        # Dispara log / console (módulo notifications S3-02 em dev)
        logger.info(message)
        print(message)
        
        return {"status": "notified", "tenant_id": tenant_id}