from urllib.error import URLError
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.core.object_storage import (
    InvalidReceiptUpload,
    ReceiptStorageError,
    S3ReceiptStorage,
)
from app.db.postgres.models import Expense, Receipt
from app.presentation.http.uploads import storage as receipt_storage
from tests.test_s4_trips_expenses_integration import (
    TENANT_A,
    TENANT_B,
    USER_ADMIN,
    USER_COLAB_1,
    USER_OTHER_TENANT,
    make_client,
    setup_test_db,
)


FOOD = "3a000000-0000-0000-0000-000000000001"


def receipt_key(tenant_id=TENANT_A):
    return f"{tenant_id}/receipts/{uuid4()}.jpg"


def storage(**overrides):
    return S3ReceiptStorage(
        endpoint="http://storage.test:9000",
        access_key="test-access",
        secret_key="test-secret",
        bucket="credly-receipts",
        **overrides,
    )


class FakeStorage:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.deleted = []

    def delete_receipt(self, tenant_id, object_key):
        if self.fail:
            raise ReceiptStorageError("Armazenamento de notas indisponível")
        self.deleted.append((tenant_id, object_key))


# --- object_storage.delete_receipt -------------------------------------------

def test_delete_receipt_sends_signed_delete_for_tenant_key():
    client = storage()
    sent = []
    client._send = lambda request: sent.append(request) or 204
    key = receipt_key()

    client.delete_receipt(TENANT_A, key)

    assert len(sent) == 1
    assert sent[0].get_method() == "DELETE"
    url = urlsplit(sent[0].full_url)
    assert url.path == f"/credly-receipts/{key}"
    assert "X-Amz-Signature=" in url.query


@pytest.mark.parametrize("status_code", [200, 204, 404])
def test_delete_receipt_accepts_success_and_already_missing(status_code):
    client = storage()
    client._send = lambda request: status_code
    client.delete_receipt(TENANT_A, receipt_key())


def test_delete_receipt_raises_on_storage_error_without_leaking_url():
    client = storage()
    client._send = lambda request: 500
    key = receipt_key()
    with pytest.raises(ReceiptStorageError) as error:
        client.delete_receipt(TENANT_A, key)
    assert key not in str(error.value)


def test_delete_receipt_network_failure_hides_presigned_url(monkeypatch):
    def unreachable(request, timeout):
        raise URLError(f"cannot reach {request.full_url}")

    monkeypatch.setattr("app.core.object_storage.urlopen", unreachable)
    key = receipt_key()
    with pytest.raises(ReceiptStorageError) as error:
        storage().delete_receipt(TENANT_A, key)
    assert key not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


def test_delete_receipt_refuses_other_tenant_key_without_calling_storage():
    client = storage()
    sent = []
    client._send = lambda request: sent.append(request) or 204
    with pytest.raises(InvalidReceiptUpload):
        client.delete_receipt(TENANT_A, receipt_key(TENANT_B))
    assert sent == []


# --- rotas PATCH/DELETE /expenses/{id} ---------------------------------------

async def scenario(fake_storage, *, with_receipt=True):
    engine, session_factory = await setup_test_db()
    owner = make_client(session_factory, USER_COLAB_1)
    owner._transport.app.dependency_overrides[receipt_storage] = lambda: fake_storage
    trip = (await owner.post(
        "/trips", json={"origin_city": "Brasília", "start_date": "2026-10-20"}
    )).json()
    key = receipt_key() if with_receipt else None
    body = {"category_id": FOOD, "amount": "40.00", "expense_date": "2026-10-21"}
    if key:
        body["object_key"] = key
    expense = (await owner.post(f"/trips/{trip['id']}/expenses", json=body)).json()
    return engine, session_factory, owner, trip, expense, key


async def rows(session_factory, expense_id):
    async with session_factory() as db:
        expense = await db.get(Expense, UUID(expense_id))
        receipts = (await db.scalars(select(Receipt))).all()
    return expense, receipts


def client_for(session_factory, user, fake_storage):
    client = make_client(session_factory, user)
    client._transport.app.dependency_overrides[receipt_storage] = lambda: fake_storage
    return client


@pytest.mark.anyio
async def test_delete_removes_expense_and_its_receipt_from_storage():
    fake = FakeStorage()
    engine, sessions, owner, _, expense, key = await scenario(fake)

    response = await owner.delete(f"/expenses/{expense['id']}")

    assert response.status_code == 204
    assert fake.deleted == [(TENANT_A, key)]
    stored, receipts = await rows(sessions, expense["id"])
    assert stored is None and receipts == []
    await engine.dispose()


@pytest.mark.anyio
async def test_delete_without_receipt_does_not_call_storage():
    fake = FakeStorage()
    engine, sessions, owner, _, expense, _ = await scenario(fake, with_receipt=False)

    assert (await owner.delete(f"/expenses/{expense['id']}")).status_code == 204
    assert fake.deleted == []
    await engine.dispose()


@pytest.mark.anyio
async def test_storage_failure_keeps_expense_and_receipt():
    fake = FakeStorage(fail=True)
    engine, sessions, owner, _, expense, key = await scenario(fake)

    response = await owner.delete(f"/expenses/{expense['id']}")

    assert response.status_code == 503
    stored, receipts = await rows(sessions, expense["id"])
    assert stored is not None
    assert [r.object_key for r in receipts] == [key]
    await engine.dispose()


@pytest.mark.anyio
async def test_replacing_receipt_deletes_previous_object():
    fake = FakeStorage()
    engine, sessions, owner, _, expense, old_key = await scenario(fake)
    new_key = receipt_key()

    same = await owner.patch(f"/expenses/{expense['id']}", json={"object_key": old_key})
    replaced = await owner.patch(f"/expenses/{expense['id']}", json={"object_key": new_key})

    assert same.status_code == 200 and replaced.status_code == 200
    assert replaced.json()["receipt"]["object_key"] == new_key
    assert fake.deleted == [(TENANT_A, old_key)]
    await engine.dispose()


@pytest.mark.anyio
async def test_replacing_receipt_with_storage_failure_keeps_old_receipt():
    fake = FakeStorage()
    engine, sessions, owner, _, expense, old_key = await scenario(fake)
    fake.fail = True

    response = await owner.patch(
        f"/expenses/{expense['id']}", json={"object_key": receipt_key(), "amount": "45.00"}
    )

    assert response.status_code == 503
    stored, receipts = await rows(sessions, expense["id"])
    assert [r.object_key for r in receipts] == [old_key]
    assert str(stored.amount) == "40.00"
    await engine.dispose()


@pytest.mark.anyio
async def test_edit_reevaluates_policy():
    fake = FakeStorage()
    engine, _, owner, _, expense, _ = await scenario(fake)
    assert expense["policy_status"] == "conforme"

    response = await owner.patch(f"/expenses/{expense['id']}", json={"amount": "110.00"})

    assert response.status_code == 200
    assert response.json()["policy_status"] == "alerta"
    assert response.json()["policy_reasons"]
    await engine.dispose()


@pytest.mark.anyio
async def test_only_owner_can_edit_or_delete_even_admin_gets_404():
    fake = FakeStorage()
    engine, sessions, _, _, expense, _ = await scenario(fake)

    for user in (USER_ADMIN, USER_OTHER_TENANT):
        other = client_for(sessions, user, fake)
        assert (await other.patch(
            f"/expenses/{expense['id']}", json={"amount": "1.00"}
        )).status_code == 404
        assert (await other.delete(f"/expenses/{expense['id']}")).status_code == 404

    stored, _ = await rows(sessions, expense["id"])
    assert str(stored.amount) == "40.00"
    assert fake.deleted == []
    await engine.dispose()


@pytest.mark.anyio
async def test_closed_trip_blocks_edit_and_delete():
    fake = FakeStorage()
    engine, sessions, owner, trip, expense, _ = await scenario(fake)
    closed = await owner.patch(f"/trips/{trip['id']}/close", json={"end_date": "2026-10-22"})
    assert closed.status_code == 200

    edit = await owner.patch(f"/expenses/{expense['id']}", json={"amount": "10.00"})
    delete = await owner.delete(f"/expenses/{expense['id']}")

    assert edit.status_code == 409 and delete.status_code == 409
    assert edit.json() == {"detail": "Viagem encerrada"}
    assert fake.deleted == []
    await engine.dispose()
