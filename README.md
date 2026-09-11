# Credly Server

API do Credly em FastAPI, executada pelo Uvicorn, gerenciada pelo uv e
organizada pela direção das dependências da Clean Architecture.

## Estrutura

```text
app/
├── domain/            # entidades e regras de negócio sem frameworks
├── application/       # casos de uso, contratos e seus resultados
│   ├── auth.py        # Login
│   ├── session.py     # RefreshSession, Logout, GetMe
│   └── tokens.py      # contratos e exceções de token
├── infrastructure/    # SQLAlchemy, Redis, Argon2, JWT e configuração
│   ├── models.py      # Tenant, User (UserRole ENUM)
│   ├── auth.py        # repositório de usuários e verificação de senha
│   ├── session.py     # RedisTokenDenylist, SqlAlchemyUserByIdRepository
│   ├── tokens.py      # TokenService (HS256)
│   ├── rate_limit.py  # LoginRateLimiter (Lua atômico)
│   └── settings.py    # Settings via pydantic-settings
├── presentation/http/ # rotas e schemas do FastAPI
│   ├── auth.py        # /auth/login, /auth/refresh, /auth/logout, /auth/me
│   └── dependencies.py# get_current_user (FastAPI Depends)
├── db/
│   └── seed.py        # dados mockados para desenvolvimento
└── main.py             # composition root da aplicação
```

As camadas internas não importam FastAPI, SQLAlchemy, Redis ou bibliotecas de
criptografia. `domain/auth.py` define a entidade de autenticação;
`application/auth.py` implementa o caso de uso de login e declara os contratos
que seus adaptadores devem cumprir. `infrastructure` implementa esses contratos.
`presentation/http/auth.py` traduz requisições e resultados para HTTP.
`app/main.py` conecta as implementações concretas, gerencia os recursos e expõe
`app`, o ponto de entrada consumido pelo Uvicorn.

## Pré-requisito

Instale o [uv](https://docs.astral.sh/uv/getting-started/installation/). O uv
seleciona o Python 3.12 de `.python-version`, cria o ambiente virtual e sincroniza
as dependências de `pyproject.toml` com as versões de `uv.lock`.
Docker com Compose é necessário para iniciar os serviços pelo arquivo fornecido.

## Execução local

Sincronize o ambiente, incluindo as dependências de desenvolvimento:

```bash
uv sync --locked
```

Copie `.env.example` para `.env` e preencha `CREDLY_JWT_SECRET` com um segredo
aleatório de pelo menos 32 bytes:

```bash
cp .env.example .env
python -c 'import secrets; print(secrets.token_urlsafe(48))'
# cole o resultado em CREDLY_JWT_SECRET no .env
```

Inicie Postgres e Redis, aplique a migration e popule com dados de teste:

```bash
docker compose up -d db redis
uv run alembic upgrade head
uv run python -m app.db.seed    # cria tenants e usuários mockados
uv run uvicorn app.main:app --reload
```

A API estará em `http://localhost:8000` e a documentação interativa em
`http://localhost:8000/docs`.

## Docker Compose

```bash
docker compose up --build
```

O Postgres usa `credly` como usuário, senha e nome do banco por padrão. Esses
valores podem ser sobrescritos por `POSTGRES_USER`, `POSTGRES_PASSWORD` e
`POSTGRES_DB`. O segredo JWT deve ser definido explicitamente.

## Testes

```bash
uv run pytest
```

Todos os testes usam SQLite em memória e FakeRedis; não exigem serviços externos.

---

## Issues Implementadas — Sprint 1

### S1-01 · Tabelas de Banco: Tenant e User

**Entregáveis:** modelos SQLAlchemy, migration Alembic reversível, script de seed.

#### Modelo `Tenant` (`app/infrastructure/models.py`)

| Coluna | Tipo | Observações |
|---|---|---|
| `id` | UUID PK | gerado automaticamente |
| `name` | varchar(255) | obrigatório |
| `cnpj` | varchar(14) | único globalmente |
| `plan` | varchar(50) | default `'free'` |
| `created_at` | timestamptz | `now()` pelo banco |

#### Modelo `User` (`app/infrastructure/models.py`)

| Coluna | Tipo | Observações |
|---|---|---|
| `id` | UUID PK | |
| `tenant_id` | UUID FK → tenants | NULL para super_admin |
| `name` | varchar(255) | |
| `email` | varchar(320) | único por tenant (`tenant_id, lower(trim(email))`) |
| `password_hash` | varchar(512) | apenas hash Argon2id, nunca senha pura |
| `role` | ENUM `user_role` | `super_admin`, `admin`, `financeiro`, `colaborador` |
| `cpf` | varchar(11) | nullable |
| `phone` | varchar(20) | nullable |
| `department` | varchar(100) | nullable |
| `manager_id` | UUID FK → users | self-referência para aprovação |
| `pix_key` | varchar(255) | nullable |
| `pix_key_type` | varchar(20) | `cpf`, `telefone`, `aleatoria`, `email` |
| `is_active` | boolean | default `true` |
| `created_at` | timestamptz | `now()` pelo banco |

**Constraints:**
- `UNIQUE (tenant_id, lower(trim(email)))` — mesmo e-mail em tenants distintos é permitido.
- `CHECK (role = 'super_admin' AND tenant_id IS NULL) OR (role != 'super_admin' AND tenant_id IS NOT NULL)` — super admin sem tenant; demais roles exigem tenant.

#### Migrations

```bash
uv run alembic upgrade head   # aplica do zero
uv run alembic downgrade -1   # desfaz a última migration
```

A migration em `migrations/versions/c992159ff359_initial.py` cria o ENUM
`user_role`, ambas as tabelas, os índices e as constraints em uma única revisão
reversível.

#### Seed (dados mockados)

```bash
uv run python -m app.db.seed
```

Cria os seguintes usuários (senha padrão: `123456`):

| Nome | E-mail | Role | Tenant |
|---|---|---|---|
| Super Admin | `admin@credly.com` | `super_admin` | — |
| Admin A | `admin@empresaa.com` | `admin` | Empresa A |
| Financeiro A | `financeiro@empresaa.com` | `financeiro` | Empresa A |
| Colaborador A | `colaborador@empresaa.com` | `colaborador` | Empresa A |
| Admin B | `admin@empresab.com` | `admin` | Empresa B |
| Financeiro B | `financeiro@empresab.com` | `financeiro` | Empresa B |
| Colaborador B | `colaborador@empresab.com` | `colaborador` | Empresa B |

---

### S1-03 · Serviço de Token JWT

**Entregáveis:** `create_access_token`, `create_refresh_token`, `decode_token`,
`get_current_user`, testes unitários.

Implementado em `app/infrastructure/tokens.py` (adaptador HS256) e exposto
publicamente por `app/core/security.py`.

#### Payload do access token

```json
{
  "sub":       "uuid-do-usuario",
  "tenant_id": "uuid-do-tenant",
  "role":      "colaborador",
  "type":      "access",
  "iat":       1757280000,
  "exp":       1757281800,
  "iss":       "costly",
  "aud":       "costly-api",
  "jti":       "uuid-único-por-token"
}
```

| Regra | Detalhe |
|---|---|
| Algoritmo | HS256 — chave vem de `JWT_SECRET_KEY` (mínimo 32 bytes) |
| Access token | expira em **30 minutos** |
| Refresh token | expira em **7 dias** |
| `type` | distingue access de refresh — refresh não é aceito como access |
| `tenant_id` | `null` quando `role == "super_admin"` |
| Regra de ouro | `tenant_id` vem **sempre** do token validado pelo backend — nunca do body, query string ou header customizado |

#### Exceções de `decode_token`

| Exceção | Quando |
|---|---|
| `TokenExpiredError` | token vencido |
| `TokenSignatureError` | assinatura inválida ou adulterada |
| `TokenMissingClaimError` | claim obrigatório ausente |
| `TokenTypeError` | `type` inesperado (ex.: refresh usado como access) |
| `TokenClaimsError` | role inválida, UUID malformado, etc. |
| `TokenMalformedError` | token não é um JWT válido |

#### Dependency FastAPI

```python
from app.presentation.http.dependencies import get_current_user
from app.domain.auth import AuthenticatedUser

@router.get("/rota-protegida")
async def rota(user: Annotated[AuthenticatedUser, Depends(get_current_user)]):
    # user.id, user.tenant_id, user.role disponíveis aqui
    ...
```

Sem token ou token inválido → **401**. Token válido mas role insuficiente → **403**
(tratado pelo RBAC da S1-05).

---

### S1-04 · Refresh, Logout e Perfil (`/auth/me`)

**Entregáveis:** 3 endpoints, denylist Redis, testes de integração.

#### Endpoints

##### `POST /auth/refresh`

Troca um refresh token válido e não-revogado por um novo access token.

```bash
curl -X POST http://localhost:8000/auth/refresh \
  -H "Content-Type: application/json" \
  -d '{"refresh_token": "eyJ..."}'
```

Resposta `200 OK`:
```json
{
  "access_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 1800
}
```

| Caso | HTTP |
|---|---|
| Refresh válido | 200 + novo access token |
| Refresh expirado | 401 |
| Refresh revogado (pós-logout) | 401 |

##### `POST /auth/logout`

Revoga o refresh token na denylist do Redis. O TTL da chave é igual ao tempo
restante do token — sem limpeza manual. Sempre retorna 204, mesmo se o token
já estava revogado (idempotente).

```bash
curl -X POST http://localhost:8000/auth/logout \
  -H "Content-Type: application/json" \
  -d '{"refresh_token": "eyJ..."}'
```

Resposta: `204 No Content`

##### `GET /auth/me`

Retorna os dados do usuário autenticado. O `tenant_id` é extraído do token — nunca
do request. Inclui o nome do tenant para que o frontend monte o menu.

```bash
curl http://localhost:8000/auth/me \
  -H "Authorization: Bearer eyJ..."
```

Resposta `200 OK`:
```json
{
  "id":          "uuid-do-usuario",
  "name":        "Colaborador A",
  "email":       "colaborador@empresaa.com",
  "role":        "colaborador",
  "tenant_id":   "uuid-do-tenant",
  "tenant_name": "Empresa A"
}
```

| Caso | HTTP |
|---|---|
| Sem header `Authorization` | 401 |
| Token inválido ou expirado | 401 |
| Refresh token enviado no lugar do access | 401 |
| Token válido | 200 + dados do usuário |

#### Testando pelo Swagger (`http://localhost:8000/docs`)

1. **Login:** `POST /auth/login` → copie o `access_token` e o `refresh_token`
2. **Authorize:** clique no botão 🔒 **Authorize** (canto superior direito) → cole o `access_token` → **Authorize**
3. **Perfil:** `GET /auth/me` → Execute → veja seus dados
4. **Refresh:** `POST /auth/refresh` → body com o `refresh_token` → novo access token
5. **Logout:** `POST /auth/logout` → body com o `refresh_token` → 204
6. **Verificar revogação:** tente o mesmo `refresh_token` em `POST /auth/refresh` → deve retornar 401

#### JWT decodificado (exemplo)

Cole qualquer token em [jwt.io](https://jwt.io) para inspecionar o payload:

```json
{
  "sub":       "738c0bc8-51f7-4df0-adf2-30ca5f49ff66",
  "tenant_id": "a1b2c3d4-...",
  "role":      "colaborador",
  "type":      "access",
  "iat":       1757280000,
  "exp":       1757281800,
  "iss":       "costly",
  "aud":       "costly-api",
  "jti":       "uuid-único"
}
```

---

## Configuração e banco

Copie `.env.example` para `.env` e configure:

```env
CREDLY_DATABASE_URL=postgresql+asyncpg://credly:credly@localhost:5432/credly
CREDLY_REDIS_URL=redis://localhost:6379/0
CREDLY_JWT_SECRET=<gere com: python -c 'import secrets; print(secrets.token_urlsafe(48))'>
```

Nunca versione o `.env`.

## Falhas e bloqueio de login

Senha incorreta, e-mail inexistente e usuário inativo retornam o mesmo 401:
`{"detail": "Credenciais inválidas"}`. Um hash dummy de Argon2id é verificado
quando o usuário não existe para equalizar o tempo de resposta.

Cada IP pode acumular 5 falhas consecutivas numa janela de 15 minutos. Na quinta
falha o IP é bloqueado por 15 minutos e requisições retornam 429 com `Retry-After`.
Login válido antes do bloqueio zera o contador. Scripts Lua tornam as transições
atômicas entre réplicas.

## Referências

- [uv](https://docs.astral.sh/uv/)
- [Argon2-cffi](https://argon2-cffi.readthedocs.io/en/stable/api.html)
- [PyJWT](https://pyjwt.readthedocs.io/en/stable/api.html)
- [Redis INCR atômico](https://redis.io/docs/latest/commands/incr/)
- [FastAPI Security](https://fastapi.tiangolo.com/tutorial/security/)


## Estrutura

```text
app/
├── domain/            # entidades e regras de negócio sem frameworks
├── application/       # casos de uso, contratos e seus resultados
├── infrastructure/    # SQLAlchemy, Redis, Argon2, JWT e configuração
├── presentation/http/ # rotas e schemas do FastAPI
└── main.py             # composition root da aplicação
```

As camadas internas não importam FastAPI, SQLAlchemy, Redis ou bibliotecas de
criptografia. `domain/auth.py` define a entidade de autenticação;
`application/auth.py` implementa o caso de uso de login e declara os contratos
que seus adaptadores devem cumprir. `infrastructure` implementa esses contratos.
`presentation/http/auth.py` traduz requisições e resultados para HTTP.
`app/main.py` conecta as implementações concretas, gerencia os recursos e expõe
`app`, o ponto de entrada consumido pelo Uvicorn.

`app/core/security.py` e `app/modules/auth/` mantêm somente os imports públicos
da issue original, por compatibilidade. A implementação segue as camadas acima.
As rotas técnicas não ganham casos de uso artificiais.

## Pré-requisito

Instale o [uv](https://docs.astral.sh/uv/getting-started/installation/). O uv
seleciona o Python 3.12 de `.python-version`, cria o ambiente virtual e sincroniza
as dependências de `pyproject.toml` com as versões de `uv.lock`.
Docker com Compose é necessário para iniciar os serviços pelo arquivo fornecido.

## Execução local

Sincronize o ambiente, incluindo as dependências de desenvolvimento:

```bash
uv sync --locked
```

Para testar o login, configure `.env` como descrito abaixo, inicie Postgres e
Redis e aplique as migrations antes de iniciar a API:

```bash
docker compose up -d db redis
uv run --no-sync alembic upgrade head
uv run --no-sync uvicorn app.main:app --reload
```

Postgres usa a porta 5432; Redis é exposto apenas em `127.0.0.1:6379` para
execução local. A API estará em `http://localhost:8000` e a documentação
interativa em `http://localhost:8000/docs`.

## Docker Compose

Após configurar o segredo JWT e aplicar a migration (instruções abaixo):

```bash
docker compose up --build
```

O Postgres usa `credly` como usuário, senha e nome do banco por padrão. Esses
valores podem ser sobrescritos por `POSTGRES_USER`, `POSTGRES_PASSWORD` e
`POSTGRES_DB`. O segredo JWT deve ser definido explicitamente.
O Docker também instala as dependências com `uv sync --locked --no-dev`.

## Testes

```bash
uv run --no-sync pytest
```

Dependências são mantidas em `pyproject.toml` e `uv.lock`; use `uv add` ou
`uv add --dev` para alterá-las e versione ambos os arquivos.

## Autenticação

`POST /auth/login` recebe `email` e `password` em JSON. Em sucesso, retorna
`access_token`, `refresh_token`, `token_type: "bearer"` e `expires_in: 1800`.
Os JWTs HS256 têm `sub`, `tenant_id`, `role`, `iat`, `exp`, `iss`, `aud`, `jti`
e `type` (`access` ou `refresh`). Access expira em 30 minutos; refresh em 7 dias.
Renovação, rotação, revogação, OAuth e autorização das demais rotas ficam para
issues posteriores. Consumidores devem validar assinatura, algoritmo fixo HS256,
issuer, audience, expiração e `type=access`; refresh não autoriza acesso à API.

### Configuração e banco

Copie `.env.example` para `.env` e configure `CREDLY_JWT_SECRET` com um segredo
aleatório de pelo menos 32 bytes (o exemplo contém o comando para gerar).
Configure `CREDLY_DATABASE_URL` usando o driver `postgresql+asyncpg` e
`CREDLY_REDIS_URL`. Nunca versione o `.env`. Sem banco ou segredo configurado,
o login retorna 503; as rotas técnicas continuam disponíveis.

Execute as migrations antes de atender logins:

```bash
uv run --no-sync alembic upgrade head
```

Com Docker Compose:

```bash
docker compose up -d db redis
docker compose run --build --rm api uv run --no-sync alembic upgrade head
docker compose up --build -d api
```

Os modelos SQLAlchemy ficam em `app/infrastructure/models.py`.
O schema inicial cria `tenants` e `users` com os campos necessários ao login.
O índice `lower(trim(email))` garante e-mail único em toda a plataforma.
Para provisionar usuários pelo código de cadastro/importação, grave exclusivamente
`hash_password(senha)` em `User.password_hash`; nunca armazene a senha original.
O tenant precisa existir e `tenant_id` e `role` são lidos do banco, nunca do login.
Não há conta padrão ou endpoint de cadastro nesta issue. Os demais campos do
modelo de usuários do PDF serão adicionados pelo módulo responsável.

### Falhas e bloqueio

Senha incorreta, e-mail inexistente e usuário inativo retornam o mesmo 401:
`{"detail": "Credenciais inválidas"}`. Um hash dummy de Argon2id é verificado
quando o usuário não existe, e a verificação roda fora do event loop.

Cada IP pode acumular 5 falhas consecutivas numa janela fixa de 15 minutos,
contada desde a primeira falha. A quinta falha retorna 401 e inicia um bloqueio
de 15 minutos. Requisições seguintes retornam 429 com `Retry-After`, mesmo com
senha correta. Login válido antes do bloqueio zera as falhas. Pedidos bloqueados
não prolongam o prazo. Redis indisponível retorna 503. Scripts Lua tornam as
transições atômicas entre réplicas, inclusive na conclusão de logins concorrentes.
Requisições que já estavam em andamento podem terminar a verificação após o
limiar, mas não recebem tokens enquanto o IP estiver bloqueado.

A aplicação usa o IP da conexão. Atrás de proxy, configure o Uvicorn para confiar
somente nos endereços dos proxies controlados (`--forwarded-allow-ips`), mantendo
a API inacessível diretamente. Não use `*` em exposição pública. Cabeçalhos
`X-Forwarded-For` enviados diretamente não são interpretados pelo módulo.

Senhas e hashes não são registrados pelo módulo; parâmetros SQL são ocultados
e erros de validação não devolvem o conteúdo recebido. Não habilite captura de
corpos HTTP em proxies, APM ou middleware de logs. Respostas com tokens usam
`Cache-Control: no-store`.

### Validação

```bash
uv run --no-sync pytest -q
uv run --no-sync alembic upgrade head --sql
```

Os testes de login usam SQLAlchemy com SQLite em memória e FakeRedis com Lua;
não exigem serviços externos. Cobrem os critérios da issue, reset e expiração
do bloqueio, isolamento por IP, concorrência do contador, indisponibilidade do
Redis, unicidade de e-mail, assinatura/claims dos tokens e proteção das senhas.
A integração com Postgres e Redis reais precisa ser validada no ambiente de
homologação. A migration pode ser renderizada em SQL PostgreSQL pelo segundo comando.

Referências de implementação: [uv no Docker](https://docs.astral.sh/uv/guides/integration/docker/), [Argon2](https://argon2-cffi.readthedocs.io/en/stable/api.html),
[PyJWT](https://pyjwt.readthedocs.io/en/stable/api.html) e
[operações atômicas de rate limit no Redis](https://redis.io/docs/latest/commands/incr/).
