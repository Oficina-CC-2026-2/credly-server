"""Adaptadores das notificações de aprovação (S5-12 in-app, S5-15 e-mail)."""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any
from uuid import UUID

from app.application.notifications import EmailSender, NotificationStore
from app.infrastructure.settings import Settings

logger = logging.getLogger("credly.notifications")


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


# --------------------------------------------------------------------- in-app


class InMemoryNotificationStore:
    """Usado no ambiente de teste; mesmo contrato da versão Mongo."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    async def add_many(self, notifications: list[dict[str, Any]]) -> None:
        self.items.extend(dict(n) for n in notifications)

    def _mine(self, tenant_id: UUID, user_id: UUID) -> list[dict[str, Any]]:
        return [
            n for n in self.items
            if n["tenant_id"] == str(tenant_id) and n["user_id"] == str(user_id)
        ]

    async def list_for_user(
        self, *, tenant_id: UUID, user_id: UUID, unread_only: bool, skip: int, limit: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        mine = self._mine(tenant_id, user_id)
        unread = sum(1 for n in mine if n["read_at"] is None)
        if unread_only:
            mine = [n for n in mine if n["read_at"] is None]
        mine.sort(key=lambda n: n["created_at"], reverse=True)
        return mine[skip:skip + limit], len(mine), unread

    async def mark_read(self, *, tenant_id: UUID, user_id: UUID, notification_id: str) -> bool:
        for n in self._mine(tenant_id, user_id):
            if n["id"] == notification_id:
                n["read_at"] = n["read_at"] or datetime.now(timezone.utc)
                return True
        return False

    async def mark_all_read(self, *, tenant_id: UUID, user_id: UUID) -> int:
        now = datetime.now(timezone.utc)
        changed = 0
        for n in self._mine(tenant_id, user_id):
            if n["read_at"] is None:
                n["read_at"] = now
                changed += 1
        return changed


class MongoNotificationStore:
    """Coleção ``notifications``. Todo filtro leva tenant_id e user_id do token."""

    def __init__(self, collection: Any) -> None:
        self.collection = collection

    async def add_many(self, notifications: list[dict[str, Any]]) -> None:
        if notifications:
            await self.collection.insert_many(
                [{**n, "_id": n["id"]} for n in notifications], ordered=False
            )

    async def list_for_user(
        self, *, tenant_id: UUID, user_id: UUID, unread_only: bool, skip: int, limit: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        scope = {"tenant_id": str(tenant_id), "user_id": str(user_id)}
        query = {**scope, "read_at": None} if unread_only else scope
        cursor = (
            self.collection.find(query, projection={"_id": 0})
            .sort("created_at", -1)
            .skip(skip)
            .limit(limit)
        )
        items = await cursor.to_list(length=limit)
        total = await self.collection.count_documents(query)
        unread = await self.collection.count_documents({**scope, "read_at": None})
        return items, total, unread

    async def mark_read(self, *, tenant_id: UUID, user_id: UUID, notification_id: str) -> bool:
        scope = {"_id": notification_id, "tenant_id": str(tenant_id), "user_id": str(user_id)}
        found = await self.collection.find_one(scope, projection={"_id": 1})
        if found is None:
            return False
        await self.collection.update_one(
            {**scope, "read_at": None}, {"$set": {"read_at": datetime.now(timezone.utc)}}
        )
        return True

    async def mark_all_read(self, *, tenant_id: UUID, user_id: UUID) -> int:
        result = await self.collection.update_many(
            {"tenant_id": str(tenant_id), "user_id": str(user_id), "read_at": None},
            {"$set": {"read_at": datetime.now(timezone.utc)}},
        )
        return result.modified_count


_test_store = InMemoryNotificationStore()


def notification_store_for(settings: Settings) -> NotificationStore:
    if settings.environment == "test":
        return _test_store
    from app.db.mongo.collections import _mongo_database

    return MongoNotificationStore(_mongo_database(settings)["notifications"])


# --------------------------------------------------------------------- e-mail


class ConsoleEmailSender:
    """Sem SMTP configurado: registra o envio sem expor o endereço completo (S6-03)."""

    def __init__(self, environment: str = "development") -> None:
        self.environment = environment

    async def send(self, *, to: str, subject: str, body: str) -> None:
        if self.environment == "development":
            logger.warning("[DEV E-MAIL] Para %s | %s\n%s", _mask_email(to), subject, body)
        else:
            logger.info("E-mail registrado para %s: %s", _mask_email(to), subject)


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _send_sync(self, message: EmailMessage) -> None:
        s = self.settings
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds) as smtp:
            if s.smtp_starttls:
                # Contexto padrão: verifica a cadeia e o nome do servidor (o starttls() sem
                # contexto não valida nada, e links de redefinição e credenciais passam por aqui).
                smtp.starttls(context=ssl.create_default_context())
            if s.smtp_username and s.smtp_password is not None:
                smtp.login(s.smtp_username, s.smtp_password.get_secret_value())
            smtp.send_message(message)

    async def send(self, *, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self.settings.smtp_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        await asyncio.to_thread(self._send_sync, message)
        logger.info("E-mail enviado para %s: %s", _mask_email(to), subject)


def email_sender_for(settings: Settings) -> EmailSender:
    if settings.smtp_host:
        return SmtpEmailSender(settings)
    return ConsoleEmailSender(settings.environment)
