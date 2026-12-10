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
*(O `.env.example` traz credenciais só para desenvolvimento local. O `JWT_SECRET_KEY` de exemplo (`change-me-...`) é público: a API só o aceita com `CREDLY_ENVIRONMENT=development` e registra um aviso ao subir; com `test` ou `production` ela se recusa a iniciar. Para um segredo próprio: `python -c 'import secrets; print(secrets.token_urlsafe(48))'`. O arquivo também define `CREDLY_SEED_PASSWORD=123456`, a senha de desenvolvimento do seed.)*

### 2. Subir os serviços e aplicar os dados iniciais
Escolha uma das opções:

#### Opção A: Via Docker Compose (Recomendado)
```bash
# 1. Subir tudo: banco de dados, Redis, MongoDB, MinIO e a API (o serviço one-shot `migrate`
#    aplica o Alembic antes de api, worker e beat)
docker compose up -d --build

# 2. Carregar os dados de demonstração (super admin + 2 empresas de teste + 2 empresas fictícias
#    com 6 meses de viagens e despesas). Idempotente.
#    Exige CREDLY_SEED_PASSWORD no .env (o .env.example traz 123456, só para desenvolvimento).
docker compose --profile seed run --rm seed
```

As portas ficam publicadas somente em `127.0.0.1`: API `8000`, MinIO S3 `9000` (`MINIO_HOST_IP`), Console do MinIO `9001`, PostgreSQL `5433`, Redis `6379` e MongoDB `27017`. Para abrir a API (`API_HOST_IP`) ou o MinIO (`MINIO_HOST_IP`) a um celular físico, troque o valor por `0.0.0.0` no `.env`, apenas em rede confiável (veja "Upload privado de notas").

#### Opção B: Via `uv` / Python Local (Ambiente WSL ou Linux)
```bash
# 1. Instalar dependências
uv sync --locked

# 2. Subir a infraestrutura de apoio no Docker
docker compose up -d db redis mongo minio minio-init

# 3. Aplicar migrações e carregar os dados (os mesmos três passos do serviço `seed` do Compose)
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed
uv run --no-sync python -m app.db.seed_demo
uv run --no-sync python -m app.db.seed_notifications

# 4. Iniciar a API com hot-reload
uv run --no-sync uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### 3. Acessar o sistema
- **Swagger UI Interativo:** [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc:** [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Healthcheck:** [http://localhost:8000/health/ready](http://localhost:8000/health/ready)

---

## 🔑 Contas Pré-configuradas para Teste (Seed de Demonstração)

Com o Compose, todas as contas usam o valor de `CREDLY_SEED_PASSWORD` do `.env`, que no `.env.example` é **`123456`** (senha de desenvolvimento). O serviço `seed` exige a variável (falha se ela estiver vazia) e aplica esse valor a todos os usuários, inclusive os do seed de demonstração. Rodando `app.db.seed` fora do Compose, o padrão de desenvolvimento também é `123456`; rodando `seed_demo` sem `CREDLY_SEED_DEMO_PASSWORD`, a senha das contas Aurora e Boreal é `Credly@Demo2026`.

Com `CREDLY_ENVIRONMENT=production` (inclui a homologação), `app.db.seed` só roda com `CREDLY_SEED_PASSWORD` explícita, de 12+ caracteres e fora das senhas públicas acima; `app.db.seed_demo` e `app.db.seed_notifications` recusam rodar, salvo `CREDLY_ALLOW_DEMO_SEED=1` (com `CREDLY_SEED_DEMO_PASSWORD` forte).

| Papel | E-mail | Empresa | Permissões |
| :--- | :--- | :--- | :--- |
| **Colaborador** | `colaborador@aurora.example.com` | Aurora Engenharia (DEMO) | Abre viagens, anexa notas e envia para aprovação |
| **Gestor / Admin** | `admin@aurora.example.com` | Aurora Engenharia (DEMO) | Aprova/rejeita no Kanban, vê dashboard e previsão WMA e recalcula a previsão |
| **Financeiro** | `financeiro1@aurora.example.com` | Aurora Engenharia (DEMO) | Somente leitura: consulta as viagens de toda a empresa e o dashboard. Não aprova, não rejeita e não recalcula a previsão; o produto não tem módulo de pagamentos |
| **Admin Outro Tenant**| `admin@boreal.example.com` | Boreal Consultoria (DEMO) | Teste de isolamento multi-tenant (RLS) |
| **Super Admin** | `admin@credly.com` | Plataforma Global | Painel global de saúde e gerenciamento de tenants |

---

## 📚 Documentação Adicional para o Cliente
- 📖 **[Guia Completo do Usuário (Colaborador e Gestor)](docs/GUIA_DO_USUARIO.md):** Passo a passo visual de como abrir viagens, usar o OCR, aprovar no Kanban e interpretar projeções preditivas.
- 📋 **[Catálogo dos 87 Endpoints Swagger](docs/SWAGGER_ENDPOINTS.md):** Referência de todas as rotas, acesso por papel, parâmetros, schemas e códigos de status HTTP.

---

## Módulos e Funcionalidades do Produto

- **Autenticação & Sessão:** Login corporativo com Argon2id, JWT HS256, refresh token rotativo, logout com denylist no Redis e rate limiting contra força bruta (`429`).
- **Multi-Tenancy & Isolamento RLS:** Isolamento estrito de dados por empresa no PostgreSQL através de Row Level Security (RLS).
- **Gestão de Viagens & Despesas:** Fluxo completo de criação e planejamento de viagens, registro de despesas com avaliação automática de políticas e encerramento.
- **Motor de Políticas Corporativas:** Regras dinâmicas de teto por categoria, categorias não reembolsáveis, exigência de comprovantes e simulador de despesas sem persistência.
- **Inteligência Fiscal & OCR:** Reconhecimento óptico de caracteres com pré-processamento de imagem, extração semântica com LLM, persistência sanitizada no MongoDB, correção manual de notas pelo colaborador e consulta de NFC-e via SEFAZ.
- **Governança & Fluxo de Aprovação:** Painel Kanban de aprovação em tempo real, bloqueio de autoaprovação, aprovação em lote para viagens conformes, justificativa obrigatória na rejeição e trilha imutável de auditoria.
- **Dashboard Gerencial & IA Preditiva:** Visão analítica consolidada de gastos por categoria e mês, tempo médio de decisão e projeção de custos futuros calculada por Média Móvel Ponderada (WMA).
- **Privacidade & Conformidade LGPD:** Anonimização definitiva de colaboradores desligados, mascaramento automático de CPF em logs e respostas, e mapa de dados auditado.
- **Super Admin:** Painel global da plataforma para governança de tenants, monitoramento de saúde dos serviços e contagem de incidentes.
- **Acessibilidade Universal:** Padrão WCAG 2.1 AA com suporte completo a leitores de tela e navegação por teclado.

## Tecnologias

| Componente | Uso |
|---|---|
| Python 3.12 | runtime |
| FastAPI + Uvicorn | API HTTP e OpenAPI |
| SQLAlchemy 2 assíncrono + asyncpg | persistência |
| PostgreSQL 16 | banco relacional e RLS |
| Redis 7 | rate limit e denylist de refresh tokens |
| MongoDB 7 | texto do OCR sanitizado, trilha de auditoria das decisões e notificações in-app |
| Celery, Tesseract e OpenCV | worker do OCR das notas e agendamento (beat) das previsões |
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
│   ├── auth.py
│   ├── cnpj.py
│   ├── privacy.py          # mascaramento de CPF e dados pessoais
│   ├── entities/
│   └── nfce/
├── application/            # casos de uso, portas e erros
│   ├── auth.py             # login
│   ├── session.py          # refresh, logout e perfil
│   ├── tokens.py           # contrato e erros de token
│   ├── users.py
│   ├── invitations.py
│   ├── password_reset.py
│   ├── notifications.py
│   ├── approval_audit.py
│   ├── nfce/
│   └── use_cases/
├── infrastructure/         # adaptadores externos
│   ├── auth.py             # usuário no SQLAlchemy e Argon2
│   ├── rate_limit.py       # contador atômico no Redis
│   ├── session.py          # denylist e usuário por ID
│   ├── settings.py         # configuração por ambiente
│   ├── tokens.py           # JWT HS256
│   ├── health.py           # readiness: Postgres, MongoDB, Redis e MinIO
│   ├── nfce/               # consulta de NFC-e na SEFAZ
│   └── services/
├── presentation/http/      # FastAPI, schemas e dependencies (um router por assunto)
│   ├── auth.py
│   ├── password_reset.py
│   ├── dependencies.py
│   ├── routes.py           # rotas de sistema
│   ├── sprint3.py          # tenants, categorias e onboarding
│   ├── users.py
│   ├── invites.py
│   ├── policies.py
│   ├── trips.py
│   ├── uploads.py
│   ├── notifications.py
│   ├── analytics.py
│   └── super_admin_dashboard.py
├── core/
│   ├── security.py         # API pública de segurança
│   ├── object_storage.py   # MinIO/S3 e URLs pré-assinadas
│   └── middleware/         # RBAC, contexto de tenant e cabeçalhos de segurança
├── modules/                # regras de negócio por assunto
│   ├── analytics/          # dashboard e previsão WMA
│   ├── expenses/
│   ├── ocr/                # worker Celery
│   ├── policies/           # motor de políticas
│   └── auth/               # imports públicos legados
├── db/
│   ├── postgres/models.py  # modelos SQLAlchemy
│   ├── mongo/              # coleções do MongoDB
│   ├── repository.py       # repositório com escopo de tenant
│   ├── session.py          # pool e contexto RLS
│   ├── seed.py             # Super Admin, Empresa A/B e histórico
│   ├── seed_demo.py        # empresas de demonstração (DEMO)
│   └── seed_notifications.py
└── main.py                 # composition root
```

Nada de teste mora em `app/`: as rotas sintéticas dos testes de RBAC e de
multi-tenancy ficam em `tests/credly_test_support/`. `domain` e `application`
não importam FastAPI, SQLAlchemy, Redis ou bibliotecas criptográficas. `app/main.py` monta as implementações concretas e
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

Cole o valor gerado em `JWT_SECRET_KEY`. O `.env.example` traz o placeholder `change-me-...`, que sobe só em `development` (com aviso no log); com `CREDLY_ENVIRONMENT=test` ou `production` a aplicação recusa iniciar com ele. O arquivo deve ficar assim:

```env
JWT_SECRET_KEY=<cole-aqui-o-segredo-gerado-acima>
CREDLY_ENVIRONMENT=development
CREDLY_ACCESS_TOKEN_TTL_SECONDS=300
CREDLY_REFRESH_TOKEN_TTL_SECONDS=604800
CREDLY_DATABASE_URL=postgresql+asyncpg://credly:credly@localhost:5433/credly
CREDLY_APP_DATABASE_URL=postgresql+asyncpg://api_user:credly-app-dev@localhost:5433/credly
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
| `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` | janela em que o refresh imediatamente anterior ainda devolve o mesmo par já emitido (0 = rotação estrita, máx. 120) | `10` |
| `CREDLY_DATABASE_URL` | URL do PostgreSQL com a credencial do **dono** do schema: só migrations (`alembic`) e seed | montada pelas variáveis abaixo |
| `CREDLY_APP_DATABASE_URL` | URL do PostgreSQL com a credencial da **aplicação** (API, worker e beat): papel `api_user`, sem superusuário e sem BYPASSRLS. O `alembic upgrade head` define a senha dele a partir desta URL. Sem ela, só em `development`, a aplicação usa a credencial do dono com `SET ROLE api_user` (e avisa no log); com `CREDLY_ENVIRONMENT=production` ela se recusa a subir | vazio |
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
| `CREDLY_MONGO_URL` | conexão MongoDB (OCR, auditoria e notificações) | `mongodb://localhost:27017` |
| `CREDLY_MONGO_DB` | banco do MongoDB | `credly` |
| `CREDLY_CORS_ALLOWED_ORIGINS` | origens do painel e do app, separadas por vírgula | `http://localhost:8081,http://127.0.0.1:8081` |
| `CREDLY_FRONTEND_URL` | base do painel; o link de recuperação de senha é `<base>/redefinir-senha` | `http://localhost:5173` |
| `CREDLY_SEED_PASSWORD` | senha dos usuários do seed (12+ caracteres e fora das senhas públicas em produção) | `123456` |
| `CREDLY_ALLOW_DEMO_SEED` | libera `seed_demo` e `seed_notifications` com `CREDLY_ENVIRONMENT=production` (só homologação) | `False` |
| `CREDLY_PII_ENCRYPTION_KEYS` | LGPD: chaveiro `id:chave,id:chave` (32 bytes em base64 url-safe) que cifra CPF, telefone e chave PIX; a primeira cifra, todas decifram | obrigatória em `production`; em `development`/`test`, chave pública de desenvolvimento |
| `CREDLY_PII_BLIND_INDEX_KEY` | LGPD: chave do índice cego (HMAC) de CPF e chave PIX | obrigatória em `production` |
| `CREDLY_RETENTION_ENABLED` | LGPD: liga a tarefa diária de expurgo por prazo (Celery Beat) | `False` (nada é apagado) |
| `CREDLY_RETENTION_DRY_RUN` | LGPD: com `true` a tarefa só relata no log o que venceu | `True` |
| `CREDLY_RETENTION_*_DAYS` | LGPD: prazos em dias por tipo de dado (`DEACTIVATED_USER`, `RECEIPT`, `EXPIRED_TOKEN`, `AUDIT`, `PRIVACY_AUDIT`, `NOTIFICATION`); `0` desliga o tipo | `365`, `1825`, `30`, `1825`, `1825`, `730` |

Cifra de CPF, telefone e chave PIX, exportação do titular e expurgo por prazo: ver
`docs/lgpd/S6-03-mapa-de-dados.md` (seção "Operação"), inclusive a troca de chave.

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
> [`docs/homologacao.md`](docs/homologacao.md). Backup diário de Postgres, Mongo e MinIO, restauração e
> teste de restauração: [`docs/backup-restauracao.md`](docs/backup-restauracao.md).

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
     "email": "admin@empresaa.com",
     "password": "123456"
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
exatamente `Content-Type` e `Content-Length` de `required_headers`. A URL
pré-assinada só trava o tipo e o tamanho declarados; o conteúdo vem do cliente.
Por isso o app chama `POST /uploads/receipts/confirm` (corpo: `object_key`) depois
do `PUT` e antes de registrar a despesa: o servidor lê o arquivo, confere os magic
bytes (JPEG, PNG ou PDF) contra o tipo declarado e, se não bater, apaga o objeto
do armazenamento e responde 422. O worker de OCR faz a mesma conferência antes de
ler qualquer nota, e o SHA-256 do arquivo (calculado no servidor) fica em
`receipt.content_sha256`.

Para exibir a nota, o app chama `POST /uploads/receipts/read` com `object_key` no
corpo e recebe uma URL de leitura com a mesma expiração curta. O colaborador só lê
as notas das próprias viagens; admin e financeiro do tenant leem as do tenant. Para
quem não pode (nota de outro colaborador, de outro tenant, sem comprovante
vinculado ou inexistente) a resposta é a mesma: 404. A chave não fica no caminho ou
na query string, evitando exposição em access logs. O backend também rejeita nomes
arbitrários: apenas chaves no formato emitido pelo próprio serviço
(`{tenant_id}/receipts/{uuid}.jpg|png|pdf`) podem receber URL de leitura.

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

### Viagem, despesa offline e idempotência

O aplicativo envia `idempotency_key` UUID em `POST /trips` e em
`POST /trips/{trip_id}/expenses`. Na abertura da viagem a chave fica vinculada
ao colaborador do tenant: repetir os mesmos dados devolve a viagem original com
`200 OK` e `Idempotency-Replayed: true`; reutilizar a chave com outros dados
responde `409`. Na despesa, a chave é única dentro do tenant e a repetição
devolve a despesa original com o mesmo cabeçalho, sem reavaliar a política nem
criar outra despesa. A primeira gravação de cada recurso responde `201 Created`.

O upload aceita a mesma chave em `POST /uploads/receipts`. Repetições geram a
mesma `object_key`, evitando arquivos órfãos quando a conexão cai depois do
upload. O backend obtém tenant e colaborador exclusivamente do JWT, valida que
a viagem pertence ao usuário, exige viagem aberta e usa categorias ativas do
tenant. A resposta da despesa contém o resultado real do motor de políticas.

### Processamento e Persistência de OCR

O [contrato de persistência e leitura](docs/s5-03-ocr-persistence.md) documenta a integração com o worker, os estados e a consulta autenticada `GET /expenses/{expense_id}/ocr`.

Como o worker lê a nota:

- **Tesseract:** `--psm` configurável (`CREDLY_OCR_TESSERACT_PSM`, padrão 6; o padrão do Tesseract, 3, perdeu o total em 20 de 20 notas do seed). Se a leitura não achar um total com valor, tenta os modos de reserva (`CREDLY_OCR_TESSERACT_FALLBACK_PSMS`, padrão `11,3`).
- **PDF:** texto embutido primeiro; sem ele, as páginas são rasterizadas e passam no OCR. Só as primeiras `CREDLY_OCR_PDF_MAX_PAGES` páginas (5) e arquivos até `CREDLY_OCR_PDF_MAX_BYTES` (10 MB); PDF corrompido ou grande demais vira `falhou` sem repetição.
- **LLM sem inventar:** valor, CNPJ e data só são aceitos se aparecerem no texto do OCR; senão o campo fica vazio, com o alerta `valor_nao_encontrado_no_texto`, `cnpj_nao_encontrado_no_texto` ou `data_nao_encontrada_no_texto`, e a despesa vai para `revisar`. O CNPJ ainda precisa fechar o dígito verificador (senão fica vazio com `cnpj_invalido_digito_verificador`). A data é procurada nos formatos numéricos comuns (`08/11/2026`, `08-11-26`, `2026-11-08`); datas por extenso ("8 nov 2026") não são reconhecidas e caem em revisão manual. O texto da nota segue ao modelo como dado não confiável (entre marcas), a resposta é validada contra um esquema estrito (campos extras são descartados) e texto com instruções ao modelo gera `possivel_injecao_prompt` e revisão.
- **Job perdido:** a tarefa `ocr.requeue_stalled_receipts` (Celery Beat, a cada `CREDLY_OCR_REQUEUE_INTERVAL_SECONDS`, 300) reenfileira notas `pendente`/`processando` paradas há mais de `CREDLY_OCR_REQUEUE_AFTER_MINUTES` (10), até `CREDLY_OCR_REQUEUE_MAX_ATTEMPTS` (3) vezes; depois a nota vira `falhou`. Exige o serviço `beat` no ar.

### Fluxo de Aprovação de Viagens e Despesas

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

Uma viagem é **conforme** (apta à aprovação em lote) quando todas as
despesas têm `policy_status = conforme`, nenhuma foi rejeitada e nenhuma está em
`revisar` ou com a nota no OCR. O lote é parcial por regra de negócio: as
viagens aptas são aprovadas e as demais voltam com `code` (`nao_encontrada`,
`propria_viagem`, `fora_da_fila` ou `nao_conforme`) e motivo. Para falha de
infraestrutura vale tudo ou nada: se a auditoria falhar, nenhuma é aprovada
(`503`). Cada aprovação gera sua auditoria com o mesmo `batch_id` e a
notificação ao dono.

### Notificações de Aprovação e Resumos

Os eventos de envio e decisão de viagens geram notificações com o resumo consolidado por
categoria (total e quantidade de despesas):

| Evento | Quem recebe | In-app | E-mail |
|---|---|---|---|
| Viagem enviada para aprovação | `admin` ativos do tenant, menos o dono | sim | sim |
| Viagem aprovada ou rejeitada (com motivo) | dono da viagem | sim | sim |
| Despesa aprovada ou rejeitada (com motivo) | dono da viagem | sim | não, para não gerar spam na aprovação em lote |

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
| GET | `/health/ready` | não | prontidão: confere Postgres, MongoDB, Redis e MinIO e responde `503` se algum falhar |

### Rotas de autenticação

| Método | Rota | Autenticação | Resultado |
|---|---|---|---|
| POST | `/auth/login` | e-mail e senha | access e refresh tokens (app) |
| POST | `/auth/refresh` | refresh no body | novo par access + refresh (rotação) |
| POST | `/auth/logout` | refresh no body | 204 e revogação da sessão |
| POST | `/auth/browser/login` | e-mail e senha | access token; refresh em cookie httpOnly (painel) |
| POST | `/auth/browser/refresh` | cookie + `X-CSRF-Token` | access token; cookie rotacionado (painel) |
| DELETE | `/auth/browser/refresh` | cookie + `X-CSRF-Token` | 204, sessão revogada e cookies apagados (painel) |
| GET | `/auth/me` | Bearer access token | perfil do usuário atual |
| POST | `/auth/password/forgot` | e-mail no body | 202 com a mesma mensagem exista ou não a conta; o link chega por e-mail |
| POST | `/auth/password/reset` | token e nova senha no body | 204 e senha redefinida; token inválido, expirado ou usado volta 400 |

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

O logout é idempotente e retorna 204. Ele revoga a **sessão** inteira: o refresh
token e os access tokens do mesmo login (claim `sid`) passam a retornar 401 na
hora, não só depois dos cinco minutos de validade. Outros logins do mesmo
usuário não são afetados. A checagem é um `EXISTS` no Redis por requisição
autenticada; se o Redis cair, as rotas autenticadas respondem 503.

O refresh token é de uso único: cada `POST /auth/refresh` devolve um novo par
(`access_token` e `refresh_token`) e o token enviado deixa de valer. Reapresentar
um refresh token já trocado indica cópia e revoga a sessão toda, inclusive o
token mais novo, com uma exceção para a rede instável: se a resposta da troca se
perdeu, repetir a chamada com o **mesmo** refresh token, até
`CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos depois da primeira (padrão 10),
devolve exatamente o mesmo par já emitido, sem criar um terceiro. A tolerância
vale só para o token imediatamente anterior e só enquanto o novo não foi usado:
depois da janela, ou com um token mais antigo, reapresentar um refresh token já
trocado derruba a sessão (401). Com a janela em 0 a rotação é estrita. Mesmo
assim, quem chama deve guardar o `refresh_token` da resposta e serializar as
renovações: a repetição é um socorro para resposta perdida, não um modo de
renovar em paralelo.

#### Login: bloqueio por IP e por conta

O IP é bloqueado por 15 minutos após 5 falhas; um login bem-sucedido não zera
esse contador (as falhas podem ter sido contra outras contas). Além disso, cada
conta (e-mail + tenant, existente ou não) tem um contador próprio somando todos
os IPs: a partir de `CREDLY_LOGIN_ACCOUNT_ATTEMPTS` falhas (10) a conta fica
bloqueada por 30 s, dobrando a cada nova falha até 15 min. O bloqueio é
consultado antes da senha, então nem a senha certa passa durante o backoff, e a
resposta (429 com `Retry-After`) é a mesma para conta inexistente. Só a senha
correta zera as falhas da conta. O limite por conta fica acima do por IP para
que um único IP não consiga trancar a conta de outra pessoa sozinho.

#### Painel: refresh token em cookie httpOnly

O painel usa `/auth/browser/*` e nunca vê o refresh token: `login` e `refresh`
gravam o cookie `credly_refresh` (httpOnly, `Secure`, `SameSite=Strict`, path
restrito à rota de refresh, por padrão `/api/auth/browser/refresh`; ajuste com
`CREDLY_AUTH_REFRESH_COOKIE_PATH` se a API não ficar atrás de `/api`). Com
`remember_me` os cookies duram o TTL do refresh token, sem ele são cookies de
sessão. O cookie legível `credly_csrf` traz um HMAC da sessão que o painel
devolve no cabeçalho `X-CSRF-Token` em `POST` e `DELETE /auth/browser/refresh`;
sem ele a resposta é 403 e o refresh token não é consumido. O painel e a API
precisam ser same-origin (`/api` no mesmo host), pois `SameSite=Strict` e
`allow_credentials=False` valem para esse arranjo.

Se a resposta de `POST /auth/browser/refresh` se perder (a rede caiu depois de o
servidor rotacionar), o navegador ainda tem o cookie antigo: repita a chamada
com o mesmo cookie e o mesmo `X-CSRF-Token`, quantas vezes precisar, até
`CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos (padrão 10) depois da
primeira. A resposta traz o mesmo `access_token` e reescreve os mesmos cookies já
emitidos, sem criar um par novo; CSRF errado continua dando 403 e não consome
nada. A tolerância vale só para o cookie imediatamente anterior e só enquanto o
novo não foi usado. Depois da janela, ou com um cookie mais antigo, reusar um
refresh token já trocado derruba a sessão inteira (401, cookies apagados) e o
usuário precisa entrar de novo.

### Rotas de testes de segurança

Os routers usados pelos testes de RBAC e multi-tenancy ficam em
`tests/credly_test_support/` e não são registrados pela aplicação. Os próprios testes
os incluem em instâncias isoladas; portanto, rotas sintéticas de teste não existem
em `app/`, na API de produção nem no OpenAPI.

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

Os papéis são os do enum do banco: `colaborador`, `financeiro`, `admin` e
`super_admin`. O "gestor" da interface e dos documentos é o `admin` (quem aprova
e rejeita viagens); não existe papel `gestor`, e um token com `role: gestor` é
recusado (401) na validação das claims.

O isolamento usa quatro camadas:

1. `set_tenant_context` extrai o `tenant_id` da identidade autenticada e o
   guarda em uma `ContextVar` durante a requisição.
2. `BaseRepository` adiciona escopo de tenant, substitui `tenant_id` recebido
   pelo cliente e retorna 404 para IDs fora do escopo.
3. O pool SQLAlchemy configura `app.current_tenant` no PostgreSQL.
4. As policies RLS das tabelas multi-tenant aplicam o mesmo limite no banco e o
   check-in limpa contexto e role antes de devolver a conexão ao pool.

Consultas globais devem usar um caminho explícito de super admin e registrar o
motivo em auditoria. Tabelas multi-tenant devem possuir índices compostos
iniciados por `tenant_id`.

## Banco de dados e migrations

Modelos atuais:

- `Tenant`: UUID, nome, CNPJ único, plano e data de criação;
- `User`: UUID, tenant, nome, e-mail, hash de senha, role, CPF, telefone,
  departamento, gestor, chave Pix, estado ativo e data de criação.
- `Trip`: tenant, colaborador, cidade de origem, período e status
  (`aberta`, `aguardando_aprovacao`, `aprovada` ou `rejeitada`; `encerrada` é
  legado e as migrations a convertem);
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

A cadeia canônica fica em `alembic/versions/`, e `alembic.ini` aponta para
`alembic`. As migrations usam RLS e outros recursos que só existem no PostgreSQL.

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

Os testes de isolamento de tenants e RLS usam PostgreSQL real, migrations, RLS e o seed.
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

## Motor e Regras de Políticas de Reembolso

Administradores de tenant gerenciam políticas e regras corporativas pelos endpoints
`/policies` e `/policies/{policy_id}/rules`. O `tenant_id` vem exclusivamente do
access token validado; tentativas de acesso a recursos de outro tenant retornam `404`.

As regras aceitam `limite_por_despesa`, `limite_por_dia` e `teto_por_viagem`.
Os valores são positivos, em BRL e têm no máximo duas casas decimais. O banco de dados
garante, por índice único parcial, que cada tenant tenha no máximo uma política
ativa vigente.

Cada regra referencia uma categoria real do mesmo cadastro usado pelo tenant, protegida por chave estrangeira; não há catálogo simulado no backend.

### Engine e Versionamento Imutável de Políticas

O motor de políticas suporta regras de `comprovante_obrigatorio` e `categoria_nao_reembolsavel`. A função pura `evaluate(expense, trip_expenses, policy)` em `app/modules/policies/engine.py` avalia as despesas e grava os campos persistentes `policy_status` e `policy_reasons` na tabela `expense`.

Ao editar uma política ativa ou suas regras, a API preserva a versão anterior intacta, cria uma nova versão ativa e copia seu conjunto de regras. A versão aplicável a uma despesa é consultada por `vigente_desde <= expense_date`; a rota de consulta é `GET /policies/effective?expense_date=AAAA-MM-DD`. Versões históricas são estritamente imutáveis.

### Simulador de Políticas de Despesa

O endpoint `POST /policies/{policy_id}/simulate` (somente Admin) avalia uma despesa
hipotética contra a política informada e devolve `status`, `reasons`,
`warnings`, `violations` e `persisted: false`. A rota usa a mesma conversão de
política (`policy_input_from`) e a mesma função de avaliação (`evaluate`), garantindo resultado 100% idêntico ao fluxo real sem gravar nem auditar dados.

## Gestão Cadastral da Empresa

Os endpoints `GET /tenants/me` e `PATCH /tenants/me` (somente Admin do tenant) consultam e editam os dados da empresa do usuário autenticado; o `tenant_id` é resolvido exclusivamente pelo token JWT. O Admin pode alterar a razão social (`name`); campos sensíveis como `cnpj`, `plan` ou `status` são protegidos contra modificação direta. O Super Admin utiliza `PATCH /tenants/{tenant_id}` para governança global de nome, CNPJ ou plano com validação estrita.

## Gestão de Usuários e Colaboradores

O Admin lista, convida, edita e desativa colaboradores e gestores exclusivamente no tenant indicado pelo JWT. O sistema garante que permissões elevadas como `super_admin` não possam ser criadas fora de seus escopos específicos e bloqueia cruzamento de dados entre empresas.

### Contrato de Viagens e Despesas

O contrato detalhado das rotas de viagens, despesas, envio de notas fiscais e encerramento está documentado em [`docs/contrato-s4-viagens-despesas.md`](docs/contrato-s4-viagens-despesas.md).

## Leitura e Validação de NFC-e via SEFAZ

Comprovantes fiscais contendo QR Code têm seus dados consultados diretamente do portal da SEFAZ correspondente ao estado de emissão. Caso a nota não possua QR Code ou ocorra indisponibilidade no portal fiscal, o sistema aciona automaticamente o pipeline de OCR tradicional para extração inteligente. O fluxo completo está descrito em [`docs/s5-11-qrcode-nfce.md`](docs/s5-11-qrcode-nfce.md).

## Garantia de Isolamento Multi-Tenant

O Credly foi concebido com arquitetura multi-tenant nativa. Além da validação em camada de aplicação no FastAPI, o PostgreSQL aplica **Row Level Security (RLS)** em todas as tabelas de negócio, isolando tenants no próprio motor do banco de dados. Testes automatizados de regressão cross-tenant validam que requisições de uma empresa jamais tenham visibilidade sobre viagens, despesas, comprovantes ou dashboards de outra.

---

## Resumo Executivo das Funcionalidades Integradas

A plataforma reúne as capacidades abaixo em um único release:

### 1. Inteligência Fiscal, Submissão e Governança
- **Processamento de Comprovantes:** Processamento em fila de notas fiscais com persistência de status (`processando`, `validado`, `revisar`), metadados e rastreamento.
- **Correção Manual pelo Colaborador:** Interface para ajuste fino de campos quando o OCR tiver baixa confiança, reavaliando as políticas instantaneamente.
- **Submissão de Relatórios de Viagem:** Transição segura de status da viagem de `aberta` para `aguardando_aprovacao`, com validação de despesas e bloqueio de notas pendentes.
- **Decisão e Auditoria:** Endpoints de aprovação e rejeição para gestores com registro obrigatório de justificativa e trilha de auditoria imutável.
- **Aprovação em Lote:** Capacidade de aprovação atômica em lote de viagens 100% conformes com as políticas corporativas.
- **Notificações:** Disparos in-app e por e-mail para colaboradores e gestores nos marcos de submissão e decisão.
- **Integração NFC-e:** Consulta direta à SEFAZ via QR Code com fallback para OCR.

### 2. Segurança, LGPD, Analytics e Predição
- **Segurança de Uploads:** Validação do tipo real do arquivo pelos *magic bytes* (JPEG `\xff\xd8\xff`, PNG `\x89PNG` e PDF `%PDF-`) em `POST /uploads/receipts/confirm` e antes do OCR, com remoção do arquivo recusado do armazenamento; leitura da nota restrita ao dono (colaborador) ou a admin/financeiro do tenant; SHA-256 do arquivo calculado no servidor; sanitização contra *path traversal* e cabeçalhos de segurança HTTP.
- **Conformidade LGPD:** Mascaramento automático de CPF em logs e respostas de OCR, e endpoint de anonimização definitiva de colaboradores desligados (`POST /users/{id}/anonymize`).
- **Base de Demonstração Realista:** Script `seed_demo.py` totalmente idempotente, gerando múltiplos tenants com usuários de todos os papéis, categorias de despesas, políticas de reembolso ativas e 6 meses de histórico de viagens.
- **Dashboard Gerencial:** Visão consolidada de despesas por categoria e mês, fila de aprovação e tempo médio decorrido até a decisão do gestor.
- **Análise Preditiva de Custos:** Algoritmo estatístico preditivo baseado em Média Móvel Ponderada (WMA) para projetar os gastos dos próximos meses e apoiar o planejamento financeiro.
- **Governança Global (Super Admin):** Painel executivo consolidado com indicadores de saúde, volume global e gestão do ciclo de vida de tenants.

---

## Rodando sem Docker, com SQLite

Atalho só para desenvolvimento local: o seed cria as tabelas sozinho no SQLite
(`create_all`), sem Alembic, porque as migrations do Alembic são do PostgreSQL. Com
SQLite a API sobe e o login funciona, e o rate limit e a denylist caem para memória se
o Redis estiver fora (só nesse modo). O SQLite **não** aplica RLS:
o isolamento entre empresas fica só na camada da aplicação, então não use esse modo para
validar isolamento (use o PostgreSQL, veja "Testes"). Fluxos que dependem de Redis,
MongoDB e MinIO (notas, OCR, auditoria e notificações) e o `/health/ready` ficam
indisponíveis sem esses serviços.

### Linux / WSL (Bash)

```bash
# 1. Variáveis de ambiente (JWT_SECRET_KEY vem do .env; veja "Configuração")
export CREDLY_DATABASE_URL="sqlite+aiosqlite:///credly_dev.db"

# 2. Criar as tabelas e carregar o seed base (Super Admin, Empresa A e Empresa B)
uv run --no-sync python -m app.db.seed

# 3. Iniciar o servidor
uv run --no-sync uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### Windows (PowerShell)

```powershell
$env:CREDLY_DATABASE_URL="sqlite+aiosqlite:///credly_dev.db"
uv run --no-sync python -m app.db.seed
uv run --no-sync uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Acesse a documentação interativa Swagger em: **`http://127.0.0.1:8000/docs`**.
