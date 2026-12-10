"""LGPD · exportação dos dados do titular (art. 18, II e V): faltava o endpoint (docs/lgpd).

O próprio usuário baixa um JSON com tudo o que o Credly guarda sobre ele; o admin do tenant faz o
mesmo, a pedido, para um usuário da empresa. Cada exportação fica na auditoria de privacidade.
"""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.mongo.privacy_audit import InMemoryPrivacyAuditCollection, _test_privacy_audit_collection
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, ExpenseOcrCorrection, Invitation, InvitationStatus, Receipt,
    ReceiptOcrStatus, Tenant, Trip, TripStatus, User, UserRole,
)
from app.application.data_export import DataExportService
from app.domain.auth import AuthenticatedUser
from app.infrastructure.data_export import SqlAlchemyDataExportSource
from app.infrastructure.notifications import _test_store, notification_store_for
from app.infrastructure.settings import Settings
from app.presentation.http import privacy
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.users import get_user_session

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
CPF, FONE, PIX, EMAIL = "52998224725", "61999990000", "maria@pix.example.com", "maria@empresa-a.com"
OUTRO_CPF = "11144477735"
HASH = "$argon2id$hash-que-nao-pode-sair"


@pytest.fixture(autouse=True)
def limpa_stores_em_memoria():
    _test_privacy_audit_collection.logs.clear()
    _test_store.items.clear()
    yield
    _test_privacy_audit_collection.logs.clear()
    _test_store.items.clear()


async def _banco():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = {}
    async with sessions() as s:
        s.add_all([Tenant(id=TENANT_A, name="A", cnpj="11222333000181"),
                   Tenant(id=TENANT_B, name="B", cnpj="11444777000161")])
        await s.flush()
        maria = User(tenant_id=TENANT_A, name="Maria Exemplo", email=EMAIL, cpf=CPF, phone=FONE,
                     pix_key=PIX, pix_key_type="email", department="Comercial", hashed_password=HASH,
                     role=UserRole.colaborador)
        admin = User(tenant_id=TENANT_A, name="Admin A", email="admin@empresa-a.com", cpf="39053344705",
                     hashed_password=HASH, role=UserRole.admin)
        colega = User(tenant_id=TENANT_A, name="Colega", email="colega@empresa-a.com", cpf=OUTRO_CPF,
                      hashed_password=HASH, role=UserRole.colaborador)
        joana = User(tenant_id=TENANT_B, name="Joana B", email="joana@empresa-b.com", cpf="12345678909",
                     hashed_password=HASH, role=UserRole.colaborador)
        s.add_all([maria, admin, colega, joana])
        await s.flush()
        hospedagem = ExpenseCategory(tenant_id=TENANT_A, name="Hospedagem")
        outra_categoria = ExpenseCategory(tenant_id=TENANT_B, name="Alimentação")
        s.add_all([hospedagem, outra_categoria])
        await s.flush()
        viagem = Trip(tenant_id=TENANT_A, user_id=maria.id, origin_city="Brasília",
                      start_date=date(2026, 9, 1), end_date=date(2026, 9, 3), status=TripStatus.rejeitada,
                      rejection_reason="Falta comprovante", decided_by_user_id=admin.id,
                      decided_at=datetime(2026, 9, 5, 12, tzinfo=timezone.utc))
        viagem_do_colega = Trip(tenant_id=TENANT_A, user_id=colega.id, origin_city="Recife",
                                start_date=date(2026, 9, 2), end_date=date(2026, 9, 4),
                                status=TripStatus.aprovada, decided_by_user_id=maria.id,
                                decided_at=datetime(2026, 9, 6, 12, tzinfo=timezone.utc),
                                rejection_reason=None)
        viagem_de_b = Trip(tenant_id=TENANT_B, user_id=joana.id, origin_city="Natal",
                           start_date=date(2026, 9, 2), end_date=date(2026, 9, 4), status=TripStatus.encerrada)
        s.add_all([viagem, viagem_do_colega, viagem_de_b])
        await s.flush()
        despesa = Expense(tenant_id=TENANT_A, trip_id=viagem.id, category_id=hospedagem.id,
                          amount=Decimal("320.50"), expense_date=date(2026, 9, 1), has_receipt=True,
                          status="registrada", policy_status="alerta", policy_reasons=["acima do teto"])
        despesa_do_colega = Expense(tenant_id=TENANT_A, trip_id=viagem_do_colega.id, category_id=hospedagem.id,
                                    amount=Decimal("99.90"), expense_date=date(2026, 9, 2), status="registrada")
        despesa_de_b = Expense(tenant_id=TENANT_B, trip_id=viagem_de_b.id, category_id=outra_categoria.id,
                               amount=Decimal("10.00"), expense_date=date(2026, 9, 2), status="registrada")
        s.add_all([despesa, despesa_do_colega, despesa_de_b])
        await s.flush()
        s.add(Receipt(tenant_id=TENANT_A, expense_id=despesa.id, ocr_status=ReceiptOcrStatus.concluido,
                      object_key=f"{TENANT_A}/receipts/{uuid4()}.jpg", mongo_ref_id="ref-ocr-1"))
        s.add(Receipt(tenant_id=TENANT_A, expense_id=despesa_do_colega.id, ocr_status=ReceiptOcrStatus.pendente,
                      object_key=f"{TENANT_A}/receipts/{uuid4()}.jpg"))
        s.add(ExpenseOcrCorrection(tenant_id=TENANT_A, expense_id=despesa.id, corrected_by=admin.id,
                                   before_values={"amount": "300.00"}, after_values={"amount": "320.50"}))
        s.add(Invitation(tenant_id=TENANT_A, email=EMAIL.upper(), name="Maria Exemplo", role=UserRole.colaborador,
                         token_hash="a" * 64, status=InvitationStatus.accepted,
                         expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
        s.add(Invitation(tenant_id=TENANT_A, email="colega@empresa-a.com", name="Colega",
                         role=UserRole.colaborador, token_hash="b" * 64, status=InvitationStatus.pending,
                         expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
        await s.commit()
        ids.update(maria=maria.id, admin=admin.id, colega=colega.id, joana=joana.id, viagem=viagem.id,
                   despesa=despesa.id)
    for dono, tenant, titulo in ((ids["maria"], TENANT_A, "Viagem rejeitada"),
                                 (ids["colega"], TENANT_A, "Notificação do colega"),
                                 (ids["joana"], TENANT_B, "Notificação de B")):
        _test_store.items.append({
            "id": str(uuid4()), "tenant_id": str(tenant), "user_id": str(dono), "kind": "viagem_rejeitada",
            "title": titulo, "body": f"Texto de {titulo}", "data": {"trip_id": str(ids["viagem"])},
            "created_at": datetime(2026, 9, 5, tzinfo=timezone.utc), "read_at": None,
        })
    return engine, sessions, ids


def _app(sessions, identidade, audit=None):
    app = FastAPI()
    app.include_router(privacy.router)
    app.state.settings = Settings(environment="test", _env_file=None)

    async def usuario():
        return identidade["user"]

    async def sessao():
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_current_user] = usuario
    app.dependency_overrides[get_user_session] = sessao
    if audit is not None:  # auditoria própria do teste (os demais componentes são os reais)
        async def servico():
            async with sessions() as s:
                yield DataExportService(
                    SqlAlchemyDataExportSource(s), notification_store_for(app.state.settings), audit)

        app.dependency_overrides[privacy.get_export_service] = servico
    return app


def _como(user_id, role="colaborador", tenant=TENANT_A):
    return {"user": AuthenticatedUser(id=user_id, tenant_id=tenant, role=role)}


async def _chamar(app, url, **params):
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://test") as c:
        return await c.get(url, params=params)


def test_titular_baixa_todos_os_proprios_dados_e_so_os_proprios():
    async def cenario():
        engine, sessions, ids = await _banco()
        resposta = await _chamar(_app(sessions, _como(ids["maria"])), "/privacy/me/export")
        await engine.dispose()
        return resposta, ids

    resposta, ids = asyncio.run(cenario())
    assert resposta.status_code == 200
    assert resposta.headers["content-type"].startswith("application/json")
    assert resposta.headers["content-disposition"] == f'attachment; filename="credly-dados-{ids["maria"]}.json"'
    assert resposta.headers["cache-control"] == "no-store"
    doc = resposta.json()
    assert (doc["formato"], doc["versao"]) == ("credly-exportacao-titular", 1)

    titular = doc["titular"]
    assert (titular["cpf"], titular["telefone"], titular["chave_pix"]) == (CPF, FONE, PIX)  # decifrados
    assert titular["nome"] == "Maria Exemplo" and titular["email"] == EMAIL
    assert titular["departamento"] == "Comercial" and titular["papel"] == "colaborador"

    (viagem,) = doc["viagens"]
    assert viagem["id"] == str(ids["viagem"]) and viagem["cidade_de_origem"] == "Brasília"
    assert viagem["situacao"] == "rejeitada" and viagem["motivo_da_rejeicao"] == "Falta comprovante"
    (despesa,) = viagem["despesas"]
    assert despesa["categoria"] == "Hospedagem" and despesa["valor"] == "320.50"
    assert despesa["avaliacao_da_politica"] == "alerta" and despesa["motivos_da_politica"] == ["acima do teto"]
    assert despesa["comprovante"]["referencia_ocr"] == "ref-ocr-1"
    assert despesa["comprovante"]["chave_de_armazenamento"].startswith(f"{TENANT_A}/receipts/")
    assert despesa["comprovante"]["leitura_ocr"] == "concluido"
    assert despesa["correcoes_ocr"][0]["antes"] == {"amount": "300.00"}

    assert [c["email"] for c in doc["convites"]] == [EMAIL.upper()]  # só o dela, achado sem diferenciar caixa
    assert [d["resultado"] for d in doc["decisoes_como_aprovador"]] == ["aprovada"]  # decidiu a viagem do colega
    assert [n["titulo"] for n in doc["notificacoes"]] == ["Viagem rejeitada"]
    assert doc["notificacoes_truncadas"] is False
    # O texto do OCR e a trilha de auditoria agora saem na exportação (ver tests/test_lgpd_export_mongo.py).
    assert not any("Texto extraído das notas" in item for item in doc["nao_incluido"])
    assert any("Arquivos das notas fiscais" in item for item in doc["nao_incluido"])

    texto = resposta.text
    for proibido in (HASH, "argon2", OUTRO_CPF, "colega@empresa-a.com", "Joana", "joana@empresa-b.com",
                     "Natal", "Recife", "Notificação do colega", "Notificação de B", "token_hash", "cpf_blind_index"):
        assert proibido not in texto, proibido


def test_exportacao_fica_na_auditoria_sem_o_conteudo():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        await _chamar(_app(sessions, _como(ids["maria"]), audit), "/privacy/me/export")
        await engine.dispose()
        return audit, ids

    audit, ids = asyncio.run(cenario())
    (log,) = audit.logs
    assert log["action"] == "exportacao_titular"
    assert (log["user_id"], log["resource_id"], log["tenant_id"]) == (str(ids["maria"]), str(ids["maria"]), str(TENANT_A))
    assert log["depois"]["titular_proprio"] is True
    assert log["depois"]["itens"] == {"convites": 1, "viagens": 1, "despesas": 1, "comprovantes": 1,
                                      "decisoes_como_aprovador": 1, "notificacoes": 1,
                                      "textos_ocr": 0, "registros_de_auditoria": 0}
    for dado in (CPF, FONE, PIX, EMAIL, "Maria Exemplo", "Brasília"):
        assert dado not in repr(log)


def test_admin_baixa_dados_de_usuario_do_tenant_a_pedido_e_a_auditoria_diz_quem_pediu():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        app = _app(sessions, _como(ids["admin"], "admin"), audit)
        resposta = await _chamar(app, f"/privacy/users/{ids['maria']}/export", motivo=" protocolo 42 ")
        await engine.dispose()
        return resposta, audit, ids

    resposta, audit, ids = asyncio.run(cenario())
    assert resposta.status_code == 200
    assert resposta.json()["titular"]["cpf"] == CPF
    (log,) = audit.logs
    assert log["user_id"] == str(ids["admin"]) and log["resource_id"] == str(ids["maria"])
    assert log["reason"] == "protocolo 42" and log["depois"]["titular_proprio"] is False


def test_so_admin_exporta_dados_de_outro_usuario_e_so_do_proprio_tenant():
    async def cenario():
        engine, sessions, ids = await _banco()
        audit = InMemoryPrivacyAuditCollection()
        url = f"/privacy/users/{ids['maria']}/export"
        resultados = {
            "colaborador": await _chamar(_app(sessions, _como(ids["colega"]), audit), url),
            "financeiro": await _chamar(_app(sessions, _como(ids["colega"], "financeiro"), audit), url),
            "admin_de_b": await _chamar(_app(sessions, _como(ids["joana"], "admin", TENANT_B), audit), url),
            "inexistente": await _chamar(_app(sessions, _como(ids["admin"], "admin"), audit),
                                         f"/privacy/users/{uuid4()}/export"),
            "super_admin": await _chamar(_app(sessions, _como(ids["admin"], "super_admin", None), audit), url),
            "super_admin_proprio": await _chamar(
                _app(sessions, _como(ids["admin"], "super_admin", None), audit), "/privacy/me/export"),
        }
        # sem token: nenhum override de identidade
        sem_token = FastAPI()
        sem_token.include_router(privacy.router)
        sem_token.state.settings = Settings(environment="test", _env_file=None)
        resultados["sem_token"] = await _chamar(sem_token, "/privacy/me/export")
        await engine.dispose()
        return resultados, audit

    resultados, audit = asyncio.run(cenario())
    assert {k: v.status_code for k, v in resultados.items()} == {
        "colaborador": 403, "financeiro": 403, "admin_de_b": 404, "inexistente": 404,
        "super_admin": 403, "super_admin_proprio": 403, "sem_token": 401,
    }
    for resposta in resultados.values():
        assert CPF not in resposta.text
    assert audit.logs == []  # nada saiu, nada foi registrado


class FalhaNaAuditoria(InMemoryPrivacyAuditCollection):
    async def record(self, **fields):
        raise ConnectionError("Mongo fora do ar")


def test_sem_auditoria_nenhum_dado_sai():
    async def cenario():
        engine, sessions, ids = await _banco()
        resposta = await _chamar(_app(sessions, _como(ids["maria"]), FalhaNaAuditoria()), "/privacy/me/export")
        await engine.dispose()
        return resposta

    resposta = asyncio.run(cenario())
    assert resposta.status_code == 500
    for dado in (CPF, FONE, PIX, EMAIL, "Maria Exemplo"):
        assert dado not in resposta.text


def test_usuario_anonimizado_e_exportavel_e_sai_sem_o_dado_apagado():
    async def cenario():
        engine, sessions, ids = await _banco()
        async with sessions() as s:
            from app.infrastructure.users import apply_user_anonymization
            u = await s.get(User, ids["maria"])
            u.is_active = False
            apply_user_anonymization(u)
            await s.commit()
        resposta = await _chamar(_app(sessions, _como(ids["admin"], "admin")), f"/privacy/users/{ids['maria']}/export")
        await engine.dispose()
        return resposta

    resposta = asyncio.run(cenario())
    titular = resposta.json()["titular"]
    assert resposta.status_code == 200 and titular["nome"] == "Titular anonimizado"
    assert titular["cpf"] is None and titular["telefone"] is None and titular["chave_pix"] is None


def test_notificacoes_sao_paginadas_ate_o_fim():
    async def cenario():
        engine, sessions, ids = await _banco()
        for n in range(250):
            _test_store.items.append({
                "id": str(uuid4()), "tenant_id": str(TENANT_A), "user_id": str(ids["maria"]), "kind": "x",
                "title": f"n{n}", "body": "b", "data": {}, "read_at": None,
                "created_at": datetime(2026, 9, 5, tzinfo=timezone.utc) + timedelta(minutes=n),
            })
        resposta = await _chamar(_app(sessions, _como(ids["maria"])), "/privacy/me/export")
        await engine.dispose()
        return resposta

    doc = asyncio.run(cenario()).json()
    assert len(doc["notificacoes"]) == 251 and doc["notificacoes_truncadas"] is False
    assert len({n["id"] for n in doc["notificacoes"]}) == 251


def test_rotas_aparecem_no_openapi_com_tag_documentada():
    from app.main import OPENAPI_TAGS, create_app

    app = create_app(Settings(environment="test", _env_file=None))
    paths = app.openapi()["paths"]
    assert "/privacy/me/export" in paths and "/privacy/users/{user_id}/export" in paths
    assert "Privacidade (LGPD)" in {tag["name"] for tag in OPENAPI_TAGS}
    assert json.dumps(paths["/privacy/me/export"]["get"]["tags"]) == '["Privacidade (LGPD)"]'
