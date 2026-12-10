"""LGPD · migração que cifra os dados existentes (e o downgrade que decifra) e rotação de chave.

A varredura (app/db/pii_encryption.py) roda no SQLite aqui; o teste do final roda a
migração b4155b3df1e0 de verdade no PostgreSQL migrado (pulado sem PostgreSQL), inclusive
sob RLS forçado como `api_user`.
"""
import base64
import importlib.util
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.db import rotate_pii_keys
from app.db.pii_encryption import decrypt_existing, encrypt_existing, rotate_keys
from app.db.postgres.models import Base
from app.infrastructure import field_encryption
from app.infrastructure.field_encryption import (
    FieldDecryptionError,
    build_cipher,
    cipher_from_settings,
    is_encrypted,
    set_field_cipher,
)
from app.infrastructure.settings import get_settings
from credly_test_support.rls_pin import pin_scope

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/b4155b3df1e0_lgpd_pii_encryption.py"


def _key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def _cipher(spec: str | None = None, blind: str | None = None):
    return build_cipher(spec or f"k1:{_key()}", blind or _key())


@pytest.fixture(autouse=True)
def restore_process_cipher():
    set_field_cipher(None)
    yield
    set_field_cipher(None)


def _sqlite_com_legado():
    """SQLite com o schema novo e linhas gravadas como o código antigo gravava: texto puro."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for tenant, cnpj in ((TENANT_A, "11222333000181"), (TENANT_B, "11444777000161")):
            conn.execute(text("INSERT INTO tenant (id, name, cnpj, plan, status, created_at, updated_at, "
                              "onboarding_completed) VALUES (:i, 'T', :c, 'free', 'ativo', "
                              "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"), {"i": tenant.hex, "c": cnpj})
        for tenant, nome, cpf, fone, pix in (
            (TENANT_A, "Maria", "52998224725", "61999990000", "52998224725"),
            (TENANT_A, "Joao", "11144477735", None, None),
            (TENANT_B, "Joana", "39053344705", "11988887777", "joana@pix.example.com"),
            (TENANT_B, "Sem PII", None, None, None),
        ):
            conn.execute(text(
                'INSERT INTO "user" (id, tenant_id, name, email, hashed_password, role, cpf, phone, pix_key, '
                "is_active, token_version, created_at) VALUES (:i, :t, :n, :e, 'x', 'colaborador', :c, :f, :p, "
                "1, 0, CURRENT_TIMESTAMP)"),
                {"i": uuid4().hex, "t": tenant.hex, "n": nome, "e": f"{nome}@x.com".lower(), "c": cpf, "f": fone, "p": pix})
    return engine


def _cru(engine):
    with engine.connect() as conn:
        return {row.name: row for row in conn.execute(text(
            'SELECT name, cpf, phone, pix_key, cpf_blind_index, pix_key_blind_index FROM "user"'))}


def test_migracao_cifra_o_que_estava_em_texto_puro_e_cria_o_indice_cego():
    engine = _sqlite_com_legado()
    cipher = _cipher()
    with engine.begin() as conn:
        stats = encrypt_existing(conn, cipher)
    cru = _cru(engine)
    assert stats.encrypted == 7 and stats.users == 3  # 3 + 1 + 3 valores; o usuário sem PII nem entra
    assert cipher.decrypt(cru["Maria"].cpf, context="user.cpf") == "52998224725"
    assert cipher.decrypt(cru["Maria"].phone, context="user.phone") == "61999990000"
    assert cipher.decrypt(cru["Joana"].pix_key, context="user.pix_key") == "joana@pix.example.com"
    assert cru["Maria"].cpf_blind_index == cipher.blind_index("52998224725", context="user.cpf")
    assert cru["Joao"].pix_key is None and cru["Joao"].pix_key_blind_index is None
    assert cru["Sem PII"].cpf is None
    assert not any("52998224725" in (v or "") for v in cru["Maria"][1:4])


def test_migracao_e_idempotente_e_nao_regrava_o_que_ja_esta_cifrado():
    engine = _sqlite_com_legado()
    cipher = _cipher()
    with engine.begin() as conn:
        encrypt_existing(conn, cipher)
    antes = _cru(engine)
    with engine.begin() as conn:
        segunda = encrypt_existing(conn, cipher)
    assert (segunda.encrypted, segunda.rotated, segunda.indexed) == (0, 0, 0)
    assert {k: tuple(v) for k, v in _cru(engine).items()} == {k: tuple(v) for k, v in antes.items()}


def test_downgrade_devolve_o_texto_puro_original():
    engine = _sqlite_com_legado()
    original = {k: tuple(v)[1:4] for k, v in _cru(engine).items()}
    cipher = _cipher()
    with engine.begin() as conn:
        encrypt_existing(conn, cipher)
    with engine.begin() as conn:
        stats = decrypt_existing(conn, cipher)
    assert stats.decrypted == 7
    assert {k: tuple(v)[1:4] for k, v in _cru(engine).items()} == original


def test_downgrade_sem_a_chave_falha_sem_deixar_nada_pela_metade():
    engine = _sqlite_com_legado()
    with engine.begin() as conn:
        encrypt_existing(conn, _cipher())
    cifrado = {k: tuple(v) for k, v in _cru(engine).items()}
    with pytest.raises(FieldDecryptionError):
        with engine.begin() as conn:  # chaveiro errado: a transação inteira é desfeita
            decrypt_existing(conn, _cipher())
    assert {k: tuple(v) for k, v in _cru(engine).items()} == cifrado


def test_rotacao_regrava_com_a_chave_nova_e_recalcula_o_indice():
    engine = _sqlite_com_legado()
    chave_antiga = _key()
    antigo = _cipher(f"k1:{chave_antiga}", blind=_key())
    with engine.begin() as conn:
        encrypt_existing(conn, antigo)
    novo_indice = _key()
    novo = build_cipher(f"k2:{_key()},k1:{chave_antiga}", novo_indice)
    with engine.begin() as conn:
        simulado = rotate_keys(conn, novo, dry_run=True)
    assert simulado.rotated == 7 and all(v.cpf is None or ":k1:" in v.cpf for v in _cru(engine).values())
    with engine.begin() as conn:
        real = rotate_keys(conn, novo)
    cru = _cru(engine)
    assert real.rotated == 7
    assert all(v.cpf is None or v.cpf.startswith("enc:v1:k2:") for v in cru.values())
    assert cru["Maria"].cpf_blind_index == novo.blind_index("52998224725", context="user.cpf")
    assert novo.decrypt(cru["Maria"].cpf, context="user.cpf") == "52998224725"
    with engine.begin() as conn:  # segunda rodada: nada a fazer
        assert rotate_keys(conn, novo).rotated == 0
    # com k1 já fora do chaveiro, o que foi regravado continua legível
    chave_k2 = base64.urlsafe_b64encode(dict(novo.keys)["k2"]).decode()
    so_k2 = build_cipher(f"k2:{chave_k2}", novo_indice)
    assert so_k2.decrypt(cru["Joana"].pix_key, context="user.pix_key") == "joana@pix.example.com"


def test_rotacao_tambem_cifra_o_que_sobrou_em_texto_puro():
    engine = _sqlite_com_legado()
    cipher = _cipher()
    with engine.begin() as conn:
        encrypt_existing(conn, cipher)
    with engine.begin() as conn:  # alguém inseriu texto puro por SQL direto depois da migração
        conn.execute(text("UPDATE \"user\" SET phone = '11911112222' WHERE name = 'Joao'"))
    with engine.begin() as conn:
        stats = rotate_keys(conn, cipher)
    assert stats.encrypted == 1
    assert is_encrypted(_cru(engine)["Joao"].phone)


def test_ferramenta_de_rotacao_imprime_so_contagens_e_recusa_sem_chave(tmp_path, monkeypatch, capsys):
    arquivo = tmp_path / "rotacao.db"
    engine = create_engine(f"sqlite:///{arquivo}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO tenant (id, name, cnpj, plan, status, created_at, updated_at, "
                          "onboarding_completed) VALUES (:i, 'T', '11222333000181', 'free', 'ativo', "
                          "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0)"), {"i": TENANT_A.hex})
        conn.execute(text('INSERT INTO "user" (id, tenant_id, name, email, hashed_password, role, cpf, is_active, '
                          "token_version, created_at) VALUES (:i, :t, 'M', 'm@x.com', 'x', 'colaborador', "
                          "'52998224725', 1, 0, CURRENT_TIMESTAMP)"), {"i": uuid4().hex, "t": TENANT_A.hex})
    engine.dispose()

    class Config:
        sync_database_url = f"sqlite:///{arquivo}"

    monkeypatch.setattr(rotate_pii_keys, "get_settings", lambda: Config)
    set_field_cipher(_cipher())
    assert rotate_pii_keys.main(["--dry-run"]) == 0
    saida = capsys.readouterr().out
    assert "simulação" in saida and "'cifrados': 1" in saida and "52998224725" not in saida
    with create_engine(f"sqlite:///{arquivo}").connect() as conn:
        assert conn.execute(text('SELECT cpf FROM "user"')).scalar() == "52998224725"  # dry-run não grava
    assert rotate_pii_keys.main([]) == 0
    with create_engine(f"sqlite:///{arquivo}").connect() as conn:
        assert is_encrypted(conn.execute(text('SELECT cpf FROM "user"')).scalar())

    # em production sem chave a ferramenta recusa, sem tocar no banco
    class Producao:
        environment = "production"
        pii_encryption_keys = None
        pii_blind_index_key = None

    monkeypatch.setattr(rotate_pii_keys, "get_field_cipher", lambda: cipher_from_settings(Producao))
    assert rotate_pii_keys.main([]) == 2
    assert "CREDLY_PII_ENCRYPTION_KEYS" in capsys.readouterr().err


# --------------------------------------------------- a migração de verdade (PostgreSQL)


def _load_migration():
    spec = importlib.util.spec_from_file_location("b4155b3df1e0_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _postgres():
    engine = create_engine(get_settings().sync_database_url)
    try:
        connection = engine.connect()
    except SQLAlchemyError:
        engine.dispose()
        pytest.skip("PostgreSQL indisponível")
    if connection.dialect.name != "postgresql":
        connection.close()
        pytest.skip("O teste da migração exige PostgreSQL")
    has_columns = connection.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'user' AND column_name = 'cpf_blind_index'"
    )).first()
    if not has_columns:
        connection.close()
        pytest.skip("Banco sem a migration b4155b3df1e0 aplicada")
    cipher = field_encryption.get_field_cipher()
    for (valor,) in connection.execute(text('SELECT cpf FROM "user" WHERE cpf LIKE \'enc:v1:%\'')):
        try:
            cipher.decrypt(valor, context="user.cpf")
        except FieldDecryptionError:
            connection.close()
            pytest.skip("Banco com dados cifrados por outra chave: o downgrade do teste não os decifraria")
    return engine, connection


def test_migracao_no_postgres_cifra_decifra_e_respeita_o_rls():
    engine, connection = _postgres()
    migration = _load_migration()
    connection.rollback()  # fecha a transação aberta pela checagem; o que vem abaixo é desfeito no fim
    try:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()  # volta ao schema antigo (cpf VARCHAR(11)...)
            tipos = dict(connection.execute(text(
                "SELECT column_name, character_maximum_length FROM information_schema.columns "
                "WHERE table_name = 'user' AND column_name IN ('cpf', 'phone', 'pix_key')")).all())
            assert tipos == {"cpf": 11, "phone": 20, "pix_key": 255}

            tenants = [(uuid4(), f"{n}9999999999999") for n in (5, 6)]
            for tenant_id, cnpj in tenants:
                connection.execute(text("INSERT INTO tenant (id, name, cnpj, status) VALUES (:i, 'Mig', :c, 'ativo')"),
                                   {"i": tenant_id, "c": cnpj})
            ativo, desativado = uuid4(), uuid4()
            for (tenant_id, _), user_id, is_active, cpf in (
                (tenants[0], ativo, True, "52998224725"), (tenants[1], desativado, False, "11144477735"),
            ):
                connection.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_id)})
                connection.execute(text(
                    'INSERT INTO "user" (id, tenant_id, name, email, hashed_password, role, cpf, phone, pix_key, is_active) '
                    "VALUES (:i, :t, 'Mig', :e, 'x', 'colaborador', :c, '61999990000', :c, :a)"),
                    {"i": user_id, "t": tenant_id, "e": f"{user_id}@mig.example.com", "c": cpf, "a": is_active})

            migration.upgrade()
            connection.execute(text("SELECT set_config('app.rls_bypass', 'on', true)"))
            linhas = {r.id: r for r in connection.execute(text(
                'SELECT id, cpf, phone, pix_key, cpf_blind_index, deactivated_at FROM "user" WHERE id IN (:a, :d)'),
                {"a": ativo, "d": desativado})}
            cipher = field_encryption.get_field_cipher()
            assert all(is_encrypted(linhas[i].cpf) and is_encrypted(linhas[i].phone) for i in (ativo, desativado))
            assert cipher.decrypt(linhas[ativo].cpf, context="user.cpf") == "52998224725"
            assert linhas[ativo].cpf_blind_index == cipher.blind_index("52998224725", context="user.cpf")
            assert linhas[ativo].deactivated_at is None and linhas[desativado].deactivated_at is not None

            migration.downgrade()
            volta = connection.execute(text('SELECT cpf, phone FROM "user" WHERE id = :a'), {"a": ativo}).one()
            assert tuple(volta) == ("52998224725", "61999990000")
            migration.upgrade()  # deixa o schema novo para o bloco do RLS

            # Sob RLS forçado (api_user não tem BYPASSRLS): a varredura passa pela política por tenant.
            connection.execute(text('UPDATE "user" SET cpf = :c WHERE id = :i'), {"c": "39053344705", "i": ativo})
            connection.execute(text("SET LOCAL ROLE api_user"))
            pin_scope(connection)  # escopo system, como o hook de checkout do Celery (v3c7e1a9d5b2)
            stats = encrypt_existing(connection, cipher)
            connection.execute(text("RESET ROLE"))
            assert stats.encrypted >= 1
            cpf = connection.execute(text('SELECT cpf FROM "user" WHERE id = :a'), {"a": ativo}).scalar()
            assert cipher.decrypt(cpf, context="user.cpf") == "39053344705"
    finally:
        connection.rollback()
        connection.close()
        engine.dispose()
