from typing import AsyncGenerator
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.postgres.models import User, UserRole
from app.db.repository import BaseRepository
from app.core.middleware.tenant_context import set_tenant_context
from app.infrastructure.settings import get_settings

# ==============================================================================
# MOCK - Sessão do Banco de Dados
# Como a issue não envolve criar a engine principal, criamos um mock simples aqui
# ==============================================================================
settings = get_settings()
engine = create_async_engine(settings.async_database_url)
async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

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

@router.get("/users")
async def list_users_from_tenant(session: AsyncSession = Depends(get_db_session_mock)):
    """
    CRITÉRIO DE ACEITE: Query de entidade multi-tenant sem filtro manual já vem filtrada pelo tenant do token
    """
    repo = UserRepository(User, session)
    # Observe que não usamos `.where(tenant_id=...)` aqui. O repositório faz sozinho.
    result = await session.execute(repo._base_query())
    users = result.scalars().all()
    return {"tenant_id_injetado_via_token": repo._get_tenant_from_context(), "users": users}


@router.get("/users/{user_id}")
async def get_user_by_id(user_id: str, session: AsyncSession = Depends(get_db_session_mock)):
    """
    CRITÉRIO DE ACEITE: Buscar por ID um registro de outro tenant devolve 404 (anti IDOR)
    """
    repo = UserRepository(User, session)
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
    repo = UserRepository(User, session)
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
    await session.commit()
    
    return {
        "mensagem": "Usuário criado. Verifique o tenant salvo em comparação ao enviado.",
        "tenant_enviado_no_payload": malicious_tenant_id,
        "tenant_realmente_salvo_no_banco": new_user.tenant_id
    }
