"""Seed das notificações in-app de demonstração (coleção Mongo `notifications`)."""
import asyncio
from collections import Counter
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import Base
from app.db.seed import seed_demo_data
from app.db.seed_notifications import (
    DECIDIDAS_POR_TENANT, NAO_LIDAS_POR_TENANT, build_notifications, save_notifications,
)

TENANT_A = "bc715849-43e7-4ffd-9a02-f1d886be6567"
TENANT_B = "74377a81-dd68-4f36-b2ef-09bbe9db260a"
ADMIN_A = "00000000-0000-0000-0000-000000000101"
COLABORADOR_A = "00000000-0000-0000-0000-000000000103"


class FakeCollection:
    """Só o `update_one(..., upsert=True)` que o seed usa, com `$set` e `$setOnInsert`."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    async def update_one(self, query, update, upsert=False):
        doc = self.docs.get(query["_id"])
        if doc is None:
            doc = self.docs[query["_id"]] = {"_id": query["_id"], **update["$setOnInsert"]}
        doc.update(update["$set"])


async def _build():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await seed_demo_data(session)
        await session.commit()
    async with sessions() as session:
        docs = await build_notifications(session)
    await engine.dispose()
    return docs


def test_seed_notifications_cover_queue_and_recent_decisions():
    docs = asyncio.run(_build())
    by_tenant = {t: [d for d in docs if d["tenant_id"] == t] for t in (TENANT_A, TENANT_B)}

    # Cada viagem na fila vira um aviso para o único admin do tenant.
    submitted_a = [d for d in by_tenant[TENANT_A] if d["kind"] == "viagem_enviada"]
    assert len(submitted_a) == 2 and {d["user_id"] for d in submitted_a} == {ADMIN_A}
    assert len([d for d in by_tenant[TENANT_B] if d["kind"] == "viagem_enviada"]) == 1

    for tenant, mine in by_tenant.items():
        decisions = [d for d in mine if d["kind"] in ("viagem_aprovada", "viagem_rejeitada")]
        assert len(decisions) == DECIDIDAS_POR_TENANT
        assert sum(d["read_at"] is None for d in decisions) == NAO_LIDAS_POR_TENANT
        assert any(d["kind"] == "viagem_rejeitada" for d in decisions), tenant
        assert all(d["read_at"] is None for d in mine if d["kind"] == "viagem_enviada")

    rejected_a = [d for d in by_tenant[TENANT_A] if d["kind"] == "despesa_rejeitada"]
    assert len(rejected_a) == 1 and rejected_a[0]["user_id"] == COLABORADOR_A
    assert all(UUID(d["id"]) and d["title"] and d["body"] for d in docs)


def test_seed_notifications_are_idempotent_and_keep_read_state():
    first, second = asyncio.run(_build()), asyncio.run(_build())
    assert [d["id"] for d in first] == [d["id"] for d in second]
    assert max(Counter(d["id"] for d in first).values()) == 1

    collection = FakeCollection()
    asyncio.run(save_notifications(collection, first))
    stored = len(collection.docs)
    read_id = next(d["id"] for d in first if d["read_at"] is None)
    collection.docs[read_id]["read_at"] = "lida-pelo-usuario"  # o usuário abriu esta notificação
    asyncio.run(save_notifications(collection, second))
    assert len(collection.docs) == stored == len(first)
    assert collection.docs[read_id]["read_at"] == "lida-pelo-usuario"
