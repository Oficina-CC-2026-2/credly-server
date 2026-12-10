"""RLS com PostgreSQL real: login, usuários, convites e redefinição de senha como `api_user`.

Só roda com `S503_REAL_DATABASES=1` (passo a passo em docs/s6-02-isolamento.md):
o banco precisa estar migrado (`alembic upgrade head` com `CREDLY_APP_DATABASE_URL` definida, que
provisiona a senha do papel) e o Redis acessível em `CREDLY_REDIS_URL`.

A API sobe pelo lifespan de verdade (`app.state.sessions` construído em `main.py`) e conecta com a
credencial da aplicação. Os dados dos cenários nascem e morrem pela credencial do DONO. Um auditor
global de engines confere que nada executou por um engine sem os hooks de RLS.
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import hash_invitation_token
from app.application.password_reset import hash_reset_token
from app.domain.cnpj import is_valid_cnpj
from app.core.middleware.tenant_context import tenant_context
from app.db.app_role import provision_app_role
from app.db import session as db_session
from app.db.postgres.models import Invitation, InvitationStatus, Tenant, User, UserRole
from app.infrastructure.password_reset import EmailPasswordResetNotifier
from app.infrastructure.security import hash_password
from app.infrastructure.settings import get_settings
from app.main import create_app
from app.presentation.http import invites as invites_module
from app.presentation.http import users as users_module
from app.presentation.http.password_reset import get_password_reset_notifier

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(os.getenv("S503_REAL_DATABASES") != "1", reason="Exige PostgreSQL real (S503_REAL_DATABASES=1)"),
]

SECRET = "synthetic-test-secret-used-only-by-rls-real-tests"
PASSWORD = "senha-de-teste-forte"
SHARED_EMAIL = f"ana-{uuid4().hex[:8]}@rls.test"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def cnpj_for(value: UUID) -> str:
    return f"{value.int % 10**14:014d}"


class Capture:
    """Recebe os e-mails (convite e redefinição) no lugar do remetente de console."""

    def __init__(self):
        self.messages = []

    async def send_invitation(self, email, acceptance_url):
        self.messages.append(("invitation", email, acceptance_url.split("?token=")[1]))

    async def send(self, *, to, subject, body):
        self.messages.append(("reset", to, body.split("?token=")[1].split()[0]))

    def tokens(self, kind, email):
        return [token for k, to, token in self.messages if k == kind and to == email]


@pytest.fixture
async def world():
    """Dois tenants ativos, um pendente e um suspenso, com usuários; tudo criado pelo dono."""
    settings = get_settings().model_copy(update={"jwt_secret": SecretStr(SECRET), "environment": "development"})
    assert settings.uses_app_database_role, (
        "Defina CREDLY_APP_DATABASE_URL (papel api_user) para rodar o RLS contra o banco real."
    )
    owner = create_async_engine(settings.async_database_url)
    owner_sessions = async_sessionmaker(owner, expire_on_commit=False)
    tag = uuid4().hex[:8]
    ids = SimpleNamespace(
        tenant_a=uuid4(), tenant_b=uuid4(), tenant_pending=uuid4(), tenant_suspended=uuid4(),
        admin_a=uuid4(), colab_a=uuid4(), admin_b=uuid4(), colab_b=uuid4(), super_admin=uuid4(),
        suspended_user=uuid4(), ana_a=uuid4(), ana_b=uuid4(),
    )
    mails = SimpleNamespace(
        admin_a=f"admin-a-{tag}@rls.test", colab_a=f"colab-a-{tag}@rls.test",
        admin_b=f"admin-b-{tag}@rls.test", colab_b=f"colab-b-{tag}@rls.test",
        super_admin=f"super-{tag}@rls.test", suspended=f"susp-{tag}@rls.test",
        unknown=f"ninguem-{tag}@rls.test",
    )
    password_hash = hash_password(PASSWORD)
    tenants = {
        ids.tenant_a: ("Empresa RLS A", "ativo"), ids.tenant_b: ("Empresa RLS B", "ativo"),
        ids.tenant_pending: ("Empresa RLS Pendente", "pendente"),
        ids.tenant_suspended: ("Empresa RLS Suspensa", "suspenso"),
    }
    async with owner_sessions.begin() as db:
        for tenant_id, (name, status) in tenants.items():
            db.add(Tenant(id=tenant_id, name=name, cnpj=cnpj_for(tenant_id), plan="pro", status=status))
        await db.flush()
        for user_id, tenant_id, name, email, role in (
            (ids.admin_a, ids.tenant_a, "Admin A", mails.admin_a, UserRole.admin),
            (ids.colab_a, ids.tenant_a, "Colab A", mails.colab_a, UserRole.colaborador),
            (ids.admin_b, ids.tenant_b, "Admin B", mails.admin_b, UserRole.admin),
            (ids.colab_b, ids.tenant_b, "Colab B", mails.colab_b, UserRole.colaborador),
            (ids.suspended_user, ids.tenant_suspended, "Suspensa", mails.suspended, UserRole.colaborador),
            (ids.ana_a, ids.tenant_a, "Ana A", SHARED_EMAIL, UserRole.colaborador),
            (ids.ana_b, ids.tenant_b, "Ana B", SHARED_EMAIL, UserRole.colaborador),
            (ids.super_admin, None, "Super", mails.super_admin, UserRole.super_admin),
        ):
            db.add(User(id=user_id, tenant_id=tenant_id, name=name, email=email,
                        hashed_password=password_hash, role=role))
    try:
        yield SimpleNamespace(settings=settings, owner_sessions=owner_sessions, owner=owner, ids=ids, mails=mails)
    finally:
        everyone = {"ids": list(tenants)}
        async with owner_sessions.begin() as db:
            for statement, params in (
                ("DELETE FROM password_reset_token WHERE tenant_id = ANY(:ids)", everyone),
                ("DELETE FROM invitation WHERE tenant_id = ANY(:ids)", everyone),
                ("DELETE FROM policy_rule WHERE policy_id IN "
                 "(SELECT id FROM reimbursement_policy WHERE tenant_id = ANY(:ids))", everyone),
                ("DELETE FROM reimbursement_policy WHERE tenant_id = ANY(:ids)", everyone),
                ("DELETE FROM expense_category WHERE tenant_id = ANY(:ids)", everyone),
                ('DELETE FROM "user" WHERE tenant_id = ANY(:ids)', everyone),
                ('DELETE FROM "user" WHERE id = :super', {"super": ids.super_admin}),
                ("DELETE FROM tenant WHERE id = ANY(:ids)", everyone),
            ):
                await db.execute(text(statement), params)
        await owner.dispose()


@pytest.fixture
def audited_engines():
    """Registra o engine de cada statement executado; o teste confere que todos passam pelo RLS."""
    seen = {}

    def record(conn, cursor, statement, parameters, context, executemany):
        seen[id(conn.engine)] = conn.engine

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def fresh_ip() -> str:
    """IP novo por cenário: os limiters de login e de redefinição guardam contagem no Redis por 15 min."""
    raw = uuid4().bytes
    return f"10.{raw[0]}.{raw[1]}.{raw[2]}"


@asynccontextmanager
async def running_api(world, audited, monkeypatch):
    capture = Capture()
    monkeypatch.setattr(invites_module, "invitation_notifier_for", lambda settings: capture)
    monkeypatch.setattr(users_module, "invitation_notifier_for", lambda settings: capture)
    app = create_app(world.settings)
    app.dependency_overrides[get_password_reset_notifier] = lambda: EmailPasswordResetNotifier(capture)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app, client=(fresh_ip(), 4242))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield SimpleNamespace(app=app, http=client, capture=capture, world=world)
    # Engines de aplicação (api): todos com os hooks de RLS e com a credencial restrita.
    for engine in audited.values():
        if engine is world.owner.sync_engine:
            continue  # setup e limpeza dos cenários, com a credencial do dono
        assert db_session.has_rls_hooks(engine), f"statement fora do RLS: {engine.url.render_as_string()}"
        assert engine.url.username == "api_user", "a API conectou com outra credencial"


async def login(http, email, password=PASSWORD, cnpj=None):
    body = {"email": email, "password": password}
    if cnpj:
        body["tenant_cnpj"] = cnpj
    return await http.post("/auth/login", json=body)


def bearer(response):
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def owner_fetch(world, sql, **params):
    async with world.owner_sessions() as db:
        return (await db.execute(text(sql), params)).all()


# --- papel e funções ------------------------------------------------------------------------------

async def test_the_app_connects_as_a_role_that_cannot_bypass_rls_or_escalate(world):
    engine = db_session.create_rls_engine(world.settings)
    try:
        async with async_sessionmaker(engine)() as db:
            who = (await db.execute(text(
                "SELECT session_user, current_user, r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb "
                "FROM pg_roles r WHERE r.rolname = session_user"
            ))).one()
            assert tuple(who)[:2] == ("api_user", "api_user")
            assert tuple(who)[2:] == (False, False, False, False)
            for statement in ('TRUNCATE "user"', "UPDATE alembic_version SET version_num = 'x'", "SET ROLE credly"):
                with pytest.raises(DBAPIError, match="permission denied"):
                    await db.execute(text(statement))
                await db.rollback()
    finally:
        await engine.dispose()


async def test_provisioning_another_login_role_gives_it_the_app_grants_and_nothing_more(world):
    role, password = f"credly_app_{uuid4().hex[:8]}", f"pw-{uuid4().hex}"
    url = make_url(world.settings.app_database_url.get_secret_value()).set(username=role, password=password)
    app_url = url.render_as_string(hide_password=False)
    engine = None
    try:
        async with world.owner.begin() as connection:
            assert await connection.run_sync(lambda sync: provision_app_role(sync, app_url)) == role
            attributes = (await connection.execute(text(
                "SELECT rolcanlogin, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :role"
            ), {"role": role})).one()
        assert tuple(attributes) == (True, False, False)

        engine = db_session.create_rls_engine(world.settings.model_copy(update={"app_database_url": SecretStr(app_url)}))
        async with async_sessionmaker(engine)() as db:
            who = (await db.execute(text("SELECT session_user, current_user"))).one()
            assert tuple(who) == (role, "api_user")
            assert (await db.execute(text('SELECT count(*) FROM "user"'))).scalar_one() == 0  # RLS sem tenant
            with pytest.raises(DBAPIError, match="permission denied"):
                await db.execute(text('TRUNCATE "user"'))
    finally:
        if engine is not None:
            await engine.dispose()
        async with world.owner.begin() as connection:
            await connection.execute(text(f"DROP ROLE IF EXISTS {role}"))


async def test_security_definer_functions_are_exactly_the_audited_ones(world):
    rows = await owner_fetch(
        world,
        "SELECT p.proname, p.proconfig, pg_get_userbyid(p.proowner) AS owner, "
        "  (SELECT array_agg(DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END) "
        "   FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a "
        "   WHERE a.privilege_type = 'EXECUTE') AS executors "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.prosecdef ORDER BY p.proname",
    )
    assert [row.proname for row in rows] == [
        # As três consultas estreitas do fluxo pré-tenant (login, perfil, redefinição de senha)...
        "credly_auth_find_login", "credly_auth_profile", "credly_reset_find_targets",
        # ...e as três das policies (v3c7e1a9d5b2): devolvem só o veredito da prova de contexto, nunca a chave.
        "credly_rls_bypass", "credly_rls_system", "credly_rls_tenant",
    ], "Função SECURITY DEFINER nova: audite o corpo, fixe o search_path e revise esta lista."
    for row in rows:
        assert any(setting.startswith("search_path=") for setting in row.proconfig), row.proname
        assert set(row.executors) == {"api_user", row.owner}, f"{row.proname}: EXECUTE só do dono e do api_user"


async def test_without_tenant_context_the_policies_hide_users_and_only_the_narrow_lookups_answer(world):
    engine = db_session.create_rls_engine(world.settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = world.ids
    try:
        async with sessions() as db:
            assert (await db.execute(text('SELECT count(*) FROM "user"'))).scalar_one() == 0
            found = (await db.execute(
                text("SELECT id, tenant_id, role, is_active, token_version FROM public.credly_auth_find_login(:e, NULL)"),
                {"e": world.mails.admin_a},
            )).all()
            assert [(row.id, row.tenant_id, row.role) for row in found] == [(ids.admin_a, ids.tenant_a, "admin")]
            # Só as colunas do login: o hash vem, mas nada de CPF, telefone ou PIX.
            columns = (await db.execute(
                text("SELECT * FROM public.credly_auth_find_login(:e, NULL)"), {"e": world.mails.admin_a},
            )).keys()
            assert set(columns) == {"id", "tenant_id", "role", "is_active", "hashed_password", "token_version"}
            # Tenant suspenso fica fora; CNPJ restringe; e-mail repetido em dois tenants volta duas linhas.
            assert (await db.execute(
                text("SELECT count(*) FROM public.credly_auth_find_login(:e, NULL)"), {"e": world.mails.suspended},
            )).scalar_one() == 0
            assert (await db.execute(
                text("SELECT count(*) FROM public.credly_auth_find_login(:e, NULL)"), {"e": SHARED_EMAIL},
            )).scalar_one() == 2
            assert (await db.execute(
                text("SELECT tenant_id FROM public.credly_auth_find_login(:e, :c)"),
                {"e": SHARED_EMAIL, "c": cnpj_for(ids.tenant_b)},
            )).scalar_one() == ids.tenant_b
            assert (await db.execute(
                text("SELECT count(*) FROM public.credly_reset_find_targets(:e)"), {"e": SHARED_EMAIL},
            )).scalar_one() == 2
            assert (await db.execute(
                text("SELECT count(*) FROM public.credly_reset_find_targets(:e)"), {"e": world.mails.suspended},
            )).scalar_one() == 0
            profile = (await db.execute(
                text("SELECT name, email, tenant_name FROM public.credly_auth_profile(:i)"), {"i": ids.admin_b},
            )).one()
            assert tuple(profile) == ("Admin B", world.mails.admin_b, "Empresa RLS B")
    finally:
        await engine.dispose()


async def test_tenant_context_still_limits_rows_and_blocks_cross_tenant_writes(world):
    engine = db_session.create_rls_engine(world.settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    token = tenant_context.set(str(world.ids.tenant_a))
    try:
        async with sessions() as db:
            tenants_seen = {row[0] for row in (await db.execute(text('SELECT DISTINCT tenant_id FROM "user"'))).all()}
            assert tenants_seen == {world.ids.tenant_a}
            with pytest.raises(DBAPIError, match="row-level security"):
                await db.execute(
                    text('INSERT INTO "user" (id, tenant_id, name, email, hashed_password, role) '
                         "VALUES (:i, :t, 'x', :e, 'x', 'colaborador')"),
                    {"i": uuid4(), "t": world.ids.tenant_b, "e": f"x-{uuid4().hex}@rls.test"},
                )
    finally:
        tenant_context.reset(token)
        await engine.dispose()


# --- HTTP: login, /auth/me e refresh --------------------------------------------------------------

async def test_login_me_and_refresh_through_the_rls_session(world, audited_engines, monkeypatch):
    async with running_api(world, audited_engines, monkeypatch) as api:
        http, ids, mails = api.http, world.ids, world.mails
        admin = await login(http, mails.admin_a)
        assert admin.status_code == 200
        me = (await http.get("/auth/me", headers=bearer(admin))).json()
        assert (me["id"], me["email"], me["role"], me["tenant_name"]) == (
            str(ids.admin_a), mails.admin_a, "admin", "Empresa RLS A")

        super_admin = await login(http, mails.super_admin)
        assert super_admin.status_code == 200
        me_super = (await http.get("/auth/me", headers=bearer(super_admin))).json()
        assert (me_super["role"], me_super["tenant_id"], me_super["tenant_name"]) == ("super_admin", None, None)

        refreshed = await http.post("/auth/refresh", json={"refresh_token": admin.json()["refresh_token"]})
        assert refreshed.status_code == 200
        assert (await http.get("/auth/me", headers=bearer(refreshed))).status_code == 200

        assert (await login(http, mails.suspended)).status_code == 401  # tenant suspenso
        assert (await login(http, mails.admin_a, password="senha-errada-1")).status_code == 401
        # O mesmo e-mail em dois tenants é ambíguo sem o CNPJ e resolvido com ele.
        assert (await login(http, SHARED_EMAIL)).status_code == 401
        ana_b = await login(http, SHARED_EMAIL, cnpj=cnpj_for(ids.tenant_b))
        assert ana_b.status_code == 200
        assert (await http.get("/auth/me", headers=bearer(ana_b))).json()["id"] == str(ids.ana_b)


async def test_a_token_for_a_user_of_another_tenant_is_refused_by_the_rls_state_lookup(world, audited_engines, monkeypatch):
    async with running_api(world, audited_engines, monkeypatch) as api:
        http, ids = api.http, world.ids
        from app.domain.auth import AuthUser
        from app.infrastructure.tokens import TokenService

        forged = TokenService(SECRET, world.settings.jwt_issuer, world.settings.jwt_audience).create_access_token(
            AuthUser(id=ids.admin_b, tenant_id=ids.tenant_a, role="admin", is_active=True, password_hash=""),
        )
        response = await http.get("/users", headers={"Authorization": f"Bearer {forged}"})
        assert response.status_code == 401


# --- HTTP: usuários e convites ---------------------------------------------------------------------

async def test_users_and_invitations_are_isolated_by_tenant(world, audited_engines, monkeypatch):
    async with running_api(world, audited_engines, monkeypatch) as api:
        http, ids, mails = api.http, world.ids, world.mails
        admin_a = bearer(await login(http, mails.admin_a))
        admin_b = bearer(await login(http, mails.admin_b))

        listed_a = {user["email"] for user in (await http.get("/users", headers=admin_a)).json()}
        listed_b = {user["email"] for user in (await http.get("/users", headers=admin_b)).json()}
        assert {mails.admin_a, mails.colab_a, SHARED_EMAIL} == listed_a
        assert {mails.admin_b, mails.colab_b, SHARED_EMAIL} == listed_b
        assert mails.colab_b not in listed_a and mails.colab_a not in listed_b

        # Escrita cruzada: o id existe, mas em outro tenant.
        assert (await http.patch(f"/users/{ids.colab_b}", headers=admin_a, json={"name": "Invasor"})).status_code == 404
        assert (await http.delete(f"/users/{ids.colab_b}/deactivate", headers=admin_a)).status_code == 404
        untouched = await owner_fetch(world, 'SELECT name, is_active FROM "user" WHERE id = :i', i=ids.colab_b)
        assert [tuple(row) for row in untouched] == [("Colab B", True)]

        # Convite de usuário pelo admin de A: aparece só para A, e B não o reenvia.
        invited = await http.post("/users", headers=admin_a,
                                  json={"email": f"novo-{uuid4().hex[:6]}@rls.test", "role": "user"})
        assert invited.status_code == 201
        invitation_id = invited.json()["invitation_id"]
        assert invitation_id in {item["id"] for item in (await http.get("/invites", headers=admin_a)).json()}
        assert invitation_id not in {item["id"] for item in (await http.get("/invites", headers=admin_b)).json()}
        assert (await http.post(f"/invites/{invitation_id}/resend", headers=admin_b)).status_code == 404
        assert (await http.post(f"/invites/{invitation_id}/resend", headers=admin_a)).status_code == 202

        # Quem não é admin do tenant não gerencia nada.
        colab = bearer(await login(http, mails.colab_a))
        assert (await http.get("/users", headers=colab)).status_code == 403
        assert (await http.get("/invites", headers=colab)).status_code == 403


async def test_super_admin_invitation_is_accepted_once_and_activates_the_tenant(world, audited_engines, monkeypatch):
    async with running_api(world, audited_engines, monkeypatch) as api:
        http, ids, mails = api.http, world.ids, world.mails
        super_admin = bearer(await login(http, mails.super_admin))
        email = f"primeiro-{uuid4().hex[:6]}@rls.test"

        assert (await http.post("/invites", headers=bearer(await login(http, mails.admin_a)),
                                json={"tenant_id": str(ids.tenant_pending), "email": email})).status_code == 403
        issued = await http.post("/invites", headers=super_admin,
                                 json={"tenant_id": str(ids.tenant_pending), "email": email})
        assert issued.status_code == 201, issued.text
        (token,) = api.capture.tokens("invitation", email)

        accepted = await http.post("/invites/accept", json={"token": token, "name": "Primeira Pessoa", "password": PASSWORD})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["tenant_id"] == str(ids.tenant_pending)
        status = await owner_fetch(world, "SELECT status FROM tenant WHERE id = :i", i=ids.tenant_pending)
        assert status[0][0] == "ativo"
        categories = await owner_fetch(world, "SELECT count(*) FROM expense_category WHERE tenant_id = :i", i=ids.tenant_pending)
        assert categories[0][0] > 0  # política e categorias padrão nasceram sob o tenant do convite
        assert (await login(http, email)).status_code == 200

        again = await http.post("/invites/accept", json={"token": token, "name": "Outra", "password": PASSWORD})
        assert again.status_code == 409
        unknown = await http.post("/invites/accept", json={"token": "x" * 43, "name": "N", "password": PASSWORD})
        assert unknown.status_code == 404


async def test_an_expired_invitation_is_refused_and_its_status_is_persisted(world, audited_engines, monkeypatch):
    raw = f"{uuid4().hex}{uuid4().hex}"
    async with world.owner_sessions.begin() as db:
        db.add(Invitation(
            tenant_id=world.ids.tenant_a, email=f"vencido-{uuid4().hex[:6]}@rls.test", role=UserRole.colaborador,
            token_hash=hash_invitation_token(raw), status=InvitationStatus.pending,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        ))
    async with running_api(world, audited_engines, monkeypatch) as api:
        response = await api.http.post("/invites/accept", json={"token": raw, "name": "Tarde", "password": PASSWORD})
        assert response.status_code == 410
    persisted = await owner_fetch(world, "SELECT status FROM invitation WHERE token_hash = :h", h=hash_invitation_token(raw))
    assert persisted[0][0] == "expired"


# --- HTTP: redefinição de senha ---------------------------------------------------------------------

async def test_password_reset_finds_accounts_across_tenants_and_consumes_the_token_once(world, audited_engines, monkeypatch):
    async with running_api(world, audited_engines, monkeypatch) as api:
        http, ids, mails = api.http, world.ids, world.mails
        for email in (mails.colab_a, mails.unknown, mails.suspended, SHARED_EMAIL):
            assert (await http.post("/auth/password/forgot", json={"email": email})).status_code == 202
        # Conta desconhecida e tenant suspenso não geram token; o e-mail em dois tenants gera dois.
        assert api.capture.tokens("reset", mails.unknown) == []
        assert api.capture.tokens("reset", mails.suspended) == []
        assert len(api.capture.tokens("reset", SHARED_EMAIL)) == 2
        (token,) = api.capture.tokens("reset", mails.colab_a)
        stored = await owner_fetch(world, "SELECT tenant_id, user_id FROM password_reset_token WHERE token_hash = :h",
                                   h=hash_reset_token(token))
        assert [tuple(row) for row in stored] == [(ids.tenant_a, ids.colab_a)]

        reset = await http.post("/auth/password/reset", json={"token": token, "new_password": "nova-senha-segura"})
        assert reset.status_code == 204, reset.text
        assert (await login(http, mails.colab_a)).status_code == 401
        assert (await login(http, mails.colab_a, password="nova-senha-segura")).status_code == 200
        version = await owner_fetch(world, 'SELECT token_version FROM "user" WHERE id = :i', i=ids.colab_a)
        assert version[0][0] == 1
        assert (await http.post("/auth/password/reset", json={"token": token, "new_password": "outra-senha-forte"})).status_code == 400
        assert (await http.post("/auth/password/reset", json={"token": uuid4().hex * 2, "new_password": "outra-senha-forte"})).status_code == 400


# --- HTTP: a tabela `tenant` sob RLS (migração v3c7e1a9d5b2) ----------------------------------------------

def valid_cnpj() -> str:
    """CNPJ com dígitos verificadores válidos (a API valida), sorteado a cada chamada."""
    while True:
        digits = [int(c) for c in f"{uuid4().int % 10**12:012d}"]
        for weights in ((5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2), (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)):
            total = sum(d * w for d, w in zip(digits, weights))
            digits.append(0 if total % 11 < 2 else 11 - total % 11)
        cnpj = "".join(map(str, digits))
        if is_valid_cnpj(cnpj):
            return cnpj


async def test_tenant_routes_keep_working_with_rls_on_the_tenant_table(world, audited_engines, monkeypatch):
    """Super admin lista, cria, edita e suspende qualquer tenant; o admin vê e edita só o próprio; nada cruza."""
    created = []
    try:
        async with running_api(world, audited_engines, monkeypatch) as api:
            http, ids, mails = api.http, world.ids, world.mails
            super_admin = bearer(await login(http, mails.super_admin))
            admin_a, admin_b = bearer(await login(http, mails.admin_a)), bearer(await login(http, mails.admin_b))

            listed = await http.get("/tenants", headers=super_admin)
            assert listed.status_code == 200, listed.text
            every_status = {t["id"]: t["status"] for t in listed.json()}
            for tenant, status in ((ids.tenant_a, "active"), (ids.tenant_b, "active"),
                                   (ids.tenant_pending, "pending"), (ids.tenant_suspended, "suspended")):
                assert every_status[str(tenant)] == status

            cnpj = valid_cnpj()
            made = await http.post("/tenants", headers=super_admin, json={"name": "Empresa Nova RLS", "cnpj": cnpj, "plan": "pro"})
            assert made.status_code == 201, made.text
            new_id = made.json()["id"]
            created.append(new_id)
            assert made.json()["status"] == "pending"
            assert (await http.post("/tenants", headers=super_admin,
                                    json={"name": "Duplicada", "cnpj": cnpj})).status_code == 409
            # A política e as categorias padrão nasceram no tenant novo, sob o contexto dele.
            assert (await owner_fetch(world, "SELECT count(*) FROM expense_category WHERE tenant_id = :i", i=UUID(new_id)))[0][0] > 0

            edited = await http.patch(f"/tenants/{new_id}", headers=super_admin, json={"name": "Renomeada pelo super admin"})
            assert edited.status_code == 200 and edited.json()["name"] == "Renomeada pelo super admin"
            suspended = await http.patch(f"/tenants/{new_id}/status", headers=super_admin, json={"status": "suspended"})
            assert (suspended.status_code, suspended.json()["status"]) == (200, "suspended")
            assert (await http.patch(f"/tenants/{uuid4()}", headers=super_admin, json={"name": "x"})).status_code == 404
            assert (await owner_fetch(world, "SELECT name, status FROM tenant WHERE id = :i", i=UUID(new_id)))[0] == (
                "Renomeada pelo super admin", "suspenso")

            # Admin de tenant: só a própria linha, e só o nome; o onboarding grava na mesma linha.
            mine = await http.get("/tenants/me", headers=admin_a)
            assert mine.status_code == 200 and mine.json()["id"] == str(ids.tenant_a)
            renamed = await http.patch("/tenants/me", headers=admin_a, json={"name": "Empresa RLS A Renomeada"})
            assert renamed.status_code == 200 and renamed.json()["name"] == "Empresa RLS A Renomeada"
            assert (await http.get("/tenants/me", headers=admin_b)).json()["id"] == str(ids.tenant_b)
            assert (await owner_fetch(world, "SELECT name FROM tenant WHERE id = :i", i=ids.tenant_b))[0][0] == "Empresa RLS B"
            progress = {"currentStep": "categorias", "currentStepIndex": 1, "completedSteps": ["empresa"],
                        "status": "in_progress", "persistence": "api"}
            assert (await http.patch("/onboarding/me", headers=admin_a, json=progress)).status_code == 200
            assert (await http.get("/onboarding/me", headers=admin_a)).json()["currentStep"] == "categorias"
            assert (await http.get("/onboarding/me", headers=admin_b)).json()["currentStep"] == "empresa"
            assert (await http.post("/onboarding/me/complete", headers=admin_a)).json()["status"] == "completed"
            assert (await http.delete("/onboarding/me", headers=admin_a)).status_code == 204

            # Rotas de super admin continuam negadas ao admin do tenant, e nada dele alcança outro tenant.
            assert (await http.get("/tenants", headers=admin_a)).status_code == 403
            assert (await http.post("/tenants", headers=admin_a, json={"name": "X", "cnpj": valid_cnpj()})).status_code == 403
            assert (await http.patch(f"/tenants/{ids.tenant_b}", headers=admin_a, json={"name": "Invadida"})).status_code == 403
            assert (await http.patch(f"/tenants/{ids.tenant_b}/status", headers=admin_a, json={"status": "suspended"})).status_code == 403
            assert (await owner_fetch(world, "SELECT name, status FROM tenant WHERE id = :i", i=ids.tenant_b))[0] == (
                "Empresa RLS B", "ativo")
    finally:
        # As rotas de tenant usam o engine global (`async_session_factory`): solta as conexões deste loop de eventos,
        # senão o próximo teste (outro `asyncio.run`) herda conexões presas ao loop que já fechou.
        await db_session.engine.dispose()
        if created:
            async with world.owner_sessions.begin() as db:
                for statement in (
                    "DELETE FROM policy_rule WHERE policy_id IN (SELECT id FROM reimbursement_policy WHERE tenant_id = ANY(:ids))",
                    "DELETE FROM reimbursement_policy WHERE tenant_id = ANY(:ids)",
                    "DELETE FROM expense_category WHERE tenant_id = ANY(:ids)",
                    "DELETE FROM tenant WHERE id = ANY(:ids)",
                ):
                    await db.execute(text(statement), {"ids": [UUID(i) for i in created]})


async def test_a_pooled_api_session_cannot_reach_other_tenants_rows_in_tenant_by_guc(world):
    """O mesmo ataque do SQL injetado, agora pelo engine da aplicação com o tenant A no contexto."""
    engine = db_session.create_rls_engine(world.settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    token = tenant_context.set(str(world.ids.tenant_a))
    try:
        async with sessions() as db:
            assert {row[0] for row in (await db.execute(text("SELECT id FROM tenant"))).all()} == {world.ids.tenant_a}
            for statement in ("SET app.rls_bypass = 'on'", "SET app.rls_bypass_proof = 'on'", "SET app.rls_pin = 'system'",
                              f"SET app.current_tenant = '{world.ids.tenant_b}'"):
                await db.execute(text(statement))
            assert (await db.execute(text("SELECT count(*) FROM tenant WHERE id = :b"), {"b": world.ids.tenant_b})).scalar_one() == 0
            assert (await db.execute(text('SELECT count(*) FROM "user" WHERE tenant_id = :b'), {"b": world.ids.tenant_b})).scalar_one() == 0
            assert (await db.execute(text("UPDATE tenant SET name = 'invadido' WHERE id = :b"), {"b": world.ids.tenant_b})).rowcount == 0
    finally:
        tenant_context.reset(token)
        await engine.dispose()
