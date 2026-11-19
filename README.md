# Credly Server

Backend do **Credly**, uma plataforma SaaS B2B completa para planejamento de viagens corporativas, prestação de contas, inteligência fiscal por OCR e gestão financeira com análise preditiva.

O serviço é construído em **FastAPI**, **PostgreSQL** e **Redis**, com arquitetura limpa (Clean Architecture), autenticação JWT Argon2id, controle de acesso RBAC e isolamento multi-tenant estrito com **Row Level Security (RLS)**.

---

## ⚡ Guia Rápido de Setup do Zero (Zero to Running em 3 Minutos)

Se você acabou de clonar o repositório, siga estes passos para colocar tudo no ar:

### 1. Criar o arquivo de ambiente (`.env`)
No terminal (Linux, WSL ou PowerShell):
```bash
cp .env.example .env
```
*(O arquivo `.env.example` já vem pré-configurado com chaves e credenciais seguras para desenvolvimento local).*

### 2. Subir os serviços e aplicar os dados iniciais
Escolha uma das opções:

#### Opção A: Via Docker Compose (Recomendado)
```bash
# 1. Iniciar banco de dados, Redis, MongoDB e MinIO
docker compose up -d db redis mongo minio minio-init

# 2. Executar as migrações do banco de dados (Alembic)
docker compose run --rm api uv run --no-sync alembic upgrade head

# 3. Carregar os dados de demonstração (2 empresas fictícias com 6 meses de viagens e despesas)
docker compose run --rm api uv run --no-sync python -m app.db.seed_demo

# 4. Iniciar a API FastAPI
docker compose up -d api
```

#### Opção B: Via `uv` / Python Local (Ambiente WSL ou Linux)
```bash
# 1. Instalar dependências
uv sync --locked

# 2. Subir a infraestrutura de apoio no Docker
docker compose up -d db redis mongo minio minio-init

# 3. Aplicar migrações e seed de demonstração
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed_demo

# 4. Iniciar a API com hot-reload
uv run --no-sync uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### 3. Acessar o sistema
- **Swagger UI Interativo:** [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc:** [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Healthcheck:** [http://localhost:8000/health/ready](http://localhost:8000/health/ready)

---

## 🔑 Contas Pré-configuradas para Teste (Seed de Demonstração)

Todas as contas usam a senha padrão: **`SenhaDemo123!`**.

| Papel | E-mail | Empresa | Permissões |
| :--- | :--- | :--- | :--- |
| **Colaborador** | `colaborador@aurora.example.com` | Aurora Alimentos | Abre viagens, anexa notas e envia para aprovação |
| **Gestor / Admin** | `admin@aurora.example.com` | Aurora Alimentos | Aprova/rejeita no Kanban, vê dashboard e previsão WMA |
| **Financeiro** | `financeiro1@aurora.example.com` | Aurora Alimentos | Consulta métricas financeiras e faz segunda aprovação |
| **Admin Outro Tenant**| `admin@boreal.example.com` | Boreal Tecnologia | Teste de isolamento multi-tenant (RLS) |
| **Super Admin** | `admin@credly.com` | Plataforma Global | Painel global de saúde e gerenciamento de tenants |

---

## 📚 Documentação Adicional para o Cliente
- 📖 **[Guia Completo do Usuário (Colaborador e Gestor)](docs/GUIA_DO_USUARIO.md):** Passo a passo visual de como abrir viagens, usar o OCR, aprovar no Kanban e interpretar projeções preditivas.
- 📋 **[Catálogo Completo dos 72 Endpoints Swagger](docs/SWAGGER_ENDPOINTS.md):** Referência de todas as rotas, payloads, verbos e códigos de status HTTP.

---

## Funcionalidades Implementadas (Sprints 1 a 6)

- **Autenticação & Sessão:** Login corporativo com Argon2id, JWT HS256, refresh token rotativo, logout com denylist no Redis e rate limiting contra força bruta (`429`).
- **Multi-Tenancy & RLS:** Isolamento de dados por empresa no PostgreSQL através de Row Level Security.
- **Viagens & Despesas (Sprints 3 e 4):** Fluxo completo de criação de viagens, registro de despesas, conferência de comprovantes e encerramento.
- **Políticas Corporativas de Reembolso (Sprint 3):** Regras dinâmicas de teto por categoria, categoria não reembolsável, comprovante obrigatório e simulador em tempo real.
- **Inteligência Fiscal & OCR (Sprint 5):** Extração de dados com LLM/Tesseract, persistência sanitizada no MongoDB (S5-03), correção manual de notas (S5-04), reavaliação de política (S5-06) e consulta a QR Code NFC-e na SEFAZ (S5-11).
- **Aprovações & Governança (Sprint 5):** Painel Kanban de aprovação (S5-09), bloqueio de autoaprovação, aprovação em lote (S5-14), justificativa obrigatória na rejeição e trilha de auditoria (S5-08).
- **Dashboard do Gestor & IA Preditiva (Sprint 6):** Agrupamento de gastos por categoria/mês, tempo médio de aprovação (S6-06) e cálculo de projeção futura com Média Móvel Ponderada (WMA) via Celery Beat (S6-13).
- **Privacidade & LGPD (Sprint 6):** Anonimização definitiva de colaboradores desligados (S6-15), mascaramento de CPF (S6-04) e mapa de dados (S6-03).
- **Super Admin (Sprint 6):** Monitoramento global da plataforma, agregados de saúde e status de tenants (S6-16).
- **Acessibilidade WCAG 2.1 AA (Sprint 6):** Navegação integral por teclado e compatibilidade com leitores de tela (S6-14).

## Tecnologias

| Componente | Uso |
|---|---|
| Python 3.12 | runtime |
| FastAPI + Uvicorn | API HTTP e OpenAPI |
| SQLAlchemy 2 assíncrono + asyncpg | persistência |
| PostgreSQL 16 | banco relacional e RLS |
| Redis 7 | rate limit e denylist de refresh tokens |
| MinIO | bucket privado e URLs S3 pré-assinadas para notas |
| Argon2 | hash de senha |
| PyJWT | emissão e validação HS256 |
| Alembic | migrations |
| uv | Python, ambiente virtual e dependências |
| pytest, HTTPX e FakeRedis | testes |

## Arquitetura

O projeto segue a direção de dependências da Clean Architecture:

```text
app/
├── domain/                 # entidades e regras sem frameworks
│   └── auth.py
├── application/            # casos de uso, portas e erros
│   ├── auth.py             # login
│   ├── session.py          # refresh, logout e perfil
│   └── tokens.py           # contrato e erros de token
├── infrastructure/         # adaptadores externos
│   ├── auth.py             # usuário no SQLAlchemy e Argon2
│   ├── rate_limit.py       # contador atômico no Redis
│   ├── session.py          # denylist e usuário por ID
│   ├── settings.py         # configuração por ambiente
│   └── tokens.py           # JWT HS256
├── presentation/http/      # FastAPI, schemas e dependencies
│   ├── auth.py
│   ├── dependencies.py
│   ├── routes.py
│   ├── test_s1_05_router.py
│   └── test_s1_06_router.py
├── core/
│   ├── security.py         # API pública de segurança
│   └── middleware/         # RBAC e contexto de tenant
├── db/
│   ├── postgres/models.py  # Tenant, User e UserRole
│   ├── repository.py       # repositório com escopo de tenant
│   ├── session.py          # pool e contexto RLS
│   └── seed.py
└── main.py                 # composition root
```

`domain` e `application` não importam FastAPI, SQLAlchemy, Redis ou
bibliotecas criptográficas. `app/main.py` monta as implementações concretas e
expõe `app` para o Uvicorn. Os módulos `app/core/security.py`,
`app/infrastructure/models.py` e `app/modules/auth/` preservam imports
públicos usados nas primeiras issues.

A decisão de multi-tenancy está detalhada em
[`docs/adr/001-multi-tenancy.md`](docs/adr/001-multi-tenancy.md).

## Pré-requisitos

Escolha uma das formas de execução:

- Docker Engine com o plugin Docker Compose; ou
- Python 3.12, [uv](https://docs.astral.sh/uv/) e Docker para Postgres/Redis.

Confirme as ferramentas:

```bash
docker --version
docker compose version
uv --version
```

Se `docker compose version` não existir, instale o plugin Compose ou substitua
`docker compose` por `docker-compose` nos comandos deste README.

## Configuração

Crie o arquivo local de ambiente:

```bash
cp .env.example .env
python -c 'import secrets; print(secrets.token_urlsafe(48))'
```

Cole o valor gerado em `JWT_SECRET_KEY`. O arquivo deve ficar assim:

```env
JWT_SECRET_KEY=um-segredo-aleatorio-com-pelo-menos-32-bytes
CREDLY_ENVIRONMENT=development
CREDLY_ACCESS_TOKEN_TTL_SECONDS=300
CREDLY_REFRESH_TOKEN_TTL_SECONDS=604800
CREDLY_DATABASE_URL=postgresql+asyncpg://credly:credly@localhost:5433/credly
CREDLY_REDIS_URL=redis://localhost:6379/0
CREDLY_OBJECT_STORAGE_ENDPOINT=http://localhost:9000
CREDLY_OBJECT_STORAGE_ACCESS_KEY=credly-minio
CREDLY_OBJECT_STORAGE_SECRET_KEY=credly-minio-development
CREDLY_OBJECT_STORAGE_BUCKET=credly-receipts
CREDLY_POSTGRES_USER=credly
CREDLY_POSTGRES_PASSWORD=credly
CREDLY_POSTGRES_DB=credly
CREDLY_POSTGRES_HOST=localhost
CREDLY_POSTGRES_PORT=5433
```

Nunca versione `.env` ou uma chave JWT real.

| Variável | Finalidade | Padrão |
|---|---|---|
| `JWT_SECRET_KEY` | assinatura dos JWTs; mínimo de 32 bytes | obrigatória para autenticação |
| `CREDLY_ENVIRONMENT` | ambiente da aplicação e disponibilidade da documentação | `development` |
| `CREDLY_ACCESS_TOKEN_TTL_SECONDS` | duração do access token | `300` |
| `CREDLY_REFRESH_TOKEN_TTL_SECONDS` | duração do refresh token | `604800` |
| `CREDLY_DATABASE_URL` | URL assíncrona completa do PostgreSQL | montada pelas variáveis abaixo |
| `CREDLY_REDIS_URL` | conexão Redis | `redis://localhost:6379/0` |
| `CREDLY_OBJECT_STORAGE_ENDPOINT` | endereço público usado nas URLs pré-assinadas | `http://localhost:9000` |
| `CREDLY_OBJECT_STORAGE_ACCESS_KEY` | access key S3/MinIO | `credly-minio` em desenvolvimento |
| `CREDLY_OBJECT_STORAGE_SECRET_KEY` | secret key S3/MinIO | somente configuração local/secret manager |
| `CREDLY_OBJECT_STORAGE_BUCKET` | bucket privado das notas | `credly-receipts` |
| `CREDLY_RECEIPT_URL_TTL_SECONDS` | validade das URLs de upload e leitura | `300` |
| `CREDLY_RECEIPT_MAX_SIZE_BYTES` | tamanho máximo declarado e assinado | `10485760` |
| `CREDLY_POSTGRES_USER` | usuário PostgreSQL | `credly` |
| `CREDLY_POSTGRES_PASSWORD` | senha PostgreSQL | `credly` |
| `CREDLY_POSTGRES_DB` | nome do banco | `credly` |
| `CREDLY_POSTGRES_HOST` | host usado pelo processo local | `db` |
| `CREDLY_POSTGRES_PORT` | porta usada pelo processo local | `5432` |

O Compose sobrescreve host e porta para os nomes internos `db:5432` e
`redis:6379`. No computador hospedeiro, o PostgreSQL fica em `localhost:5433`
e o Redis em `localhost:6379`.

## Execução local com uv

Sincronize as dependências, inicie a infraestrutura, aplique as migrations e
execute o seed:

```bash
uv sync --locked
docker compose up -d db redis mongo minio minio-init
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed
uv run --no-sync uvicorn app.main:app --reload
```

A aplicação fica disponível em:

- API: <http://localhost:8000>
- health check: <http://localhost:8000/health>
- Swagger UI: <http://localhost:8000/docs>
- OpenAPI JSON: <http://localhost:8000/openapi.json>

## Execução completa com Docker Compose

> Ambiente de homologação (TLS, domínio público, deploy): veja
> [`docs/homologacao.md`](docs/homologacao.md).

Com o `.env` configurado:

```bash
docker compose up -d db redis mongo minio minio-init
docker compose run --build --rm api uv run --no-sync alembic upgrade head
docker compose run --build --rm api uv run --no-sync python -m app.db.seed
docker compose up --build -d api
```

Acompanhe a inicialização:

```bash
docker compose ps
docker compose logs -f api
```

Pare os containers sem apagar os dados:

```bash
docker compose down
```

Para apagar também os volumes persistentes e recriar banco e Redis do zero:

```bash
docker compose down -v
```

Esse último comando remove os dados locais.

## Primeiro login pelo Swagger

Depois de aplicar as migrations e executar o seed:

1. Abra <http://localhost:8000/docs>.
2. Expanda **POST /auth/login** e clique em **Try it out**.
3. Envie:
   ```json
   {
     "email": "--------@xxx",
     "password": "xxxxxxx"
   }
   ```
4. Copie apenas o valor de `access_token` da resposta.
5. Clique em **Authorize**, cole o token no campo `BearerAuth` e confirme.
6. Execute **GET /auth/me**.

O Swagger passa a enviar `Authorization: Bearer <access_token>`. A resposta de
`/auth/me` identifica o usuário, a role e o tenant obtidos do token validado.

## Usuários do seed

Todos usam a senha de desenvolvimento `123456`.

| Nome | E-mail | Role | Tenant |
|---|---|---|---|
| Super Admin | `admin@credly.com` | `super_admin` | sem tenant |
| Admin A | `admin@empresaa.com` | `admin` | Empresa A |
| Financeiro A | `financeiro@empresaa.com` | `financeiro` | Empresa A |
| Colaborador A | `colaborador@empresaa.com` | `colaborador` | Empresa A |
| Admin B | `admin@empresab.com` | `admin` | Empresa B |
| Financeiro B | `financeiro@empresab.com` | `financeiro` | Empresa B |
| Colaborador B | `colaborador@empresab.com` | `colaborador` | Empresa B |

O seed é idempotente: pode ser executado novamente. Os tenants e usuários de
desenvolvimento existentes são atualizados sem criar duplicatas.

## API HTTP

### Upload privado de notas

`POST /uploads/receipts` aceita somente colaborador autenticado e recebe os
metadados do arquivo, não os bytes. São permitidos `image/jpeg`, `image/png` e
`application/pdf`, com limite padrão de 10 MB. A resposta contém uma URL de
upload válida por cinco minutos, uma `object_key` iniciada pelo `tenant_id` do
JWT e os cabeçalhos que precisam acompanhar o `PUT` direto ao Object Storage.

```bash
curl -X POST http://localhost:8000/uploads/receipts \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"content_type":"image/jpeg","size_bytes":2457600}'
```

O aplicativo envia o arquivo diretamente para `upload_url`, repetindo
exatamente `Content-Type` e `Content-Length` de `required_headers`. Para exibir
a nota, chama `POST /uploads/receipts/read` com `object_key` no corpo e recebe
uma URL de leitura com a mesma expiração curta. A chave não fica no caminho ou
na query string, evitando exposição em access logs. Uma chave de outro tenant
retorna 404. O backend também rejeita nomes arbitrários: apenas chaves no
formato emitido pelo próprio serviço (`{tenant_id}/receipts/{uuid}.jpg|png|pdf`)
podem receber URL de leitura.

O bucket `credly-receipts` é criado pelo serviço `minio-init` sem acesso
anônimo. A API não devolve URL pública permanente, não recebe a imagem e não
registra URL pré-assinada, chave do objeto ou conteúdo da nota nos logs.
O MinIO aceita requisições do navegador somente das origens locais definidas em
`MINIO_API_CORS_ALLOW_ORIGIN`; isso não concede acesso anônimo ao bucket.
A porta S3 (`9000`) é publicada em `127.0.0.1` por padrão e o Console (`9001`)
permanece sempre local. Para testar em um celular físico numa rede confiável,
defina `MINIO_HOST_IP=0.0.0.0` e
`CREDLY_OBJECT_STORAGE_ENDPOINT=http://IP_LAN_DO_COMPUTADOR:9000` no `.env`.
Isso torna o endpoint alcançável pelo app, mas mantém o bucket privado: somente
URLs pré-assinadas e temporárias autorizam upload ou leitura.
O ambiente de desenvolvimento compila os binários oficiais `minio` e `mc` a
partir dos módulos Go fixados em `docker/minio/Dockerfile`. A imagem local
`credly-minio:local` evita depender de autenticação no Docker Hub ou Quay.

### Despesa offline e idempotência

O aplicativo envia `idempotency_key` em `POST /trips/{trip_id}/expenses`.
A chave é única dentro do tenant: repetir a mesma operação devolve a despesa
original com `200 OK` e `Idempotency-Replayed: true`, sem executar novamente a
avaliação nem criar outra despesa. A primeira gravação responde `201 Created`.

O upload aceita a mesma chave em `POST /uploads/receipts`. Repetições geram a
mesma `object_key`, evitando arquivos órfãos quando a conexão cai depois do
upload. O backend obtém tenant e colaborador exclusivamente do JWT, valida que
a viagem pertence ao usuário, exige viagem aberta e usa categorias ativas do
tenant. A resposta da despesa contém o resultado real do motor de políticas.

### Resultado de OCR — S5-03

O [contrato de persistência e leitura](docs/s5-03-ocr-persistence.md) documenta a integração com o worker, os estados e a consulta autenticada `GET /expenses/{expense_id}/ocr`.

### Aprovação de viagens e despesas — S5-07 e S5-08

Ao encerrar uma viagem (`PATCH /trips/{id}/close`), a API muda seu estado para
`aguardando_aprovacao`. O envio é bloqueado com `409` enquanto alguma despesa
estiver em `revisar` ou com a nota ainda no OCR (`receipt.ocr_status` em
`pendente` ou `processando`).

| Método | Rota | Quem | Resultado |
|---|---|---|---|
| GET | `/approvals/trips` | `admin` | fila do tenant em `aguardando_aprovacao`, sem as viagens do próprio aprovador; cada item traz `compliant`, e `compliant_only=true` filtra só as conformes |
| POST | `/trips/{id}/approve` | `admin` | viagem `aprovada` |
| POST | `/approvals/trips/approve` | `admin` | aprova em lote até 50 viagens conformes; as demais voltam em `skipped` com o motivo |
| POST | `/trips/{id}/reject` | `admin` | viagem `rejeitada`; corpo `{"reason": "..."}` obrigatório |
| POST | `/expenses/{id}/approve` | `admin` | despesa `aprovada` |
| POST | `/expenses/{id}/reject` | `admin` | despesa `rejeitada`; motivo obrigatório |

O aprovador é qualquer `admin` do mesmo tenant (o tenant vem do token), e
ninguém decide a própria viagem nem as despesas dela. Cada decisão grava na
coleção `approval_audit` do MongoDB quem decidiu, quando, o motivo e os
estados anterior e posterior. Se a trilha de auditoria falhar, a decisão é
desfeita e a API responde `503`.

Uma viagem é **conforme** (apta à aprovação em lote da S5-14) quando todas as
despesas têm `policy_status = conforme`, nenhuma foi rejeitada e nenhuma está em
`revisar` ou com a nota no OCR. O lote é parcial por regra de negócio: as
viagens aptas são aprovadas e as demais voltam com `code` (`nao_encontrada`,
`propria_viagem`, `fora_da_fila` ou `nao_conforme`) e motivo. Para falha de
infraestrutura vale tudo ou nada: se a auditoria falhar, nenhuma é aprovada
(`503`). Cada aprovação gera sua auditoria com o mesmo `batch_id` e a
notificação ao dono.

### Notificações de aprovação — S5-12 e S5-15

Os eventos da S5-07 e da S5-08 geram notificações com o resumo consolidado por
categoria (total e quantidade de despesas):

| Evento | Quem recebe | In-app | E-mail |
|---|---|---|---|
| Viagem enviada para aprovação | `admin` ativos do tenant, menos o dono | sim | sim |
| Viagem aprovada ou rejeitada (com motivo) | dono da viagem | sim | sim |
| Despesa aprovada ou rejeitada (com motivo) | dono da viagem | sim | não, para não gerar spam na aprovação em lote (S5-14) |

As notificações in-app ficam na coleção `notifications` do MongoDB e são lidas
pelo próprio usuário, com tenant e usuário vindos do token:
`GET /notifications` (`unread_only`, `page`, `page_size`; devolve `unread_count`),
`POST /notifications/{id}/read` e `POST /notifications/read-all`.

O e-mail usa SMTP quando `CREDLY_SMTP_HOST` está definido (veja `.env.example`).
Sem host, o envio só é registrado no log, com o endereço mascarado. A entrega
acontece depois do commit, em background: falha de e-mail ou do MongoDB é
registrada no log e não desfaz o envio nem a decisão.

### Rotas de sistema

| Método | Rota | Autenticação | Resultado |
|---|---|---|---|
| GET | `/` | não | status da API |
| GET | `/health` | não | disponibilidade do processo |

### Rotas de autenticação

| Método | Rota | Autenticação | Resultado |
|---|---|---|---|
| POST | `/auth/login` | e-mail e senha | access e refresh tokens |
| POST | `/auth/refresh` | refresh no body | novo access token |
| POST | `/auth/logout` | refresh no body | 204 e revogação do refresh |
| GET | `/auth/me` | Bearer access token | perfil do usuário atual |

Os schemas, exemplos e respostas de erro estão publicados no Swagger.
Em produção (`CREDLY_ENVIRONMENT=production`), `/docs`, `/redoc` e
`/openapi.json` ficam desabilitados.

#### Login

```bash
curl -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@empresaa.com","password":"123456"}'
```

Quando o mesmo e-mail pertencer a mais de uma empresa, informe o CNPJ para
selecionar a conta. O JWT continua recebendo o `tenant_id` do usuário salvo no
banco, nunca do corpo da requisição:

```bash
curl -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"pessoa@exemplo.com","password":"...","tenant_cnpj":"11111111111111"}'
```

Resposta 200:

```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 300
}
```

#### Refresh, perfil e logout

```bash
curl -X POST http://localhost:8000/auth/refresh \
  -H 'Content-Type: application/json' \
  -d '{"refresh_token":"eyJ..."}'

curl http://localhost:8000/auth/me \
  -H 'Authorization: Bearer eyJ...'

curl -X POST http://localhost:8000/auth/logout \
  -H 'Content-Type: application/json' \
  -d '{"refresh_token":"eyJ..."}'
```

O logout é idempotente e retorna 204. Um refresh revogado passa a retornar 401.
O access token permanece stateless até expirar; o TTL curto padrão de cinco
minutos limita essa janela. A revogação imediata exigiria alterar o contrato de
logout, que atualmente recebe apenas o refresh token.

### Rotas de demonstração de segurança

Os routers usados pelos testes de RBAC e multi-tenancy não são registrados pela
aplicação normal. Os próprios testes os incluem em instâncias isoladas; portanto,
`/test-s1-05/*` e `/test-s1-06/*` não existem na API nem no OpenAPI.

## JWT e segurança

Payload de um access token:

```json
{
  "sub": "00000000-0000-0000-0000-000000000101",
  "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
  "role": "admin",
  "type": "access",
  "iat": 1757280000,
  "exp": 1757280300,
  "iss": "costly",
  "aud": "costly-api",
  "jti": "uuid-unico-do-token"
}
```

Regras aplicadas:

- algoritmo fixo HS256;
- assinatura, issuer, audience, expiração e claims obrigatórios são validados;
- refresh token não é aceito como access token;
- `tenant_id` é nulo somente para `super_admin`;
- `tenant_id` e `role` vêm sempre do token validado no backend;
- senhas são armazenadas com Argon2id;
- e-mail inexistente, senha errada e usuário inativo retornam a mesma mensagem;
- quando o e-mail não existe, uma comparação contra hash dummy reduz diferenças
  de tempo;
- tokens e senhas não são incluídos em representações de domínio nem em
  parâmetros SQL registrados.

O login permite cinco falhas consecutivas por IP em uma janela de 15 minutos.
Após o limite, o Redis mantém o bloqueio temporário e a API responde 429 com
`Retry-After`. Um login válido antes do bloqueio limpa o contador.

| Código | Quando acontece |
|---|---|
| 401 | credenciais inválidas; token ausente, inválido, expirado, revogado ou de tipo incorreto |
| 403 | token válido, mas a role não pertence à lista exata permitida pela rota |
| 404 | recurso fora do tenant ou usuário do token removido; evita revelar sua existência |
| 429 | IP temporariamente bloqueado por falhas de login |
| 422 | corpo ou parâmetro inválido |
| 503 | banco, Redis ou configuração de autenticação indisponível |

## RBAC e isolamento multi-tenant

`require_role()` usa negação por padrão e comparação exata de papéis. Não há
herança implícita: uma rota que aceita somente `admin` também nega
`super_admin`, a menos que ambos sejam declarados.

O isolamento usa duas camadas:

1. `set_tenant_context` extrai o `tenant_id` da identidade autenticada e o
   guarda em uma `ContextVar` durante a requisição.
2. `BaseRepository` adiciona escopo de tenant, substitui `tenant_id` recebido
   pelo cliente e retorna 404 para IDs fora do escopo.
3. O pool SQLAlchemy configura `app.current_tenant` no PostgreSQL.
4. A policy RLS da tabela `user` aplica o mesmo limite no banco e o check-in
   limpa contexto e role antes de devolver a conexão ao pool.

Consultas globais devem usar um caminho explícito de super admin e registrar o
motivo em auditoria. Tabelas multi-tenant devem possuir índices compostos
iniciados por `tenant_id`.

## Banco de dados e migrations

Modelos atuais:

- `Tenant`: UUID, nome, CNPJ único, plano e data de criação;
- `User`: UUID, tenant, nome, e-mail, hash de senha, role, CPF, telefone,
  departamento, gestor, chave Pix, estado ativo e data de criação.
- `Trip`: tenant, colaborador, cidade de origem, período e status
  (`aberta` ou `encerrada`);
- `Expense`: tenant, viagem, categoria, valor, data, status e resultado da
  avaliação de política;
- `Receipt`: tenant, despesa, chave privada do objeto, estado do OCR e
  referência opcional ao documento bruto no MongoDB.

Restrições relevantes:

- e-mail único por `(tenant_id, email)`;
- `super_admin` exige `tenant_id = NULL`;
- demais papéis exigem `tenant_id`;
- exclusão de tenant remove seus usuários;
- exclusão de gestor preserva subordinados com `manager_id = NULL`.
- toda viagem, despesa e nota possui `tenant_id` e índice composto iniciado
  pelo tenant;
- `trip`, `expense` e `receipt` usam RLS forçada para impedir acesso cruzado;
- as chaves estrangeiras incluem o `tenant_id`: uma viagem não pode apontar
  para usuário de outra empresa, nem uma despesa ou nota para registros de
  outro tenant;
- o banco guarda `object_key` da nota, nunca uma URL de leitura permanente;
- uma viagem aberta não possui `end_date`; uma viagem encerrada exige essa data,
  que deve ser igual ou posterior ao início;
- a mesma chave privada não pode ser vinculada a duas notas no mesmo tenant.

### ERD — viagens e despesas

```mermaid
erDiagram
    TENANT ||--o{ TRIP : possui
    USER ||--o{ TRIP : abre
    TRIP ||--o{ EXPENSE : contem
    EXPENSE_CATEGORY ||--o{ EXPENSE : classifica
    EXPENSE ||--o| RECEIPT : possui

    TRIP {
        uuid id PK
        uuid tenant_id FK
        uuid user_id FK
        string origin_city
        date start_date
        date end_date
        string status
    }

    EXPENSE {
        uuid id PK
        uuid tenant_id FK
        uuid trip_id FK
        uuid category_id FK
        decimal amount
        date expense_date
        string status
        string policy_status
        json policy_reasons
    }

    RECEIPT {
        uuid id PK
        uuid tenant_id FK
        uuid expense_id FK
        string object_key
        string ocr_status
        string mongo_ref_id
    }
```

As três tabelas repetem `tenant_id` intencionalmente. Isso permite índices e
RLS diretos em cada tabela de negócio, sem depender de joins para descobrir o
tenant. A URL pré-assinada do Object Storage é gerada sob demanda e expira em
pouco tempo; somente a chave estável do objeto fica persistida.

Comandos Alembic:

```bash
uv run --no-sync alembic current
uv run --no-sync alembic upgrade head
uv run --no-sync alembic downgrade -1
uv run --no-sync alembic history
```

A cadeia canônica fica em `alembic/versions/`. O diretório legado
`migrations/` permanece no repositório, mas `alembic.ini` aponta para
`alembic`.

## Testes

A suíte rápida, sem depender de serviços externos, cobre arquitetura, sistema,
auth, OpenAPI, sessão, JWT e RBAC:

```bash
uv run --no-sync pytest -q \
  tests/test_architecture.py \
  tests/test_system_routes.py \
  tests/test_s1_02_login.py \
  tests/test_auth_openapi.py \
  tests/test_s1_03_tokens.py \
  tests/test_s1_04_refresh.py \
  tests/test_s1_05_rbac.py
```

Os testes S1-06, S1-07 e S1-08 usam PostgreSQL real, migrations, RLS e o seed.
Prepare o banco e execute cada grupo em um processo separado:

```bash
docker compose up -d db redis
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed

uv run --no-sync pytest -q tests/test_s1_06_tenant_isolation.py
uv run --no-sync pytest -q tests/test_s1_07_rls.py
uv run --no-sync pytest -q tests/security/test_tenant_isolation.py
```

O workflow `.github/workflows/security_tests.yml` executa o cenário de
isolamento em pull requests para `main` e `develop`.

## Solução de problemas

### `uv: comando não encontrado`

Instale o uv conforme a documentação oficial e abra um novo terminal. Como
alternativa, execute os comandos da aplicação pelo Docker Compose.

### `unknown shorthand flag: 'd' in -d`

O Docker instalado não reconheceu o subcomando Compose. Verifique
`docker compose version`; instale o plugin ou use `docker-compose up -d`.

### Porta 8000 em uso

Descubra o processo ou container existente:

```bash
sudo ss -ltnp 'sport = :8000'
docker ps --filter publish=8000
```

Pare a instância anterior ou publique a API em outra porta, por exemplo alterando
o Compose para `8001:8000`.

### `service "api" is not running`

Confira `docker compose ps -a` e `docker compose logs api`. Para migrations e
seed, `docker compose run --rm api ...` funciona mesmo antes de o serviço
`api` permanecer em execução.

### Visualizar o PostgreSQL no VS Code

Use uma extensão como **Database Client JDBC** ou **SQLTools** com driver
PostgreSQL. Conecte em `localhost:5433`, banco `credly`, usuário `credly` e
a senha definida no Compose.

## Referências

- [FastAPI](https://fastapi.tiangolo.com/)
- [uv](https://docs.astral.sh/uv/)
- [SQLAlchemy](https://docs.sqlalchemy.org/)
- [Alembic](https://alembic.sqlalchemy.org/)
- [PostgreSQL Row Security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
- [Redis](https://redis.io/docs/latest/)
- [Argon2-cffi](https://argon2-cffi.readthedocs.io/)
- [PyJWT](https://pyjwt.readthedocs.io/)

## Políticas de reembolso — S3-10

Administradores de tenant gerenciam políticas e regras pelos endpoints
`/policies` e `/policies/{policy_id}/rules`. O `tenant_id` vem exclusivamente do
access token validado; acesso a recursos de outro tenant retorna `404`.

As regras aceitam `limite_por_despesa`, `limite_por_dia` e `teto_por_viagem`.
Os valores são positivos, em BRL e têm no máximo duas casas decimais. O banco
garante, por índice único parcial, que cada tenant tenha no máximo uma política
ativa.

A S3-09 persiste políticas e regras no PostgreSQL. Cada regra referencia uma
categoria real do mesmo cadastro usado pelo tenant, protegida por chave
estrangeira; não há catálogo simulado no backend.

### Engine e versionamento de políticas — S3-11 a S3-13

A S3-11 adiciona regras de `comprovante_obrigatorio` e
`categoria_nao_reembolsavel`. A S3-12 fornece a função pura
`evaluate(expense, trip_expenses, policy)` em `app/modules/policies/engine.py` e
os campos persistentes `policy_status` e `policy_reasons` na tabela `expense`.

Ao editar uma política ativa ou suas regras, a API preserva a versão anterior,
cria uma nova versão ativa e copia seu conjunto de regras. A versão aplicável a
uma despesa é consultada por `vigente_desde <= expense_date`; a rota de consulta
é `GET /policies/effective?expense_date=AAAA-MM-DD`. Versões históricas são
imutáveis.

### Simulador de política — S3-15

`POST /policies/{policy_id}/simulate` (somente Admin) avalia uma despesa
hipotética contra a política informada e devolve `status`, `reasons`,
`warnings`, `violations` e `persisted: false`. A rota usa a mesma conversão de
política (`policy_input_from`) e o mesmo `evaluate` do serviço de avaliação da
S3-12, por isso o resultado é idêntico. Nada é gravado nem auditado. O nome da
categoria nos motivos vem de `/categories` do próprio tenant; categoria
desconhecida aparece como "Categoria". Política de outro tenant retorna `404`.

## Dados da empresa — S3-03

`GET /tenants/me` e `PATCH /tenants/me` (somente Admin do tenant) leem e editam
a empresa do usuário autenticado; o `tenant_id` vem só do token. O Admin altera
apenas `name` (espaços nas pontas são removidos e nome vazio é rejeitado);
enviar `cnpj`, `plan`, `status` ou qualquer outro campo retorna `422`. O Super
Admin usa `PATCH /tenants/{tenant_id}` para alterar nome, CNPJ ou plano; o CNPJ
é novamente validado e duplicidade retorna `409`.

## Gestão de usuários — S3-04

O Admin lista, convida, edita e desativa usuários apenas no tenant indicado
pelo JWT. O contrato público aceita somente as roles `admin` e `user`;
`user` é persistida como `colaborador` para manter compatibilidade com o RBAC e
os dados existentes. `super_admin`, `financeiro` e qualquer `tenant_id` enviado
pelo cliente são rejeitados.

### Contrato de viagens e despesas — S4-09

O contrato das rotas da Sprint 4 (viagens, despesas, envio da nota e
encerramento) está em `docs/contrato-s4-viagens-despesas.md` e é gerado dos
schemas de `app/presentation/http/trip_schemas.py`. As rotas devem usar
`ENDPOINT_DOCS[<operação>]` no decorator para que o Swagger mostre os mesmos
exemplos e códigos de erro.

## Leitura do QR code da NFC-e — S5-11

Nota com QR code tem os dados lidos do portal da SEFAZ do estado da nota; sem
QR code, ou se a consulta falhar, segue para o OCR. O
[contrato de integração](docs/s5-11-qrcode-nfce.md) documenta a chamada pelo
worker de OCR, os estados atendidos, os motivos de fallback e as regras de
segurança da consulta.

## Onda 2 — política e Super Admin

A [documentação da Onda 2](docs/onda-2-pignata.md) descreve a revalidação após OCR/correção e o endpoint exclusivo de métricas globais. Aplique as migrations antes de consumir o dashboard.

Relatórios atualizados de Pignata (17/11): [Onda 1](docs/pignata/onda-1-relatorio.md), [Onda 2](docs/pignata/onda-2-relatorio.md), [auditoria](docs/pignata/auditoria-2026-11-17.md).

## Isolamento S6-02

O [relatório da S6-02](docs/s6-02-isolamento.md) documenta os testes de OCR, aprovação e dashboard com PostgreSQL/RLS e MongoDB reais, a base utilizada e a configuração de CI pendente.

---

## Consolidação e Entregas das Sprints 5 e 6 (`Prototipo_Final`)

A branch `Prototipo_Final` reúne e unifica todas as entregas das Sprints 4, 5 e 6 em um release integrado e testado.

### 1. Entregas da Sprint 5 (OCR, Submissão e Aprovação)
- **OCR Assíncrono e Persistência de Dados (S5-01 / S5-03):** Processamento em fila de comprovantes com persistência de status (`processing`, `completed`, `failed`), metadados de nota fiscal e rastreamento completo.
- **Correção Manual de Dados do OCR (S5-04):** Rotas para edição manual dos campos extraídos incorretamente ou incompletos pelo OCR, permitindo ao colaborador ajustar data, valor total, CNPJ e itens antes da submissão.
- **Envio de Relatórios de Viagem para Aprovação (S5-07):** Transição de status da viagem de `draft` para `submitted` (`POST /trips/{id}/submit`), com verificação obrigatória de despesas mínimas e conformidade com as regras vigentes da política do tenant.
- **API de Aprovação e Rejeição (S5-08):** Endpoints exclusivos para Admin e Financeiro (`POST /trips/{id}/approve` e `POST /trips/{id}/reject`), com auditoria da decisão, registro obrigatório de justificativa em caso de reprovação e histórico imutável.
- **Aprovação em Lote (S5-14):** Endpoint `POST /approvals/trips/approve` para aprovação atômica em lote de até 50 viagens conformes.
- **Notificações In-App e E-mail (S5-12 / S5-15):** Notificações in-app e por e-mail no fluxo de submissão e decisão de viagens.
- **Integração NFC-e via QR Code (S5-11):** Leitura automática de comprovantes fiscais via QR Code com consulta à SEFAZ e fallback inteligente para o pipeline de OCR tradicional.

### 2. Entregas da Sprint 6 (Segurança, LGPD, Demonstração, Dashboard e Predição)
- **Segurança da API e Uploads (S6-01):** Validação real de tipo MIME via *magic bytes* no upload de recibos (suporte estrito a JPEG `\xff\xd8\xff`, PNG `\x89PNG` e PDF `%PDF-`), sanitização rigorosa de nomes de arquivo contra *path traversal* e cabeçalhos de segurança HTTP.
- **Isolamento de Endpoints (S6-02):** Cobertura e testes automatizados de isolamento de endpoints de OCR, aprovação e dashboard.
- **LGPD e Proteção de Dados (S6-03 / S6-15):** Anonimização e redação automática de CPF e dados sensíveis extraídos de recibos nos logs e nas respostas de OCR, e funcionalidade para anonimização de titulares desligados (`POST /users/{id}/anonymize`).
- **Carga de Dados de Demonstração (S6-05 / S6-06):** Script `app.db.seed` e `seed_demo.py` totalmente idempotente, gerando múltiplos tenants (Empresa A, Empresa B), usuários com todas as roles, categorias de despesas, políticas de reembolso ativas, viagens simuladas e cenários prontos para homologação.
- **Dashboard do Gestor Financeiro (S6-06):** Endpoint analítico e visualização de métricas gerenciais isoladas por tenant (`GET /analytics/dashboard`), incluindo gastos agregados por categoria e mês, fila de aprovação e tempo médio de aprovação.
- **Módulo Preditivo de Despesas (S6-13):** Algoritmo preditivo baseado em média móvel ponderada (WMA - *Weighted Moving Average*) para prever o custo estimado de viagens futuras e sugerir orçamentos baseados no histórico do tenant.
- **Dashboard Global do Super Admin (S6-16):** Rota e métricas globais consolidadas para governança da plataforma.
- **Homologação e Confiabilidade (S6-07 / S6-08):** Bateria de testes de arquitetura, isolamento multi-tenant, roteiro de aceitação de homologação e modelos SQLAlchemy com 100% de aprovação.

---

## Como Rodar o Backend na Branch `Prototipo_Final`

### No Windows (PowerShell)
```powershell
cd C:\Users\Luk\Documents\Credly\credly-server

# 1. (Opcional) Executar o seed de demonstração no banco SQLite
$env:CREDLY_DATABASE_URL="sqlite+aiosqlite:///credly_dev.db"
.\.venv\Scripts\python.exe -m app.db.seed

# 2. Iniciar o servidor HTTP FastAPI na porta 8000
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### No Linux / WSL (Bash)
```bash
cd /mnt/c/Users/Luk/Documents/Credly/credly-server

# 1. Configurar variáveis e rodar seed
export CREDLY_DATABASE_URL="sqlite+aiosqlite:///credly_dev.db"
python3 -m app.db.seed

# 2. Iniciar o servidor
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```
Acesse a documentação interativa Swagger em: **`http://127.0.0.1:8000/docs`**.
