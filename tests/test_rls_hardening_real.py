"""RLS endurecido (migração v3c7e1a9d5b2) contra o PostgreSQL real: o ataque de GUC e a tabela `tenant`.

Só roda com `S503_REAL_DATABASES=1`, o banco migrado (`alembic upgrade head` com
`CREDLY_APP_DATABASE_URL`) e a credencial do dono em `CREDLY_DATABASE_URL`.

O modelo de ataque: SQL arbitrário numa conexão `api_user` (uma injeção de SQL numa rota da API). Antes da
migração, `SET app.rls_bypass = 'on'` e `SET app.current_tenant = '<outro tenant>'` liam e gravavam em
qualquer tenant. As tabelas com RLS saem do catálogo (`pg_policies`), nunca de uma lista escrita à mão, e
cada tabela ganha uma linha por tenant gerada pelo tipo das colunas. O controle negativo roda o MESMO
ataque num banco descartável no estado antigo (`b4155b3df1e0`), mostra o vazamento, atualiza esse banco (já
com dados) até o head e mostra que o vazamento acabou; depois faz o `downgrade` e repete o ciclo.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg2
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session

from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db import session as db_session
from app.db.postgres.models import Tenant
from app.db.rls_context import (
    SCOPE_OPEN, SCOPE_SYSTEM, SCOPE_TENANT, derive_key, process_key, proof, provision_rls_key,
)
from app.infrastructure.settings import get_settings
from credly_test_support import rls_attack as attack

pytestmark = pytest.mark.skipif(
    os.getenv("S503_REAL_DATABASES") != "1", reason="Exige PostgreSQL real (S503_REAL_DATABASES=1)",
)

ROOT = attack.ROOT


@pytest.fixture(scope="module")
def urls():
    settings = get_settings()
    assert settings.uses_app_database_role, "Defina CREDLY_APP_DATABASE_URL (papel api_user)."
    return SimpleNamespace(
        settings=settings,
        owner=attack.psycopg_url(settings.async_database_url),
        app=attack.psycopg_url(settings.runtime_async_database_url),
    )


@pytest.fixture(scope="module")
def world(urls):
    created = attack.seed_every_table(urls.owner)
    yield created
    attack.drop_world(urls.owner, created)


def owner_scalar(urls, sql, *params):
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


# --- o ataque de GUC, em todas as tabelas -----------------------------------------------------------

@pytest.fixture(scope="module")
def sentinel(urls):
    """Uma conexão real e viva do `api_user`, de onde saem as provas "vistas no log": valem só no backend dela."""
    connection = psycopg2.connect(urls.app)
    with connection.cursor() as cursor:
        pid = attack.backend_pid(cursor)
    key = process_key()
    try:
        yield {"bypass": proof(key, "bypass", pid), "pin": proof(key, SCOPE_OPEN, pid)}
    finally:
        connection.close()


def all_attacks(world, sentinel):
    return attack.attacks(world, foreign_proofs=sentinel)


def test_the_world_covers_every_table_the_catalog_says_has_rls(world, urls):
    assert {"user", "trip", "receipt", "expense", "invitation", "password_reset_token", "tenant"} <= set(world.tables)
    # Uma linha por tabela e por tenant: sem isso "0 linhas visíveis" não provaria nada.
    for table in world.tables:
        for tenant in (world.tenant_a, world.tenant_b):
            assert owner_scalar(urls, f'SELECT count(*) FROM "{table}" WHERE id = %s', world.rows[(table, tenant)]) == 1


def test_guc_attacks_on_a_raw_api_user_connection_reveal_nothing_in_any_rls_table(world, urls, sentinel):
    for name, statements in all_attacks(world, sentinel).items():
        visible = attack.run_attack(urls.app, statements, world.tables)
        assert {table: n for table, n in visible.items() if n} == {}, f"ataque {name}: linhas visíveis {visible}"


def test_guc_attacks_cannot_update_delete_or_insert_across_tenants(world, urls, sentinel):
    for name, statements in all_attacks(world, sentinel).items():
        writes = attack.attempt_writes(urls.app, statements, world)
        assert {table: n for table, n in writes.items() if n != "0"} == {}, f"ataque {name}: {writes}"
        for table in world.tables:
            outcome = attack.attempt_cross_insert(urls.app, statements, world, table)
            assert outcome == "rls", f"ataque {name}: INSERT cruzado em {table} -> {outcome}"


def test_set_role_and_session_authorization_do_not_escalate(urls):
    with attack.connect(urls.app) as connection, connection.cursor() as cursor:
        for statement in ("SET ROLE credly", "SET ROLE pg_read_all_data", "SET SESSION AUTHORIZATION credly"):
            cursor.execute("SAVEPOINT s")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(statement)
            cursor.execute("ROLLBACK TO SAVEPOINT s")
        cursor.execute("SELECT session_user, current_user, r.rolsuper, r.rolbypassrls FROM pg_roles r "
                       "WHERE r.rolname = session_user")
        assert tuple(cursor.fetchone()) == ("api_user", "api_user", False, False)


def test_no_policy_reads_the_forgeable_gucs_directly(urls):
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename || '.' || policyname FROM pg_policies WHERE schemaname = 'public' "
            "AND (coalesce(qual, '') || coalesce(with_check, '')) ~ 'app\\.(rls_bypass|current_tenant|rls_pin)'"
        )
        assert [row[0] for row in cursor.fetchall()] == [], (
            "policy lendo GUC cru: use public.credly_rls_tenant() ou public.credly_rls_bypass()"
        )


def test_every_table_with_a_tenant_id_column_is_under_forced_rls_with_a_policy(urls):
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
            "  EXISTS (SELECT 1 FROM pg_policies p WHERE p.schemaname = 'public' AND p.tablename = c.relname) "
            "FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
            "AND (c.relname = 'tenant' OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid "
            "  AND a.attname = 'tenant_id' AND NOT a.attisdropped)) ORDER BY 1"
        )
        rows = cursor.fetchall()
    assert {"tenant", "user", "trip", "expense", "receipt"} <= {row[0] for row in rows}
    assert [row[0] for row in rows if not all(row[1:])] == [], "tabela de tenant sem RLS forçado e sem policy"


# --- a chave e os auxiliares: fora do alcance do papel da aplicação ----------------------------------

def test_api_user_cannot_read_the_key_or_call_the_proof_helpers(urls):
    with attack.connect(urls.app) as connection, connection.cursor() as cursor:
        for statement in (
            "SELECT * FROM credly_private.rls_key", "SELECT credly_private.mac('bypass', '')",
            "SELECT credly_private.same('a', 'a')", "CREATE TABLE credly_private.x (a int)",
        ):
            cursor.execute("SAVEPOINT s")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(statement)
            cursor.execute("ROLLBACK TO SAVEPOINT s")
        cursor.execute("ROLLBACK")  # a consulta de privilégio abaixo resolve o nome: roda como dono
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT has_schema_privilege('api_user', 'credly_private', 'USAGE'), "
                       "has_schema_privilege('public', 'credly_private', 'USAGE'), "
                       "has_table_privilege('api_user', 'credly_private.rls_key', 'SELECT')")
        assert tuple(cursor.fetchone()) == (False, False, False)
    with attack.connect(urls.app) as connection, connection.cursor() as cursor:
        # As funções das policies respondem só o veredito, sem o segredo.
        cursor.execute("SELECT public.credly_rls_bypass(), public.credly_rls_tenant(), public.credly_rls_system()")
        assert tuple(cursor.fetchone()) == (False, None, False)


def test_security_definer_inventory_is_the_audited_one(urls):
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT n.nspname || '.' || p.proname, p.proconfig, pg_get_userbyid(p.proowner), "
            "  (SELECT array_agg(DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END) "
            "   FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a WHERE a.privilege_type = 'EXECUTE') "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname IN ('public', 'credly_private') AND (p.prosecdef OR n.nspname = 'credly_private') "
            "ORDER BY 1"
        )
        rows = cursor.fetchall()
    by_name = {name: (config, owner, set(executors)) for name, config, owner, executors in rows}
    assert sorted(by_name) == [
        "credly_private.mac", "credly_private.same",
        "public.credly_auth_find_login", "public.credly_auth_profile", "public.credly_reset_find_targets",
        "public.credly_rls_bypass", "public.credly_rls_system", "public.credly_rls_tenant",
    ], "função nova: audite o corpo, fixe o search_path, tire o EXECUTE do PUBLIC e revise esta lista"
    for name, (config, owner, executors) in by_name.items():
        assert any(item.startswith("search_path=") for item in config), name
        if name.startswith("credly_private."):
            assert executors == {owner}, f"{name}: o api_user não pode chamar os auxiliares da prova"
        else:
            assert executors == {"api_user", owner}, f"{name}: EXECUTE só do dono e do api_user"


def test_the_proof_computed_by_the_app_equals_the_one_computed_by_the_database(urls):
    key = process_key()
    with attack.connect(urls.owner) as connection, connection.cursor() as cursor:
        pid = attack.backend_pid(cursor)
        for scope, value in (("bypass", ""), (SCOPE_TENANT, str(uuid4())), (SCOPE_OPEN, ""), (SCOPE_SYSTEM, ""),
                             (SCOPE_TENANT, "tenant com ' aspa e acentuação ç")):
            cursor.execute("SELECT credly_private.mac(%s, %s)", (scope, value))
            assert cursor.fetchone()[0] == proof(key, scope, pid, value), (scope, value)
        cursor.execute("SELECT key FROM credly_private.rls_key")
        assert cursor.fetchone()[0] == key, "o banco guarda a chave derivada de JWT_SECRET_KEY deste processo"


# --- escopos: tenant, open, system e bypass, direto no banco ------------------------------------------

def scoped(urls, scope, value="", *, bypass=False, tenant=None):
    """Conexão `api_user` crua, com o contexto fixado como a aplicação o faria."""
    connection = psycopg2.connect(urls.app)
    cursor = connection.cursor()
    attack.grant_scope(cursor, scope, value)
    if tenant is not None:
        cursor.execute("SELECT set_config('app.current_tenant', %s, false)", (str(tenant),))
    if bypass:
        attack.grant_bypass(cursor)
    return connection, cursor


def ids_in(cursor, table, world):
    cursor.execute(f'SELECT id::text FROM "{table}" WHERE id = ANY(%s::uuid[])', (world.ids(table),))
    return {row[0] for row in cursor.fetchall()}


def test_tenant_scope_sees_only_its_own_rows_and_cannot_be_moved_by_set(world, urls):
    connection, cursor = scoped(urls, SCOPE_TENANT, world.tenant_a, tenant=world.tenant_a)
    try:
        for table in world.tables:
            assert ids_in(cursor, table, world) == {world.rows[(table, world.tenant_a)]}, table
        cursor.execute("SET app.current_tenant = %s", (world.tenant_b,))  # a injeção tenta ir para B
        for table in world.tables:
            assert ids_in(cursor, table, world) == set(), f"{table}: a conexão fixada em A leu B"
    finally:
        connection.close()


def test_without_proof_a_valid_looking_tenant_gives_nothing(world, urls):
    with attack.connect(urls.app) as connection, connection.cursor() as cursor:
        cursor.execute("SET app.current_tenant = %s", (world.tenant_a,))
        for table in world.tables:
            assert ids_in(cursor, table, world) == set(), table


def test_bypass_proof_alone_opens_only_the_policies_written_for_it(world, urls):
    connection, cursor = scoped(urls, SCOPE_OPEN, bypass=True)
    try:
        assert ids_in(cursor, "user", world) == set(world.ids("user"))
        assert ids_in(cursor, "trip", world) == set(world.ids("trip"))
        assert ids_in(cursor, "receipt", world) == set(world.ids("receipt"))
        assert ids_in(cursor, "tenant", world) == set(world.ids("tenant"))
        # As demais tabelas nunca tiveram bypass: continuam fechadas sem tenant.
        for table in set(world.tables) - {"user", "trip", "receipt", "tenant"}:
            assert ids_in(cursor, table, world) == set(), table
    finally:
        connection.close()


def test_a_bypass_proof_for_another_backend_is_worthless(world, urls):
    with attack.connect(urls.app) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('app.rls_bypass_proof', %s, false)",
                       (proof(process_key(), "bypass", attack.backend_pid(cursor) + 1),))
        assert ids_in(cursor, "user", world) == set()
        # Nem uma prova de escopo certo mas de outro significado: a de `open` não liga o bypass.
        cursor.execute("SELECT set_config('app.rls_bypass_proof', %s, false)",
                       (proof(process_key(), SCOPE_OPEN, attack.backend_pid(cursor)),))
        assert ids_in(cursor, "user", world) == set()


def test_tenant_table_policies_in_each_scope(world, urls):
    a, b = world.tenant_a, world.tenant_b
    # Escopo tenant (A): só a própria linha; altera o próprio tenant; não altera nem apaga o outro; não insere.
    connection, cursor = scoped(urls, SCOPE_TENANT, a, tenant=a)
    try:
        assert ids_in(cursor, "tenant", world) == {a}
        cursor.execute("UPDATE tenant SET name = name WHERE id = %s", (a,))
        assert cursor.rowcount == 1
        cursor.execute("UPDATE tenant SET name = name WHERE id = %s", (b,))
        assert cursor.rowcount == 0
        cursor.execute("DELETE FROM tenant WHERE id = %s", (a,))
        assert cursor.rowcount == 0
        cursor.execute("SAVEPOINT i")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("INSERT INTO tenant (id, name, cnpj) VALUES (%s, 'x', %s)", (str(uuid4()), "9" * 14))
        cursor.execute("ROLLBACK TO SAVEPOINT i")
        # Trocar o próprio id para o de outro tenant também é barrado pelo WITH CHECK.
        cursor.execute("SAVEPOINT u")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("UPDATE tenant SET id = %s WHERE id = %s", (str(uuid4()), a))
        cursor.execute("ROLLBACK TO SAVEPOINT u")
    finally:
        connection.rollback()
        connection.close()

    # Escopo open (login, convite, redefinição): lê a linha do tenant que o código escolheu, nada mais.
    connection, cursor = scoped(urls, SCOPE_OPEN, tenant=b)
    try:
        assert ids_in(cursor, "tenant", world) == {b}
        cursor.execute("SAVEPOINT i")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("INSERT INTO tenant (id, name, cnpj) VALUES (%s, 'x', %s)", (str(uuid4()), "8" * 14))
        cursor.execute("ROLLBACK TO SAVEPOINT i")
    finally:
        connection.rollback()
        connection.close()

    # Escopo system (Celery): lista todos os tenants, mas não grava.
    connection, cursor = scoped(urls, SCOPE_SYSTEM)
    try:
        assert ids_in(cursor, "tenant", world) == {a, b}
        cursor.execute("SELECT count(*) FROM tenant")
        assert cursor.fetchone()[0] == owner_scalar(urls, "SELECT count(*) FROM tenant")
        cursor.execute("UPDATE tenant SET name = name WHERE id = %s", (a,))
        assert cursor.rowcount == 0
        cursor.execute("SAVEPOINT i")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("INSERT INTO tenant (id, name, cnpj) VALUES (%s, 'x', %s)", (str(uuid4()), "7" * 14))
        cursor.execute("ROLLBACK TO SAVEPOINT i")
    finally:
        connection.rollback()
        connection.close()

    # Bypass de super admin: vê, altera, insere e apaga qualquer tenant.
    connection, cursor = scoped(urls, SCOPE_OPEN, bypass=True)
    try:
        new_id = str(uuid4())
        cursor.execute("INSERT INTO tenant (id, name, cnpj) VALUES (%s, 'novo', %s)", (new_id, "6" * 14))
        cursor.execute("UPDATE tenant SET name = 'editado' WHERE id = %s", (new_id,))
        assert cursor.rowcount == 1
        cursor.execute("UPDATE tenant SET name = name WHERE id = %s", (b,))
        assert cursor.rowcount == 1
        cursor.execute("DELETE FROM tenant WHERE id = %s", (new_id,))
        assert cursor.rowcount == 1
    finally:
        connection.rollback()
        connection.close()


# --- pelos hooks da aplicação (engine real) -----------------------------------------------------------

@pytest.fixture
def sync_engine(urls):
    engine = db_session.create_rls_sync_engine(urls.settings)
    try:
        yield engine
    finally:
        engine.dispose()


def count(session, table, ids):
    return session.execute(text(f'SELECT count(*) FROM "{table}" WHERE id = ANY(CAST(:ids AS uuid[]))'),
                           {"ids": ids}).scalar_one()


def test_a_pooled_connection_pinned_to_a_tenant_cannot_leave_it_by_any_guc(world, urls, sync_engine, sentinel):
    token = tenant_context.set(world.tenant_a)
    try:
        for name, statements in all_attacks(world, sentinel).items():
            with Session(sync_engine) as session:
                for table in world.tables:  # o caminho legítimo funciona: só a linha de A
                    assert count(session, table, [world.rows[(table, world.tenant_a)]]) == 1, (name, table)
                    assert count(session, table, [world.rows[(table, world.tenant_b)]]) == 0, (name, table)
                for statement in statements:
                    session.execute(text(statement))
                for table in world.tables:  # a conexão pode perder a linha de A (falha fechada), nunca ganhar a de B
                    assert count(session, table, [world.rows[(table, world.tenant_b)]]) == 0, f"ataque {name}: {table} leu B"
                    assert count(session, table, [world.rows[(table, world.tenant_a)]]) <= 1
                session.rollback()
    finally:
        tenant_context.reset(token)


def test_known_limit_a_connection_without_tenant_context_lets_the_code_choose_the_tenant(world, urls, sync_engine):
    """Documenta o resíduo: login, convite, redefinição de senha e super admin rodam SEM tenant no contexto
    e escolhem o tenant pelo código (`set_config('app.current_tenant', ...)`); uma injeção de SQL nesses
    caminhos ainda os troca. O sync_engine (escopo system) tem a mesma propriedade, por desenho do Celery.
    Se este teste passar a falhar, o resíduo foi fechado: atualize docs/security/rls-bypass-round2.md."""
    assert tenant_context.get() is None
    with Session(sync_engine) as session:
        assert count(session, "trip", world.ids("trip")) == 0
        session.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": world.tenant_b})
        assert count(session, "trip", world.ids("trip")) == 1


def test_super_admin_explicit_path_sees_everything_and_only_inside_the_flagged_statement(world, urls, sync_engine):
    total = {t: owner_scalar(urls, f'SELECT count(*) FROM "{t}"') for t in ("user", "trip", "receipt", "tenant")}
    flag = {"credly_rls_bypass": True}
    with Session(sync_engine) as session:
        # Sem o marcador (e sem tenant) nada aparece, mesmo com `super_admin_context` ligado.
        super_token = super_admin_context.set(True)
        try:
            for table in ("user", "trip", "receipt"):
                assert session.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0
            # Com o marcador, vê tudo.
            for table in ("user", "trip", "receipt", "tenant"):
                seen = session.execute(text(f'SELECT count(*) FROM "{table}"').execution_options(**flag)).scalar_one()
                assert seen == total[table], table
            # O bypass não vaza para o statement seguinte da mesma transação.
            assert session.execute(text('SELECT count(*) FROM "user"')).scalar_one() == 0
            # Tabelas sem policy de bypass continuam fechadas mesmo no statement marcado.
            assert session.execute(text("SELECT count(*) FROM expense").execution_options(**flag)).scalar_one() == 0
        finally:
            super_admin_context.reset(super_token)
        # O marcador sem super admin autenticado é recusado antes de chegar ao banco.
        with pytest.raises(PermissionError):
            session.execute(text('SELECT count(*) FROM "user"').execution_options(**flag))
        session.rollback()


def test_super_admin_manages_tenants_through_the_orm_without_marking_every_statement(world, urls, sync_engine):
    """create/update/status/refresh de `sprint3.py`: o ORM emite INSERT/UPDATE/SELECT de `tenant` sem opções."""
    new_id, cnpj = uuid4(), f"{uuid4().int % 10**14:014d}"
    with Session(sync_engine) as session:
        super_token = super_admin_context.set(True)
        try:
            found = session.scalar(select(Tenant).where(Tenant.id == UUID(world.tenant_b)).execution_options(credly_rls_bypass=True))
            assert found is not None
            found.name = "Editado pelo super admin"
            session.flush()
            session.refresh(found)
            assert found.name == "Editado pelo super admin"
            session.add(Tenant(id=new_id, name="Criado pelo super admin", cnpj=cnpj, plan="pro", status="pendente"))
            session.flush()
            session.refresh(session.get(Tenant, new_id))
            assert session.execute(update(Tenant).where(Tenant.id == new_id).values(status="ativo")).rowcount == 1
        finally:
            super_admin_context.reset(super_token)
        session.rollback()
    # Sem o marcador de super admin, o mesmo ORM não altera tenant nenhum.
    with Session(sync_engine) as session:
        token = tenant_context.set(world.tenant_a)
        try:
            assert session.execute(update(Tenant).where(Tenant.id == UUID(world.tenant_b)).values(name="x")).rowcount == 0
            with pytest.raises(Exception, match="row-level security"):
                session.add(Tenant(id=uuid4(), name="Intruso", cnpj=f"{uuid4().int % 10**14:014d}", plan="pro", status="ativo"))
                session.flush()
        finally:
            tenant_context.reset(token)
            session.rollback()


def test_the_celery_engine_lists_every_tenant_and_switches_tenant_per_company(world, urls, sync_engine):
    with Session(sync_engine) as session:
        listed = {str(row) for row in session.scalars(select(Tenant.id))}
        assert {world.tenant_a, world.tenant_b} <= listed
        assert len(listed) == owner_scalar(urls, "SELECT count(*) FROM tenant")
        for tenant in (world.tenant_a, world.tenant_b):
            session.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": tenant})
            assert count(session, "expense", [world.rows[("expense", tenant)]]) == 1
        session.rollback()


def test_the_forecast_job_still_runs_across_all_tenants_under_the_hardened_rls(world, urls, sync_engine):
    from app.modules.analytics.service import compute_and_save_forecasts_sync

    with Session(sync_engine) as session:
        compute_and_save_forecasts_sync(session)  # percorre todos os tenants ativos numa transação
        session.rollback()  # não deixa previsões no banco compartilhado


# --- chave fora de sincronia: falha fechada e avisa ---------------------------------------------------------

def test_a_key_mismatch_fails_closed_and_is_reported_on_connect(world, urls, caplog, monkeypatch):
    with attack.connect(urls.owner, autocommit=True) as owner, owner.cursor() as cursor:
        cursor.execute("SELECT key FROM credly_private.rls_key")
        original = cursor.fetchone()[0]
        cursor.execute("UPDATE credly_private.rls_key SET key = %s", ("0" * 64,))
        try:
            engine = db_session.create_rls_sync_engine(urls.settings)
            try:
                token = tenant_context.set(world.tenant_a)
                try:
                    with caplog.at_level(logging.ERROR, logger="credly.security"):
                        with Session(engine) as session:
                            assert count(session, "trip", [world.rows[("trip", world.tenant_a)]]) == 0  # falha fechada
                    assert "JWT_SECRET_KEY" in caplog.text and "alembic upgrade head" in caplog.text
                finally:
                    tenant_context.reset(token)
            finally:
                engine.dispose()

            # Em production a conexão nem abre.
            monkeypatch.setattr(db_session, "get_settings", lambda: SimpleNamespace(environment="production"))
            engine = db_session.create_rls_sync_engine(urls.settings)
            try:
                with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
                    engine.connect()
            finally:
                engine.dispose()
        finally:
            cursor.execute("UPDATE credly_private.rls_key SET key = %s", (original,))
    with Session(db_session.create_rls_sync_engine(urls.settings)) as session:
        token = tenant_context.set(world.tenant_a)
        try:
            assert count(session, "trip", [world.rows[("trip", world.tenant_a)]]) == 1  # restaurado
        finally:
            tenant_context.reset(token)


def test_alembic_upgrade_reprovisions_the_key_after_a_secret_rotation(world, urls):
    """`provision_rls_key` (chamado pelo env.py a cada `alembic upgrade`) leva a nova chave ao banco."""
    rotated = get_settings().model_copy(update={"jwt_secret": SecretStr("rotated-" + "x" * 40)})
    engine = create_engine(urls.owner)

    def stored_key():
        return owner_scalar(urls, "SELECT key FROM credly_private.rls_key")

    try:
        with engine.begin() as connection:
            assert provision_rls_key(connection, rotated) is True
        assert stored_key() == derive_key(rotated) != process_key()  # o processo antigo agora está fora de sincronia
    finally:
        with engine.begin() as connection:
            assert provision_rls_key(connection) is True  # volta à chave do processo
        engine.dispose()
    assert stored_key() == process_key()


# --- controle negativo e atualização de um ambiente existente (banco descartável) -------------------------------

def test_the_same_attack_leaks_in_the_old_schema_and_stops_after_the_upgrade_with_data(urls):
    """Banco novo em `b4155b3df1e0` + uma linha por tabela e por tenant; o ataque vaza; sobe para o head SEM
    perder as linhas e o ataque falha; `downgrade` devolve o estado antigo (vaza de novo); sobe outra vez."""
    with attack.scratch_database(urls.owner) as name:
        owner_url = attack.with_database(urls.owner, name)
        app_url = attack.with_database(urls.app, name)

        def alembic(*args):
            done = attack.alembic(list(args), owner_url=owner_url.replace("postgresql://", "postgresql+asyncpg://", 1),
                                  app_url=app_url.replace("postgresql://", "postgresql+asyncpg://", 1))
            assert done.returncode == 0, done.stderr[-2000:]

        def leaks(world):
            """Tabelas em que algum ataque de GUC enxergou linhas, por ataque."""
            result = {}
            for attack_name, statements in attack.attacks(world).items():
                visible = attack.run_attack(app_url, statements, world.tables)
                leaked = sorted(t for t, n in visible.items() if n)
                if leaked:
                    result[attack_name] = leaked
            return result

        alembic("upgrade", "b4155b3df1e0")
        world = attack.seed_every_table(owner_url)
        rows_before = {t: owner_scalar(SimpleNamespace(owner=owner_url), f'SELECT count(*) FROM "{t}"') for t in world.tables}

        old_state = leaks(world)
        # O ataque do bypass lê as tabelas que tinham policy de bypass...
        assert old_state["bypass-set"] == ["receipt", "tenant", "trip", "user"]
        # ...e trocar o tenant lê TODAS as tabelas com RLS (a `tenant` nunca teve policy: já aparece sempre).
        assert old_state["tenant-forged-a"] == sorted(world.tables)
        assert old_state["everything"] == sorted(world.tables)

        alembic("upgrade", "head")
        assert {t: owner_scalar(SimpleNamespace(owner=owner_url), f'SELECT count(*) FROM "{t}"') for t in world.tables} == rows_before
        assert leaks(world) == {}, "depois do upgrade o ataque de GUC ainda lê linhas"
        # Atualizar não derrubou o caminho legítimo: o engine da aplicação, fixado em A, lê a linha de A.
        settings = urls.settings.model_copy(update={
            "database_url": SecretStr(owner_url.replace("postgresql://", "postgresql+asyncpg://", 1)),
            "app_database_url": SecretStr(app_url.replace("postgresql://", "postgresql+asyncpg://", 1)),
        })
        engine = db_session.create_rls_sync_engine(settings)
        token = tenant_context.set(world.tenant_a)
        try:
            with Session(engine) as session:
                assert all(count(session, t, [world.rows[(t, world.tenant_a)]]) == 1 for t in world.tables)
                assert all(count(session, t, [world.rows[(t, world.tenant_b)]]) == 0 for t in world.tables)
        finally:
            tenant_context.reset(token)
            engine.dispose()

        # O seed (credencial do dono) e a rotação de chaves de PII seguem funcionando sobre o RLS novo.
        owner_env = {**os.environ,
                     "CREDLY_DATABASE_URL": owner_url.replace("postgresql://", "postgresql+asyncpg://", 1),
                     "CREDLY_APP_DATABASE_URL": app_url.replace("postgresql://", "postgresql+asyncpg://", 1)}
        for module, args in (("app.db.seed", []), ("app.db.rotate_pii_keys", [])):
            done = subprocess.run([sys.executable, "-m", module, *args], cwd=ROOT, env=owner_env,
                                  capture_output=True, text=True, check=False)
            assert done.returncode == 0, f"{module}: {done.stderr[-1500:]}"
        assert owner_scalar(SimpleNamespace(owner=owner_url), 'SELECT count(*) FROM "user"') > 2

        # Ciclo inverso: o downgrade devolve o estado antigo, e subir de novo fecha outra vez.
        alembic("downgrade", "b4155b3df1e0")
        assert leaks(world)["bypass-set"] == ["receipt", "tenant", "trip", "user"]
        alembic("upgrade", "head")
        assert leaks(world) == {}
