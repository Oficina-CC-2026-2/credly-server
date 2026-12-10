"""LGPD · retenção e expurgo: não havia rotina nenhuma, então dado vencido ficava para sempre.

A tarefa (Celery Beat) anonimiza usuários desativados há mais de N dias, apaga comprovantes deles
(arquivo, texto do OCR e registro), tokens vencidos e documentos antigos de auditoria e
notificações. Defaults conservadores; nada acontece sem CREDLY_RETENTION_ENABLED; dry-run só relata.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.users import ANONYMIZED_NAME, anonymized_email
from app.core.object_storage import ReceiptStorageError
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, Invitation, InvitationStatus, PasswordResetToken, Receipt,
    Tenant, Trip, TripStatus, User, UserRole,
)
from app.infrastructure.settings import Settings
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.modules.ocr.worker import celery_app
from app.modules.retention import __main__ as retention_cli
from app.modules.retention import worker
from app.modules.retention.policy import RetentionPolicy
from app.modules.retention.service import RetentionRunner
from app.modules.retention.stores import POLICY_AUDIT, SYSTEM_ACTOR, InMemoryRetentionMongo

NOW = datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc)
TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
CPF = "52998224725"


def dias(n: int) -> datetime:
    return NOW - timedelta(days=n)


class FakeStorage:
    def __init__(self, falha_em: set[str] | None = None) -> None:
        self.apagados: list[tuple[UUID, str]] = []
        self.falha_em = falha_em or set()

    def delete_receipt(self, tenant_id, object_key, timeout=10.0):
        if object_key in self.falha_em:
            raise ReceiptStorageError("Armazenamento indisponível (URLError) em DELETE")
        self.apagados.append((tenant_id, object_key))


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _usuario(tenant, nome, *, ativo, desativado_em=None, email=None):
    return User(tenant_id=tenant, name=nome, email=email or f"{nome.lower().replace(' ', '.')}@x.com",
                hashed_password="hash-original", role=UserRole.colaborador, cpf=CPF, phone="61999990000",
                pix_key=CPF, pix_key_type="cpf", department="Comercial", is_active=ativo,
                deactivated_at=desativado_em)


def _comprovante(s, tenant, categoria, usuario, mongo, nome):
    viagem = Trip(tenant_id=tenant, user_id=usuario.id, origin_city="Brasília", start_date=date(2025, 1, 1),
                  end_date=date(2025, 1, 2), status=TripStatus.aprovada)
    s.add(viagem)
    s.flush()
    despesa = Expense(tenant_id=tenant, trip_id=viagem.id, category_id=categoria.id, amount=Decimal("50.00"),
                      expense_date=date(2025, 1, 1), has_receipt=True, status="aprovada")
    s.add(despesa)
    s.flush()
    chave = f"{tenant}/receipts/{uuid4()}.jpg"
    recibo = Receipt(tenant_id=tenant, expense_id=despesa.id, object_key=chave, mongo_ref_id=f"ref-{nome}")
    s.add(recibo)
    s.flush()
    mongo.ocr_results.append({"_id": f"ref-{nome}", "tenant_id": str(tenant), "receipt_id": str(recibo.id),
                              "ocr_text": "texto da nota"})
    return despesa, recibo


def _cenario(factory, mongo):
    """Dois tenants; em cada: usuário vencido, recente, ativo e sem data de desativação."""
    ids = {}
    with factory() as s:
        s.add_all([Tenant(id=TENANT_A, name="A", cnpj="11222333000181"),
                   Tenant(id=TENANT_B, name="B", cnpj="11444777000161")])
        s.flush()
        for tenant, sufixo in ((TENANT_A, "a"), (TENANT_B, "b")):
            categoria = ExpenseCategory(tenant_id=tenant, name="Hospedagem")
            s.add(categoria)
            s.flush()
            vencido = _usuario(tenant, f"Vencido {sufixo}", ativo=False, desativado_em=dias(400))
            recente = _usuario(tenant, f"Recente {sufixo}", ativo=False, desativado_em=dias(100))
            ativo = _usuario(tenant, f"Ativo {sufixo}", ativo=True)
            sem_data = _usuario(tenant, f"Sem Data {sufixo}", ativo=False, desativado_em=None)
            s.add_all([vencido, recente, ativo, sem_data])
            s.flush()
            for nome, user in (("vencido", vencido), ("recente", recente), ("ativo", ativo)):
                despesa, recibo = _comprovante(s, tenant, categoria, user, mongo, f"{nome}-{sufixo}")
                ids[f"despesa_{nome}_{sufixo}"], ids[f"recibo_{nome}_{sufixo}"] = despesa.id, recibo.id
                ids[f"chave_{nome}_{sufixo}"] = recibo.object_key
            s.add(Invitation(tenant_id=tenant, email=vencido.email.upper(), name=vencido.name,
                             role=UserRole.colaborador, token_hash=uuid4().hex * 2, status=InvitationStatus.pending,
                             expires_at=NOW + timedelta(days=1)))
            s.add_all([
                PasswordResetToken(tenant_id=tenant, user_id=ativo.id, token_hash=uuid4().hex * 2,
                                   expires_at=dias(40)),                      # vencido há 40 dias: sai
                PasswordResetToken(tenant_id=tenant, user_id=ativo.id, token_hash=uuid4().hex * 2,
                                   expires_at=dias(10)),                      # vencido há 10: fica (prazo 30)
                PasswordResetToken(tenant_id=tenant, user_id=ativo.id, token_hash=uuid4().hex * 2,
                                   expires_at=NOW + timedelta(hours=1)),      # ainda válido
                Invitation(tenant_id=tenant, email=f"velho-{sufixo}@x.com", role=UserRole.colaborador,
                           token_hash=uuid4().hex * 2, status=InvitationStatus.expired, expires_at=dias(35)),
                Invitation(tenant_id=tenant, email=f"novo-{sufixo}@x.com", role=UserRole.colaborador,
                           token_hash=uuid4().hex * 2, status=InvitationStatus.pending,
                           expires_at=NOW + timedelta(days=2)),
            ])
            for chave, valor in (("vencido", vencido), ("recente", recente), ("ativo", ativo), ("sem_data", sem_data)):
                ids[f"{chave}_{sufixo}"] = valor.id
        s.commit()
    mongo.collections["policy_audit"] = [{"data": dias(2000), "n": "velho"}, {"data": dias(10), "n": "novo"}]
    mongo.collections["approval_audit"] = [{"data": dias(1900), "n": "velho"}]
    mongo.collections["notifications"] = [{"created_at": dias(800), "n": "velha"}, {"created_at": dias(5), "n": "nova"}]
    mongo.collections["privacy_audit"] = [{"data": dias(1900), "n": "velho"}, {"data": dias(3), "n": "novo"}]
    return ids


def _politica(**extra) -> RetentionPolicy:
    return RetentionPolicy(**{"enabled": True, "dry_run": False, **extra})


def _rodar(factory, mongo, storage, **extra):
    return RetentionRunner(_politica(**extra), factory, storage, mongo, now=NOW).run()


def _estado(factory):
    with factory() as s:
        return {
            "usuarios": {u.id: u for u in s.scalars(select(User))},
            "por_nome": {u.name: u for u in s.scalars(select(User))},
            "recibos": {r.id for r in s.scalars(select(Receipt))},
            "despesas": {e.id for e in s.scalars(select(Expense))},
            "tokens": s.scalars(select(PasswordResetToken.id)).all(),
            "convites": {i.email: i for i in s.scalars(select(Invitation))},
        }


# ------------------------------------------------------------------ travas de segurança


def test_defaults_sao_conservadores_e_nada_roda_sem_habilitar():
    settings = Settings(environment="test", _env_file=None)
    politica = RetentionPolicy.from_settings(settings)
    assert politica.enabled is False and politica.dry_run is True
    assert (politica.deactivated_user_days, politica.receipt_days) == (365, 1825)
    assert (politica.expired_token_days, politica.audit_days, politica.privacy_audit_days) == (30, 1825, 1825)
    assert politica.notification_days == 730 and politica.batch_size == 500


def test_politica_desabilitada_nao_le_nem_apaga_nada(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    _cenario(factory, mongo)
    antes = _estado(factory)
    chamadas = []

    def factory_espiao():
        chamadas.append(1)
        return factory()

    relatorio = RetentionRunner(RetentionPolicy(), factory_espiao, storage, mongo, now=NOW).run()
    assert relatorio.status == "desabilitada" and relatorio.outcomes == []
    assert chamadas == [] and storage.apagados == [] and mongo.audit == []
    assert len(mongo.collections["policy_audit"]) == 2 and len(mongo.ocr_results) == 6
    assert _estado(factory)["recibos"] == antes["recibos"]


def test_tarefa_com_configuracao_padrao_nao_toca_no_banco():
    relatorio = worker.purge_expired_data(settings=Settings(environment="test", _env_file=None),
                                          session_factory=lambda: pytest.fail("não podia abrir sessão"))
    assert relatorio["status"] == "desabilitada" and relatorio["itens"] == []


def test_dry_run_relata_o_que_venceu_sem_alterar_nada(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    ids = _cenario(factory, mongo)
    antes = _estado(factory)
    relatorio = _rodar(factory, mongo, storage, dry_run=True)
    assert relatorio.status == "simulacao" and relatorio.total_processados == 0
    por_tipo = {}
    for item in relatorio.outcomes:
        por_tipo.setdefault(item.tipo, 0)
        por_tipo[item.tipo] += item.candidatos
    assert por_tipo == {"usuarios_desativados": 2, "comprovantes": 0, "tokens_expirados": 4,
                        "auditoria": 2, "notificacoes": 1, "auditoria_privacidade": 1}
    usuarios = [i for i in relatorio.outcomes if i.tipo == "usuarios_desativados" and i.tenant_id == str(TENANT_A)]
    assert usuarios[0].ids == [str(ids["vencido_a"])]
    # nada mudou: banco, armazenamento, MongoDB e auditoria
    depois = _estado(factory)
    assert depois["recibos"] == antes["recibos"] and len(depois["tokens"]) == len(antes["tokens"])
    assert {u.id: u.name for u in depois["usuarios"].values()} == {u.id: u.name for u in antes["usuarios"].values()}
    assert storage.apagados == [] and mongo.audit == []
    assert len(mongo.collections["policy_audit"]) == 2 and len(mongo.collections["notifications"]) == 2


# ----------------------------------------------------------------------------- usuários


def test_anonimiza_so_quem_esta_desativado_alem_do_prazo(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    ids = _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, storage, receipt_days=0)
    estado = _estado(factory)
    for sufixo in ("a", "b"):
        vencido = estado["usuarios"][ids[f"vencido_{sufixo}"]]
        assert vencido.name == ANONYMIZED_NAME and vencido.email == anonymized_email(vencido.id)
        assert vencido.cpf is vencido.phone is vencido.pix_key is vencido.pix_key_type is None
        assert vencido.department is None and vencido.hashed_password != "hash-original"
        assert vencido.cpf_blind_index is None and vencido.pix_key_blind_index is None
        assert vencido.is_active is False and vencido.token_version == 1
        for nome in (f"Recente {sufixo}", f"Ativo {sufixo}", f"Sem Data {sufixo}"):
            intacto = estado["por_nome"][nome]
            assert intacto.cpf == CPF and intacto.name == nome and intacto.hashed_password == "hash-original"
            assert intacto.cpf_blind_index is not None
    # o convite do titular foi anonimizado e revogado
    convite = next(i for i in estado["convites"].values() if i.email == anonymized_email(ids["vencido_a"]))
    assert convite.name is None
    assert convite.status == InvitationStatus.revoked
    # despesas ficam (só o titular foi anonimizado)
    assert ids["despesa_vencido_a"] in estado["despesas"] and ids["despesa_vencido_b"] in estado["despesas"]
    assert relatorio.status == "executada"


def test_cada_tenant_e_tipo_vai_para_a_auditoria_sem_dado_pessoal(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    ids = _cenario(factory, mongo)
    _rodar(factory, mongo, storage, receipt_days=0)
    usuarios = [a for a in mongo.audit if a["resource_type"] == "user"]
    assert {a["tenant_id"] for a in usuarios} == {str(TENANT_A), str(TENANT_B)}
    a = next(a for a in usuarios if a["tenant_id"] == str(TENANT_A))
    assert a["user_id"] == SYSTEM_ACTOR and a["action"] == "expurgo_retencao"
    assert a["reason"] == "retencao:usuarios_desativados:365d"
    assert a["depois"]["processados"] == 1 and a["depois"]["ids"] == [str(ids["vencido_a"])]
    assert a["antes"]["prazo_dias"] == 365
    texto = repr(mongo.audit)
    for pessoal in (CPF, "Vencido a", "vencido.a@x.com", "61999990000"):
        assert pessoal not in texto


def test_prazo_zero_desliga_o_tipo(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=0, expired_token_days=0,
                       audit_days=0, privacy_audit_days=0, notification_days=0)
    assert relatorio.outcomes == [] and mongo.audit == []
    assert all(u.cpf == CPF for u in _estado(factory)["usuarios"].values())


def test_lote_limita_cada_execucao_e_a_seguinte_continua(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    with factory() as s:
        s.add(Tenant(id=TENANT_A, name="A", cnpj="11222333000181"))
        s.flush()
        s.add_all([_usuario(TENANT_A, f"Antigo {n}", ativo=False, desativado_em=dias(500 - n)) for n in range(5)])
        s.commit()
    primeira = _rodar(factory, mongo, storage, batch_size=2, receipt_days=0, expired_token_days=0)
    (item,) = [i for i in primeira.outcomes if i.tipo == "usuarios_desativados"]
    assert (item.candidatos, item.processados) == (5, 2)
    segunda = _rodar(factory, mongo, storage, batch_size=2, receipt_days=0, expired_token_days=0)
    assert [i.candidatos for i in segunda.outcomes if i.tipo == "usuarios_desativados"] == [3]
    anonimizados = [u for u in _estado(factory)["usuarios"].values() if u.name == ANONYMIZED_NAME]
    assert len(anonimizados) == 4


def test_sem_auditoria_nao_ha_anonimizacao_e_os_outros_tenants_seguem(factory):
    class QuebraSoNoTenantA(InMemoryRetentionMongo):
        def record_audit(self, **fields):
            if fields["tenant_id"] == TENANT_A and fields["resource_type"] == "user":
                raise ConnectionError("Mongo fora do ar")
            super().record_audit(**fields)

    mongo, storage = QuebraSoNoTenantA(), FakeStorage()
    ids = _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, storage, receipt_days=0)
    usuarios = _estado(factory)["usuarios"]
    assert usuarios[ids["vencido_a"]].cpf == CPF and usuarios[ids["vencido_a"]].name != ANONYMIZED_NAME
    assert usuarios[ids["vencido_b"]].name == ANONYMIZED_NAME
    falho = next(i for i in relatorio.outcomes if i.tipo == "usuarios_desativados" and i.tenant_id == str(TENANT_A))
    assert falho.erro == "ConnectionError"


def test_anonimizacao_da_retencao_e_a_mesma_do_pedido_do_titular(factory):
    """As duas vias usam apply_user_anonymization: o que uma apaga a outra também apaga."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.application.users import UserManagementService
    from app.db.mongo.privacy_audit import InMemoryPrivacyAuditCollection

    mongo = InMemoryRetentionMongo()
    ids = _cenario(factory, mongo)
    _rodar(factory, mongo, FakeStorage(), receipt_days=0)
    via_retencao = _estado(factory)["usuarios"][ids["vencido_a"]]

    async def via_api():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as s:
            s.add(Tenant(id=TENANT_A, name="A", cnpj="11222333000181"))
            await s.flush()
            titular = _usuario(TENANT_A, "Vencido a", ativo=False, desativado_em=dias(400))
            s.add(titular)
            await s.commit()
            tid = titular.id
        async with sessions() as s:
            service = UserManagementService(SqlAlchemyUserManagementRepository(s), invitations=None,
                                            privacy_audit=InMemoryPrivacyAuditCollection())
            u = await service.anonymize(TENANT_A, tid, actor_id=uuid4())
        await engine.dispose()
        return u

    via_titular = asyncio.run(via_api())
    campos = ("cpf", "phone", "pix_key", "pix_key_type", "department", "manager_id", "is_active",
              "cpf_blind_index", "pix_key_blind_index", "token_version")
    assert [getattr(via_retencao, c) for c in campos] == [getattr(via_titular, c) for c in campos]
    assert via_retencao.name == via_titular.name == ANONYMIZED_NAME


def test_desativar_registra_o_instante_que_a_retencao_usa_para_contar_os_dias():
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def cenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as s:
            s.add(Tenant(id=TENANT_A, name="A", cnpj="11222333000181"))
            await s.flush()
            admin = User(tenant_id=TENANT_A, name="Adm", email="adm@x.com", hashed_password="x", role=UserRole.admin)
            colab = _usuario(TENANT_A, "Colab", ativo=True)
            s.add_all([admin, colab])
            await s.commit()
            colab_id = colab.id
        antes = datetime.now(timezone.utc) - timedelta(seconds=5)
        async with sessions() as s:
            await SqlAlchemyUserManagementRepository(s).deactivate(TENANT_A, colab_id)
        async with sessions() as s:
            u = await s.get(User, colab_id)
        await engine.dispose()
        return antes, u

    antes, u = asyncio.run(cenario())
    assert u.is_active is False and u.deactivated_at is not None
    assert u.deactivated_at.replace(tzinfo=timezone.utc) >= antes


# -------------------------------------------------------------------------- comprovantes


def test_comprovantes_de_usuario_desativado_alem_do_prazo_perdem_arquivo_ocr_e_registro(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    ids = _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=365)
    estado = _estado(factory)
    for sufixo, tenant in (("a", TENANT_A), ("b", TENANT_B)):
        assert ids[f"recibo_vencido_{sufixo}"] not in estado["recibos"]
        assert (tenant, ids[f"chave_vencido_{sufixo}"]) in storage.apagados
        assert ids[f"despesa_vencido_{sufixo}"] in estado["despesas"]  # a despesa fica
        # recente (100 dias) e ativo: comprovante intocado
        for nome in ("recente", "ativo"):
            assert ids[f"recibo_{nome}_{sufixo}"] in estado["recibos"]
    assert len(storage.apagados) == 2
    restantes = {doc["_id"] for doc in mongo.ocr_results}
    assert "ref-vencido-a" not in restantes and "ref-vencido-b" not in restantes and len(restantes) == 4
    audit = [a for a in mongo.audit if a["resource_type"] == "comprovante"]
    assert {a["tenant_id"] for a in audit} == {str(TENANT_A), str(TENANT_B)}
    assert str(ids["recibo_vencido_a"]) in next(a for a in audit if a["tenant_id"] == str(TENANT_A))["depois"]["ids"]
    assert relatorio.total_processados >= 2


def test_falha_no_armazenamento_mantem_o_registro_e_a_proxima_execucao_tenta_de_novo(factory):
    mongo = InMemoryRetentionMongo()
    ids = _cenario(factory, mongo)
    storage = FakeStorage(falha_em={ids["chave_vencido_a"]})
    primeira = _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=365, expired_token_days=0)
    estado = _estado(factory)
    assert ids["recibo_vencido_a"] in estado["recibos"]          # continua listado: será repetido
    assert ids["recibo_vencido_b"] not in estado["recibos"]      # o outro tenant seguiu
    item = next(i for i in primeira.outcomes if i.tipo == "comprovantes" and i.tenant_id == str(TENANT_A))
    assert (item.falhas, item.processados) == (1, 0)
    assert "ref-vencido-a" in {doc["_id"] for doc in mongo.ocr_results}  # texto do OCR só sai com o arquivo

    storage.falha_em.clear()
    segunda = _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=365, expired_token_days=0)
    assert ids["recibo_vencido_a"] not in _estado(factory)["recibos"]
    assert "ref-vencido-a" not in {doc["_id"] for doc in mongo.ocr_results}
    assert next(i for i in segunda.outcomes if i.tipo == "comprovantes" and i.tenant_id == str(TENANT_A)).processados == 1


# ------------------------------------------------------------------------------ tokens


def test_tokens_e_convites_vencidos_alem_do_prazo_saem_e_os_validos_ficam(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    _cenario(factory, mongo)
    _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=0)
    with factory() as s:
        restantes = list(s.scalars(select(PasswordResetToken)))
        convites = {i.email for i in s.scalars(select(Invitation))}
    assert len(restantes) == 4  # 2 por tenant: o de 10 dias e o ainda válido
    assert all(t.expires_at.replace(tzinfo=timezone.utc) > dias(30) for t in restantes)
    assert "velho-a@x.com" not in convites and "velho-b@x.com" not in convites
    assert {"novo-a@x.com", "novo-b@x.com"} <= convites
    audit = [a for a in mongo.audit if a["resource_type"] == "token"]
    assert len(audit) == 2 and all(a["depois"]["processados"] == 2 for a in audit)  # 1 token + 1 convite por tenant


# ------------------------------------------------------------------------------ MongoDB


def test_auditoria_e_notificacoes_antigas_saem_e_o_expurgo_fica_registrado(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, storage, deactivated_user_days=0, receipt_days=0, expired_token_days=0)
    assert [d["n"] for d in mongo.collections["policy_audit"]] == ["novo"]
    assert mongo.collections["approval_audit"] == []
    assert [d["n"] for d in mongo.collections["notifications"]] == ["nova"]
    assert [d["n"] for d in mongo.collections["privacy_audit"]] == ["novo"]
    por_colecao = {i.colecao: i.processados for i in relatorio.outcomes if i.colecao}
    assert por_colecao == {"policy_audit": 1, "approval_audit": 1, "notifications": 1, "privacy_audit": 1}
    registros = {a["resource_type"]: a for a in mongo.audit}
    assert set(registros) == {"policy_audit", "approval_audit", "notifications", "privacy_audit"}
    assert registros["policy_audit"]["depois"] == {"processados": 1, "collection": "policy_audit"}
    assert registros["policy_audit"]["tenant_id"] == "plataforma" and registros["policy_audit"]["user_id"] == SYSTEM_ACTOR


def test_falha_numa_collection_nao_impede_as_demais(factory):
    class PoliticasFora(InMemoryRetentionMongo):
        def delete_older_than(self, collection, cutoff):
            if collection == POLICY_AUDIT:
                raise TimeoutError("mongo")
            return super().delete_older_than(collection, cutoff)

    mongo = PoliticasFora()
    _cenario(factory, mongo)
    relatorio = _rodar(factory, mongo, FakeStorage(), deactivated_user_days=0, receipt_days=0, expired_token_days=0)
    quebrado = next(i for i in relatorio.outcomes if i.colecao == "policy_audit")
    assert quebrado.erro == "TimeoutError"
    assert mongo.collections["notifications"][0]["n"] == "nova" and len(mongo.collections["notifications"]) == 1


# ------------------------------------------------------------------------------ Celery


def test_tarefa_esta_registrada_no_celery_e_agendada_todo_dia():
    assert worker.TASK_NAME in celery_app.tasks
    assert "app.modules.retention.worker" in celery_app.conf.include
    agenda = worker.configure_retention_beat_schedule()
    entrada = agenda["purge-expired-personal-data-daily"]
    assert entrada["task"] == "retention.purge_expired_data"
    assert (entrada["schedule"].hour, entrada["schedule"].minute) == ({3}, {30})
    # registrar de novo não duplica nem apaga o agendamento de outros módulos
    from app.modules.analytics.worker import configure_analytics_beat_schedule
    configure_analytics_beat_schedule()
    final = worker.configure_retention_beat_schedule()
    assert {"purge-expired-personal-data-daily", "calculate-category-spend-forecasts-daily"} <= set(final)


def test_tarefa_executa_com_a_politica_das_configuracoes(factory):
    mongo, storage = InMemoryRetentionMongo(), FakeStorage()
    ids = _cenario(factory, mongo)
    settings = Settings(environment="test", retention_enabled=True, retention_dry_run=False,
                        retention_receipt_days=0, _env_file=None)
    relatorio = worker.purge_expired_data(settings=settings, session_factory=factory, storage=storage, mongo=mongo)
    assert relatorio["status"] == "executada" and relatorio["processados"] > 0
    assert _estado(factory)["usuarios"][ids["vencido_a"]].name == ANONYMIZED_NAME
    # argumento dry_run da execução manual vence a configuração
    mongo2, storage2 = InMemoryRetentionMongo(), FakeStorage()
    simulado = worker.purge_expired_data(dry_run=True, settings=settings, session_factory=factory,
                                         storage=storage2, mongo=mongo2)
    assert simulado["status"] == "simulacao" and simulado["processados"] == 0


def test_comando_manual_repassa_o_modo(monkeypatch, capsys):
    recebido = []
    monkeypatch.setattr(retention_cli, "purge_expired_data", lambda dry_run: recebido.append(dry_run) or {"status": "ok"})
    assert retention_cli.main(["--dry-run"]) == 0
    assert retention_cli.main(["--execute"]) == 0
    assert retention_cli.main([]) == 0
    assert recebido == [True, False, None]
    assert '"status": "ok"' in capsys.readouterr().out


def test_politica_vem_das_variaveis_de_ambiente(monkeypatch):
    monkeypatch.setenv("CREDLY_RETENTION_ENABLED", "true")
    monkeypatch.setenv("CREDLY_RETENTION_DRY_RUN", "false")
    monkeypatch.setenv("CREDLY_RETENTION_DEACTIVATED_USER_DAYS", "90")
    monkeypatch.setenv("CREDLY_RETENTION_NOTIFICATION_DAYS", "0")
    politica = RetentionPolicy.from_settings(Settings(environment="test", _env_file=None))
    assert (politica.enabled, politica.dry_run, politica.deactivated_user_days, politica.notification_days) == \
        (True, False, 90, 0)
