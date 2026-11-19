# Ambiente de homologação (S6-07)

Critério de aceite: API, painel e serviços (Postgres, MongoDB, Redis, S3) no ar
em uma URL acessível ao cliente; app instalável por build de teste.

O ambiente roda em qualquer servidor Linux com Docker Engine e Docker Compose
v2, a partir de `docker-compose.homolog.yml`. O painel e o build de teste do app
vivem no repositório `credly-web` (ver `docs/homologacao-web.md` de lá).

## Arquitetura

```text
                 Internet (HTTPS, Let's Encrypt)
                              │
               ┌──────────────┴───────────────┐
               │ caddy  :80 → :443 (único com │
               │        porta publicada)      │
               └──────┬──────────────┬────────┘
   https://HOMOLOG_DOMAIN            https://S3_DOMAIN
   ├── /api/*  → api:8000 (sem /api)  └── minio:9000 (só a porta S3)
   └── /*      → painel:80
                      rede "edge"
 ─────────────────────────────────────────────────────────────
                      rede "data" (internal: sem saída nem porta no host)
   api ──► db (Postgres 16)   mongo (MongoDB 7, auth)
       ──► redis (Redis 7, senha)   minio (bucket privado)
   worker (Celery: OCR e QR code da NFC-e)    beat (Celery Beat: previsões 02:00 UTC)
   migrate (one-shot: alembic upgrade head)   minio-init (one-shot: bucket)
   seed (sob demanda, profile "seed")
```

- **Painel e API são same-origin.** O painel chama `/api`, e o Caddy repassa
  `/api/*` à API **removendo o prefixo**, exatamente como o proxy do Vite em dev
  (`rewrite: path.replace(/^\/api/, '')`). A API não precisa de CORS para o
  painel; o app nativo não usa CORS.
- **S3 público só para URLs pré-assinadas.** O app faz o `PUT` do comprovante
  direto no MinIO, então a porta S3 é publicada pelo Caddy em `S3_DOMAIN`. O
  bucket é privado (`mc anonymous set none`), o console do MinIO fica desligado
  (`MINIO_BROWSER=off`) e o CORS do MinIO libera apenas a origem do painel.
- **Swagger desligado.** `CREDLY_ENVIRONMENT=production` desativa `/docs`,
  `/redoc` e `/openapi.json`.
- **IP do cliente.** O Uvicorn roda com `--proxy-headers --forwarded-allow-ips *`;
  é seguro porque só o Caddy alcança a porta 8000, e mantém o rate limit de
  login por IP real em vez do IP do proxy.

### Imagens

| Serviço | Imagem | Origem |
|---|---|---|
| api, worker, beat, migrate, seed | `ghcr.io/oficina-cc-2026-2/credly-server:homolog` | `Dockerfile` |
| minio, minio-init | `ghcr.io/oficina-cc-2026-2/credly-minio:homolog` | `docker/minio/Dockerfile` |
| painel | `ghcr.io/oficina-cc-2026-2/credly-web:homolog` | `credly-web/Dockerfile` |
| caddy, db, mongo, redis | oficiais (`caddy:2.10-alpine`, `postgres:16-alpine`, `mongo:7-jammy`, `redis:7-alpine`) | Docker Hub |

O MinIO continua compilado da fonte: as imagens oficiais deixaram de ser
distribuídas publicamente (`minio/minio` não existe mais no Docker Hub e
`quay.io/minio/minio` exige autenticação). O workflow publica a imagem compilada
no GHCR, então o servidor não compila Go.

### Health

- `GET https://HOMOLOG_DOMAIN/api/health`: liveness, sempre `{"status":"healthy"}`.
- `GET https://HOMOLOG_DOMAIN/api/health/ready`: readiness. Pinga Postgres,
  MongoDB, Redis e MinIO; responde `200 {"status":"ready","checks":{...}}` ou
  `503` com o serviço que falhou marcado como `"error"`. É o healthcheck do
  container da API.

## Variáveis

Todas ficam em `.env.homolog` **no servidor** (modelo comentado em
`.env.homolog.example`). Gere segredos com `openssl rand -hex 32`; use hex,
porque as senhas entram em URLs de conexão.

| Variável | Uso |
|---|---|
| `HOMOLOG_DOMAIN` | Painel e API (`/api`). Ex.: `homolog.<dominio>` |
| `S3_DOMAIN` | Porta S3 do MinIO. Ex.: `s3.homolog.<dominio>` |
| `ACME_EMAIL` | Contato do Let's Encrypt |
| `HTTP_PORT`, `HTTPS_PORT` | Portas do Caddy no host (padrão 80/443) |
| `CREDLY_API_IMAGE`, `CREDLY_MINIO_IMAGE`, `CREDLY_WEB_IMAGE` | Imagens; troque `:homolog` por `:sha-<commit>` para fixar/rollback |
| `JWT_SECRET_KEY` | Segredo do JWT (≥ 32 bytes) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Dono do banco |
| `MONGO_ROOT_USER`, `MONGO_ROOT_PASSWORD`, `CREDLY_MONGO_DB` | MongoDB com autenticação |
| `REDIS_PASSWORD` | Redis com `requirepass` |
| `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `CREDLY_OBJECT_STORAGE_BUCKET` | MinIO e credenciais de assinatura da API |
| `CREDLY_SEED_PASSWORD` | Senha dos usuários do seed (≥ 12 caracteres; o seed recusa senha fraca em produção) |
| `CREDLY_SEED_COMMAND` | Comando do seed (padrão `python -m app.db.seed`) |
| `CREDLY_LLM_*` | OCR/LLM; vazios na homologação (ver Limitações) |

O Compose deriva o resto: URLs de conexão, `CREDLY_OBJECT_STORAGE_ENDPOINT=https://S3_DOMAIN`,
`CREDLY_CORS_ALLOWED_ORIGINS=https://HOMOLOG_DOMAIN` e
`CREDLY_INVITATION_ACCEPTANCE_URL=https://HOMOLOG_DOMAIN/accept-invite`.

## Como subir pela primeira vez

1. **DNS**: registros A (e AAAA, se houver IPv6) de `HOMOLOG_DOMAIN` e
   `S3_DOMAIN` para o IP do servidor. Portas 80 e 443 (TCP e UDP) abertas.
2. **Servidor**: Docker Engine + Compose v2 e um usuário de deploy no grupo
   `docker`. Crie o diretório e o `.env.homolog`:

   ```bash
   sudo mkdir -p /opt/credly-homolog && sudo chown "$USER" /opt/credly-homolog
   cd /opt/credly-homolog
   # copie .env.homolog.example para .env.homolog e preencha
   chmod 600 .env.homolog
   ```

3. **Primeiro deploy**: rode o workflow (seção seguinte) ou, manualmente, copie
   `docker-compose.homolog.yml` e `deploy/homolog/Caddyfile` para o diretório e:

   ```bash
   docker login ghcr.io   # só se os pacotes do GHCR forem privados
   docker compose -f docker-compose.homolog.yml --env-file .env.homolog pull
   docker compose -f docker-compose.homolog.yml --env-file .env.homolog up -d --no-build --wait
   ```

   A ordem é garantida pelos `depends_on`: bancos saudáveis → `migrate` e
   `minio-init` concluídos → API saudável → Caddy.

4. **Dados de demonstração** (opcional, idempotente):

   ```bash
   docker compose -f docker-compose.homolog.yml --env-file .env.homolog run --rm seed
   ```

   Cria o super admin `admin@credly.com` e, para as Empresas A e B, admin,
   financeiro e colaborador (ver README, "Usuários do seed"), todos com a
   senha `CREDLY_SEED_PASSWORD`. Quando o S6-05 for integrado, defina
   `CREDLY_SEED_COMMAND="python -m app.db.seed_demo"`; o serviço já repassa a
   mesma senha em `CREDLY_SEED_DEMO_PASSWORD`.

Para subir tudo localmente, sem domínio, use `HOMOLOG_DOMAIN=homolog.localhost`
e `S3_DOMAIN=s3.homolog.localhost`: o Caddy emite certificados da CA interna
para `*.localhost` e `docker compose ... build` gera as imagens a partir do
código (a do painel: `docker build -t ghcr.io/oficina-cc-2026-2/credly-web:homolog .`
no `credly-web`).

## Deploy

Workflow `.github/workflows/homolog.yml`, disparo manual em
*Actions → Deploy homologação (S6-07) → Run workflow*:

1. builda e publica `credly-server` e `credly-minio` no GHCR com as tags
   `homolog` e `sha-<commit>`;
2. copia `docker-compose.homolog.yml` e o `Caddyfile` para o servidor via SSH;
3. faz `pull` e `up -d --wait` (as migrations rodam no `migrate`);
4. confere `https://HOMOLOG_DOMAIN/api/health/ready`.

O painel é publicado e atualizado pelo workflow equivalente do `credly-web`.

| Configuração (environment `homolog` do repositório) | Tipo |
|---|---|
| `HOMOLOG_SSH_HOST`, `HOMOLOG_SSH_USER` | secret |
| `HOMOLOG_SSH_KEY` (chave privada do usuário de deploy) | secret |
| `HOMOLOG_SSH_KNOWN_HOSTS` (saída de `ssh-keyscan <host>`) | secret |
| `HOMOLOG_PATH` (padrão `/opt/credly-homolog`) | variable |
| `HOMOLOG_DOMAIN` (para o teste final de health) | variable |

Permissões: o workflow usa o `GITHUB_TOKEN` com `packages: write`. Na
organização, *Settings → Actions → General → Workflow permissions* precisa
permitir isso, e cada pacote do GHCR precisa dar acesso de escrita ao
repositório (*Package settings → Manage Actions access*) se ele tiver sido
criado por outro repositório. O mesmo token faz o `docker login` temporário no
servidor durante o deploy.

O GitHub só oferece "Run workflow" para workflows presentes na branch padrão
(`main`). Enquanto este arquivo estiver só em `merge-Sprint-4`, faça o primeiro
deploy manualmente (passo 3 acima) ou leve o workflow para a branch padrão.

**Rollback**: no `.env.homolog`, fixe `CREDLY_API_IMAGE=...:sha-<commit anterior>`
e rode `up -d --no-build`.

## Resetar os dados

```bash
cd /opt/credly-homolog
C="docker compose -f docker-compose.homolog.yml --env-file .env.homolog"
$C down
docker volume rm credly-homolog_postgres_data credly-homolog_mongo_data \
  credly-homolog_redis_data credly-homolog_minio_data
$C up -d --no-build --wait     # recria schema e bucket
$C run --rm seed               # opcional
```

Não remova `caddy_data` (evite `down -v`): ele guarda os certificados, e
reemiti-los repetidamente esbarra no limite do Let's Encrypt. As credenciais do
Mongo só são aplicadas quando o volume é criado; para trocá-las, resete
`mongo_data`.

## Limitações conhecidas

- **Conexão do Postgres.** A API conecta com o usuário dono (`POSTGRES_USER`),
  igual ao Compose de desenvolvimento. O RLS é aplicado porque o engine de
  `app/db/session.py` faz `SET ROLE api_user` em cada conexão. Conectar a API
  inteira como `api_user` foi testado e **quebra o login**: `find_by_email` lê
  a tabela `"user"` (com `FORCE ROW LEVEL SECURITY`) sem tenant no contexto, e
  todo login responde 401. Mudar isso exige ajustar o código de autenticação.
- **OCR e previsões.** O `worker` (OCR com Tesseract e leitura do QR code da
  NFC-e na SEFAZ) e o `beat` (recálculo diário das previsões) sobem com o
  restante do Compose. A extração estruturada por LLM só roda se
  `CREDLY_LLM_BASE_URL`, `CREDLY_LLM_API_KEY` e `CREDLY_LLM_MODEL` estiverem
  preenchidas; vazias, as notas sem QR code legível terminam com
  `ocr_status: "falhou"` depois de 3 tentativas. Confira com
  `docker compose ... logs worker beat`.
- **Endpoints S3.** A API assina as URLs com `https://S3_DOMAIN`, o mesmo host
  que o app usa no `PUT`. O worker lê o comprovante por
  `CREDLY_OBJECT_STORAGE_INTERNAL_ENDPOINT` (`http://minio:9000`).

## Checklist do critério de aceite

- [ ] `https://HOMOLOG_DOMAIN/` abre o painel e um deep-link (ex.: `/login/admin-financeiro`) também
- [ ] `https://HOMOLOG_DOMAIN/api/health/ready` responde `200` com os quatro checks `ok`
- [ ] Login no painel com um usuário do seed
- [ ] `https://HOMOLOG_DOMAIN/api/docs` responde `404` (Swagger desligado)
- [ ] `https://S3_DOMAIN/<bucket>/` responde `403` (bucket privado)
- [ ] Nenhuma porta além de 80/443 aberta: `docker compose ... ps` mostra portas só no `caddy`
- [ ] App de homolog instalado pelo APK do workflow do `credly-web`: login, abrir
      viagem, enviar foto de comprovante e registrar despesa
