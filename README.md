# Credly Server

API do Credly em FastAPI, executada pelo Uvicorn, gerenciada pelo uv e
organizada pela direção das dependências da Clean Architecture.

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
