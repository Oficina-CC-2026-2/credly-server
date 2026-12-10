# RLS: bypass e tenant que o papel da aplicação não consegue forjar (rodada 2, item 7)

Migração `alembic/versions/v3c7e1a9d5b2_round2_trip_idempotency_and_rls_hardening.py` (bloco `# --- RLS ---`),
código em `app/db/rls_context.py`, `app/db/session.py` e `alembic/env.py`.

## O problema

As policies de RLS liam `current_setting('app.rls_bypass')` (bypass de super admin) e
`current_setting('app.current_tenant')` (tenant da requisição). Qualquer papel do PostgreSQL consegue
setar um GUC `app.*` (`SET`, `SET LOCAL`, `set_config`). Logo, o `api_user`, rodando SQL arbitrário numa
conexão da aplicação (uma injeção de SQL em qualquer rota), executava `SET app.rls_bypass = 'on'` ou
`SET app.current_tenant = '<outro tenant>'` e lia e gravava as linhas de todos os tenants. O bypass
"explícito" do código era conveniência, não barreira. A tabela `tenant` também não tinha RLS: qualquer
sessão listava todos os tenants (nome, CNPJ, plano, status).

Reprodução (antes da migração, como `api_user`): `SET app.rls_bypass = 'on'; SELECT count(*) FROM "user"`
devolvia os usuários de todos os tenants; `SET app.current_tenant = '<uuid de B>'` devolvia as despesas de B.

## O que foi feito (mecanismo)

Um segredo que o `api_user` não consegue ler, conferido pelo próprio banco.

1. **A chave.** `credly_private.rls_key` guarda uma chave (64 hex). O schema `credly_private` e a tabela
   não dão privilégio nenhum ao `api_user` nem ao PUBLIC (`permission denied for schema credly_private`).
   A chave é `HMAC-SHA256(JWT_SECRET_KEY, "credly/rls-context/v1")`: derivação de mão única, então o banco
   nunca guarda o segredo do JWT, e não existe variável nova. A migração grava a primeira cópia e
   `alembic/env.py` a regrava a cada `alembic upgrade` (como já faz com a senha do `api_user`), de modo
   que rotacionar `JWT_SECRET_KEY` e rodar o `migrate` propaga a chave nova.
2. **A prova.** `credly_private.mac(escopo, valor)` calcula
   `sha256('o:' || chave || ':' || sha256('i:' || chave || ':' || escopo || ':' || pg_backend_pid() || ':' || valor))`.
   A aplicação calcula a mesma conta em Python (`app/db/rls_context.py::proof`) e a envia por GUC.
   A prova é presa ao `pg_backend_pid()` da conexão: uma prova vista num log, em `pg_stat_activity` ou
   num erro não vale em outra conexão.
3. **As funções que as policies chamam** (SECURITY DEFINER, dono do schema, `search_path = pg_catalog, pg_temp`,
   `EXECUTE` revogado do PUBLIC e concedido só ao `api_user`; devolvem o veredito, nunca a chave):
   - `credly_rls_bypass()`: o GUC `app.rls_bypass_proof` é uma prova válida de escopo `bypass`?
   - `credly_rls_tenant()`: devolve `app.current_tenant` se `app.rls_pin` prova que a conexão está fixada
     nesse tenant (escopo `tenant`), ou se a prova é de escopo `open` ou `system`; senão devolve NULL e a
     policy nega.
   - `credly_rls_system()`: a prova é de escopo `system` (jobs do Celery)?
4. **As policies** deixam de ler os GUCs crus. As por tenant comparam `tenant_id::text` com
   `(SELECT public.credly_rls_tenant())` e as de bypass (`"user"`, `trip_super_admin_read`,
   `receipt_super_admin_read`) usam `(SELECT public.credly_rls_bypass())`. O `SELECT` faz da chamada um
   InitPlan (uma avaliação por statement, não por linha): medido, `count(*) FROM trip` levou 0,20 ms contra
   0,38 ms das policies antigas (as funções em `plpgsql`; em `LANGUAGE sql` ficou em 0,80 ms). Sem chave
   no banco o RLS falha fechado (nada é visível).
5. **O que a aplicação envia** (`app/db/session.py`):
   - A cada **checkout** do pool: `app.rls_pin` com a prova do contexto da conexão e `app.current_tenant`.
     Escopo `tenant` quando o contexto da requisição tem tenant (a conexão fica presa àquele tenant: um
     `SET app.current_tenant` posterior para outro tenant faz `credly_rls_tenant()` devolver NULL e a
     conexão não lê nada); escopo `open` sem tenant no contexto (login, convite, redefinição de senha,
     super admin: o próprio código escolhe o tenant depois); escopo `system` no engine síncrono do Celery
     (`create_rls_sync_engine`), que lista os tenants e troca de tenant por empresa.
   - **Só durante o statement** marcado com `credly_rls_bypass`, e só com `super_admin_context` ligado:
     `app.rls_bypass_proof` (via `set_config(..., true)`), apagado logo depois do statement. Sem super
     admin autenticado o hook levanta `PermissionError`. Regra adicional: com `super_admin_context` ligado,
     os statements que o ORM emite apenas sobre a tabela `tenant` (INSERT/UPDATE/DELETE/SELECT do flush e do
     `refresh` em `sprint3.py`, que não carregam `execution_options`) também recebem a prova de bypass.
   - A cada **checkin**: zera `app.current_tenant`, `app.rls_pin` e `app.rls_bypass_proof`, `RESET ROLE`, e
     fecha a transação do próprio hook (sem isso o `pre_ping` do psycopg2 quebrava na segunda utilização
     de uma conexão do pool sync; defeito que já existia).
6. **Conferência na conexão.** `receive_connect` testa a chave do processo contra a do banco; se divergem
   (JWT_SECRET_KEY diferente do usado no `migrate`), registra erro com a instrução de correção e, em
   `production`, recusa a conexão.

## A tabela `tenant`

`ENABLE` + `FORCE ROW LEVEL SECURITY`:

| Operação | Quem consegue |
|---|---|
| SELECT | a linha do próprio tenant (contexto `tenant`), o bypass de super admin, o contexto `system` (Celery) e o contexto `open` só pelo tenant que o código fixou |
| UPDATE | a linha do próprio tenant (onboarding e configurações do admin da empresa) ou o bypass (com `WITH CHECK`: não dá para trocar o `id`) |
| INSERT | só o bypass de super admin (`POST /tenants`) |
| DELETE | só o bypass |

As funções SECURITY DEFINER de login, perfil e redefinição de senha (migração `u9f4a7c1d2e8`) continuam
lendo `tenant` com os privilégios do dono.

## Alternativas avaliadas e descartadas

- **(ii) Segundo papel de login e dois engines** (um `api_user` para tenant, outro para super admin).
  Descartada: uma transação do ORM atravessa vários binds (o `Session` de `sprint3.py` mistura leitura de
  tenant com bypass e escrita sob o tenant novo), exigiria refatorar todas as rotas e jobs, e as duas
  credenciais continuariam no mesmo processo (quem executa código na API lê as duas). Não fecha a troca de
  `app.current_tenant`.
- **Endurecer só o bypass e deixar `app.current_tenant` forjável.** Descartada: viola o requisito de que
  nenhuma combinação de GUC leia outro tenant (a injeção só trocaria `rls_bypass` por `current_tenant`).
- **Nonce assinado por transação (`txid_current()`).** Descartada: uma ida a mais ao banco por transação, e
  o banco precisaria da chave em claro do mesmo jeito.
- **GUC com nome secreto** (por exemplo `app.rls_bypass_<segredo>`). Descartada: o nome aparece no texto do
  statement (log, `pg_stat_activity`) e não fica preso ao tenant nem ao backend.
- **Guardar só o hash do segredo no banco.** Descartada: para a prova do tenant (e para ligar a prova ao pid) o
  banco precisa da chave em claro de qualquer forma.

## Limites conhecidos (honestos)

- **Quem executa código dentro do processo da API ou do worker** tem `JWT_SECRET_KEY` (ou a chave derivada) e
  calcula qualquer prova. O mecanismo protege contra SQL injetado na sessão do `api_user`, não contra RCE.
- **Escopo `open`**: login, aceite de convite, redefinição de senha (rotas anônimas) e super admin rodam sem
  tenant no contexto e escolhem o tenant pelo código. Uma injeção de SQL numa dessas rotas ainda consegue
  `SET app.current_tenant = '<uuid>'` e ler aquele tenant. Para isso precisa conhecer o UUID da vítima (a
  tabela `tenant` está sob RLS, então não dá para listá-los). O escopo `system` (Celery) tem a mesma
  propriedade por desenho (o job percorre as empresas). `tests/test_rls_hardening_real.py::test_known_limit_*`
  documenta o resíduo e falha se ele for fechado, para a doc ser atualizada.
- **Três funções de consulta estreita** (`credly_auth_find_login`, `credly_auth_profile`,
  `credly_reset_find_targets`, de `u9f4a7c1d2e8`) continuam sendo canais de leitura entre tenants por e-mail
  (a primeira devolve `hashed_password` por e-mail). Não foram alteradas.
- O admin de um tenant consegue alterar as colunas da própria linha de `tenant` (a policy é por linha, sem
  restrição de coluna); as rotas só expõem o nome.
- A chave fica em claro no banco: aparece em `pg_dump` e backups do banco, e no log do servidor se o log de
  statements estiver ligado (as provas, não a chave, passam por statements; a chave só no `provision_rls_key`,
  que roda com a credencial do dono). Quem tem o dump do banco pode forjar provas.
- Provas presas ao `pg_backend_pid()`: reutilização de pid mais um log vazado seria um ataque teórico.
- **PgBouncer em modo transaction** não é suportado (as GUCs de sessão e o pid ficariam inconsistentes).
- Em development com a credencial do dono e `SET ROLE api_user` (sem `CREDLY_APP_DATABASE_URL`) o `RESET ROLE`
  escapa do RLS; em production isso é recusado pelo `receive_connect`.

## Operação e implantação

- **Nenhuma variável nova.** `JWT_SECRET_KEY` precisa ser **idêntica** no serviço `migrate`, na API, no worker
  e no beat (o compose de homologação já passa a mesma variável aos quatro).
- **Ordem**: `migrate` (`alembic upgrade head`) antes de subir API, worker e beat. Em ambiente já em
  `b4155b3df1e0` a migração troca as policies com `ALTER POLICY` (nenhuma linha muda) e grava a chave.
- **Rotação do JWT_SECRET_KEY**: trocar o valor, rodar o `migrate` (regrava a chave), reiniciar API, worker e
  beat. Se um processo subir com a chave antiga, `receive_connect` registra
  `A chave do contexto RLS deste processo ... não confere` (erro) e, em `production`, recusa a conexão; sem
  isso o RLS esconderia todas as linhas, o que seria visível como listas vazias e 401.
- **Ambiente que já aplicou uma versão intermediária de `v3c7e1a9d5b2`** (só com a coluna
  `trip.idempotency_key`): `alembic downgrade b4155b3df1e0 && alembic upgrade head`, ou recriar o banco.
- O dono do schema (a credencial de `CREDLY_DATABASE_URL`) precisa ser superusuário ou ter `BYPASSRLS`:
  as funções SECURITY DEFINER leem `tenant` e `"user"` com os privilégios dele, e a migração aborta com
  mensagem clara se não for.
- Seed, `seed_demo` e `rotate_pii_keys` rodam com a credencial do dono e não mudam.

## Como verificar

`tests/test_rls_hardening_real.py` (PostgreSQL real, `S503_REAL_DATABASES=1`):

- gera uma linha por tabela e por tenant a partir do catálogo (`pg_policies`, nada escrito à mão) e roda o
  ataque de GUC (`SET`, `set_config` de sessão e local, `SET LOCAL`, `SET ROLE`, prova em branco, prova de
  outro backend, `app.rls_pin` adivinhado, tudo junto) pelo `api_user`: nenhuma linha de outro tenant, nenhum
  UPDATE/DELETE e nenhum INSERT cruzado;
- **controle negativo**: num banco descartável em `b4155b3df1e0`, com uma linha por tabela e por tenant, o
  mesmo ataque lê `receipt`, `tenant`, `trip` e `user` (bypass) e todas as tabelas (troca de tenant); depois de
  `alembic upgrade head` (com os dados) o ataque não lê nada; `downgrade` volta a vazar; `upgrade` fecha de novo;
  seed e `rotate_pii_keys` seguem funcionando;
- `tenant` por escopo, o caminho de super admin explícito, o engine do Celery, a chave fora de sincronia e a
  rotação da chave.

`tests/test_rls_context.py` cobre a derivação da chave, a prova e o que cada hook envia, sem banco.

Para reproduzir o vazamento antigo à mão: aplique a migração até `b4155b3df1e0`, conecte como `api_user` e
rode `SET app.rls_bypass = 'on'; SELECT count(*) FROM "user";`.
