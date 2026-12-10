"""S6-01, recomendação 2: o objeto da nota tem dono (um colaborador não sobrescreve nem reivindica o de outro).

Ataque que existia: `POST /uploads/receipts` fazia a chave do objeto igual à `idempotency_key`
(`<tenant>/receipts/<key>.<ext>`). O colaborador B, conhecendo a chave de A (mesmo tenant), gerava a URL de
envio do objeto de A e o sobrescrevia; e `POST /trips/{id}/expenses` aceitava qualquer `object_key` com o
prefixo do tenant, então B também vinculava à própria despesa o arquivo que A enviou.

Agora o dono vai assinado dentro do UUID da chave (`app/presentation/http/receipt_ownership.py`). O teste de
controle no fim roda o cenário com a lógica anterior (chave = idempotency_key, vínculo sem conferir o dono)
e mostra que o ataque dava certo; os demais provam que agora falha e que o fluxo legítimo continua igual.
"""
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

import pytest
from receipt_flow_support import (
    ADMIN, BUCKET, COLLEAGUE, JPEG, OTHER_TENANT, OTHER_TENANT_ADMIN, OWNER, TENANT, build_flow,
    make_storage,
)
from receipt_ownership_support import owned_key
from sqlalchemy import select

from app.core.object_storage import InvalidReceiptUpload
from app.db.postgres.models import ExpenseCategory, Receipt
from app.domain.auth import AuthenticatedUser
from app.presentation.http.receipt_ownership import (
    NOT_OWNER_DETAIL,
    new_receipt_object_id,
    object_key_belongs_to,
)

SECRET = "unit-test-receipt-secret-with-more-than-32-bytes"
OPERATION = UUID("7c9e6679-7425-40de-944b-e07fc1f90ae7")  # a idempotency_key de A, que B "conhece"
ANA = OWNER  # colaborador A do tenant
BRUNO = COLLEAGUE  # colaborador B do mesmo tenant


@pytest.fixture
def anyio_backend():
    return "asyncio"


def key_for(user: AuthenticatedUser, operation: UUID | None = None, ext: str = "jpg", secret: str = SECRET) -> str:
    return f"{user.tenant_id}/receipts/{new_receipt_object_id(secret, user.tenant_id, user.id, operation)}.{ext}"


# ---- a derivação da chave (unitário) --------------------------------------------------------

def test_same_collaborator_and_key_always_get_the_same_object_id():
    first = new_receipt_object_id(SECRET, TENANT, ANA.id, OPERATION)
    assert first == new_receipt_object_id(SECRET, TENANT, ANA.id, OPERATION)


def test_another_collaborator_or_tenant_with_the_same_idempotency_key_gets_another_object_id():
    ids = {
        new_receipt_object_id(SECRET, TENANT, ANA.id, OPERATION),
        new_receipt_object_id(SECRET, TENANT, BRUNO.id, OPERATION),
        new_receipt_object_id(SECRET, OTHER_TENANT, ANA.id, OPERATION),
        new_receipt_object_id(SECRET, TENANT, ANA.id, uuid4()),
    }
    assert len(ids) == 4
    assert OPERATION not in ids  # a chave do objeto deixou de ser a própria idempotency_key


def test_without_an_idempotency_key_every_object_id_is_new():
    assert len({new_receipt_object_id(SECRET, TENANT, ANA.id) for _ in range(200)}) == 200


def test_object_ids_keep_the_format_the_read_url_and_the_app_expect():
    """UUID v4 (versão e variante) para passar na regex de leitura de `S3ReceiptStorage`."""
    storage = make_storage()
    for operation in [None, OPERATION, *(uuid4() for _ in range(300))]:
        object_id = new_receipt_object_id(SECRET, TENANT, ANA.id, operation)
        assert object_id.version == 4 and object_id.variant == "specified in RFC 4122"
        key = f"{TENANT}/receipts/{object_id}.jpg"
        assert storage.create_receipt_read_url(TENANT, key).object_key == key


def test_only_the_collaborator_the_key_was_issued_to_owns_it():
    key = key_for(ANA, OPERATION)
    assert object_key_belongs_to(SECRET, TENANT, ANA.id, key)
    assert not object_key_belongs_to(SECRET, TENANT, BRUNO.id, key)  # mesmo tenant, outro colaborador
    assert not object_key_belongs_to(SECRET, OTHER_TENANT, ANA.id, key)  # prefixo de outro tenant
    assert not object_key_belongs_to("outro-segredo-do-servidor-com-32-bytes-ou-mais", TENANT, ANA.id, key)


def test_ownership_holds_for_every_extension_and_for_random_keys():
    for ext in ("jpg", "png", "pdf"):
        assert object_key_belongs_to(SECRET, TENANT, ANA.id, key_for(ANA, ext=ext))
    for _ in range(300):
        key = key_for(ANA)
        assert object_key_belongs_to(SECRET, TENANT, ANA.id, key)
        assert not object_key_belongs_to(SECRET, TENANT, BRUNO.id, key)


def test_keys_not_issued_by_the_server_never_belong_to_anyone():
    legacy = [
        f"{TENANT}/receipts/{uuid4()}.jpg",  # chave antiga: UUID v4 qualquer
        f"{TENANT}/receipts/{OPERATION}.jpg",  # a própria idempotency_key como chave (formato anterior)
        f"{TENANT}/receipts/rec1.jpg",
        f"{TENANT}/receipts/{uuid4()}.exe",
        f"{TENANT}/receipts/nested/{uuid4()}.jpg",
        f"{TENANT}/receipts/../{uuid4()}.jpg",
        f"{TENANT}/receipts/{str(uuid4()).upper()}.jpg",
        "", f"{TENANT}/receipts/", f"{TENANT}/receipts/{uuid4()}",
    ]
    for key in legacy:
        for user in (ANA, BRUNO):
            assert not object_key_belongs_to(SECRET, TENANT, user.id, key), key


def test_tampering_with_any_hex_digit_of_the_object_id_breaks_ownership():
    key = key_for(ANA, OPERATION)
    prefix = f"{TENANT}/receipts/"
    object_id, ext = key[len(prefix):].rsplit(".", 1)
    for position in range(len(object_id)):
        if object_id[position] == "-":
            continue
        swap = "0" if object_id[position] != "0" else "1"
        forged = f"{prefix}{object_id[:position]}{swap}{object_id[position + 1:]}.{ext}"
        assert not object_key_belongs_to(SECRET, TENANT, ANA.id, forged), position


def test_chance_of_a_forged_key_owned_by_someone_else_is_negligible():
    """Chaves aleatórias (como as que B inventaria) nunca valem para A: a tag tem 62 bits."""
    hits = sum(
        object_key_belongs_to(SECRET, TENANT, ANA.id, f"{TENANT}/receipts/{uuid4()}.jpg")
        for _ in range(5000)
    )
    assert hits == 0


# ---- o fluxo HTTP: upload, confirmação e vínculo à despesa -----------------------------------

def object_key_in(upload_url: str) -> str:
    """A chave que a URL pré-assinada de fato grava (é o que importa para sobrescrever)."""
    return unquote(urlsplit(upload_url).path.removeprefix(f"/{BUCKET}/"))


def app_secret(flow) -> str:
    return flow.app.state.settings.object_storage_secret_key.get_secret_value()


async def request_upload(flow, user, operation=None, content_type="image/jpeg", size=len(JPEG)):
    flow.act_as(user)
    body = {"content_type": content_type, "size_bytes": size}
    if operation is not None:
        body["idempotency_key"] = str(operation)
    response = await flow.client.post("/uploads/receipts", json=body)
    assert response.status_code == 201, response.text
    payload = response.json()
    assert object_key_in(payload["upload_url"]) == payload["object_key"]
    return payload


async def open_trip(flow, user) -> str:
    flow.act_as(user)
    response = await flow.client.post("/trips", json={"origin_city": "Brasília", "start_date": "2026-11-01"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def category_id(flow) -> str:
    async with flow.sessions() as db:
        return str(await db.scalar(select(ExpenseCategory.id)))


async def register(flow, user, trip_id, object_key, **extra):
    flow.act_as(user)
    return await flow.client.post(f"/trips/{trip_id}/expenses", json={
        "category_id": await category_id(flow), "amount": "42.50", "expense_date": "2026-11-02",
        "object_key": object_key, **extra,
    })


@pytest.mark.anyio
async def test_b_with_the_idempotency_key_of_a_never_gets_an_upload_url_for_the_object_of_a(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = JPEG  # A já enviou a nota

        b = await request_upload(flow, BRUNO, OPERATION)  # B manda a MESMA idempotency_key

        assert b["object_key"] != a["object_key"]
        assert object_key_in(b["upload_url"]) == b["object_key"] != a["object_key"]
        assert a["object_key"] not in b["upload_url"]
        # B "envia" o que quiser para a URL dele: o objeto de A fica intacto.
        flow.minio.objects[object_key_in(b["upload_url"])] = b"conteudo-de-B"
        assert flow.minio.objects[a["object_key"]] == JPEG
        # E as duas chaves pertencem cada uma ao seu dono.
        assert object_key_belongs_to(app_secret(flow), TENANT, ANA.id, a["object_key"])
        assert object_key_belongs_to(app_secret(flow), TENANT, BRUNO.id, b["object_key"])
        assert not object_key_belongs_to(app_secret(flow), TENANT, BRUNO.id, a["object_key"])
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_a_repeating_the_same_idempotency_key_keeps_receiving_the_same_object(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        first = await request_upload(flow, ANA, OPERATION)
        retry = await request_upload(flow, ANA, OPERATION)
        other_type = await request_upload(flow, ANA, OPERATION, content_type="application/pdf")
        fresh = await request_upload(flow, ANA)

        assert retry["object_key"] == first["object_key"]
        assert urlsplit(retry["upload_url"]).path == urlsplit(first["upload_url"]).path
        # a extensão acompanha o tipo declarado, como antes; o identificador do objeto é o mesmo
        assert other_type["object_key"].rsplit(".", 1)[0] == first["object_key"].rsplit(".", 1)[0]
        assert fresh["object_key"] != first["object_key"]
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_b_cannot_bind_the_object_of_a_to_his_own_expense(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = JPEG
        trip_a, trip_b = await open_trip(flow, ANA), await open_trip(flow, BRUNO)
        flow.minio.calls.clear()

        stolen = await register(flow, BRUNO, trip_b, a["object_key"])

        assert stolen.status_code == 422, stolen.text
        assert stolen.json() == {"detail": NOT_OWNER_DETAIL}
        assert flow.minio.calls == []  # nem leu o arquivo de A
        assert await flow.receipt(a["object_key"]) is None
        # A continua conseguindo: o objeto dela segue livre e é dela.
        mine = await register(flow, ANA, trip_a, a["object_key"])
        assert mine.status_code == 201, mine.text
        assert mine.json()["receipt"]["object_key"] == a["object_key"]
        assert (await flow.receipt(a["object_key"])) is not None
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_b_gets_the_same_answer_for_a_bound_key_an_unbound_key_and_a_made_up_key(monkeypatch):
    """Sem oráculo: B não descobre se o objeto de A existe, se já foi vinculado ou se a chave é inventada."""
    flow = await build_flow(monkeypatch)
    try:
        bound = await request_upload(flow, ANA, OPERATION)
        unbound = await request_upload(flow, ANA)
        for key in (bound["object_key"], unbound["object_key"]):
            flow.minio.objects[key] = JPEG + key.encode()
        trip_a, trip_b = await open_trip(flow, ANA), await open_trip(flow, BRUNO)
        assert (await register(flow, ANA, trip_a, bound["object_key"])).status_code == 201

        answers = [
            await register(flow, BRUNO, trip_b, key)
            for key in (bound["object_key"], unbound["object_key"], f"{TENANT}/receipts/{uuid4()}.jpg")
        ]

        assert {(r.status_code, r.text) for r in answers} == {(422, answers[0].text)}
        assert answers[0].json() == {"detail": NOT_OWNER_DETAIL}
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_b_cannot_confirm_the_pending_upload_of_a_nor_make_the_server_delete_it(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = b"A ainda esta enviando: conteudo incompleto"
        flow.minio.calls.clear()

        flow.act_as(BRUNO)
        denied = await flow.client.post("/uploads/receipts/confirm", json={"object_key": a["object_key"]})

        assert (denied.status_code, denied.json()["detail"]) == (404, "Nota não encontrada")
        assert flow.minio.calls == []  # não leu nem apagou
        assert flow.minio.has(a["object_key"])

        flow.minio.objects[a["object_key"]] = JPEG
        flow.act_as(ANA)
        confirmed = await flow.client.post("/uploads/receipts/confirm", json={"object_key": a["object_key"]})
        assert confirmed.status_code == 200 and confirmed.json()["content_type"] == "image/jpeg"
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_the_key_of_another_tenant_is_still_refused_and_each_tenant_gets_its_own_object(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        other = AuthenticatedUser(id=uuid4(), tenant_id=OTHER_TENANT, role="colaborador")
        theirs = await request_upload(flow, other, OPERATION)

        assert theirs["object_key"].startswith(f"{OTHER_TENANT}/receipts/")
        assert theirs["object_key"].split("/")[-1] != a["object_key"].split("/")[-1]
        trip_b = await open_trip(flow, BRUNO)
        cross_tenant = await register(flow, BRUNO, trip_b, theirs["object_key"])
        assert (cross_tenant.status_code, cross_tenant.json()["detail"]) == (
            422, "Chave da nota não pertence ao tenant"
        )
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_legacy_receipts_stay_readable_but_legacy_keys_cannot_start_a_new_binding(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        # Comprovantes já registrados (chave antiga, sem dono assinado) continuam lidos pelo dono.
        flow.minio.objects[flow.owner_key] = JPEG
        flow.act_as(ANA)
        read = await flow.client.post("/uploads/receipts/read", json={"object_key": flow.owner_key})
        assert read.status_code == 200 and read.json()["object_key"] == flow.owner_key
        flow.act_as(BRUNO)
        assert (await flow.client.post(
            "/uploads/receipts/read", json={"object_key": flow.owner_key}
        )).status_code == 404

        # Chave antiga ainda não vinculada (envio anterior à correção): só vincula depois de reenviar.
        legacy = f"{TENANT}/receipts/{uuid4()}.jpg"
        flow.minio.objects[legacy] = JPEG + b"legado"
        trip_a = await open_trip(flow, ANA)
        refused = await register(flow, ANA, trip_a, legacy)
        assert (refused.status_code, refused.json()["detail"]) == (422, NOT_OWNER_DETAIL)
        flow.act_as(ANA)
        assert (await flow.client.post(
            "/uploads/receipts/confirm", json={"object_key": legacy}
        )).status_code == 404

        # O caminho de recuperação documentado: pedir a URL de novo e reenviar.
        fresh = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[fresh["object_key"]] = JPEG + b"reenviado"
        assert (await register(flow, ANA, trip_a, fresh["object_key"])).status_code == 201
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_the_offline_retry_of_an_expense_with_a_receipt_still_replays(monkeypatch):
    """A repetição da despesa (mesma idempotency_key) segue 200 + Idempotency-Replayed."""
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = JPEG
        trip_a = await open_trip(flow, ANA)
        operation = str(uuid4())

        first = await register(flow, ANA, trip_a, a["object_key"], idempotency_key=operation)
        again = await register(flow, ANA, trip_a, a["object_key"], idempotency_key=operation)

        assert first.status_code == 201 and again.status_code == 200
        assert again.headers["idempotency-replayed"] == "true"
        assert again.json()["id"] == first.json()["id"]
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_roles_other_than_collaborator_still_cannot_upload(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        for user in (ADMIN, OTHER_TENANT_ADMIN):
            flow.act_as(user)
            denied = await flow.client.post(
                "/uploads/receipts", json={"content_type": "image/png", "size_bytes": 10}
            )
            assert denied.status_code == 403
    finally:
        await flow.close()


# ---- patch de despesa: a troca de nota também confere o dono ---------------------------------

@pytest.mark.anyio
async def test_b_cannot_attach_the_object_of_a_by_editing_his_expense(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = JPEG
        trip_b = await open_trip(flow, BRUNO)
        flow.act_as(BRUNO)
        expense = await flow.client.post(f"/trips/{trip_b}/expenses", json={
            "category_id": await category_id(flow), "amount": "42.50", "expense_date": "2026-11-02",
        })
        assert expense.status_code == 201, expense.text

        stolen = await flow.client.patch(
            f"/expenses/{expense.json()['id']}", json={"object_key": a["object_key"]}
        )

        assert stolen.status_code == 422, stolen.text
        assert await flow.receipt(a["object_key"]) is None
    finally:
        await flow.close()


# ---- controle negativo: a lógica anterior permitia o ataque ----------------------------------

@pytest.mark.anyio
async def test_control_the_previous_logic_let_b_overwrite_and_claim_the_object_of_a(monkeypatch):
    """Roda o MESMO roteiro com a lógica anterior e mostra que o ataque funcionava.

    Lógica anterior: `object_id = idempotency_key` (chave do objeto = chave de A) e nenhuma conferência de
    dono ao vincular nem ao confirmar. Se este teste deixar de passar, a lógica anterior (que é o bug) mudou
    de significado e os testes acima deixam de provar a correção.
    """
    flow = await build_flow(monkeypatch)
    try:
        monkeypatch.setattr(
            "app.presentation.http.uploads.new_receipt_object_id",
            lambda secret, tenant, user, operation=None: operation,
        )
        monkeypatch.setattr("app.presentation.http.trips.require_receipt_owner", lambda *args: None)
        monkeypatch.setattr("app.presentation.http.uploads.object_key_belongs_to", lambda *args: True)

        a = await request_upload(flow, ANA, OPERATION)
        flow.minio.objects[a["object_key"]] = JPEG  # A enviou a nota dela
        b = await request_upload(flow, BRUNO, OPERATION)

        # 1. B recebe a URL de envio do objeto de A e o sobrescreve.
        assert b["object_key"] == a["object_key"] == f"{TENANT}/receipts/{OPERATION}.jpg"
        flow.minio.objects[object_key_in(b["upload_url"])] = b"\xff\xd8\xff\xe0 B sobrescreveu a nota de A"
        assert flow.minio.objects[a["object_key"]].startswith(b"\xff\xd8\xff\xe0 B sobrescreveu")

        # 2. B vincula o objeto de A a uma despesa dele (e poderia apagá-lo pela confirmação).
        trip_b = await open_trip(flow, BRUNO)
        claimed = await register(flow, BRUNO, trip_b, a["object_key"])
        assert claimed.status_code == 201, claimed.text
        receipt = await flow.receipt(a["object_key"])
        assert isinstance(receipt, Receipt)

        # 3. Com isso A perdeu o objeto: o vínculo dela agora é recusado (409), e a nota é de B.
        trip_a = await open_trip(flow, ANA)
        lost = await register(flow, ANA, trip_a, a["object_key"])
        assert lost.status_code == 409
    finally:
        await flow.close()


def test_the_receipt_storage_signature_is_unchanged_by_the_owner_id():
    """`create_receipt_upload` segue aceitando um `object_id` UUID: nenhuma mudança em app/core."""
    storage = make_storage()
    object_id = new_receipt_object_id(SECRET, TENANT, ANA.id, OPERATION)
    result = storage.create_receipt_upload(TENANT, content_type="image/png", size_bytes=10, object_id=object_id)
    assert result.object_key == f"{TENANT}/receipts/{object_id}.png"
    with pytest.raises(InvalidReceiptUpload):
        storage.create_receipt_read_url(TENANT, f"{OTHER_TENANT}/receipts/{object_id}.png")
