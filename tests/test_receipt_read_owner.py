"""POST /uploads/receipts/read confere o dono (relatório de avaliação: "um colega da mesma
empresa que conheça a chave do arquivo baixa o comprovante de outro colaborador").

Regra: o colaborador lê só as notas das próprias viagens; admin e financeiro do tenant leem as
do tenant. Quem não pode recebe 404, igual a nota inexistente, sem consultar o armazenamento.
"""
from uuid import uuid4

import pytest

from receipt_flow_support import (
    ADMIN, COLLEAGUE, FINANCEIRO, JPEG, OTHER_TENANT, OTHER_TENANT_ADMIN, OWNER, TENANT,
    build_flow, receipt_key,
)

from app.domain.auth import AuthenticatedUser


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def read(flow, key):
    return await flow.client.post("/uploads/receipts/read", json={"object_key": key})


@pytest.mark.anyio
async def test_colleague_in_the_same_tenant_cannot_read_another_collaborators_receipt(monkeypatch):
    """Reprodução do relatório: o colega conhece a chave, o objeto existe, e mesmo assim é 404."""
    flow = await build_flow(monkeypatch, user=COLLEAGUE)
    try:
        flow.minio.objects[flow.owner_key] = JPEG

        response = await read(flow, flow.owner_key)

        assert (response.status_code, response.json()["detail"]) == (404, "Nota não encontrada")
        assert "read_url" not in response.text
        assert flow.minio.calls == [], "nem chegou a perguntar ao armazenamento"
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_collaborator_reads_their_own_receipt(monkeypatch):
    flow = await build_flow(monkeypatch, user=OWNER)
    try:
        flow.minio.objects[flow.owner_key] = JPEG
        response = await read(flow, flow.owner_key)
        assert response.status_code == 200
        body = response.json()
        assert body["object_key"] == flow.owner_key and body["expires_in"] == 300
        assert "X-Amz-Signature=" in body["read_url"]
        assert body["read_url"].startswith("http://localhost:9000/"), "URL pública, não a interna"
        # cada um lê a sua: o colega lê a dele
        flow.act_as(COLLEAGUE)
        flow.minio.objects[flow.colleague_key] = JPEG
        assert (await read(flow, flow.colleague_key)).status_code == 200
    finally:
        await flow.close()


@pytest.mark.anyio
@pytest.mark.parametrize("reader", [ADMIN, FINANCEIRO], ids=["admin", "financeiro"])
async def test_admin_and_financeiro_read_any_receipt_of_the_tenant(monkeypatch, reader):
    flow = await build_flow(monkeypatch, user=reader)
    try:
        for key in (flow.owner_key, flow.colleague_key):
            flow.minio.objects[key] = JPEG
            assert (await read(flow, key)).status_code == 200
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_nobody_reads_a_key_with_no_receipt_attached(monkeypatch):
    """Objeto enviado mas ainda sem despesa: não há dono para conferir, então ninguém lê."""
    flow = await build_flow(monkeypatch)
    try:
        key = receipt_key("jpg")
        flow.minio.objects[key] = JPEG
        for user in (OWNER, COLLEAGUE, ADMIN, FINANCEIRO):
            flow.act_as(user)
            assert (await read(flow, key)).status_code == 404, user.role
        assert flow.minio.calls == []
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_other_tenants_cannot_read_even_an_admin(monkeypatch):
    flow = await build_flow(monkeypatch, user=OTHER_TENANT_ADMIN)
    try:
        flow.minio.objects[flow.owner_key] = JPEG
        # chave de outro tenant: barrada pelo formato, antes de qualquer consulta
        assert (await read(flow, flow.owner_key)).status_code == 404
        # chave com o prefixo do próprio tenant, mas sem comprovante dele
        assert (await read(flow, receipt_key("jpg", tenant=OTHER_TENANT))).status_code == 404
        assert flow.minio.calls == []
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_unknown_roles_are_denied_by_default(monkeypatch):
    flow = await build_flow(monkeypatch)
    try:
        flow.minio.objects[flow.owner_key] = JPEG
        flow.act_as(AuthenticatedUser(id=uuid4(), tenant_id=TENANT, role="gestor"))
        assert (await read(flow, flow.owner_key)).status_code == 404
        flow.act_as(AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin"))
        assert (await read(flow, flow.owner_key)).status_code == 403
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_authorized_read_still_maps_missing_object_and_storage_failure(monkeypatch):
    flow = await build_flow(monkeypatch, user=OWNER)
    try:
        missing = await read(flow, flow.owner_key)  # nada no armazenamento
        assert (missing.status_code, missing.json()["detail"]) == (404, "Nota não encontrada")

        flow.minio.objects[flow.owner_key] = JPEG
        flow.minio.fail = 500
        down = await read(flow, flow.owner_key)
        assert (down.status_code, down.json()["detail"]) == (
            503, "Armazenamento de notas indisponível"
        )
    finally:
        await flow.close()


@pytest.mark.anyio
async def test_denied_and_missing_receipts_answer_identically(monkeypatch):
    """Sem oráculo: nota de outro colaborador e nota inexistente têm a mesma resposta."""
    flow = await build_flow(monkeypatch, user=COLLEAGUE)
    try:
        denied = await read(flow, flow.owner_key)
        absent = await read(flow, receipt_key("jpg"))
        assert (denied.status_code, denied.json()) == (absent.status_code, absent.json())
    finally:
        await flow.close()
