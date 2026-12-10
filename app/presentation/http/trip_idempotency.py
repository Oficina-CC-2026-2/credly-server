"""Idempotência de `POST /trips` (fila offline do app).

A fila do app reenvia o `POST` quando a resposta se perde; sem uma chave, cada reenvio abriria
uma viagem nova. A chave é única por (tenant, colaborador): `uq_trip_tenant_user_idempotency`.

Decisão sobre corpo diferente: as despesas (`POST /trips/{id}/expenses`) devolvem o recurso
existente sem comparar o corpo. Aqui a mesma chave com outra cidade de origem ou outra data de
início vira `409`: a viagem é o próprio contêiner de todas as despesas, e devolver uma viagem
para outro destino com `200` faria o app registrar despesas na viagem errada sem nenhum aviso.
O `409` carrega `detail` em texto (não a lista de erros de validação do `422`), para o app
distinguir "corrija o formulário" de "gere uma chave nova".
"""
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.postgres.models import Trip
from app.presentation.http.trip_schemas import TripCreate

KEY_REUSED_DETAIL = "Chave de idempotência já usada com outros dados"
CREATE_FAILED_DETAIL = "Não foi possível abrir a viagem"
REPLAYED_HEADER = "Idempotency-Replayed"


async def find_trip_by_key(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, key: UUID
) -> Trip | None:
    """Viagem que este colaborador já abriu com essa chave (outro colaborador nunca entra)."""
    return await db.scalar(
        select(Trip).where(
            Trip.tenant_id == tenant_id,
            Trip.user_id == user_id,
            Trip.idempotency_key == key,
        )
    )


def ensure_same_request(trip: Trip, body: TripCreate) -> None:
    """409 se a chave já abriu uma viagem com outros dados.

    Só compara o que o corpo define (`origin_city`, `start_date`); o resto da viagem muda
    com o ciclo de vida (encerramento, decisão) e não faz parte do pedido.
    """
    if trip.origin_city != body.origin_city or trip.start_date != body.start_date:
        raise HTTPException(status.HTTP_409_CONFLICT, KEY_REUSED_DETAIL)
