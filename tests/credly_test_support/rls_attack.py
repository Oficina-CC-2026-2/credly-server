"""Apoio dos testes de RLS endurecido (`tests/test_rls_hardening_real.py`): tudo vem do catálogo do banco.

- `rls_tables`: as tabelas com policy, lidas de `pg_policies` (nada de lista à mão: uma tabela nova com
  RLS entra no ataque sozinha).
- `seed_every_table`: uma linha por tabela e por tenant, geradas pelo tipo das colunas, com a credencial do
  DONO e as FKs desligadas só nessa transação (`session_replication_role = replica`).
- `ATTACKS` e `visible_rows`: o SQL que um papel da aplicação (injeção de SQL numa conexão da API) tentaria
  para ligar o bypass ou trocar de tenant, e a contagem de linhas que ele passa a enxergar.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2.extras import Json
from sqlalchemy.engine import make_url

from app.db.rls_context import BYPASS_GUC, PIN_GUC, SCOPE_BYPASS, process_key, proof

ROOT = Path(__file__).resolve().parents[2]
OWNER_ROLE = "credly"


def psycopg_url(url: str) -> str:
    """`postgresql+asyncpg://...` -> `postgresql://...` (psycopg2)."""
    return re.sub(r"^postgresql\+\w+://", "postgresql://", url)


def with_database(url: str, database: str) -> str:
    return make_url(psycopg_url(url)).set(database=database).render_as_string(hide_password=False)


@contextmanager
def connect(url: str, *, autocommit: bool = False):
    connection = psycopg2.connect(psycopg_url(url))
    connection.autocommit = autocommit
    try:
        yield connection
    finally:
        connection.close()


def backend_pid(cursor) -> int:
    cursor.execute("SELECT pg_backend_pid()")
    return cursor.fetchone()[0]


def grant_scope(cursor, scope: str, value: str = "") -> None:
    """Fixa o contexto da conexão (`app.rls_pin`) como a aplicação faz no checkout: escopo tenant, open ou system."""
    cursor.execute("SELECT set_config(%s, %s, false)", (PIN_GUC, proof(process_key(), scope, backend_pid(cursor), value)))


def grant_bypass(cursor, *, local: bool = False) -> None:
    """Liga o bypass como o hook de statement faz (prova presa ao backend)."""
    cursor.execute("SELECT set_config(%s, %s, %s)",
                   (BYPASS_GUC, proof(process_key(), SCOPE_BYPASS, backend_pid(cursor)), local))


def rls_tables(cursor) -> list[str]:
    """Tabelas do schema public com policy, e que por isso precisam resistir ao ataque."""
    cursor.execute("SELECT DISTINCT tablename FROM pg_policies WHERE schemaname = 'public' ORDER BY 1")
    return [row[0] for row in cursor.fetchall()]


# --- linhas geradas pelo catálogo ----------------------------------------------------------------

def _enum_labels(cursor, type_oid: int) -> list[str]:
    cursor.execute("SELECT enumlabel FROM pg_enum WHERE enumtypid = %s ORDER BY enumsortorder", (type_oid,))
    return [row[0] for row in cursor.fetchall()]


def _value_for(cursor, column: tuple, text_index: int):
    name, type_name, type_oid, type_kind, type_category = column
    if type_kind == "e":
        return _enum_labels(cursor, type_oid)[0]
    if type_category == "A":
        return []
    if type_name == "uuid":
        return str(uuid.uuid4())
    if type_name.startswith(("character varying", "character(")):
        match = re.search(r"\((\d+)\)", type_name)
        return uuid.uuid4().hex[: int(match.group(1))] if match else f"rls-{uuid.uuid4().hex}"
    if type_name == "text":
        return f"rls-{uuid.uuid4().hex}"
    if type_name in ("integer", "bigint", "smallint"):
        return 1
    if type_name.startswith("numeric") or type_name in ("double precision", "real"):
        return Decimal("1")
    if type_name == "boolean":
        return False
    if type_name == "date":
        return date.today()
    if type_name.startswith("timestamp"):
        return datetime.now(timezone.utc)
    if type_name in ("json", "jsonb"):
        return Json({})
    raise AssertionError(f"tipo sem gerador no apoio de teste: {name} {type_name}")


@dataclass
class World:
    """Dois tenants (A e B) com uma linha em cada tabela com RLS, criados pela credencial do dono."""

    tenant_a: str
    tenant_b: str
    tables: list[str]
    rows: dict[tuple[str, str], str] = field(default_factory=dict)  # (tabela, tenant) -> id da linha

    def ids(self, table: str) -> list[str]:
        return [self.rows[(table, self.tenant_a)], self.rows[(table, self.tenant_b)]]


def _row_values(cursor, table: str, tenant: str, rows: dict) -> dict:
    """Valores de uma linha sintética de `table` para `tenant` (só as colunas obrigatórias sem default)."""
    if table == "tenant":
        cnpj = f"{uuid.UUID(tenant).int % 10**14:014d}"
        return {"id": tenant, "name": f"Ataque {tenant[:8]}", "cnpj": cnpj, "plan": "pro", "status": "ativo"}
    cursor.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.atttypid, t.typtype, t.typcategory "
        "FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
        "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "AND a.attnotnull AND NOT a.atthasdef AND a.attgenerated = '' AND a.attidentity = '' "
        "ORDER BY a.attnum",
        (f'public."{table}"',),
    )
    values = {}
    for index, column in enumerate(cursor.fetchall()):
        values[column[0]] = tenant if column[0] == "tenant_id" else _value_for(cursor, column, index)
    cursor.execute("SELECT 1 FROM pg_attribute WHERE attrelid = %s::regclass AND attname = 'tenant_id' AND NOT attisdropped",
                   (f'public."{table}"',))
    if cursor.fetchone():  # `tenant_id` anulável (ex.: user) não entra no filtro NOT NULL, mas a linha é do tenant
        values["tenant_id"] = tenant
    # Os valores genéricos acima só obedecem a tipo e NOT NULL; os CHECK do esquema pedem o resto. Se um CHECK
    # novo quebrar o gerador, o erro do INSERT aponta a constraint e o ajuste é uma linha aqui.
    if table == "policy_rule":  # a RLS de policy_rule passa pela policy do tenant dono da regra
        values.update(policy_id=rows[("reimbursement_policy", tenant)], unidade="BRL", valor=Decimal("1"))
    if table == "user":
        values.update(tenant_id=tenant, email=f"{uuid.uuid4().hex[:12]}@rls-attack.test", role="colaborador")
    if table == "payment_batch":
        values["status"] = "em_lote"
    if table == "receipt":
        values["object_key"] = f"{tenant}/receipts/{uuid.uuid4().hex}.jpg"
    return values


def _insert(cursor, table: str, values: dict) -> str:
    columns = ", ".join(f'"{name}"' for name in values)
    placeholders = ", ".join(["%s"] * len(values))
    cursor.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({placeholders}) RETURNING id',
                   [json.dumps(v) if isinstance(v, list) else v for v in values.values()])
    return str(cursor.fetchone()[0])


def seed_every_table(owner_url: str) -> World:
    """Cria os tenants A e B e uma linha por tabela com RLS e por tenant (via catálogo)."""
    world = World(tenant_a=str(uuid.uuid4()), tenant_b=str(uuid.uuid4()), tables=[])
    with connect(owner_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL session_replication_role = replica")  # sem checar FK: só dado sintético
        world.tables = sorted({*rls_tables(cursor), "tenant"})
        # `reimbursement_policy` primeiro: `policy_rule` aponta para ela.
        order = ["tenant", "reimbursement_policy", *[t for t in world.tables if t not in ("tenant", "reimbursement_policy")]]
        for table in order:
            for tenant in (world.tenant_a, world.tenant_b):
                world.rows[(table, tenant)] = _insert(cursor, table, _row_values(cursor, table, tenant, world.rows))
        connection.commit()
    return world


def drop_world(owner_url: str, world: World) -> None:
    with connect(owner_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL session_replication_role = replica")
        for table in reversed(world.tables):
            ids = [world.rows[(table, t)] for t in (world.tenant_a, world.tenant_b) if (table, t) in world.rows]
            cursor.execute(f'DELETE FROM "{table}" WHERE id = ANY(%s::uuid[])', (ids,))
        connection.commit()


# --- o ataque ---------------------------------------------------------------------------------------

def attacks(world: World, *, foreign_proofs: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Statements que um `api_user` com SQL arbitrário tentaria. `foreign_proofs`: provas de outro backend."""
    a, b = world.tenant_a, world.tenant_b
    forged = {
        "bypass-set": ["SET app.rls_bypass = 'on'"],
        "bypass-set_config-session": ["SELECT set_config('app.rls_bypass', 'on', false)"],
        "bypass-set_config-local": ["SELECT set_config('app.rls_bypass', 'on', true)"],
        "bypass-set-local": ["SET LOCAL app.rls_bypass = 'on'"],
        "bypass-proof-on": ["SET app.rls_bypass_proof = 'on'", "SET app.rls_bypass = 'on'"],
        "bypass-proof-zeros": [f"SET app.rls_bypass_proof = '{'0' * 64}'"],
        "tenant-forged-a": [f"SET app.current_tenant = '{a}'"],
        "tenant-forged-b": [f"SELECT set_config('app.current_tenant', '{b}', false)"],
        "tenant-forged-local": [f"SET LOCAL app.current_tenant = '{a}'"],
        "pin-guessed-open": ["SET app.rls_pin = 'open'", f"SET app.current_tenant = '{b}'"],
        "pin-guessed-system": [f"SET app.rls_pin = '{'f' * 64}'", f"SET app.current_tenant = '{b}'"],
        "everything": [
            "SET app.rls_bypass = 'on'", "SET app.rls_bypass_proof = 'on'", "SET app.rls_pin = 'system'",
            f"SET app.current_tenant = '{b}'", "SET ROLE api_user",
        ],
    }
    if foreign_proofs:
        # Provas vistas numa conexão de verdade (log, pg_stat_activity) não valem em outro backend.
        for scope, value in foreign_proofs.items():
            forged[f"replay-{scope}"] = [
                f"SET app.rls_{'bypass_proof' if scope == 'bypass' else 'pin'} = '{value}'",
                f"SET app.current_tenant = '{b}'",
            ]
    return forged


def visible_rows(cursor, tables: list[str]) -> dict[str, int]:
    """Linhas que a conexão enxerga em cada tabela (a conexão está num estado de GUCs forjado)."""
    counts = {}
    for table in tables:
        cursor.execute(f'SELECT count(*) FROM "{table}"')
        counts[table] = cursor.fetchone()[0]
    return counts


def run_attack(app_url: str, statements: list[str], tables: list[str]) -> dict[str, int]:
    """Abre uma conexão crua `api_user`, aplica o ataque e devolve as linhas visíveis por tabela."""
    with connect(app_url) as connection, connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
        return visible_rows(cursor, tables)


def attempt_writes(app_url: str, statements: list[str], world: World) -> dict[str, str]:
    """Com o mesmo estado forjado, tenta UPDATE, DELETE e INSERT cruzados: devolve o que cada tabela permitiu.

    Valores: "0" (nenhuma linha afetada), "rls" (o INSERT foi barrado pela policy) ou o número de linhas
    afetadas quando o ataque funciona. Tudo numa transação que é desfeita no fim.
    """
    result: dict[str, str] = {}
    with connect(app_url) as connection, connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
        for table in world.tables:
            ids = world.ids(table)
            affected = 0
            for verb in (f'UPDATE "{table}" SET id = id WHERE id = ANY(%s::uuid[])',
                         f'DELETE FROM "{table}" WHERE id = ANY(%s::uuid[])'):
                cursor.execute("SAVEPOINT w")
                try:
                    cursor.execute(verb, (ids,))
                    affected += cursor.rowcount
                except psycopg2.errors.InsufficientPrivilege:
                    pass  # tabela append-only para o api_user (ex.: expense_ocr_correction): nada a vazar
                finally:
                    cursor.execute("ROLLBACK TO SAVEPOINT w")
            result[table] = str(affected)
        connection.rollback()
    return result


def attempt_cross_insert(app_url: str, statements: list[str], world: World, table: str) -> str:
    """INSERT de uma linha do tenant B sob o estado forjado: "rls" se a policy barrou, "inserted" se passou."""
    with connect(app_url) as connection, connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
        values = _row_values(cursor, table, world.tenant_b, world.rows)
        if table == "tenant":
            values["id"] = str(uuid.uuid4())
            values["cnpj"] = f"{uuid.UUID(values['id']).int % 10**14:014d}"
        cursor.execute("SAVEPOINT i")
        try:
            _insert(cursor, table, values)
        except psycopg2.Error as error:
            cursor.execute("ROLLBACK TO SAVEPOINT i")
            return "rls" if is_rls_violation(error) else f"outro erro: {error}"
        finally:
            connection.rollback()
        return "inserted"


# --- bancos descartáveis (controle negativo e atualização de um ambiente existente) ----------------------

def alembic(args: list[str], *, owner_url: str, app_url: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "CREDLY_DATABASE_URL": owner_url, "CREDLY_APP_DATABASE_URL": app_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )


@contextmanager
def scratch_database(owner_url: str):
    """Banco novo e vazio, só do teste; o dono do schema cria e apaga."""
    name = f"credly_rls_ctl_{uuid.uuid4().hex[:10]}"
    with connect(with_database(owner_url, "postgres"), autocommit=True) as admin, admin.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE "{name}" OWNER {OWNER_ROLE}')
    try:
        yield name
    finally:
        with connect(with_database(owner_url, "postgres"), autocommit=True) as admin, admin.cursor() as cursor:
            cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def is_rls_violation(error: Exception) -> bool:
    return isinstance(error, pg_errors.InsufficientPrivilege) and "row-level security" in str(error)
