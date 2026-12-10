"""Exportação contábil em streaming: períodos grandes são lidos por cursor, em blocos.

Antes, a rota montava todas as linhas na memória antes de responder. Agora lê do banco em blocos de
`EXPORT_BATCH_SIZE` linhas, ordenados por (data da despesa, id), e envia o CSV/JSON em partes. O corpo
e o contrato (colunas, separadores, BOM, array JSON) são os mesmos; o que muda é a forma de ler e de
enviar. O Postgres real roda com `S503_REAL_DATABASES=1`.
"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.db.postgres.models import Expense, Trip, TripStatus, User, UserRole
from app.presentation.http import payments
from app.presentation.http.payments import session as payments_session
from test_payments_accounting import (
    CSV_HEADER,
    csv_rows,
    export_url,
    payments_scenario,
    run,
)
from test_s5_03_ocr_persistence import anyio_backend, case, client  # noqa: F401
from trip_flow_support import TENANT_A, trip_spec

BIG_PERIOD = [
    # varias despesas no mesmo dia (empata a data e exige o id como desempate) e dias diferentes
    ("registrada", "conforme", "10.00"), ("registrada", "conforme", "11.00"),
    ("registrada", "conforme", "12.00"), ("registrada", "conforme", "13.00"),
    ("registrada", "conforme", "14.00"), ("registrada", "conforme", "15.00"),
    ("registrada", "conforme", "16.00"),
]


async def big_scenario():
    s = await payments_scenario(trips={
        "big": trip_spec(status=TripStatus.aprovada, city="Brasília", expenses=BIG_PERIOD),
        "second": trip_spec(status=TripStatus.aprovada, city="Recife",
                            expenses=[("registrada", "conforme", "99.00")] * 4),
    })
    async with s.sessions() as db:
        ids = list(await db.scalars(select(Expense.id).order_by(Expense.id)))
        for index, expense_id in enumerate(ids):
            # 3 datas, com vários registros em cada uma
            day = date(2026, 11, 2 + (index % 3))
            await db.execute(update(Expense).where(Expense.id == expense_id).values(expense_date=day))
        await db.commit()
    return s


async def expected_order(s):
    async with s.sessions() as db:
        rows = (await db.execute(
            select(Expense.expense_date, Expense.id, Expense.amount)
            .where(Expense.status != "rejeitada").order_by(Expense.expense_date, Expense.id)
        )).all()
    return [f"{amount:.2f}" for _, _, amount in rows]


@pytest.mark.parametrize("size", [1, 2, 3, 5, 11, 12, 1000])
def test_csv_in_blocks_has_every_row_once_in_cursor_order(monkeypatch, size):
    async def scenario():
        s = await big_scenario()
        expected = await expected_order(s)
        assert len(expected) == 11
        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", size)
        response = await s.client.get(export_url(decimal_separator="."))
        assert response.status_code == 200
        text = response.content.decode("utf-8-sig")
        assert text.count(";".join(CSV_HEADER)) == 1  # cabeçalho uma vez só, com o BOM antes dele
        assert response.content.startswith(b"\xef\xbb\xbf")
        rows = csv_rows(response)
        assert [row["amount"] for row in rows] == expected
        dates = [row["expense_date"] for row in rows]
        assert dates == sorted(dates)
        await s.close()

    run(scenario())


@pytest.mark.parametrize("size", [1, 4, 11, 12])
def test_json_in_blocks_is_the_same_array_as_one_big_read(monkeypatch, size):
    async def scenario():
        s = await big_scenario()
        whole = (await s.client.get(export_url(format="json"))).json()
        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", size)
        response = await s.client.get(export_url(format="json"))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        parts = response.json()
        assert isinstance(parts, list) and len(parts) == 11
        assert parts == whole  # mesmas linhas, mesma ordem
        assert [item["expense_date"] for item in parts] == sorted(item["expense_date"] for item in parts)
        await s.close()

    run(scenario())


def test_each_read_is_bounded_by_the_block_size(monkeypatch):
    async def scenario():
        s = await big_scenario()
        sizes: list[int] = []
        original = payments._latest_batches

        async def spy(db, tenant_id, trip_ids):
            sizes.append(len(trip_ids))
            return await original(db, tenant_id, trip_ids)

        monkeypatch.setattr(payments, "_latest_batches", spy)
        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", 3)
        assert (await s.client.get(export_url())).status_code == 200
        assert len(sizes) == 4 and all(size <= 2 for size in sizes)  # 3+3+3+2 linhas, 2 viagens
        await s.close()

    run(scenario())


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_period_without_expenses_still_answers_a_valid_file(fmt):
    async def scenario():
        s = await payments_scenario()
        response = await s.client.get(export_url(
            format=fmt, start_date="2025-01-01", end_date="2025-01-31"))
        assert response.status_code == 200
        if fmt == "json":
            assert response.content == b"[]"
        else:
            assert response.content.decode("utf-8-sig").strip() == ";".join(CSV_HEADER)
        await s.close()

    run(scenario())


def test_streamed_body_has_no_content_length_and_leaves_in_one_part_per_block(monkeypatch):
    async def scenario():
        s = await big_scenario()
        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", 3)
        async with s.client.stream("GET", export_url()) as response:
            assert response.status_code == 200
            assert "content-length" not in response.headers
            await response.aread()
        # O transporte do teste junta o corpo; as partes de verdade saem do gerador (aqui sem rede).
        async with s.sessions() as db:
            filters = [Expense.tenant_id == TENANT_A, Expense.status != "rejeitada",
                       Trip.status == TripStatus.aprovada]
            blocks = [rows async for rows in payments._export_chunks(db, TENANT_A, filters)]
            assert [len(rows) for rows in blocks] == [3, 3, 3, 2]
            parts = [
                part async for part in payments._csv_stream(
                    blocks[0], _aiter(blocks[1:]), separator=";", decimal_separator=",", bom=True)
            ]
        assert len(parts) == 5  # cabeçalho (com o BOM) + um pedaço por bloco (4)
        assert parts[0].startswith("\ufeff") and parts[0].count("\r\n") == 1
        assert sum(part.count("\r\n") for part in parts) == 12
        await s.close()

    run(scenario())


async def _aiter(items):
    for item in items:
        yield item


def test_database_failure_before_the_first_block_is_an_http_error_not_a_partial_200(monkeypatch):
    async def scenario():
        s = await big_scenario()

        async def broken(db, tenant_id, filters):
            raise RuntimeError("banco indisponível")
            yield []  # pragma: no cover

        monkeypatch.setattr(payments, "_export_chunks", broken)
        with pytest.raises(RuntimeError):
            await s.client.get(export_url())
        await s.close()

    run(scenario())


def test_failure_in_the_middle_of_the_stream_is_logged_and_aborts(monkeypatch, caplog):
    async def scenario():
        s = await big_scenario()
        original = payments._export_chunks

        async def flaky(db, tenant_id, filters):
            count = 0
            async for rows in original(db, tenant_id, filters):
                count += 1
                if count == 2:
                    raise RuntimeError("conexão caiu no bloco 2")
                yield rows

        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", 3)
        monkeypatch.setattr(payments, "_export_chunks", flaky)
        with caplog.at_level("ERROR", logger="credly.payments"):
            with pytest.raises(RuntimeError):
                await s.client.get(export_url())
        assert "Exportação contábil interrompida" in caplog.text
        await s.close()

    run(scenario())


# --------------------------------------------------------------- banco real (RLS) em blocos


@pytest.mark.anyio
async def test_export_in_blocks_with_the_real_session_and_tenant_isolation(case, monkeypatch):  # noqa: F811
    """Mesma rota, mesma sessão com RLS (Postgres real) ou SQLite: nada de outro tenant, tudo uma vez."""
    foreign_owner, foreign_trip = uuid4(), uuid4()
    mine = uuid4()
    created: list = []
    async with case.initial_data.begin() as db:
        db.add(User(id=foreign_owner, tenant_id=case.other_tenant, name="Pessoa B",
                    email=f"{foreign_owner}@example.invalid", hashed_password="x",
                    role=UserRole.colaborador))
        await db.flush()
        db.add_all([
            Trip(id=mine, tenant_id=case.tenant, user_id=case.owner, origin_city="Cidade A",
                 start_date=date(2026, 11, 1), end_date=date(2026, 11, 3),
                 status=TripStatus.aprovada, payment_status="pendente"),
            Trip(id=foreign_trip, tenant_id=case.other_tenant, user_id=foreign_owner,
                 origin_city="Cidade B", start_date=date(2026, 11, 1), end_date=date(2026, 11, 3),
                 status=TripStatus.aprovada, payment_status="pendente"),
        ])
        await db.flush()
        for index in range(7):
            expense = Expense(
                id=uuid4(), tenant_id=case.tenant, trip_id=mine, category_id=case.original_category,
                amount=Decimal(f"{20 + index}.00"), expense_date=date(2026, 11, 2 + index % 2),
                status="registrada", policy_status="conforme", policy_reasons=[])
            created.append(expense.id)
            db.add(expense)
        db.add(Expense(id=uuid4(), tenant_id=case.other_tenant, trip_id=foreign_trip,
                       category_id=case.foreign_category, amount=Decimal("777.00"),
                       expense_date=date(2026, 11, 2), status="registrada",
                       policy_status="conforme", policy_reasons=[]))
    try:
        monkeypatch.setattr(payments, "EXPORT_BATCH_SIZE", 3)
        http = client(case, "financeiro")
        http._transport.app.dependency_overrides[payments_session] = _sessions_of(case)
        async with http:
            response = await http.get(export_url(format="json"))
            assert response.status_code == 200, response.text
            items = response.json()
            amounts = [item["amount"] for item in items]
            assert sorted(amounts) == sorted(f"{20 + i}.00" for i in range(7))  # 7 de A, 0 de B
            assert "777.00" not in amounts
            assert [item["expense_date"] for item in items] == sorted(item["expense_date"] for item in items)
            as_csv = await http.get(export_url(decimal_separator="."))
            assert len(csv_rows(as_csv)) == 7
    finally:
        async with case.initial_data.begin() as db:
            for expense in (await db.scalars(select(Expense).where(
                    Expense.trip_id.in_([mine, foreign_trip])))).all():
                await db.delete(expense)
            await db.flush()
            for trip_id in (mine, foreign_trip):
                trip = await db.get(Trip, trip_id)
                if trip is not None:
                    await db.delete(trip)
            await db.flush()
            owner = await db.get(User, foreign_owner)
            if owner is not None:
                await db.delete(owner)


def _sessions_of(case):
    async def override():
        async with case.sessions() as db:
            yield db

    return override
