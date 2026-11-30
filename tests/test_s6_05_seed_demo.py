"""S6-05 · o seed de demonstração cria 2 tenants com 6 meses de dados, é
idempotente e não usa dados pessoais reais."""
import asyncio
import functools
import io
import logging
import threading
from datetime import date, datetime, timezone

import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.object_storage import ReceiptStorageError, S3ReceiptStorage
from app.db import seed_demo, seed_guard
from app.infrastructure.settings import Settings
from app.db.postgres.models import (
    Base, Expense, ExpenseCategory, PolicyRule, Receipt, ReimbursementPolicy, Tenant, Trip,
    TripStatus, User, UserRole,
)

REFERENCIA = date(2026, 11, 18)
AGORA = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
MODELOS = (Tenant, User, ExpenseCategory, ReimbursementPolicy, PolicyRule, Trip, Expense, Receipt)


async def _contagens(engine) -> dict[str, int]:
    async with AsyncSession(engine) as s:
        return {m.__name__: await s.scalar(select(func.count()).select_from(m)) for m in MODELOS}


async def _rodar(referencias: list[date], resetar_no_fim: bool = False):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    resultados = []
    for ref in referencias:
        await seed_demo.aplicar(engine, referencia=ref, agora=AGORA, senha="senha-de-teste")
        resultados.append(await _contagens(engine))
    if resetar_no_fim:
        await seed_demo.aplicar(engine, referencia=referencias[-1], agora=AGORA, resetar=True,
                                senha="senha-de-teste")
        resultados.append(await _contagens(engine))
    async with AsyncSession(engine) as s:
        users = (await s.scalars(select(User))).all()
        trips = (await s.scalars(select(Trip))).all()
        expenses = (await s.scalars(select(Expense))).all()
    await engine.dispose()
    return resultados, users, trips, expenses


def test_cria_dois_tenants_com_seis_meses_de_viagens():
    (cont,), users, trips, expenses = asyncio.run(_rodar([REFERENCIA]))
    assert cont["Tenant"] == 2
    assert cont["ReimbursementPolicy"] == 2
    assert cont["Trip"] == sum(t.viagens + seed_demo.ABERTAS_POR_TENANT for t in seed_demo.TENANTS)
    assert cont["Expense"] == cont["Receipt"] > 0
    enviadas = [t for t in trips if t.status != TripStatus.aberta]
    assert all(t.end_date < REFERENCIA for t in enviadas)
    meses = {(t.start_date.year, t.start_date.month) for t in enviadas}
    assert meses == {(2026, m) for m in range(5, 11)}  # maio a outubro
    assert {e.policy_status for e in expenses} <= {"conforme", "alerta"}
    assert any(e.policy_status == "alerta" for e in expenses)


def test_viagens_usam_o_fluxo_real_de_aprovacao_com_despesas_coerentes():
    _, users, trips, expenses = asyncio.run(_rodar([REFERENCIA]))
    admins = {u.tenant_id: u.id for u in users if u.role == UserRole.admin}
    despesas = {}
    for e in expenses:
        despesas.setdefault(e.trip_id, []).append(e)
    assert all(t.status != TripStatus.encerrada for t in trips)  # nada no formato legado

    for tenant in seed_demo.TENANTS:
        do_tenant = [t for t in trips if t.tenant_id == tenant.id]
        por_status = {s: [t for t in do_tenant if t.status.value == s]
                      for s in ("aberta", "aguardando_aprovacao", "aprovada", "rejeitada")}
        assert len(por_status["aguardando_aprovacao"]) == seed_demo.PENDENTES_POR_TENANT
        assert len(por_status["aberta"]) == seed_demo.ABERTAS_POR_TENANT
        assert por_status["aprovada"] and por_status["rejeitada"]
        assert sum(map(len, por_status.values())) == len(do_tenant)

        for t in por_status["aberta"]:
            assert t.end_date is None
            assert (t.submitted_at, t.decided_at, t.decided_by_user_id, t.rejection_reason) == (None,) * 4
            assert t.approval_status == "pendente"
            assert despesas[t.id] and {e.status for e in despesas[t.id]} == {"registrada"}
        for t in por_status["aguardando_aprovacao"]:
            assert t.submitted_at is not None
            assert (t.decided_at, t.decided_by_user_id, t.rejection_reason) == (None,) * 3
            assert t.approval_status == "aguardando_aprovacao" and t.closed_at == t.submitted_at
            assert {e.status for e in despesas[t.id]} == {"registrada"}
        for t in por_status["aprovada"]:
            assert t.submitted_at <= t.decided_at
            assert t.decided_by_user_id == admins[tenant.id] and t.rejection_reason is None
            assert t.approval_status == "aprovada" and t.approved_at == t.decided_at
            assert {e.status for e in despesas[t.id]} == {"aprovada"}
        for t in por_status["rejeitada"]:
            assert t.submitted_at <= t.decided_at
            assert t.decided_by_user_id == admins[tenant.id] and t.rejection_reason
            assert t.approval_status == "rejeitada" and t.approved_at is None
            estados = [e.status for e in despesas[t.id]]
            assert estados.count("rejeitada") == 1 and set(estados) <= {"rejeitada", "aprovada"}
        # A fila é das viagens enviadas mais recentemente.
        decididas = por_status["aprovada"] + por_status["rejeitada"]
        assert (min(t.submitted_at for t in por_status["aguardando_aprovacao"])
                >= max(t.submitted_at for t in decididas))


def test_pode_rodar_de_novo_sem_duplicar():
    resultados, *_ = asyncio.run(_rodar([REFERENCIA, REFERENCIA, date(2027, 1, 10)], resetar_no_fim=True))
    assert all(r == resultados[0] for r in resultados)


def test_nenhum_dado_pessoal_real():
    _, users, _, _ = asyncio.run(_rodar([REFERENCIA]))
    assert all(u.email.endswith(".example.com") for u in users)
    assert all(seed_demo.cpf_valido(u.cpf) for u in users)
    assert len({u.cpf for u in users}) == len(users)


def test_geracao_e_deterministica():
    politicas = {t.id: seed_demo.regras_padrao(t.id) for t in seed_demo.TENANTS}
    a = seed_demo.gerar(REFERENCIA, politicas, AGORA)
    b = seed_demo.gerar(REFERENCIA, politicas, AGORA)
    assert [e["amount"] for e in a["expenses"]] == [e["amount"] for e in b["expenses"]]
    assert [u["cpf"] for u in a["users"]] == [u["cpf"] for u in b["users"]]


# ---- imagens das notas no armazenamento (MinIO) ------------------------------------------------

@functools.cache
def _dados() -> dict[str, list[dict]]:
    politicas = {t.id: seed_demo.regras_padrao(t.id) for t in seed_demo.TENANTS}
    return seed_demo.gerar(REFERENCIA, politicas, AGORA)


@pytest.fixture
def render_barato(monkeypatch):
    """~970 JPEGs de verdade custam ~14 s; os testes de envio só precisam de bytes de JPEG."""
    monkeypatch.setattr(seed_demo, "renderizar_nota", lambda nota: b"\xff\xd8\xff" + nota.object_key.encode())


class ArmazenamentoFake:
    """Guarda o que recebe; `erro` falha todos os envios, `falhar` só as chaves listadas."""

    def __init__(self, erro: Exception | None = None, falhar: frozenset[str] = frozenset()):
        self.erro, self.falhar = erro, falhar
        self.enviados: dict[str, bytes] = {}
        self.chamadas = 0
        self._trava = threading.Lock()

    def upload_receipt(self, tenant_id, object_key, data, **_):
        with self._trava:
            self.chamadas += 1
        if self.erro is not None:
            raise self.erro
        if object_key in self.falhar:
            raise ReceiptStorageError("Armazenamento respondeu 500 a PUT")
        self.enviados[object_key] = data


def test_cada_nota_semeada_recebe_um_upload_no_seu_object_key(render_barato):
    dados = _dados()
    chaves = [r["object_key"] for r in dados["receipts"]]
    fake = ArmazenamentoFake()

    assert seed_demo.enviar_notas(dados, fake) == (len(chaves), 0)

    assert len(chaves) > 900
    assert set(fake.enviados) == set(chaves) and fake.chamadas == len(chaves)  # 1 PUT por nota
    assert all(img.startswith(b"\xff\xd8\xff") for img in fake.enviados.values())


def test_a_imagem_da_nota_e_um_jpeg_branco_e_pequeno():
    notas = seed_demo.notas_a_enviar(_dados())
    por_categoria = {n.categoria: n for n in notas}  # uma nota de cada categoria
    assert len(por_categoria) >= 5
    for nota in por_categoria.values():
        dados_jpeg = seed_demo.renderizar_nota(nota)
        imagem = Image.open(io.BytesIO(dados_jpeg))
        assert imagem.format == "JPEG" and imagem.width >= 400
        assert imagem.getpixel((2, 2)) == (255, 255, 255)  # fundo branco
        assert imagem.getpixel((imagem.width // 2, imagem.height - 2)) == (255, 255, 255)
        assert 0 < len(dados_jpeg) < 200 * 1024
        assert seed_demo.renderizar_nota(nota) == dados_jpeg  # determinística


def test_as_notas_trazem_os_dados_da_despesa():
    dados = _dados()
    notas = {n.object_key: n for n in seed_demo.notas_a_enviar(dados)}
    despesas = {d["id"]: d for d in dados["expenses"]}
    assert len(notas) == len(dados["receipts"])
    for r in dados["receipts"]:
        nota, despesa = notas[r["object_key"]], despesas[r["expense_id"]]
        assert (nota.valor, nota.data, nota.tenant_id) == (
            despesa["amount"], despesa["expense_date"], despesa["tenant_id"])
    assert seed_demo._numero_br(seed_demo._dinheiro(1234.5)) == "1.234,50"


def test_object_keys_do_seed_passam_na_validacao_de_leitura_da_api():
    # A API só entrega URL para chaves `{tenant}/receipts/{uuid v4}.ext`; o ID da despesa é uuid5.
    api = S3ReceiptStorage(endpoint="http://localhost:9000", access_key="a", secret_key="s",
                           bucket="credly-receipts")
    receipts = _dados()["receipts"]
    for r in receipts:
        assert api.create_receipt_read_url(r["tenant_id"], r["object_key"]).object_key == r["object_key"]
    assert len({r["object_key"] for r in receipts}) == len(receipts)


def test_falha_de_armazenamento_nao_aborta_o_seed_e_nao_tenta_o_resto(caplog, render_barato):
    dados = _dados()
    fake = ArmazenamentoFake(erro=ReceiptStorageError("Armazenamento indisponível (URLError) em PUT"))
    with caplog.at_level(logging.WARNING, logger="credly.seed_demo"):
        resultado = seed_demo.enviar_notas(dados, fake)
    assert resultado == (0, len(dados["receipts"]))
    assert fake.chamadas == 1  # só a sonda: não espera ~1000 timeouts
    assert "indisponível" in caplog.text
    assert not any(r["object_key"] in caplog.text for r in dados["receipts"])


def test_falha_em_algumas_notas_continua_com_as_demais(caplog, render_barato):
    dados = _dados()
    chaves = [r["object_key"] for r in dados["receipts"]]
    fake = ArmazenamentoFake(falhar=frozenset({chaves[10], chaves[500]}))
    with caplog.at_level(logging.WARNING, logger="credly.seed_demo"):
        resultado = seed_demo.enviar_notas(dados, fake)
    assert resultado == (len(chaves) - 2, 2)
    assert set(fake.enviados) == set(chaves) - {chaves[10], chaves[500]}
    assert "2 de" in caplog.text


def test_sem_armazenamento_configurado_so_avisa(caplog):
    dados = _dados()
    with caplog.at_level(logging.WARNING, logger="credly.seed_demo"):
        assert seed_demo.enviar_notas(dados, None) == (0, len(dados["receipts"]))
    assert "não configurado" in caplog.text


def test_minio_inacessivel_de_verdade_nao_levanta():
    fora = S3ReceiptStorage(endpoint="http://127.0.0.1:1", access_key="a", secret_key="s",
                            bucket="credly-receipts")  # porta 1: conexão recusada
    dados = _dados()
    assert seed_demo.enviar_notas(dados, fora) == (0, len(dados["receipts"]))


def test_main_termina_com_sucesso_mesmo_com_o_minio_fora(monkeypatch, capsys):
    dados = _dados()

    class Motor:
        async def dispose(self):
            pass

    async def aplicar_falso(engine, **_):
        return dados

    monkeypatch.setattr(seed_guard, "get_settings",
                        lambda: Settings(environment="development", _env_file=None))
    monkeypatch.setattr(seed_demo, "create_async_engine", lambda *a, **k: Motor())
    monkeypatch.setattr(seed_demo, "aplicar", aplicar_falso)
    monkeypatch.setattr(seed_demo, "_armazenamento_do_ambiente",
                        lambda: ArmazenamentoFake(erro=ReceiptStorageError("fora")))

    asyncio.run(seed_demo._main([]))  # não levanta

    saida = capsys.readouterr().out
    assert "Seed de demonstração aplicado" in saida
    assert f"0 enviadas, {len(dados['receipts'])} sem imagem" in saida
