"""Política de retenção: o que vence, depois de quantos dias, e as travas de segurança."""
from __future__ import annotations

from dataclasses import dataclass, replace

# Tipos de dado, na ordem em que a tarefa os trata. O nome vai para o relatório e para a auditoria.
USUARIOS_DESATIVADOS = "usuarios_desativados"
COMPROVANTES = "comprovantes"
TOKENS_EXPIRADOS = "tokens_expirados"
AUDITORIA = "auditoria"
AUDITORIA_PRIVACIDADE = "auditoria_privacidade"
NOTIFICACOES = "notificacoes"


@dataclass(frozen=True)
class RetentionPolicy:
    """Valores vêm de CREDLY_RETENTION_* (ver Settings). Prazo 0 desliga o tipo de dado.

    Nada é apagado nem anonimizado com ``enabled`` falso. Com ``dry_run`` a tarefa só
    conta e lista o que venceu.
    """

    enabled: bool = False
    dry_run: bool = True
    batch_size: int = 500
    deactivated_user_days: int = 365
    receipt_days: int = 1825
    expired_token_days: int = 30
    audit_days: int = 1825
    privacy_audit_days: int = 1825
    notification_days: int = 730

    @classmethod
    def from_settings(cls, settings: object) -> "RetentionPolicy":
        return cls(
            enabled=settings.retention_enabled,
            dry_run=settings.retention_dry_run,
            batch_size=settings.retention_batch_size,
            deactivated_user_days=settings.retention_deactivated_user_days,
            receipt_days=settings.retention_receipt_days,
            expired_token_days=settings.retention_expired_token_days,
            audit_days=settings.retention_audit_days,
            privacy_audit_days=settings.retention_privacy_audit_days,
            notification_days=settings.retention_notification_days,
        )

    def with_dry_run(self, dry_run: bool | None) -> "RetentionPolicy":
        """Força o modo de uma execução manual (``None`` mantém o da configuração)."""
        if dry_run is None:
            return self
        return replace(self, dry_run=dry_run)

    def days_for(self, kind: str) -> int:
        return {
            USUARIOS_DESATIVADOS: self.deactivated_user_days,
            COMPROVANTES: self.receipt_days,
            TOKENS_EXPIRADOS: self.expired_token_days,
            AUDITORIA: self.audit_days,
            AUDITORIA_PRIVACIDADE: self.privacy_audit_days,
            NOTIFICACOES: self.notification_days,
        }[kind]
