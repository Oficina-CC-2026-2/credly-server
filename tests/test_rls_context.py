"""Contexto RLS autenticado (`app/db/rls_context.py` e os hooks de `app/db/session.py`), sem banco.

O comportamento contra o PostgreSQL real (o ataque de GUC, a tabela `tenant`, o controle negativo) está
em `test_rls_hardening_real.py`; aqui ficam a derivação da chave, a prova e o que cada hook manda ao banco.
"""
import hashlib
import hmac
import logging
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, insert, literal, select, text, update
from sqlalchemy.dialects import postgresql

from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db import rls_context
from app.db import session as db_session
from app.db.postgres.models import Expense, Tenant, User
from app.db.rls_context import (
    DEVELOPMENT_SECRET, KEY_LABEL, SCOPE_BYPASS, SCOPE_OPEN, SCOPE_SYSTEM, SCOPE_TENANT,
    derive_key, proof, provision_rls_key,
)
from app.infrastructure.settings import Settings

JWT = "jwt-secret-" + "x" * 40


def settings_with(jwt=JWT, environment="development"):
    return SimpleNamespace(jwt_secret=SecretStr(jwt) if jwt is not None else None, environment=environment)


# --- chave e prova -------------------------------------------------------------------------------------------

def test_the_key_is_an_hmac_of_the_jwt_secret_so_the_database_never_sees_the_secret_itself():
    expected = hmac.new(JWT.encode(), KEY_LABEL, hashlib.sha256).hexdigest()
    key = derive_key(settings_with())
    assert key == expected and re.fullmatch(r"[0-9a-f]{64}", key)
    assert JWT not in key
    assert derive_key(settings_with()) == key
    assert derive_key(settings_with(jwt=JWT + "2")) != key  # a rotação do JWT troca a chave


def test_without_a_jwt_secret_only_non_production_falls_back_to_the_public_development_key():
    expected = hmac.new(DEVELOPMENT_SECRET, KEY_LABEL, hashlib.sha256).hexdigest()
    assert derive_key(settings_with(jwt=None, environment="development")) == expected
    assert derive_key(settings_with(jwt=None, environment="test")) == expected
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        derive_key(settings_with(jwt=None, environment="production"))
    # Com o segredo configurado nem a chave de desenvolvimento entra.
    assert derive_key(settings_with(environment="production")) != expected


def test_the_proof_is_a_double_envelope_hash_bound_to_key_scope_backend_and_value():
    key = derive_key(settings_with())
    inner = hashlib.sha256(f"i:{key}:tenant:77:abc".encode()).hexdigest()
    assert proof(key, "tenant", 77, "abc") == hashlib.sha256(f"o:{key}:{inner}".encode()).hexdigest()
    base = proof(key, "tenant", 77, "abc")
    assert len({base, proof(key, "bypass", 77, "abc"), proof(key, "tenant", 78, "abc"),
                proof(key, "tenant", 77, "abd"), proof("0" * 64, "tenant", 77, "abc")}) == 5
    assert proof(key, "bypass", 5) == proof(key, "bypass", 5, "")


def test_process_key_follows_the_process_settings(monkeypatch):
    monkeypatch.setattr(rls_context, "get_settings", lambda: settings_with(jwt="outra-" + "y" * 40))
    assert rls_context.process_key() == derive_key(settings_with(jwt="outra-" + "y" * 40))


def test_provision_does_nothing_outside_postgres():
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        assert provision_rls_key(connection, Settings(jwt_secret=JWT, _env_file=None)) is False


# --- hooks: o que cada um manda ao banco -----------------------------------------------------------------------

class Recorder:
    """DBAPI falso: grava os statements e responde ao pid e ao veredito da função de tenant."""

    def __init__(self, pid=4242, hardened=True, tenant_answer="probe", login=(False, "api_user")):
        self.pid, self.hardened, self.tenant_answer, self.login = pid, hardened, tenant_answer, login
        self.statements: list[str] = []
        self.committed = self.rolled_back = False
        self.row = None
        self.fail_on: str | None = None

    def cursor(self):
        return self

    def execute(self, statement, *args):
        if self.fail_on and self.fail_on in statement:
            raise RuntimeError("falha simulada")
        self.statements.append(statement)
        if "FROM pg_roles" in statement:
            self.row = (*self.login, self.pid)
        elif "to_regprocedure" in statement:
            self.row = (self.hardened,)
        elif "SELECT public.credly_rls_tenant()" in statement:
            self.row = (self.tenant_answer,)
        elif "pg_backend_pid()" in statement:
            self.row = (self.pid,)

    def fetchone(self):
        return self.row

    def close(self):
        pass

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


@pytest.fixture(autouse=True)
def fixed_process_key(monkeypatch):
    key = derive_key(settings_with())
    monkeypatch.setattr(db_session, "process_key", lambda: key)
    return key


def checkout(recorder, *, tenant=None, system=False):
    # O hook de connect já guardou o pid no record; o caminho sem pid tem teste próprio (abaixo).
    record = SimpleNamespace(info={"credly_backend_pid": recorder.pid, **({"credly_rls_system": True} if system else {})})
    token = tenant_context.set(tenant)
    try:
        db_session.receive_checkout(recorder, record, None)
    finally:
        tenant_context.reset(token)
    return record


def pin_in(statement):
    return re.search(r"app\.rls_pin', '([0-9a-f]{64})'", statement).group(1)


def test_checkout_with_a_tenant_pins_the_connection_to_that_tenant(fixed_process_key):
    recorder = Recorder()
    tenant = str(uuid4())
    checkout(recorder, tenant=tenant)
    assert recorder.statements[0] == "SET ROLE api_user;"
    assert len(recorder.statements) == 2  # SET ROLE + um único SELECT com os três set_config
    select_sql = recorder.statements[1]
    assert pin_in(select_sql) == proof(fixed_process_key, SCOPE_TENANT, 4242, tenant)
    assert f"set_config('app.current_tenant', '{tenant}', false)" in select_sql
    assert "set_config('app.rls_bypass_proof', '', false)" in select_sql  # bypass sempre começa desligado
    assert "app.rls_bypass'" not in select_sql  # a GUC antiga, que as policies não leem mais


def test_checkout_without_tenant_is_open_scope_and_the_celery_engine_is_system_scope(fixed_process_key):
    recorder = Recorder()
    checkout(recorder)
    assert pin_in(recorder.statements[1]) == proof(fixed_process_key, SCOPE_OPEN, 4242)
    assert "set_config('app.current_tenant', '', false)" in recorder.statements[1]

    recorder = Recorder()
    checkout(recorder, system=True)
    assert pin_in(recorder.statements[1]) == proof(fixed_process_key, SCOPE_SYSTEM, 4242)

    # Com tenant no contexto o escopo é o do tenant, mesmo no engine do Celery.
    recorder = Recorder()
    tenant = str(uuid4())
    checkout(recorder, tenant=tenant, system=True)
    assert pin_in(recorder.statements[1]) == proof(fixed_process_key, SCOPE_TENANT, 4242, tenant)


def test_checkout_quotes_the_tenant_value_and_asks_the_backend_pid_only_once(fixed_process_key):
    recorder = Recorder(pid=99)
    record = SimpleNamespace(info={})
    token = tenant_context.set("x'); DROP TABLE trip; --")
    try:
        db_session.receive_checkout(recorder, record, None)
        db_session.receive_checkout(recorder, record, None)
    finally:
        tenant_context.reset(token)
    sql = recorder.statements[-1]
    assert "set_config('app.current_tenant', 'x''); DROP TABLE trip; --', false)" in sql
    assert pin_in(sql) == proof(fixed_process_key, SCOPE_TENANT, 99, "x'); DROP TABLE trip; --")
    assert sum("pg_backend_pid()" in s for s in recorder.statements) == 1  # o pid vai para o record e é reaproveitado


def test_checkout_failure_rolls_back_and_raises():
    recorder = Recorder()
    recorder.fail_on = "set_config"
    with pytest.raises(RuntimeError):
        checkout(recorder)
    assert recorder.rolled_back


def test_checkin_clears_every_rls_guc_resets_the_role_and_ends_its_own_transaction():
    recorder = Recorder()
    db_session.receive_checkin(recorder, SimpleNamespace(info={}))
    reset_sql = recorder.statements[0]
    for guc in ("app.current_tenant", "app.rls_pin", "app.rls_bypass_proof"):
        assert f"set_config('{guc}', '', false)" in reset_sql
    assert recorder.statements[1].strip().rstrip(";") == "RESET ROLE"
    # O pool já fez o rollback antes do checkin: sem este commit a conexão volta "em transação" e o
    # pre-ping do psycopg2 falha no checkout seguinte.
    assert recorder.committed


def test_mark_system_scope_flags_the_connection_record():
    record = SimpleNamespace(info={})
    db_session.mark_system_scope(object(), record)
    assert record.info["credly_rls_system"] is True


def test_the_sync_engine_is_marked_system_and_the_async_engine_is_not():
    settings = Settings(jwt_secret=JWT, database_url="postgresql+asyncpg://credly:o@127.0.0.1:1/credly",
                        app_database_url="postgresql+asyncpg://api_user:a@127.0.0.1:1/credly", _env_file=None)
    from sqlalchemy import event

    sync_engine = db_session.create_rls_sync_engine(settings)
    async_engine = db_session.create_rls_engine(settings)
    assert event.contains(sync_engine, "connect", db_session.mark_system_scope)
    assert not event.contains(async_engine.sync_engine, "connect", db_session.mark_system_scope)


# --- bypass explícito: só no statement marcado e só com super admin ---------------------------------------------------

def context_for(statement=None, **options):
    compiled = statement.compile(dialect=postgresql.dialect()) if statement is not None else None
    return SimpleNamespace(execution_options=options, compiled=compiled)


def run_before(context, recorder):
    conn = SimpleNamespace(connection=SimpleNamespace(info={"credly_backend_pid": 4242}, cursor=lambda: recorder))
    db_session.enable_explicit_rls_bypass(conn, recorder, "", (), context, False)
    db_session.disable_explicit_rls_bypass(conn, recorder, "", (), context, False)


@pytest.fixture
def as_super_admin():
    token = super_admin_context.set(True)
    yield
    super_admin_context.reset(token)


def test_an_unflagged_statement_never_carries_a_bypass_proof(as_super_admin):
    recorder = Recorder()
    run_before(context_for(select(User)), recorder)
    run_before(context_for(text("select 1")), recorder)
    assert recorder.statements == []


def test_a_flagged_statement_sends_the_bypass_proof_and_clears_it_afterwards(as_super_admin, fixed_process_key):
    recorder = Recorder()
    run_before(context_for(select(User), credly_rls_bypass=True), recorder)
    enable, disable = recorder.statements
    assert re.search(r"set_config\('app\.rls_bypass_proof', '([0-9a-f]{64})', true\)", enable)
    assert proof(fixed_process_key, SCOPE_BYPASS, 4242) in enable
    assert "set_config('app.rls_bypass_proof', '', true)" in disable


def test_a_flagged_statement_without_a_super_admin_is_refused_before_reaching_the_database():
    recorder = Recorder()
    with pytest.raises(PermissionError, match="super admin"):
        run_before(context_for(select(User), credly_rls_bypass=True), recorder)
    assert recorder.statements == []


def test_orm_statements_only_on_tenant_get_the_bypass_in_super_admin_flows(as_super_admin, fixed_process_key):
    """Flush/refresh do ORM em `tenant` não carregam `execution_options`: o super admin precisa deles funcionando."""
    for statement in (
        insert(Tenant).values(name="x"), update(Tenant).values(name="y"), delete(Tenant),
        select(Tenant), select(Tenant).where(Tenant.id == uuid4()),
    ):
        recorder = Recorder()
        run_before(context_for(statement), recorder)
        assert len(recorder.statements) == 2, statement
        assert proof(fixed_process_key, SCOPE_BYPASS, 4242) in recorder.statements[0]


def test_tenant_orm_statements_get_no_bypass_without_super_admin():
    recorder = Recorder()
    run_before(context_for(update(Tenant).values(name="y")), recorder)
    assert recorder.statements == []  # a policy do tenant decide: sem super admin é só a própria linha


def test_statements_that_touch_anything_besides_tenant_never_get_the_implicit_bypass(as_super_admin):
    for statement in (
        select(User), update(User).values(name="x"), delete(Expense),
        select(Tenant, User).join(User, User.tenant_id == Tenant.id),
        select(User).outerjoin(Tenant, Tenant.id == User.tenant_id),
        select(User.id).where(User.tenant_id.in_(select(Tenant.id))),
        select(literal(1)),
    ):
        recorder = Recorder()
        run_before(context_for(statement), recorder)
        assert recorder.statements == [], str(statement)[:60]
    assert db_session._statement_touches_only_tenant_table(SimpleNamespace(compiled=None)) is False


# --- chave fora de sincronia -----------------------------------------------------------------------------------------

@pytest.fixture
def environment(monkeypatch):
    def use(name):
        monkeypatch.setattr(db_session, "get_settings", lambda: SimpleNamespace(environment=name))
    return use


def connect(recorder):
    record = SimpleNamespace(info={})
    db_session.receive_connect(recorder, record)
    return record


def test_connect_records_the_login_role_and_the_backend_pid():
    record = connect(Recorder(pid=31337))
    assert record.info == {"credly_login_role": "api_user", "credly_backend_pid": 31337}


def test_a_matching_key_is_silent(environment, caplog):
    environment("production")
    with caplog.at_level(logging.WARNING, logger="credly.security"):
        connect(Recorder(tenant_answer="probe"))
    assert caplog.text == ""


def test_a_key_that_does_not_match_the_database_fails_loudly(environment, caplog):
    out_of_sync = Recorder(tenant_answer=None)  # a função não reconheceu a prova: chave diferente da do banco
    environment("development")
    with caplog.at_level(logging.ERROR, logger="credly.security"):
        connect(out_of_sync)
    assert "JWT_SECRET_KEY" in caplog.text and "alembic upgrade head" in caplog.text
    environment("production")
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        connect(Recorder(tenant_answer=None))


def test_a_database_before_the_hardening_migration_skips_the_key_check(environment, caplog):
    environment("production")
    recorder = Recorder(hardened=False, tenant_answer=None)
    with caplog.at_level(logging.ERROR, logger="credly.security"):
        connect(recorder)
    assert caplog.text == ""
    assert not any("credly_rls_tenant()" in s and "SELECT public" in s for s in recorder.statements)
