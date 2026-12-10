"""Idempotência de `POST /trips` (fila offline do app).

Contrato (ver `docs/idempotencia-offline.md`): `idempotency_key` opcional; a mesma chave, pelo mesmo
colaborador do mesmo tenant, devolve `200` + `Idempotency-Replayed: true` + a viagem original (estado
atual) em vez de abrir outra; a mesma chave com outros dados é `409`; a chave é por (tenant,
colaborador).

Roda com SQLite em memória por padrão e com o PostgreSQL real (RLS, `api_user`) quando
`S503_REAL_DATABASES=1`. A corrida e a restrição única só fazem sentido no Postgres e ficam
marcadas para ele.
"""
import asyncio
import os
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import Base, Tenant, Trip, TripStatus, User, UserRole
from app.db.session import async_session_factory
from app.db.session import engine as tenant_engine
from app.domain.auth import AuthenticatedUser
from app.infrastructure.settings import get_settings
from app.main import create_app
from app.presentation.http import trip_idempotency
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.trips import session as trips_session

pytestmark = pytest.mark.anyio

REAL_DATABASES = os.getenv("S503_REAL_DATABASES") == "1"
only_postgres = pytest.mark.skipif(not REAL_DATABASES, reason="Exige PostgreSQL real (S503_REAL_DATABASES=1)")

KEY = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
BODY = {"origin_city": "Brasília", "start_date": "2026-10-20"}
REPLAYED = "idempotency-replayed"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def cnpj_for(value: UUID) -> str:
    return f"{value.int % 10**14:014d}"


@pytest.fixture
async def world():
    """Dois tenants (A com dois colaboradores e um admin, B com um colaborador), criados pelo dono."""
    if REAL_DATABASES:
        engine = create_async_engine(get_settings().async_database_url)
        app_sessions = async_session_factory  # api_user + RLS, como a produção
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        app_sessions = None
    owner_sessions = async_sessionmaker(engine, expire_on_commit=False)
    if app_sessions is None:
        app_sessions = owner_sessions

    tenant_a, tenant_b = uuid4(), uuid4()
    users = {
        "ana": AuthenticatedUser(id=uuid4(), tenant_id=tenant_a, role="colaborador"),
        "bia": AuthenticatedUser(id=uuid4(), tenant_id=tenant_a, role="colaborador"),
        "gil": AuthenticatedUser(id=uuid4(), tenant_id=tenant_a, role="admin"),
        "cid": AuthenticatedUser(id=uuid4(), tenant_id=tenant_b, role="colaborador"),
    }
    async with owner_sessions.begin() as db:
        for tenant_id, name in ((tenant_a, "Empresa A"), (tenant_b, "Empresa B")):
            db.add(Tenant(id=tenant_id, name=name, cnpj=cnpj_for(tenant_id), plan="pro", status="ativo"))
        await db.flush()
        for label, user in users.items():
            db.add(User(
                id=user.id, tenant_id=user.tenant_id, name=label.capitalize(),
                email=f"{label}-{user.id.hex[:8]}@trip-idempotency.test",
                hashed_password="fixture", role=UserRole(user.role),
            ))

    clients: list[AsyncClient] = []

    def client(label: str) -> AsyncClient:
        user = users[label]
        app = create_app()
        app.dependency_overrides[get_current_user] = lambda: user
        if not REAL_DATABASES:
            async def sqlite_session():
                async with app_sessions() as db:
                    yield db

            app.dependency_overrides[trips_session] = sqlite_session
        http = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        clients.append(http)
        return http

    async def trips_with_key(label: str | None, key: str = KEY) -> list[Trip]:
        async with owner_sessions() as db:
            query = select(Trip).where(Trip.idempotency_key == UUID(key))
            if label is not None:
                query = query.where(Trip.user_id == users[label].id)
            else:
                query = query.where(Trip.tenant_id.in_([tenant_a, tenant_b]))
            return list((await db.scalars(query)).all())

    async def trip_count() -> int:
        async with owner_sessions() as db:
            return await db.scalar(
                select(func.count()).select_from(Trip).where(Trip.tenant_id.in_([tenant_a, tenant_b]))
            )

    try:
        yield SimpleNamespace(
            client=client, users=users, owner_sessions=owner_sessions, tenants=(tenant_a, tenant_b),
            trips_with_key=trips_with_key, trip_count=trip_count,
        )
    finally:
        for http in clients:
            await http.aclose()
        async with owner_sessions.begin() as db:
            await db.execute(delete(Trip).where(Trip.tenant_id.in_([tenant_a, tenant_b])))
            await db.execute(delete(User).where(User.tenant_id.in_([tenant_a, tenant_b])))
            await db.execute(delete(Tenant).where(Tenant.id.in_([tenant_a, tenant_b])))
        if REAL_DATABASES:
            await tenant_engine.dispose()
        await engine.dispose()


def with_key(key=KEY, **changes):
    return {**BODY, "idempotency_key": key, **changes}


async def test_first_post_with_key_creates_the_trip_and_stores_the_key(world):
    response = await world.client("ana").post("/trips", json=with_key())

    assert response.status_code == 201, response.text
    assert REPLAYED not in response.headers
    body = response.json()
    assert body["origin_city"] == "Brasília" and body["status"] == "aberta"
    assert body["user_id"] == str(world.users["ana"].id)
    assert "idempotency_key" not in body  # a chave é do pedido, não faz parte da viagem devolvida
    [stored] = await world.trips_with_key("ana")
    assert str(stored.id) == body["id"] and stored.idempotency_key == UUID(KEY)


async def test_repeating_the_same_key_returns_the_original_trip_without_creating_another(world):
    ana = world.client("ana")
    first = await ana.post("/trips", json=with_key())
    again = await ana.post("/trips", json=with_key())
    third = await ana.post("/trips", json=with_key())

    assert first.status_code == 201
    for replay in (again, third):
        assert replay.status_code == 200, replay.text
        assert replay.headers[REPLAYED] == "true"
        assert replay.json() == first.json()  # mesmo corpo do 201
    assert len(await world.trips_with_key("ana")) == 1
    assert await world.trip_count() == 1


async def test_replay_returns_the_current_state_of_a_trip_that_already_changed(world):
    ana = world.client("ana")
    first = (await ana.post("/trips", json=with_key())).json()
    decided_at = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
    async with world.owner_sessions.begin() as db:
        trip = await db.get(Trip, UUID(first["id"]))
        trip.status = TripStatus.aprovada
        trip.end_date = date(2026, 10, 25)
        trip.decided_at = decided_at
        trip.decided_by_user_id = world.users["gil"].id

    replay = await ana.post("/trips", json=with_key())

    assert replay.status_code == 200 and replay.headers[REPLAYED] == "true"
    body = replay.json()
    assert body["id"] == first["id"]
    assert body["status"] == "aprovada"
    assert body["end_date"] == "2026-10-25"
    assert body["decided_by"] == {"id": str(world.users["gil"].id), "name": "Gil"}
    assert body["decided_at"] is not None
    assert len(await world.trips_with_key("ana")) == 1


async def test_without_a_key_every_post_creates_a_trip(world):
    ana = world.client("ana")
    first = await ana.post("/trips", json=BODY)
    second = await ana.post("/trips", json=BODY)
    explicit_null = await ana.post("/trips", json={**BODY, "idempotency_key": None})

    assert [r.status_code for r in (first, second, explicit_null)] == [201, 201, 201]
    assert len({r.json()["id"] for r in (first, second, explicit_null)}) == 3
    assert all(REPLAYED not in r.headers for r in (first, second, explicit_null))
    assert await world.trip_count() == 3


@pytest.mark.parametrize("changes", [
    {"origin_city": "Curitiba"},
    {"start_date": "2026-10-21"},
    {"origin_city": "Curitiba", "start_date": "2026-11-01"},
])
async def test_same_key_with_different_data_is_a_clear_conflict_and_changes_nothing(world, changes):
    ana = world.client("ana")
    original = (await ana.post("/trips", json=with_key())).json()

    response = await ana.post("/trips", json=with_key(**changes))

    assert response.status_code == 409, response.text
    assert response.json() == {"detail": "Chave de idempotência já usada com outros dados"}
    assert REPLAYED not in response.headers
    [stored] = await world.trips_with_key("ana")
    assert str(stored.id) == original["id"]
    assert (stored.origin_city, stored.start_date) == ("Brasília", date(2026, 10, 20))
    assert await world.trip_count() == 1


async def test_whitespace_around_the_city_is_not_a_different_body(world):
    ana = world.client("ana")
    first = await ana.post("/trips", json=with_key())
    replay = await ana.post("/trips", json=with_key(origin_city="  Brasília  "))

    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]


async def test_the_key_is_per_collaborator_and_per_tenant(world):
    ana = (await world.client("ana").post("/trips", json=with_key())).json()
    bia = await world.client("bia").post("/trips", json=with_key())  # mesmo tenant, outro colaborador
    cid = await world.client("cid").post("/trips", json=with_key())  # outro tenant
    gil = await world.client("gil").post("/trips", json=with_key())  # admin do mesmo tenant

    for label, response in (("bia", bia), ("cid", cid), ("gil", gil)):
        assert response.status_code == 201, (label, response.text)
        assert REPLAYED not in response.headers
        assert response.json()["id"] != ana["id"]
        assert response.json()["user_id"] == str(world.users[label].id)
    assert len({r.json()["id"] for r in (bia, cid, gil)} | {ana["id"]}) == 4

    # Cada um repete a própria chave e recebe a própria viagem, nunca a de outro.
    for label, original in (("ana", ana), ("bia", bia.json()), ("cid", cid.json()), ("gil", gil.json())):
        replay = await world.client(label).post("/trips", json=with_key())
        assert replay.status_code == 200 and replay.json()["id"] == original["id"]
    assert len(await world.trips_with_key(None)) == 4


async def test_the_key_of_another_collaborator_with_different_data_is_not_a_conflict(world):
    await world.client("ana").post("/trips", json=with_key())

    response = await world.client("bia").post("/trips", json=with_key(origin_city="Recife"))

    assert response.status_code == 201  # nem sequer percebe que a chave existe para a Ana


@pytest.mark.parametrize("bad_key", [
    "not-a-uuid", "", "   ", 123, 12.5, True, [], {}, "7c9e6679-7425-40de-944b-e07fc1f90ae", f"{KEY}0",
])
async def test_invalid_key_is_a_validation_error_and_creates_nothing(world, bad_key):
    response = await world.client("ana").post("/trips", json=with_key(key=bad_key))

    assert response.status_code == 422, response.text
    assert "idempotency_key" in str(response.json()["detail"])
    assert await world.trip_count() == 0


async def test_the_key_is_normalised_to_a_uuid_before_the_comparison(world):
    ana = world.client("ana")
    first = await ana.post("/trips", json=with_key())

    upper = await ana.post("/trips", json=with_key(key=KEY.upper()))
    compact = await ana.post("/trips", json=with_key(key=KEY.replace("-", "")))

    for replay in (upper, compact):
        assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    assert await world.trip_count() == 1


async def test_unknown_fields_are_still_rejected(world):
    response = await world.client("ana").post("/trips", json={**with_key(), "user_id": str(uuid4())})
    assert response.status_code == 422
    assert await world.trip_count() == 0


async def test_lost_race_on_the_unique_constraint_returns_the_winner_as_a_replay(world, monkeypatch):
    """O pré-teste não viu a viagem (o outro commit ainda não era visível): o commit bate na
    restrição única, e o servidor devolve a viagem vencedora em vez de 500 ou de uma segunda."""
    ana = world.client("ana")
    winner = (await ana.post("/trips", json=with_key())).json()
    real_find = trip_idempotency.find_trip_by_key
    calls = []

    async def blind_precheck(db, tenant_id, user_id, key):
        calls.append(key)
        return None if len(calls) == 1 else await real_find(db, tenant_id, user_id, key)

    monkeypatch.setattr(trip_idempotency, "find_trip_by_key", blind_precheck)

    response = await ana.post("/trips", json=with_key())

    assert len(calls) == 2  # pré-teste cego, depois a busca depois do rollback
    assert response.status_code == 200, response.text
    assert response.headers[REPLAYED] == "true"
    assert response.json()["id"] == winner["id"]
    assert len(await world.trips_with_key("ana")) == 1


async def test_lost_race_with_different_data_is_a_conflict(world, monkeypatch):
    ana = world.client("ana")
    await ana.post("/trips", json=with_key())
    real_find = trip_idempotency.find_trip_by_key
    calls = []

    async def blind_precheck(db, tenant_id, user_id, key):
        calls.append(key)
        return None if len(calls) == 1 else await real_find(db, tenant_id, user_id, key)

    monkeypatch.setattr(trip_idempotency, "find_trip_by_key", blind_precheck)

    response = await ana.post("/trips", json=with_key(origin_city="Recife"))

    assert response.status_code == 409
    assert response.json() == {"detail": "Chave de idempotência já usada com outros dados"}
    assert len(await world.trips_with_key("ana")) == 1


async def test_integrity_error_without_a_key_is_not_swallowed(world, monkeypatch):
    """Sem chave não há replay possível: um erro de integridade continua sendo erro."""
    async def failing_commit(self):
        raise IntegrityError("INSERT", {}, Exception("falha simulada"))

    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.commit", failing_commit)
    with pytest.raises(IntegrityError):
        await world.client("ana").post("/trips", json=BODY)


@only_postgres
async def test_simultaneous_posts_with_the_same_key_create_one_trip(world, monkeypatch):
    """Todos os pedidos passam pelo pré-teste (nenhuma viagem ainda) antes de qualquer commit:
    um vence a restrição única e os outros recebem a mesma viagem como replay."""
    attempts = 6
    real_find = trip_idempotency.find_trip_by_key
    arrived = 0
    everyone_checked = asyncio.Event()

    async def synchronised_precheck(db, tenant_id, user_id, key):
        nonlocal arrived
        found = await real_find(db, tenant_id, user_id, key)
        if found is None and not everyone_checked.is_set():
            arrived += 1
            if arrived == attempts:
                everyone_checked.set()
            await asyncio.wait_for(everyone_checked.wait(), timeout=20)
        return found

    monkeypatch.setattr(trip_idempotency, "find_trip_by_key", synchronised_precheck)
    clients = [world.client("ana") for _ in range(attempts)]

    responses = await asyncio.gather(*(c.post("/trips", json=with_key()) for c in clients))

    assert sorted(r.status_code for r in responses) == [200] * (attempts - 1) + [201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert [r.headers.get(REPLAYED) for r in responses].count("true") == attempts - 1
    created = next(r for r in responses if r.status_code == 201)
    assert all(r.json() == created.json() for r in responses)
    assert len(await world.trips_with_key("ana")) == 1


@only_postgres
async def test_simultaneous_posts_from_different_collaborators_each_create_their_trip(world):
    responses = await asyncio.gather(*(world.client(label).post("/trips", json=with_key())
                                       for label in ("ana", "bia", "cid", "gil")))

    assert [r.status_code for r in responses] == [201, 201, 201, 201]
    assert len({r.json()["id"] for r in responses}) == 4


def test_unique_constraint_is_declared_on_the_model():
    constraints = {c.name: c for c in Trip.__table__.constraints}
    declared = constraints["uq_trip_tenant_user_idempotency"]
    assert [column.name for column in declared.columns] == ["tenant_id", "user_id", "idempotency_key"]
    assert Trip.__table__.c.idempotency_key.nullable is True


@only_postgres
async def test_postgres_enforces_the_constraint_per_tenant_and_collaborator(world):
    ana, bia = world.users["ana"], world.users["bia"]
    key = uuid4()

    def trip(user, **extra):
        return Trip(id=uuid4(), tenant_id=user.tenant_id, user_id=user.id, origin_city="X",
                    start_date=date(2026, 10, 20), status=TripStatus.aberta, **extra)

    async with world.owner_sessions.begin() as db:
        constraint = await db.scalar(text(
            "SELECT string_agg(a.attname, ',' ORDER BY k.ord) FROM pg_constraint c "
            "JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord) ON true "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
            "WHERE c.conname = 'uq_trip_tenant_user_idempotency' AND c.contype = 'u'"
        ))
        assert constraint == "tenant_id,user_id,idempotency_key"
        db.add_all([trip(ana, idempotency_key=key), trip(bia, idempotency_key=key),
                    trip(ana), trip(ana)])  # outro colaborador com a mesma chave e NULL repetido: permitidos
    with pytest.raises(IntegrityError):
        async with world.owner_sessions.begin() as db:
            db.add(trip(ana, idempotency_key=key))


def test_offline_contract_doc_for_the_app_exists_and_covers_the_three_operations():
    doc = Path("docs/idempotencia-offline.md").read_text(encoding="utf-8")
    for promise in ("POST /trips", "POST /trips/{id}/expenses", "POST /uploads/receipts",
                    "Idempotency-Replayed", "409", "422", "uma única vez por item pendente"):
        assert promise in doc, promise
