"""Segunda rodada de correções: idempotência de viagens e endurecimento do RLS.

Revision ID: v3c7e1a9d5b2
Revises: b4155b3df1e0

Uma única revisão para a rodada inteira (nenhuma revisão de merge):

1. `trip.idempotency_key`: chave de idempotência de `POST /trips`, como a das despesas
   (`expense.idempotency_key`), mas única por (tenant, colaborador).
2. RLS: o bypass de super admin deixa de ser um GUC que o papel da aplicação consegue ligar
   sozinho, e a tabela `tenant` entra sob RLS (ver abaixo).

RLS: o problema que esta revisão fecha
--------------------------------------
As policies liam `current_setting('app.rls_bypass')` e `current_setting('app.current_tenant')`. Um GUC
`app.*` qualquer papel consegue setar (`SET`, `set_config`), então qualquer SQL executado numa conexão
da aplicação (injeção de SQL, por exemplo) ligava o bypass, ou trocava de tenant, e lia as linhas de
todos os tenants. O bypass explícito era conveniência do código, não barreira.

Mecanismo (opção escolhida: segredo que o `api_user` não lê; ver `docs/security/rls-bypass-round2.md`)
- `credly_private.rls_key`: uma linha com a chave do contexto RLS. O schema `credly_private` e a tabela
  não dão nenhum privilégio ao `api_user` nem ao PUBLIC. A chave é derivada de `JWT_SECRET_KEY` por
  HMAC-SHA256 (`app/db/rls_context.py`) e regravada a cada `alembic upgrade` (`alembic/env.py`); a
  migração grava a primeira cópia.
- `credly_private.mac(escopo, valor)`: hash duplo (`sha256`) com a chave, preso a `pg_backend_pid()`.
  A aplicação calcula a mesma conta (`app/db/rls_context.py::proof`) e a envia por GUC.
- Três funções SECURITY DEFINER (dono do schema, `search_path = pg_catalog, pg_temp`, `EXECUTE` só ao
  `api_user`), que devolvem só o veredito:
  - `credly_rls_bypass()`: o GUC `app.rls_bypass_proof` é a prova de bypass desta conexão? A aplicação
    só o envia nos statements marcados com `credly_rls_bypass` e com `super_admin_context` ligado.
  - `credly_rls_tenant()`: devolve `app.current_tenant` se a conexão está fixada (`app.rls_pin`) nesse
    tenant, ou se o contexto é `open`/`system` (o próprio código escolhe o tenant: convite, redefinição
    de senha, jobs do Celery). Qualquer outro valor devolve NULL e a policy nega.
  - `credly_rls_system()`: a conexão é de um engine síncrono do Celery (`app.rls_pin` de escopo system)?
- Todas as policies por tenant passam a comparar com `(SELECT public.credly_rls_tenant())` e as de
  bypass (`"user"`, `trip_super_admin_read`, `receipt_super_admin_read`) com
  `(SELECT public.credly_rls_bypass())`. O `SELECT` torna a chamada um InitPlan: uma avaliação por
  statement, não uma por linha.
- Sem chave no banco (tabela vazia) as funções devolvem NULL/falso: o RLS falha fechado.

Tabela `tenant`
- ENABLE + FORCE ROW LEVEL SECURITY. SELECT: a linha do tenant do contexto, o bypass de super admin ou
  um contexto `system` (os jobs do Celery listam os tenants). UPDATE: a linha do próprio tenant
  (onboarding e configurações do admin da empresa) ou o bypass. INSERT e DELETE: só o bypass.
- As funções SECURITY DEFINER de login/redefinição/perfil (migração u9f4a7c1d2e8) continuam lendo
  `tenant` com os privilégios do dono (superusuário ou BYPASSRLS, o que aquela migração já exige).

Atualização de um ambiente existente (em `b4155b3df1e0`, com dados): as policies são trocadas por
`ALTER POLICY` (as linhas não mudam) e a chave é gravada na mesma transação. Depois da migração, todo
processo que acessa o banco precisa ter o mesmo `JWT_SECRET_KEY` do `migrate`; ao rotacionar o
segredo, rode o `migrate` de novo antes de subir a API, o worker e o beat.

`downgrade`: desfaz o bloco RLS e deixa o banco como estava em `b4155b3df1e0` (policies originais,
`tenant` sem RLS, sem funções nem schema novos).
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "v3c7e1a9d5b2"
down_revision = "b4155b3df1e0"
branch_labels = None
depends_on = None

APP_ROLE = "api_user"

# Expressões das policies. `_NEW_*` usam as funções que conferem a prova; `_OLD_*` são as de
# `b4155b3df1e0` (o `downgrade` restaura exatamente estas).
_NEW_TENANT = "tenant_id::text = (SELECT public.credly_rls_tenant())"
_OLD_TENANT = "tenant_id::text = current_setting('app.current_tenant', true)"
_NEW_BYPASS = "(SELECT public.credly_rls_bypass())"
_OLD_BYPASS = "current_setting('app.rls_bypass', true) = 'on'"

# (tabela, policy) das políticas de isolamento por tenant que só comparam `tenant_id`.
_TENANT_POLICIES = (
    ("category_spend_forecast", "category_spend_forecast_tenant_isolation"),
    ("expense", "expense_tenant_isolation"),
    ("expense_category", "expense_category_tenant_isolation"),
    ("expense_ocr_correction", "expense_ocr_correction_tenant"),
    ("payment_batch", "payment_batch_tenant_isolation"),
    ("payment_batch_trip", "payment_batch_trip_tenant_isolation"),
    ("receipt", "receipt_tenant_isolation"),
    ("reimbursement_policy", "reimbursement_policy_tenant_isolation"),
    ("trip", "trip_tenant_isolation"),
)


def _policy_rule_check(tenant_expression: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM reimbursement_policy p "
        f"WHERE p.id = policy_rule.policy_id AND p.{tenant_expression})"
    )


def _rewritten_policies(tenant: str, bypass: str) -> list[tuple[str, str, str, str]]:
    """(tabela, policy, USING, WITH CHECK) de todas as policies existentes, com as expressões dadas."""
    token = "current_setting('app.current_{}_token', true)"
    policies = [(t, p, tenant, tenant) for t, p in _TENANT_POLICIES]
    policies += [
        ("policy_rule", "policy_rule_tenant_isolation", _policy_rule_check(tenant), _policy_rule_check(tenant)),
        (
            "invitation", "invitation_tenant_or_token_isolation",
            f"{tenant} OR token_hash = {token.format('invitation')}", tenant,
        ),
        (
            "password_reset_token", "password_reset_token_tenant_or_token_isolation",
            f"{tenant} OR token_hash = {token.format('password_reset')}", tenant,
        ),
        ("user", "tenant_isolation_policy", f"{bypass} OR {tenant}", f"{bypass} OR {tenant}"),
        ("trip", "trip_super_admin_read", bypass, None),
        ("receipt", "receipt_super_admin_read", bypass, None),
    ]
    return policies


def _alter_policy(table: str, policy: str, using: str, with_check: str | None) -> None:
    check = f" WITH CHECK ({with_check})" if with_check is not None else ""
    op.execute(f'ALTER POLICY {policy} ON "{table}" USING ({using}){check}')


def _rls_upgrade() -> None:
    from app.db.rls_context import provision_rls_key

    # As funções de login/redefinição/perfil e o `rotate_pii_keys` leem `tenant` e `"user"` com os
    # privilégios do dono; com FORCE RLS em `tenant` isso só funciona se o dono ignora o RLS.
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION
                    'O usuário que aplica a migração (%) precisa ser superusuário ou ter BYPASSRLS: '
                    'as funções SECURITY DEFINER leem tenant e "user" com os privilégios dele.', current_user;
            END IF;
        END
        $$;
    """)

    # 1. A chave do contexto RLS, onde o papel da aplicação não alcança.
    op.execute("CREATE SCHEMA IF NOT EXISTS credly_private")
    op.execute("REVOKE ALL ON SCHEMA credly_private FROM PUBLIC")
    op.execute(f"REVOKE ALL ON SCHEMA credly_private FROM {APP_ROLE}")
    op.execute("""
        CREATE TABLE credly_private.rls_key (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            key text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("REVOKE ALL ON TABLE credly_private.rls_key FROM PUBLIC")
    op.execute(f"REVOKE ALL ON TABLE credly_private.rls_key FROM {APP_ROLE}")

    # 2. Prova: hash duplo com a chave, preso ao backend. Comparação por digest (não vaza prefixo).
    #    PL/pgSQL (plano em cache na sessão) em vez de SQL puro: cada statement avalia as funções
    #    das policies uma vez, e a versão SQL custava o dobro.
    op.execute("""
        CREATE FUNCTION credly_private.mac(p_scope text, p_value text) RETURNS text
        LANGUAGE plpgsql STABLE
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            k text;
        BEGIN
            SELECT r.key INTO k FROM credly_private.rls_key r WHERE r.singleton;
            IF k IS NULL THEN
                RETURN NULL;
            END IF;
            RETURN encode(sha256(convert_to(
                'o:' || k || ':' ||
                encode(sha256(convert_to(
                    'i:' || k || ':' || p_scope || ':' || pg_backend_pid()::text || ':' || coalesce(p_value, ''),
                    'UTF8')), 'hex'),
                'UTF8')), 'hex');
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION credly_private.same(p_given text, p_expected text) RETURNS boolean
        LANGUAGE sql IMMUTABLE
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT coalesce(
                sha256(convert_to(p_given, 'UTF8')) = sha256(convert_to(p_expected, 'UTF8')), false)
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION credly_private.mac(text, text) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION credly_private.same(text, text) FROM PUBLIC")

    # 3. As três funções que as policies chamam.
    op.execute("""
        CREATE FUNCTION public.credly_rls_bypass() RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            given text := current_setting('app.rls_bypass_proof', true);
        BEGIN
            IF given IS NULL OR given = '' THEN
                RETURN false;
            END IF;
            RETURN credly_private.same(given, credly_private.mac('bypass', ''));
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.credly_rls_tenant() RETURNS text
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            tenant text := nullif(current_setting('app.current_tenant', true), '');
            pin text := current_setting('app.rls_pin', true);
        BEGIN
            IF tenant IS NULL OR pin IS NULL OR pin = '' THEN
                RETURN NULL;
            END IF;
            IF credly_private.same(pin, credly_private.mac('tenant', tenant))
               OR credly_private.same(pin, credly_private.mac('open', ''))
               OR credly_private.same(pin, credly_private.mac('system', '')) THEN
                RETURN tenant;
            END IF;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.credly_rls_system() RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            pin text := current_setting('app.rls_pin', true);
        BEGIN
            IF pin IS NULL OR pin = '' THEN
                RETURN false;
            END IF;
            RETURN credly_private.same(pin, credly_private.mac('system', ''));
        END
        $$
    """)
    for name in ("credly_rls_bypass", "credly_rls_tenant", "credly_rls_system"):
        op.execute(f"REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION public.{name}() TO {APP_ROLE}")
    op.execute(
        "COMMENT ON FUNCTION public.credly_rls_bypass() IS "
        "'RLS: o bypass de super admin desta conexão tem prova válida? SECURITY DEFINER.'"
    )
    op.execute(
        "COMMENT ON FUNCTION public.credly_rls_tenant() IS "
        "'RLS: tenant do contexto, se app.current_tenant está fixado por prova (ou o contexto escolhe o tenant). SECURITY DEFINER.'"
    )
    op.execute(
        "COMMENT ON FUNCTION public.credly_rls_system() IS "
        "'RLS: a conexão é de um job do Celery (escopo system)? SECURITY DEFINER.'"
    )

    # 4. Primeira cópia da chave, na mesma transação. Nas próximas execuções do `alembic upgrade`
    #    o env.py a regrava (rotação de JWT_SECRET_KEY).
    provision_rls_key(op.get_bind())

    # 5. Policies existentes passam a conferir a prova.
    for table, policy, using, check in _rewritten_policies(_NEW_TENANT, _NEW_BYPASS):
        _alter_policy(table, policy, using, check)

    # 6. `tenant` sob RLS.
    op.execute("ALTER TABLE tenant ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenant FORCE ROW LEVEL SECURITY")
    own = "id::text = (SELECT public.credly_rls_tenant())"
    bypass = "(SELECT public.credly_rls_bypass())"
    system = "(SELECT public.credly_rls_system())"
    op.execute(f"CREATE POLICY tenant_select_policy ON tenant FOR SELECT USING ({own} OR {bypass} OR {system})")
    op.execute(f"CREATE POLICY tenant_update_policy ON tenant FOR UPDATE USING ({own} OR {bypass}) WITH CHECK ({own} OR {bypass})")
    op.execute(f"CREATE POLICY tenant_insert_policy ON tenant FOR INSERT WITH CHECK ({bypass})")
    op.execute(f"CREATE POLICY tenant_delete_policy ON tenant FOR DELETE USING ({bypass})")

    # 7. Rede de segurança: nenhuma policy pode ter ficado lendo os GUCs crus.
    op.execute("""
        DO $$
        DECLARE leftover text;
        BEGIN
            SELECT string_agg(tablename || '.' || policyname, ', ') INTO leftover
            FROM pg_policies
            WHERE schemaname = 'public'
              AND (coalesce(qual, '') || coalesce(with_check, '')) ~ 'app\\.(rls_bypass|current_tenant)''';
            IF leftover IS NOT NULL THEN
                RAISE EXCEPTION 'Policies ainda leem GUCs forjáveis: %', leftover;
            END IF;
        END
        $$;
    """)


def _rls_downgrade() -> None:
    # 1. `tenant` volta a ficar sem RLS.
    for policy in ("tenant_delete_policy", "tenant_insert_policy", "tenant_update_policy", "tenant_select_policy"):
        op.execute(f"DROP POLICY IF EXISTS {policy} ON tenant")
    op.execute("ALTER TABLE tenant NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenant DISABLE ROW LEVEL SECURITY")

    # 2. Policies de volta ao que eram em b4155b3df1e0 (antes de largar as funções que elas chamam).
    for table, policy, using, check in _rewritten_policies(_OLD_TENANT, _OLD_BYPASS):
        _alter_policy(table, policy, using, check)

    # 3. Funções, chave e schema.
    for name in ("credly_rls_system", "credly_rls_tenant", "credly_rls_bypass"):
        op.execute(f"DROP FUNCTION IF EXISTS public.{name}()")
    op.execute("DROP FUNCTION IF EXISTS credly_private.same(text, text)")
    op.execute("DROP FUNCTION IF EXISTS credly_private.mac(text, text)")
    op.execute("DROP TABLE IF EXISTS credly_private.rls_key")
    op.execute("DROP SCHEMA IF EXISTS credly_private")


def upgrade() -> None:
    # --- idempotência de POST /trips ---
    op.add_column(
        "trip",
        sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_trip_tenant_user_idempotency", "trip", ["tenant_id", "user_id", "idempotency_key"]
    )

    # --- RLS ---
    _rls_upgrade()


def downgrade() -> None:
    # --- RLS ---
    _rls_downgrade()

    # --- idempotência de POST /trips ---
    op.drop_constraint("uq_trip_tenant_user_idempotency", "trip", type_="unique")
    op.drop_column("trip", "idempotency_key")
