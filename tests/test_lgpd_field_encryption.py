"""LGPD · cifra em repouso de CPF, telefone e chave PIX (models.py:198-207 do relatório).

Antes: as três colunas guardavam texto puro (String(11)/(20)/(255)); quem lesse o banco, um
backup ou uma réplica via o CPF e a chave PIX de todos. Agora o banco guarda AES-256-GCM por
campo, com chave do ambiente, rotação por chaveiro e índice cego (HMAC) para busca.
"""
import asyncio
import base64
import os
import re
import secrets
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.users import UserManagementService
from app.db.postgres.models import Base, Tenant, User, UserRole
from app.infrastructure.field_encryption import (
    DEVELOPMENT_BLIND_INDEX_KEY,
    DEVELOPMENT_ENCRYPTION_KEYS,
    FieldDecryptionError,
    FieldEncryptionNotConfigured,
    build_cipher,
    cipher_from_settings,
    get_field_cipher,
    is_encrypted,
    normalize_for_index,
    parse_keyring,
    set_field_cipher,
)
from app.infrastructure.settings import Settings
from app.infrastructure.users import SqlAlchemyUserManagementRepository

TENANT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
CPF, FONE, PIX = "52998224725", "61999990000", "maria@pix.example.com"


def _key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def _cipher(ids=("k1",), blind=None):
    return build_cipher(",".join(f"{i}:{_key()}" for i in ids), blind or _key())


@pytest.fixture(autouse=True)
def restore_process_cipher():
    set_field_cipher(None)
    yield
    set_field_cipher(None)


# --------------------------------------------------------------------------- a cifra


def test_texto_cifrado_nao_contem_o_valor_e_muda_a_cada_gravacao():
    cipher = _cipher()
    a = cipher.encrypt(CPF, context="user.cpf")
    b = cipher.encrypt(CPF, context="user.cpf")
    assert a.startswith("enc:v1:k1:") and is_encrypted(a)
    assert CPF not in a and a != b  # nonce aleatório: quem vê o banco não enxerga CPF repetido
    assert cipher.decrypt(a, context="user.cpf") == cipher.decrypt(b, context="user.cpf") == CPF


def test_acentos_e_valores_longos_fazem_ida_e_volta():
    cipher = _cipher()
    valor = "chave-pix-çãõ-" + "x" * 240
    assert cipher.decrypt(cipher.encrypt(valor, context="user.pix_key"), context="user.pix_key") == valor


def test_texto_cifrado_de_um_campo_nao_decifra_em_outro():
    cipher = _cipher()
    token = cipher.encrypt(CPF, context="user.cpf")
    with pytest.raises(FieldDecryptionError):
        cipher.decrypt(token, context="user.phone")


def test_adulteracao_e_chave_errada_sao_detectadas():
    cipher = _cipher()
    token = cipher.encrypt(CPF, context="user.cpf")
    prefixo, carga = token.rsplit(":", 1)
    adulterado = prefixo + ":" + ("A" if carga[0] != "A" else "B") + carga[1:]
    with pytest.raises(FieldDecryptionError):
        cipher.decrypt(adulterado, context="user.cpf")
    with pytest.raises(FieldDecryptionError):
        _cipher().decrypt(token, context="user.cpf")  # outra chave, mesmo id "k1"
    with pytest.raises(FieldDecryptionError):
        cipher.decrypt("11144477735", context="user.cpf")  # texto puro não é cifrado


def test_rotacao_a_chave_antiga_continua_decifrando_e_a_nova_cifra():
    antigo = _cipher(("k1",))
    token_antigo = antigo.encrypt(PIX, context="user.pix_key")
    chave_k1 = dict(antigo.keys)["k1"]
    rotacionado = build_cipher(
        f"k2:{_key()},k1:{base64.urlsafe_b64encode(chave_k1).decode()}", _key()
    )
    assert rotacionado.active_key_id == "k2"
    assert rotacionado.decrypt(token_antigo, context="user.pix_key") == PIX
    assert rotacionado.encrypt(PIX, context="user.pix_key").startswith("enc:v1:k2:")
    assert rotacionado.key_id_of(token_antigo) == "k1"
    # tirar k1 do chaveiro antes de regravar quebra a leitura, com erro claro e sem vazar chave
    chave_k2 = base64.urlsafe_b64encode(dict(rotacionado.keys)["k2"]).decode()
    sem_k1 = build_cipher(f"k2:{chave_k2}", _key())
    with pytest.raises(FieldDecryptionError, match="'k1' não está no chaveiro"):
        sem_k1.decrypt(token_antigo, context="user.pix_key")


@pytest.mark.parametrize("bruto", [
    "", "sem-separador", "k1:curta", "k1:@@@@", ":" + "A" * 43, "k!:" + "A" * 43,
    f"k1:{base64.urlsafe_b64encode(os.urandom(16)).decode()}",  # 16 bytes, não 32
])
def test_chaveiro_malformado_e_recusado(bruto):
    with pytest.raises(ValueError) as erro:
        parse_keyring(bruto)
    assert "A" * 20 not in str(erro.value)


def test_id_de_chave_repetido_e_recusado():
    chave = _key()
    with pytest.raises(ValueError, match="repetido"):
        parse_keyring(f"k1:{chave},k1:{chave}")


def test_indice_cego_e_estavel_normalizado_e_separado_por_campo():
    cipher = _cipher()
    a = cipher.blind_index("529.982.247-25", context="user.cpf")
    assert a == cipher.blind_index(CPF, context="user.cpf")  # pontuação não muda o índice do CPF
    assert re.fullmatch(r"[0-9a-f]{64}", a) and CPF not in a
    assert a != cipher.blind_index(CPF, context="user.pix_key")  # mesmo valor, campo diferente
    assert cipher.blind_index("Maria@PIX.example.com ", context="user.pix_key") == \
        cipher.blind_index(PIX, context="user.pix_key")
    assert a != _cipher().blind_index(CPF, context="user.cpf")  # outra chave de índice
    assert normalize_for_index("user.cpf", " 529.982.247-25 ") == CPF


# ----------------------------------------------------------------------- configuração


def test_development_e_test_sem_chave_usam_a_chave_publica_de_desenvolvimento():
    for ambiente in ("development", "test"):
        cipher = cipher_from_settings(Settings(environment=ambiente, _env_file=None))
        assert cipher.active_key_id == "dev"
        assert cipher.keys == build_cipher(DEVELOPMENT_ENCRYPTION_KEYS, DEVELOPMENT_BLIND_INDEX_KEY).keys


def test_production_sem_chave_recusa_e_nao_cai_na_chave_publica():
    with pytest.raises(FieldEncryptionNotConfigured, match="CREDLY_PII_ENCRYPTION_KEYS"):
        cipher_from_settings(Settings(environment="production", _env_file=None))
    with pytest.raises(FieldEncryptionNotConfigured):  # só metade configurada também não vale
        cipher_from_settings(Settings(
            environment="production", pii_encryption_keys=f"k1:{_key()}", _env_file=None,
        ))
    with pytest.raises(FieldEncryptionNotConfigured):
        cipher_from_settings(Settings(
            environment="development", pii_blind_index_key=_key(), _env_file=None,
        ))


def test_production_com_as_duas_chaves_cifra_com_elas():
    chave, indice = _key(), _key()
    cipher = cipher_from_settings(Settings(
        environment="production", pii_encryption_keys=f"2026:{chave}", pii_blind_index_key=indice,
        _env_file=None,
    ))
    assert cipher.active_key_id == "2026"
    assert "dev" not in {key_id for key_id, _ in cipher.keys}


def test_chave_malformada_derruba_o_boot_sem_repetir_a_chave():
    segredo = "k1:isto-nao-e-base64-valido-" + "Z" * 8
    with pytest.raises(ValidationError) as erro:
        Settings(environment="development", pii_encryption_keys=segredo, _env_file=None)
    assert "Z" * 8 not in str(erro.value)
    with pytest.raises(ValidationError):
        Settings(environment="development", pii_blind_index_key="curta", _env_file=None)


def test_variavel_vazia_equivale_a_nao_configurada():
    settings = Settings(environment="development", pii_encryption_keys="  ", pii_blind_index_key="", _env_file=None)
    assert settings.pii_encryption_keys is None and settings.pii_blind_index_key is None


def test_api_em_production_nao_sobe_sem_as_chaves():
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(Settings(
        environment="production", jwt_secret=secrets.token_urlsafe(32),
        _env_file=None,
    ))
    with pytest.raises(FieldEncryptionNotConfigured):
        with TestClient(app):
            pass


def test_env_example_e_compose_nao_trazem_chave_real_e_o_homolog_exige_as_chaves():
    raiz = Path(__file__).resolve().parents[1]
    exemplo = (raiz / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^CREDLY_PII_ENCRYPTION_KEYS=$", exemplo, re.M)
    assert re.search(r"^CREDLY_PII_BLIND_INDEX_KEY=$", exemplo, re.M)
    homolog = (raiz / "docker-compose.homolog.yml").read_text(encoding="utf-8")
    assert "CREDLY_PII_ENCRYPTION_KEYS: ${CREDLY_PII_ENCRYPTION_KEYS:?" in homolog
    assert "CREDLY_PII_BLIND_INDEX_KEY: ${CREDLY_PII_BLIND_INDEX_KEY:?" in homolog
    assert "CREDLY_RETENTION_ENABLED: ${CREDLY_RETENTION_ENABLED:-false}" in homolog


# ------------------------------------------------------------------- na coluna (ORM)


async def _banco():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as s:
        s.add(Tenant(id=TENANT, name="A", cnpj="11222333000181"))
        await s.commit()
    return engine, sessions


def _usuario(**extra) -> User:
    return User(tenant_id=TENANT, name="Maria", email=f"{uuid4().hex[:8]}@a.com", hashed_password="x",
                role=UserRole.colaborador, **extra)


async def _cru(engine, user_id):
    async with engine.connect() as conn:
        row = (await conn.execute(
            text('SELECT cpf, phone, pix_key, cpf_blind_index, pix_key_blind_index FROM "user" WHERE id = :i'),
            {"i": user_id.hex},
        )).one()
    return row


def test_banco_guarda_texto_cifrado_e_a_aplicacao_continua_vendo_texto_puro():
    async def cenario():
        engine, sessions = await _banco()
        async with sessions() as s:
            u = _usuario(cpf=CPF, phone=FONE, pix_key=PIX, pix_key_type="email")
            s.add(u)
            await s.commit()
            uid = u.id
        cru = await _cru(engine, uid)
        async with sessions() as s:
            lido = await s.get(User, uid)
        await engine.dispose()
        return cru, lido

    cru, lido = asyncio.run(cenario())
    for coluna, valor in zip(cru[:3], (CPF, FONE, PIX)):
        assert coluna.startswith("enc:v1:") and valor not in coluna
    assert (lido.cpf, lido.phone, lido.pix_key) == (CPF, FONE, PIX)
    cipher = get_field_cipher()
    assert cru.cpf_blind_index == cipher.blind_index(CPF, context="user.cpf")
    assert cru.pix_key_blind_index == cipher.blind_index(PIX, context="user.pix_key")


def test_busca_por_cpf_usa_o_indice_cego_e_acompanha_atualizacoes():
    async def cenario():
        engine, sessions = await _banco()
        async with sessions() as s:
            a, b = _usuario(cpf=CPF), _usuario(cpf="11144477735")
            s.add_all([a, b])
            await s.commit()
            ids = (a.id, b.id)
        cipher = get_field_cipher()

        async def achar(cpf):
            async with sessions() as s:
                return [u.id for u in await s.scalars(select(User).where(
                    User.tenant_id == TENANT,
                    User.cpf_blind_index == cipher.blind_index(cpf, context="user.cpf")))]

        achou = await achar("529.982.247-25")  # com pontuação
        async with sessions() as s:
            # a coluna cifrada nunca casa com o texto puro: por isso existe o índice
            coluna_cifrada = list(await s.scalars(select(User.id).where(User.cpf == CPF)))
        async with sessions() as s:
            u = await s.get(User, ids[0])
            u.cpf = "39053344705"
            await s.commit()
        depois = (await achar(CPF), await achar("39053344705"))
        async with sessions() as s:
            u = await s.get(User, ids[0])
            u.cpf = None
            await s.commit()
        limpo = await achar("39053344705")
        await engine.dispose()
        return ids, achou, coluna_cifrada, depois, limpo

    ids, achou, coluna_cifrada, depois, limpo = asyncio.run(cenario())
    assert achou == [ids[0]]
    assert coluna_cifrada == []
    assert depois == ([], [ids[0]]) and limpo == []


def test_atualizar_outro_campo_nao_toca_o_indice_nem_exige_ler_o_cpf():
    async def cenario():
        engine, sessions = await _banco()
        async with sessions() as s:
            u = _usuario(cpf=CPF)
            s.add(u)
            await s.commit()
            uid = u.id
        antes = await _cru(engine, uid)
        async with sessions() as s:
            u = await s.get(User, uid)
            u.name = "Maria Silva"
            await s.commit()
        depois = await _cru(engine, uid)
        await engine.dispose()
        return antes, depois

    antes, depois = asyncio.run(cenario())
    assert antes.cpf_blind_index == depois.cpf_blind_index
    assert antes.cpf == depois.cpf  # o texto cifrado nem foi regravado


def test_linha_antiga_em_texto_puro_ainda_e_lida_e_texto_trocado_de_coluna_falha():
    async def cenario():
        engine, sessions = await _banco()
        async with sessions() as s:
            u = _usuario(cpf=CPF, phone=FONE)
            s.add(u)
            await s.commit()
            uid = u.id
        async with engine.begin() as conn:  # linha anterior à migração, inserida por SQL direto
            await conn.execute(text('UPDATE "user" SET pix_key = :p WHERE id = :i'),
                               {"p": "chave-legada-em-texto-puro", "i": uid.hex})
        async with sessions() as s:
            legado = (await s.get(User, uid)).pix_key
        # cola o texto cifrado do CPF na coluna do telefone: o contexto autenticado recusa
        async with engine.begin() as conn:
            cpf_cifrado = (await conn.execute(text('SELECT cpf FROM "user" WHERE id = :i'), {"i": uid.hex})).scalar()
            await conn.execute(text('UPDATE "user" SET phone = :c WHERE id = :i'), {"c": cpf_cifrado, "i": uid.hex})
        erro = None
        async with sessions() as s:
            try:
                await s.get(User, uid)
            except FieldDecryptionError as e:
                erro = e
        await engine.dispose()
        return legado, erro

    legado, erro = asyncio.run(cenario())
    assert legado == "chave-legada-em-texto-puro"
    assert isinstance(erro, FieldDecryptionError) and CPF not in str(erro)


def test_rotacao_de_chave_nao_impede_ler_o_que_foi_gravado_com_a_chave_antiga():
    async def cenario():
        antiga = _cipher(("k1",))
        set_field_cipher(antiga)
        engine, sessions = await _banco()
        async with sessions() as s:
            u = _usuario(cpf=CPF, pix_key=PIX)
            s.add(u)
            await s.commit()
            uid = u.id
        chave_k1 = base64.urlsafe_b64encode(dict(antiga.keys)["k1"]).decode()
        set_field_cipher(build_cipher(f"k2:{_key()},k1:{chave_k1}", base64.urlsafe_b64encode(antiga.blind_index_key).decode()))
        async with sessions() as s:
            antes = (await s.get(User, uid)).cpf
        async with sessions() as s:
            u = await s.get(User, uid)
            u.pix_key = "nova-chave"
            await s.commit()
        cru = await _cru(engine, uid)
        await engine.dispose()
        return antes, cru

    antes, cru = asyncio.run(cenario())
    assert antes == CPF
    assert cru.cpf.startswith("enc:v1:k1:") and cru.pix_key.startswith("enc:v1:k2:")


def test_importacao_csv_e_consulta_por_e_mail_continuam_funcionando_com_usuario_cifrado():
    async def cenario():
        engine, sessions = await _banco()
        async with sessions() as s:
            s.add(_usuario(cpf=CPF, phone=FONE, pix_key=PIX))
            s.add(User(tenant_id=TENANT, name="Ja Existe", email="ja@a.com", hashed_password="x",
                       role=UserRole.colaborador, cpf="11144477735"))
            await s.commit()

        class Convites:
            async def issue(self, tenant_id, email, role, name=None):
                from types import SimpleNamespace
                return SimpleNamespace(id=uuid4())

        async with sessions() as s:
            service = UserManagementService(SqlAlchemyUserManagementRepository(s), invitations=Convites())
            relatorio = await service.import_csv(
                TENANT, "nome;email;role\nNova Pessoa;nova@a.com;user\nJa Existe;ja@a.com;user\n")
            lista = await service.list(TENANT)
        await engine.dispose()
        return relatorio, lista

    relatorio, lista = asyncio.run(cenario())
    assert (relatorio.accepted_count, relatorio.rejected_count) == (1, 1)
    assert {u.cpf for u in lista} == {CPF, "11144477735"}


def test_seed_de_demonstracao_grava_cpf_cifrado():
    from datetime import date, datetime, timezone

    from app.db import seed_demo

    async def cenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await seed_demo.aplicar(engine, referencia=date(2026, 11, 18),
                                agora=datetime(2026, 11, 18, 12, tzinfo=timezone.utc), senha="senha-de-teste")
        async with engine.connect() as conn:
            crus = [r[0] for r in await conn.execute(text('SELECT cpf FROM "user" WHERE cpf IS NOT NULL'))]
        sessions = async_sessionmaker(engine)
        async with sessions() as s:
            lidos = [u.cpf for u in await s.scalars(select(User)) if u.cpf]
        await engine.dispose()
        return crus, lidos

    crus, lidos = asyncio.run(cenario())
    assert crus and all(valor.startswith("enc:v1:") for valor in crus)
    assert all(seed_demo.cpf_valido(cpf) for cpf in lidos) and len(lidos) == len(crus)


def test_mascaramento_do_cpf_antes_do_llm_nao_depende_da_cifra():
    from app.domain.privacy import mask_personal_data

    assert mask_personal_data(f"CPF 529.982.247-25 e {CPF}") == "CPF [CPF_OCULTO] e [CPF_OCULTO]"
