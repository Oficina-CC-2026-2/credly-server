"""Chaves de nota emitidas para um colaborador, como `POST /uploads/receipts` devolve.

`POST /trips/{id}/expenses` só vincula uma `object_key` emitida para o próprio colaborador (o dono vai
assinado dentro do UUID, ver `app/presentation/http/receipt_ownership.py`). Os testes que registram
despesa com nota precisam de chaves assim; uma chave montada à mão (`.../receipts/rec1.jpg`) é recusada.
"""
from uuid import UUID

from app.presentation.http.receipt_ownership import new_receipt_object_id


def owned_key(app, user, ext: str = "jpg", operation_key: UUID | None = None) -> str:
    """Chave do objeto que o servidor emitiria para `user` (tem `id` e `tenant_id`) neste `app`."""
    secret = app.state.settings.object_storage_secret_key.get_secret_value()
    object_id = new_receipt_object_id(secret, user.tenant_id, user.id, operation_key)
    return f"{user.tenant_id}/receipts/{object_id}.{ext}"
