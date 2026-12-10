"""Papel da aplicação sem privilégios e consultas pré-tenant estreitas.

Revision ID: u9f4a7c1d2e8
Revises: u9f3a6b1d7e2

A API, o worker e o beat passam a conectar como `api_user` (sem superusuário e sem
BYPASSRLS), então toda sessão fica sujeita ao RLS. Três fluxos precisam ler `"user"`
antes de existir tenant no contexto e, por isso, não conseguem passar pela policy
`tenant_isolation_policy`. Em vez de uma sessão sem RLS, cada um ganha uma função
SECURITY DEFINER própria, que devolve só as colunas que o fluxo usa:

- `credly_auth_find_login(email, cnpj)`: login (POST /auth/login).
- `credly_reset_find_targets(email)`: pedido de redefinição de senha (POST /auth/password/forgot).
- `credly_auth_profile(user_id)`: perfil do usuário do token (GET /auth/me).

Aceite de convite e redefinição de senha com token já têm policy por token
(`app.current_invitation_token` e `app.current_password_reset_token`).

As funções rodam com os privilégios de quem aplica a migração (o dono do schema), que
precisa ignorar o RLS (superusuário ou BYPASSRLS, como já exige o seed). A migração
recusa rodar sem isso, para o login não passar a falhar em silêncio. `search_path`
fica fixo, o EXECUTE sai do PUBLIC e só `api_user` o recebe.
"""
from alembic import op

revision = "u9f4a7c1d2e8"
down_revision = "u9f3a6b1d7e2"
branch_labels = None
depends_on = None

APP_ROLE = "api_user"

FUNCTIONS = (
    ("credly_auth_find_login", "text, text"),
    ("credly_reset_find_targets", "text"),
    ("credly_auth_profile", "uuid"),
)


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION
                    'O usuário que aplica a migração (%) precisa ser superusuário ou ter BYPASSRLS: '
                    'as funções SECURITY DEFINER de login e redefinição de senha rodam com os '
                    'privilégios dele e precisam ignorar o RLS.', current_user;
            END IF;
        END
        $$;
    """)

    # 1. O papel da aplicação nunca ignora o RLS, nem cria papéis, bancos ou replicação.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_ROLE}') THEN
                CREATE ROLE {APP_ROLE} LOGIN;
            END IF;
            ALTER ROLE {APP_ROLE} WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
        END
        $$;
    """)
    # TRUNCATE não passa pelo RLS e `alembic_version` não é dado da aplicação.
    op.execute(f"REVOKE TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM {APP_ROLE}")
    op.execute(f"REVOKE ALL ON TABLE public.alembic_version FROM {APP_ROLE}")

    # 2. Consultas pré-tenant.
    op.execute("""
        CREATE OR REPLACE FUNCTION public.credly_auth_find_login(p_email text, p_tenant_cnpj text DEFAULT NULL)
        RETURNS TABLE (id uuid, tenant_id uuid, role text, is_active boolean,
                       hashed_password text, token_version integer)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT u.id, u.tenant_id, u.role::text, u.is_active, u.hashed_password,
                   COALESCE(u.token_version, 0)
            FROM public."user" u
            LEFT JOIN public.tenant t ON t.id = u.tenant_id
            WHERE lower(trim(u.email)) = p_email
              AND (u.tenant_id IS NULL OR t.status <> 'suspenso')
              AND (p_tenant_cnpj IS NULL OR t.cnpj = p_tenant_cnpj)
            LIMIT 2
        $$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.credly_reset_find_targets(p_email text)
        RETURNS TABLE (tenant_id uuid, user_id uuid, email text, tenant_name text)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT u.tenant_id, u.id, u.email, t.name
            FROM public."user" u
            JOIN public.tenant t ON t.id = u.tenant_id
            WHERE lower(trim(u.email)) = p_email
              AND u.is_active IS TRUE
              AND t.status <> 'suspenso'
            ORDER BY u.tenant_id
        $$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.credly_auth_profile(p_user_id uuid)
        RETURNS TABLE (id uuid, tenant_id uuid, role text, is_active boolean,
                       name text, email text, tenant_name text)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT u.id, u.tenant_id, u.role::text, u.is_active, u.name, u.email, t.name
            FROM public."user" u
            LEFT JOIN public.tenant t ON t.id = u.tenant_id
            WHERE u.id = p_user_id
        $$;
    """)
    for name, args in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION public.{name}({args}) FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{name}({args}) TO {APP_ROLE}")
    op.execute(
        "COMMENT ON FUNCTION public.credly_auth_find_login(text, text) IS "
        "'Login: usuário por e-mail (e CNPJ opcional), antes de haver tenant no contexto. SECURITY DEFINER.'"
    )
    op.execute(
        "COMMENT ON FUNCTION public.credly_reset_find_targets(text) IS "
        "'Redefinição de senha: contas ativas por e-mail, antes de haver tenant. SECURITY DEFINER.'"
    )
    op.execute(
        "COMMENT ON FUNCTION public.credly_auth_profile(uuid) IS "
        "'GET /auth/me: perfil do usuário do token. SECURITY DEFINER.'"
    )


def downgrade() -> None:
    for name, args in FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{name}({args})")
    op.execute(f"GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO {APP_ROLE}")
