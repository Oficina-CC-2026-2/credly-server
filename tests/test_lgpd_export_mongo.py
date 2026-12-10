"""LGPD · a exportação do titular inclui o que o Credly guarda dele no MongoDB.

A primeira versão deixava de fora o texto do OCR (collection `receipt_ocr_results`), as referências
dos arquivos dos comprovantes (SHA-256, chave NFC-e) e as trilhas de auditoria sobre o titular
(`approval_audit`, `privacy_audit`, `policy_audit`). O titular tem direito a tudo o que é dado
pessoal dele (art. 18, II), inclusive o que mora fora do PostgreSQL.
"""
import asyncio
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.application.data_export import AUDIT_CAP, DataExportService, ExportSourceUnavailable
from app.db.mongo.collections import _test_approval_audit_collection, _test_audit_collection
from app.db.mongo.privacy_audit import InMemoryPrivacyAuditCollection, _test_privacy_audit_collection
from app.db.postgres.models import Receipt
from app.infrastructure.data_export import SqlAlchemyDataExportSource
from app.infrastructure.notifications import notification_store_for
from app.infrastructure.settings import Settings
from app.infrastructure.subject_documents import (
    InMemorySubjectDocuments,
    MongoSubjectDocuments,
    _test_receipt_ocr,
)
from test_lgpd_export import TENANT_A, TENANT_B, _app, _banco, _chamar, _como, limpa_stores_em_memoria  # noqa: F401

SHA = "ab" * 32
CHAVE_NFCE = "53261110433218000193650010000123451000123456"
TEXTO_OCR = "RESTAURANTE CENTRAL\nCLIENTE MARIA EXEMPLO\nTOTAL R$ 320,50"


@pytest.fixture(autouse=True)
def limpa_mongo_em_memoria():
    stores = (_test_receipt_ocr, _test_approval_audit_collection.logs, _test_audit_collection.logs,
              _test_privacy_audit_collection.logs)
    for store in stores:
        store.clear()
    yield
    for store in stores:
        store.clear()


def _ocr(receipt_id, tenant=TENANT_A, texto=TEXTO_OCR):
    return {
        "tenant_id": str(tenant), "receipt_id": str(receipt_id), "object_key": f"{tenant}/receipts/x.jpg",
        "ocr_text": texto, "llm_response": {"valor": 320.5, "cnpj_emissor": "10433218000193"},
        "extraction": {"amount": "320.50", "confidence": "0.97"},
        "created_at": datetime(2026, 9, 2, 10, tzinfo=timezone.utc),
    }


def _auditoria(tenant, user, resource, action, data, resource_type="trip", reason=None):
    return {"tenant_id": str(tenant), "user_id": str(user), "resource_type": resource_type,
            "resource_id": str(resource), "action": action, "reason": reason, "antes": {}, "depois": {},
            "data": data}


async def _receipt_id_da_maria(sessions, ids):
    from sqlalchemy import select
    from app.db.postgres.models import Expense

    async with sessions() as s:
        return await s.scalar(select(Receipt.id).join(Expense, Expense.id == Receipt.expense_id)
                              .where(Expense.id == ids["despesa"]))


async def _exportar(ids, sessions, quem="maria", tenant=TENANT_A):
    return await _chamar(_app(sessions, _como(ids[quem], tenant=tenant)), "/privacy/me/export")


def test_exportacao_traz_o_texto_do_ocr_e_as_referencias_do_arquivo():
    async def cenario():
        engine, sessions, ids = await _banco()
        receipt_id = await _receipt_id_da_maria(sessions, ids)
        async with sessions() as s:
            receipt = await s.get(Receipt, receipt_id)
            receipt.content_sha256 = SHA
            receipt.nfce_access_key = CHAVE_NFCE
            await s.commit()
        _test_receipt_ocr.append(_ocr(receipt_id))
        _test_receipt_ocr.append(_ocr(uuid4()))  # nota de outra pessoa: não pode sair
        _test_receipt_ocr.append(_ocr(receipt_id, tenant=TENANT_B, texto="DE OUTRO TENANT"))
        resposta = await _exportar(ids, sessions)
        await engine.dispose()
        return resposta

    resposta = asyncio.run(cenario())
    assert resposta.status_code == 200
    (viagem,) = resposta.json()["viagens"]
    (despesa,) = viagem["despesas"]
    comprovante = despesa["comprovante"]
    assert comprovante["sha256"] == SHA and comprovante["chave_de_acesso_nfce"] == CHAVE_NFCE
    assert comprovante["ocr"]["texto"] == TEXTO_OCR
    assert comprovante["ocr"]["extracao"] == {"amount": "320.50", "confidence": "0.97"}
    assert comprovante["ocr"]["resposta_do_leitor"]["cnpj_emissor"] == "10433218000193"
    assert comprovante["ocr"]["gravado_em"].startswith("2026-09-02")
    assert "DE OUTRO TENANT" not in resposta.text
    assert resposta.text.count("RESTAURANTE CENTRAL") == 1


def test_comprovante_sem_resultado_de_ocr_sai_com_ocr_nulo():
    async def cenario():
        engine, sessions, ids = await _banco()
        resposta = await _exportar(ids, sessions)
        await engine.dispose()
        return resposta

    (despesa,) = asyncio.run(cenario()).json()["viagens"][0]["despesas"]
    assert despesa["comprovante"]["ocr"] is None


def test_exportacao_traz_a_trilha_de_auditoria_sobre_o_titular_e_so_ela():
    async def cenario():
        engine, sessions, ids = await _banco()
        maria, admin, colega = ids["maria"], ids["admin"], ids["colega"]
        quando = lambda dia: datetime(2026, 9, dia, 12, tzinfo=timezone.utc)  # noqa: E731
        # decisão do admin sobre a viagem da Maria (sobre ela) e outra dela como aprovadora (por ela)
        _test_approval_audit_collection.logs.append(
            _auditoria(TENANT_A, admin, ids["viagem"], "rejeitada", quando(5), reason="Falta comprovante"))
        _test_approval_audit_collection.logs.append(
            _auditoria(TENANT_A, maria, uuid4(), "aprovada", quando(6)))
        # nada a ver com ela: decisão do admin sobre a viagem do colega, e a de outro tenant
        _test_approval_audit_collection.logs.append(_auditoria(TENANT_A, admin, uuid4(), "aprovada", quando(7)))
        _test_approval_audit_collection.logs.append(
            _auditoria(TENANT_B, maria, ids["viagem"], "aprovada", quando(8)))
        # privacidade: exportação anterior feita pelo admin sobre ela; exportação do colega
        _test_privacy_audit_collection.logs.append(
            _auditoria(TENANT_A, admin, maria, "exportacao_titular", quando(9), resource_type="user",
                       reason="protocolo 42"))
        _test_privacy_audit_collection.logs.append(
            _auditoria(TENANT_A, colega, colega, "exportacao_titular", quando(9), resource_type="user"))
        # política alterada por ela (é dela) e por outro admin (não é)
        _test_audit_collection.logs.append({"tenant_id": str(TENANT_A), "user_id": str(maria),
                                            "policy_id": str(uuid4()), "action": "criar", "antes": None,
                                            "depois": {"nome": "P"}, "data": quando(10).isoformat()})
        _test_audit_collection.logs.append({"tenant_id": str(TENANT_A), "user_id": str(admin),
                                            "policy_id": str(uuid4()), "action": "criar", "antes": None,
                                            "depois": {"nome": "Q"}, "data": quando(11).isoformat()})
        resposta = await _exportar(ids, sessions)
        await engine.dispose()
        return resposta, ids

    resposta, ids = asyncio.run(cenario())
    doc = resposta.json()
    trilha = doc["trilha_de_auditoria"]
    assert [(e["origem"], e["acao"]) for e in trilha] == [
        ("politicas", "criar"),
        ("privacidade", "exportacao_titular"),
        ("aprovacao", "aprovada"),
        ("aprovacao", "rejeitada"),
    ]  # do mais recente ao mais antigo
    rejeitada = trilha[3]
    assert rejeitada["feito_por"] == str(ids["admin"]) and rejeitada["motivo"] == "Falta comprovante"
    assert rejeitada["recurso_id"] == str(ids["viagem"]) and rejeitada["tipo_do_recurso"] == "trip"
    assert trilha[1]["motivo"] == "protocolo 42"
    assert doc["trilha_de_auditoria_truncada"] is False
    assert "Q" not in resposta.text.replace("Quantidade", "")  # a política do outro admin não sai


def test_a_propria_exportacao_aparece_na_proxima_e_a_auditoria_nao_guarda_o_conteudo():
    async def cenario():
        engine, sessions, ids = await _banco()
        primeira = await _exportar(ids, sessions)
        segunda = await _exportar(ids, sessions)
        await engine.dispose()
        return primeira, segunda

    primeira, segunda = asyncio.run(cenario())
    assert primeira.json()["trilha_de_auditoria"] == []
    (entrada,) = segunda.json()["trilha_de_auditoria"]
    assert entrada["origem"] == "privacidade" and entrada["acao"] == "exportacao_titular"
    (log1, log2) = _test_privacy_audit_collection.logs
    # O registro guarda só contagens: 0 itens de trilha na primeira, 1 (a primeira exportação) na segunda.
    assert (log1["depois"]["itens"]["registros_de_auditoria"], log2["depois"]["itens"]["registros_de_auditoria"]) == (0, 1)
    for dado in ("Maria Exemplo", "RESTAURANTE"):
        assert dado not in repr(_test_privacy_audit_collection.logs)


class MongoForaDoAr(InMemorySubjectDocuments):
    async def audit_trail(self, tenant_id, user_id, resource_ids):
        raise ExportSourceUnavailable()


def test_se_o_mongo_cai_a_exportacao_nao_sai_incompleta_nem_e_registrada():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        app = _app(sessions, _como(ids["maria"]), audit)
        from app.presentation.http import privacy

        async def servico():
            async with sessions() as s:
                yield DataExportService(SqlAlchemyDataExportSource(s), notification_store_for(
                    Settings(environment="test", _env_file=None)), audit, MongoForaDoAr())

        app.dependency_overrides[privacy.get_export_service] = servico
        resposta = await _chamar(app, "/privacy/me/export")
        await engine.dispose()
        return resposta, audit

    resposta, audit = asyncio.run(cenario())
    assert resposta.status_code == 503
    assert "Maria Exemplo" not in resposta.text
    assert audit.logs == []  # nada saiu, nada foi registrado


# --- MongoDB real -----------------------------------------------------------------------------


@pytest.mark.skipif(os.getenv("S503_REAL_DATABASES") != "1", reason="Exige MongoDB real (S503_REAL_DATABASES=1)")
def test_leitura_no_mongo_real_filtra_por_tenant_e_titular():
    from motor.motor_asyncio import AsyncIOMotorClient

    maria, admin, receipt_id, viagem = uuid4(), uuid4(), uuid4(), uuid4()
    settings = Settings(_env_file=None)
    banco = f"credly_export_{uuid4().hex[:8]}"

    async def cenario():
        client = AsyncIOMotorClient(settings.mongo_url.get_secret_value(), serverSelectionTimeoutMS=3000)
        db = client[banco]
        try:
            await db["receipt_ocr_results"].insert_many([
                {"_id": "a", **_ocr(receipt_id)}, {"_id": "b", **_ocr(uuid4())},
                {"_id": "c", **_ocr(receipt_id, tenant=TENANT_B)},
            ])
            quando = datetime(2026, 9, 5, tzinfo=timezone.utc)
            await db["approval_audit"].insert_many([
                _auditoria(TENANT_A, admin, viagem, "rejeitada", quando),
                _auditoria(TENANT_A, admin, uuid4(), "aprovada", quando),
                _auditoria(TENANT_B, admin, viagem, "aprovada", quando),
            ])
            await db["privacy_audit"].insert_one(
                _auditoria(TENANT_A, admin, maria, "exportacao_titular", quando, resource_type="user"))
            await db["policy_audit"].insert_one({"tenant_id": str(TENANT_A), "user_id": str(maria),
                                                 "policy_id": str(uuid4()), "action": "criar", "data": quando})
            fonte = MongoSubjectDocuments(db)
            ocr = await fonte.receipt_ocr(TENANT_A, [receipt_id])
            trilha, cortada = await fonte.audit_trail(TENANT_A, maria, [viagem])
            vazio = await fonte.receipt_ocr(TENANT_A, [])
            return ocr, trilha, cortada, vazio
        finally:
            await client.drop_database(banco)
            client.close()

    ocr, trilha, cortada, vazio = asyncio.run(cenario())
    assert list(ocr) == [str(receipt_id)] and ocr[str(receipt_id)]["texto"] == TEXTO_OCR
    assert vazio == {}
    assert sorted((e["origem"], e["acao"]) for e in trilha) == [
        ("aprovacao", "rejeitada"), ("politicas", "criar"), ("privacidade", "exportacao_titular"),
    ]
    assert cortada is False
    assert all(e["data"].startswith("2026-09-05") for e in trilha)  # datetime virou texto ISO


@pytest.mark.skipif(os.getenv("S503_REAL_DATABASES") != "1", reason="Exige MongoDB real (S503_REAL_DATABASES=1)")
def test_mongo_indisponivel_vira_erro_de_exportacao():
    from motor.motor_asyncio import AsyncIOMotorClient

    async def cenario():
        client = AsyncIOMotorClient("mongodb://127.0.0.1:1", serverSelectionTimeoutMS=100)
        fonte = MongoSubjectDocuments(client["x"])
        with pytest.raises(ExportSourceUnavailable):
            await fonte.receipt_ocr(TENANT_A, [uuid4()])
        with pytest.raises(ExportSourceUnavailable):
            await fonte.audit_trail(TENANT_A, uuid4(), [])
        client.close()

    asyncio.run(cenario())


def test_teto_da_trilha_marca_como_truncada():
    async def cenario():
        engine, sessions, ids = await _banco()
        for n in range(AUDIT_CAP + 3):
            _test_approval_audit_collection.logs.append(
                _auditoria(TENANT_A, ids["maria"], uuid4(), "aprovada",
                           datetime(2026, 9, 1, tzinfo=timezone.utc).replace(microsecond=n % 1000)))
        resposta = await _exportar(ids, sessions)
        await engine.dispose()
        return resposta

    doc = asyncio.run(cenario()).json()
    assert len(doc["trilha_de_auditoria"]) == AUDIT_CAP and doc["trilha_de_auditoria_truncada"] is True

