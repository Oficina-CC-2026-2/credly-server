"""Testes de integração das histórias da Sprint 4 (S4-02, S4-04, S4-05, S4-06, S4-07)."""
import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import (
    Base,
    Expense,
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    Receipt,
    ReceiptOcrStatus,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.domain.auth import AuthenticatedUser
from app.main import create_app
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.sprint3 import session as sprint3_session
from app.presentation.http.trips import session as trips_session
from fake_receipt_storage import FakeReceiptStorage
from receipt_ownership_support import owned_key


TENANT_A = UUID("1a111111-1111-1111-1111-111111111111")
TENANT_B = UUID("2b222222-2222-2222-2222-222222222222")

USER_COLAB_1 = AuthenticatedUser(id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"), tenant_id=TENANT_A, role="colaborador")
USER_COLAB_2 = AuthenticatedUser(id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"), tenant_id=TENANT_A, role="colaborador")
USER_ADMIN = AuthenticatedUser(id=UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"), tenant_id=TENANT_A, role="admin")
USER_OTHER_TENANT = AuthenticatedUser(id=UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"), tenant_id=TENANT_B, role="colaborador")


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def setup_test_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as db:
        tenant_a = Tenant(id=TENANT_A, name="Empresa A", cnpj="11222333000181", plan="pro", status="ativo")
        tenant_b = Tenant(id=TENANT_B, name="Empresa B", cnpj="45723174000110", plan="free", status="ativo")
        db.add_all([tenant_a, tenant_b])

        cat_food = ExpenseCategory(id=UUID("3a000000-0000-0000-0000-000000000001"), tenant_id=TENANT_A, name="Alimentação", active=True)
        cat_trans = ExpenseCategory(id=UUID("3b000000-0000-0000-0000-000000000002"), tenant_id=TENANT_A, name="Transporte", active=True)
        cat_inactive = ExpenseCategory(id=UUID("3c000000-0000-0000-0000-000000000003"), tenant_id=TENANT_A, name="Inativa", active=False)
        db.add_all([cat_food, cat_trans, cat_inactive])

        policy = ReimbursementPolicy(
            id=uuid4(),
            tenant_id=TENANT_A,
            nome="Política Padrão",
            versao=1,
            vigente_desde=date(2026, 1, 1),
            ativa=True,
        )
        db.add(policy)
        await db.flush()

        rule1 = PolicyRule(
            id=uuid4(),
            policy_id=policy.id,
            category_id=cat_food.id,
            tipo=PolicyRuleType.limite_por_despesa,
            valor=Decimal("100.00"),
            unidade="BRL",
        )
        rule2 = PolicyRule(
            id=uuid4(),
            policy_id=policy.id,
            category_id=cat_food.id,
            tipo=PolicyRuleType.comprovante_obrigatorio,
            valor=Decimal("50.00"),
            unidade="BRL",
        )
        db.add_all([rule1, rule2])
        await db.commit()

    return engine, session_factory


def make_client(session_factory, current_user: AuthenticatedUser):
    app = create_app()
    app.state.receipt_storage = FakeReceiptStorage()

    async def get_user_override():
        return current_user

    async def get_session_override():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_current_user] = get_user_override
    app.dependency_overrides[trips_session] = get_session_override
    app.dependency_overrides[sprint3_session] = get_session_override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.anyio
async def test_s4_02_create_and_list_trips():
    engine, session_factory = await setup_test_db()

    client_user1 = make_client(session_factory, USER_COLAB_1)
    client_user2 = make_client(session_factory, USER_COLAB_2)
    client_admin = make_client(session_factory, USER_ADMIN)
    client_other = make_client(session_factory, USER_OTHER_TENANT)

    # 1. Criação de viagem com sucesso
    resp = await client_user1.post("/trips", json={"origin_city": "Curitiba", "start_date": "2026-10-20"})
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["origin_city"] == "Curitiba"
    assert data["status"] == "aberta"
    assert data["user_id"] == str(USER_COLAB_1.id)
    assert data["tenant_id"] == str(TENANT_A)
    trip_id = data["id"]

    # 2. Rejeição de campos extras (extra forbid)
    resp_err = await client_user1.post("/trips", json={"origin_city": "SP", "start_date": "2026-10-20", "extra": 123})
    assert resp_err.status_code == 422

    # 3. User 2 cria outra viagem
    resp2 = await client_user2.post("/trips", json={"origin_city": "Florianópolis", "start_date": "2026-10-22"})
    assert resp2.status_code == 201

    # 4. Listagem: User 1 vê apenas a sua
    list1 = await client_user1.get("/trips")
    assert list1.status_code == 200
    assert list1.json()["total"] == 1
    assert list1.json()["items"][0]["id"] == trip_id

    # 5. Listagem: Admin vê as viagens de todo o tenant
    list_admin = await client_admin.get("/trips")
    assert list_admin.status_code == 200
    assert list_admin.json()["total"] == 2

    # 6. Listagem: Outro tenant não vê nada
    list_other = await client_other.get("/trips")
    assert list_other.status_code == 200
    assert list_other.json()["total"] == 0

    # 7. Detalhes: User 1 consulta a própria viagem
    det1 = await client_user1.get(f"/trips/{trip_id}")
    assert det1.status_code == 200
    assert det1.json()["id"] == trip_id
    assert det1.json()["total"] == "0.00"

    # 8. Detalhes: User 2 tenta consultar viagem do User 1 -> 404 (IDOR)
    det2 = await client_user2.get(f"/trips/{trip_id}")
    assert det2.status_code == 404

    # 9. Detalhes: Admin pode consultar viagem do User 1
    det_adm = await client_admin.get(f"/trips/{trip_id}")
    assert det_adm.status_code == 200

    await engine.dispose()


@pytest.mark.anyio
async def test_s4_04_create_expenses_and_policy_evaluation():
    engine, session_factory = await setup_test_db()
    client_user1 = make_client(session_factory, USER_COLAB_1)

    # Cria viagem aberta
    resp = await client_user1.post("/trips", json={"origin_city": "Brasília", "start_date": "2026-10-20"})
    trip_id = resp.json()["id"]
    food_cat = "3a000000-0000-0000-0000-000000000001"

    # 1. Despesa dentro da política com nota fiscal
    key1 = owned_key(client_user1._transport.app, USER_COLAB_1)
    resp_exp1 = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": food_cat,
            "amount": "45.00",
            "expense_date": "2026-10-21",
            "object_key": key1,
            "has_receipt": True,
        },
    )
    assert resp_exp1.status_code == 201, resp_exp1.text
    data1 = resp_exp1.json()
    assert data1["policy_status"] == "conforme"
    assert data1["ocr_status"] == "pendente"
    assert data1["receipt"]["object_key"] == key1
    exp1_id = data1["id"]

    # 2. Despesa acima do limite de R$ 100,00 -> alerta
    key2 = owned_key(client_user1._transport.app, USER_COLAB_1)
    resp_exp2 = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": food_cat,
            "amount": "120.00",
            "expense_date": "2026-10-21",
            "object_key": key2,
            "has_receipt": True,
        },
    )
    assert resp_exp2.status_code == 201
    data2 = resp_exp2.json()
    assert data2["policy_status"] == "alerta"
    assert any("limite" in r.lower() for r in data2["policy_reasons"])

    # 3. Despesa acima de R$ 50 sem nota fiscal -> violação de comprovante obrigatório
    resp_exp3 = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": food_cat,
            "amount": "60.00",
            "expense_date": "2026-10-21",
            "has_receipt": False,
        },
    )
    assert resp_exp3.status_code == 201
    data3 = resp_exp3.json()
    assert data3["policy_status"] == "violacao"
    assert any("comprovante" in r.lower() for r in data3["policy_reasons"])

    # 4. Reutilização de object_key -> 409
    resp_dup = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": food_cat,
            "amount": "20.00",
            "expense_date": "2026-10-21",
            "object_key": key1,
            "has_receipt": True,
        },
    )
    assert resp_dup.status_code == 409

    # 5. Data antes do início da viagem -> 422
    resp_date_err = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": food_cat,
            "amount": "20.00",
            "expense_date": "2026-10-15",
            "has_receipt": False,
        },
    )
    assert resp_date_err.status_code == 422

    # 6. Categoria inativa -> 422
    resp_inact = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={
            "category_id": "3c000000-0000-0000-0000-000000000003",
            "amount": "20.00",
            "expense_date": "2026-10-21",
            "has_receipt": False,
        },
    )
    assert resp_inact.status_code == 422

    # 7. Consulta dos detalhes da viagem traz os totais agregados por categoria
    det = await client_user1.get(f"/trips/{trip_id}")
    assert det.status_code == 200
    det_data = det.json()
    assert det_data["total"] == "225.00"
    assert len(det_data["expenses"]) == 3
    assert det_data["totals_by_category"][0]["category_name"] == "Alimentação"
    assert det_data["totals_by_category"][0]["total"] == "225.00"

    await engine.dispose()


@pytest.mark.anyio
async def test_s4_05_update_and_delete_expense():
    engine, session_factory = await setup_test_db()
    client_user1 = make_client(session_factory, USER_COLAB_1)
    client_user2 = make_client(session_factory, USER_COLAB_2)

    # Cria viagem e despesa
    t_resp = await client_user1.post("/trips", json={"origin_city": "Rio de Janeiro", "start_date": "2026-10-20"})
    trip_id = t_resp.json()["id"]
    food_cat = "3a000000-0000-0000-0000-000000000001"

    e_resp = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={"category_id": food_cat, "amount": "40.00", "expense_date": "2026-10-21", "has_receipt": False},
    )
    exp_id = e_resp.json()["id"]

    # 1. Update de valor (aumenta para 110, gerando violação)
    up_resp = await client_user1.patch(f"/expenses/{exp_id}", json={"amount": "110.00"})
    assert up_resp.status_code == 200
    assert up_resp.json()["amount"] == "110.00"
    assert up_resp.json()["policy_status"] == "violacao"

    # 2. Outro usuário não pode editar -> 404
    up_user2 = await client_user2.patch(f"/expenses/{exp_id}", json={"amount": "20.00"})
    assert up_user2.status_code == 404

    # 3. Outro usuário não pode deletar -> 404
    del_user2 = await client_user2.delete(f"/expenses/{exp_id}")
    assert del_user2.status_code == 404

    # 4. User 1 deleta a própria despesa -> 204
    del_user1 = await client_user1.delete(f"/expenses/{exp_id}")
    assert del_user1.status_code == 204

    # 5. Despesa não existe mais
    up_again = await client_user1.patch(f"/expenses/{exp_id}", json={"amount": "50.00"})
    assert up_again.status_code == 404

    await engine.dispose()


@pytest.mark.anyio
async def test_s4_06_s4_07_close_trip():
    engine, session_factory = await setup_test_db()
    client_user1 = make_client(session_factory, USER_COLAB_1)

    t_resp = await client_user1.post("/trips", json={"origin_city": "Belo Horizonte", "start_date": "2026-10-20"})
    trip_id = t_resp.json()["id"]
    food_cat = "3a000000-0000-0000-0000-000000000001"

    await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={"category_id": food_cat, "amount": "50.00", "expense_date": "2026-10-21", "has_receipt": False},
    )

    # 1. Encerra a viagem (S4-06)
    close_resp = await client_user1.patch(f"/trips/{trip_id}/close", json={"end_date": "2026-10-24"})
    assert close_resp.status_code == 200, close_resp.text
    close_data = close_resp.json()
    assert close_data["status"] == "aguardando_aprovacao"
    assert close_data["end_date"] == "2026-10-24"
    assert close_data["summary"]["total"] == "50.00"
    assert close_data["summary"]["expense_count"] == 1

    # 2. Tentar encerrar novamente -> 409
    close_again = await client_user1.patch(f"/trips/{trip_id}/close", json={})
    assert close_again.status_code == 409

    # 3. Tentar adicionar despesa em viagem encerrada -> 409
    add_exp = await client_user1.post(
        f"/trips/{trip_id}/expenses",
        json={"category_id": food_cat, "amount": "30.00", "expense_date": "2026-10-22", "has_receipt": False},
    )
    assert add_exp.status_code == 409

    # 4. Tentar fechar com data anterior à de início -> 422
    t2_resp = await client_user1.post("/trips", json={"origin_city": "Recife", "start_date": "2026-10-20"})
    t2_id = t2_resp.json()["id"]
    err_close = await client_user1.patch(f"/trips/{t2_id}/close", json={"end_date": "2026-10-18"})
    assert err_close.status_code == 422

    await engine.dispose()


@pytest.mark.anyio
async def test_collaborator_can_list_categories():
    """Garante que o colaborador tem acesso a GET /categories (desbloqueia o app mobile)."""
    engine, session_factory = await setup_test_db()
    client_colab = make_client(session_factory, USER_COLAB_1)
    resp = await client_colab.get("/categories")
    assert resp.status_code == 200
    names = [c["name"] for c in resp.json()]
    assert "Alimentação" in names
    assert "Transporte" in names

    await engine.dispose()
