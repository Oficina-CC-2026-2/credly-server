"""Rotas sintéticas só para os testes de isolamento multi-tenant (S1-06/S1-08).

Ficam em tests/ de propósito: a aplicação nunca as registra. Os testes as incluem
em instâncias próprias do FastAPI, então elas não existem na API nem no OpenAPI.
"""
from typing import AsyncGenerator
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, ConfigDict
from uuid import UUID

from app.core.middleware.tenant_context import set_tenant_context, tenant_context
from app.db.postgres.models import User, UserRole
from app.db.repository import BaseRepository
from app.infrastructure.settings import get_settings
from app.db.session import async_session_factory

settings = get_settings()

async def get_db_session_mock() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        yield session

# ==============================================================================
# ROUTER DE TESTES PARA ISSUE S1-06
# Toda rota aqui passa pelo middleware mockado de extrair o JWT e setar o contexto
# ==============================================================================
router = APIRouter(
    prefix="/test-s1-06",
    tags=["Teste Issue S1-06 (Multi-tenant)"],
    dependencies=[Depends(set_tenant_context)]
)

class UserRepository(BaseRepository[User]):
    pass


class ProbeUserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID | None
    name: str
    email: str
    role: UserRole
    is_active: bool


class ProbeUserListResponse(BaseModel):
    tenant_id_injetado_via_token: str | None
    users: list[ProbeUserResponse]

@router.get("/users", response_model=ProbeUserListResponse)
async def list_users_from_tenant(session: AsyncSession = Depends(get_db_session_mock)):
    """
    CRITÉRIO DE ACEITE: Query de entidade multi-tenant sem filtro manual já vem filtrada pelo tenant do token
    """
    repo = BaseRepository(User, session)
    # Observe que não usamos `.where(tenant_id=...)` aqui. O repositório faz sozinho.
    result = await session.execute(repo._base_query())
    users = result.scalars().all()
    return {"tenant_id_injetado_via_token": repo._get_tenant_from_context(), "users": users}


@router.get("/users/{user_id}", response_model=ProbeUserResponse)
async def get_user_by_id(user_id: str, session: AsyncSession = Depends(get_db_session_mock)):
    """
    CRITÉRIO DE ACEITE: Buscar por ID um registro de outro tenant devolve 404 (anti IDOR)
    """
    repo = BaseRepository(User, session)
    return await repo.get_by_id(user_id)


@router.post("/users")
async def create_user_with_malicious_payload(
    malicious_tenant_id: str,
    session: AsyncSession = Depends(get_db_session_mock)
):
    """
    CRITÉRIO DE ACEITE: tenant_id no body é ignorado em favor do token
    Simulando um body que tenta forçar a criação no tenant recebido por parâmetro.
    """
    repo = BaseRepository(User, session)
    import uuid
    random_id = str(uuid.uuid4())[:8]
    payload = {
        "name": "Hacker da Silva",
        "email": f"hacker_{random_id}@email.com",
        "hashed_password": "123",
        "role": UserRole.colaborador,
        "tenant_id": malicious_tenant_id # Tentativa de injeção
    }

    new_user = await repo.create(payload)
    await session.flush()
    persisted_tenant_id = new_user.tenant_id
    # This is a security probe, not application data. Roll it back so repeated
    # test runs do not pollute the development database.
    await session.rollback()

    return {
        "mensagem": "Isolamento validado sem persistir o usuário de teste.",
        "tenant_enviado_no_payload": malicious_tenant_id,
        "tenant_realmente_salvo_no_banco": persisted_tenant_id,
    }
