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
   worker (Celery: OCR e QR code da NFC-e)    beat (Celery Beat: previsões 02:00 UTC, OCR parado a cada 5 min)
   volume-init (one-shot, o primeiro: dono dos volumes de dados; sem rede)
   migrate (one-shot: alembic upgrade head)   minio-init (one-shot: bucket + usuários)
   db-init / mongo-init (one-shot: usuários de serviço dos bancos)
   backup (backup diário de Postgres, Mongo e MinIO; ver docs/backup-restauracao.md)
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
| api, worker, beat, migrate, seed | `ghcr.io/oficina-cc-2026-2/credly-server:sha-<commit>` | `Dockerfile` |
| minio, minio-init | `ghcr.io/oficina-cc-2026-2/credly-minio:sha-<commit>` | `docker/minio/Dockerfile` |
| painel | `ghcr.io/oficina-cc-2026-2/credly-web:homolog` | `credly-web/Dockerfile` |
| backup | `ghcr.io/oficina-cc-2026-2/credly-backup:sha-<commit>` | `docker/backup/Dockerfile` |
| caddy, db, mongo, redis | oficiais (`caddy:2.10-alpine`, `postgres:16-alpine`, `mongo:7-jammy`, `redis:7-alpine`) | Docker Hub |
| volume-init | `alpine:3.22` (a mesma base das imagens do MinIO e do backup) | Docker Hub |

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
| `CREDLY_API_IMAGE`, `CREDLY_MINIO_IMAGE`, `CREDLY_BACKUP_IMAGE`, `CREDLY_WEB_IMAGE` | Imagens; API, MinIO e backup usam obrigatoriamente `:sha-<commit>` no workflow para permitir rollback exato |
| `JWT_SECRET_KEY` | Segredo do JWT (≥ 32 bytes) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Dono do banco: só `migrate` e `seed` usam |
| `POSTGRES_APP_PASSWORD` | Senha do papel `api_user`, com o qual API, worker e beat conectam (obrigatória) |
| `CREDLY_PII_ENCRYPTION_KEYS`, `CREDLY_PII_BLIND_INDEX_KEY` | LGPD: chaveiro de cifra (`id:chave,id:chave`, 32 bytes em base64 url-safe) de CPF, telefone e chave PIX e chave do índice cego. Obrigatórias: sem elas o `migrate` e a API não sobem. Têm de existir no `.env.homolog` antes do primeiro `up` com esta versão; perdê-las torna esses dados irrecuperáveis (guarde uma cópia fora do servidor). Troca de chave: `docs/lgpd/S6-03-mapa-de-dados.md` |
| `CREDLY_RETENTION_ENABLED`, `CREDLY_RETENTION_DRY_RUN`, `CREDLY_RETENTION_*_DAYS` | LGPD: expurgo por prazo (tarefa diária do `worker`). Desligado (`false`) e em simulação (`true`) por padrão; os prazos padrão são sugestões a validar com o DPO antes de ligar |
| `CREDLY_METRICS_TOKEN` | Token do `GET /metrics` (Prometheus, `Authorization: Bearer`). Mínimo de 16 caracteres; vazio desliga o endpoint. O Caddy não publica `/api/metrics`: colete de dentro da rede (`api:8000/metrics`) |
| `CREDLY_SENTRY_DSN`, `CREDLY_SENTRY_TRACES_SAMPLE_RATE` | Sentry opcional; sem DSN nada é enviado. Corpo de requisição, variáveis locais e dados pessoais não vão |
| `CREDLY_LOG_LEVEL` | Nível dos logs JSON da API (padrão `INFO`); o worker usa o `--loglevel` do Celery |
| `POSTGRES_BACKUP_USER`, `POSTGRES_BACKUP_PASSWORD` | Usuário só de leitura do backup (criado pelo `db-init`) |
| `MONGO_ROOT_USER`, `MONGO_ROOT_PASSWORD`, `CREDLY_MONGO_DB` | MongoDB com autenticação; o root só é usado pelo `mongo-init` |
| `MONGO_APP_USER`, `MONGO_APP_PASSWORD` | Usuário do Mongo que a API e o worker usam (`readWrite` só no banco do Credly) |
| `MONGO_BACKUP_USER`, `MONGO_BACKUP_PASSWORD` | Usuário do Mongo do backup (papel `backup`) |
| `REDIS_PASSWORD` | Redis com `requirepass` |
| `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `CREDLY_OBJECT_STORAGE_BUCKET` | MinIO; o root só é usado pelo servidor e pelo `minio-init` |
| `MINIO_APP_ACCESS_KEY`, `MINIO_APP_SECRET_KEY` | Usuário do MinIO que a API e o worker usam (só o bucket do Credly) |
| `MINIO_BACKUP_ACCESS_KEY`, `MINIO_BACKUP_SECRET_KEY` | Usuário do MinIO do backup (só leitura) |
| `BACKUP_*`, `CREDLY_BACKUP_IMAGE` | Agenda, retenção, cifra e S3 externo do backup (ver `docs/backup-restauracao.md`) |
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

   A ordem é garantida pelos `depends_on`: `volume-init` concluído → bancos saudáveis →
   `migrate` e `minio-init` concluídos → API saudável → Caddy.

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

1. roda `pytest` e `ruff check` (job `tests`, com PostgreSQL 16, MongoDB 7 e Redis 7 de serviço,
   migrations e seed, e `S503_REAL_DATABASES=1`); sem eles verdes, nada é publicado
   nem implantado;
2. builda e publica `credly-server`, `credly-minio` e `credly-backup` no GHCR só com a tag
   imutável `sha-<commit>` (não existe mais a tag móvel `homolog` para esses três);
   o digest de cada imagem sai no resumo do job;
3. copia `docker-compose.homolog.yml` e o `Caddyfile` para o servidor via SSH;
4. faz `pull` e `up -d --wait` já apontando `CREDLY_API_IMAGE` e
   `CREDLY_MINIO_IMAGE` e `CREDLY_BACKUP_IMAGE` para o `sha-<commit>` do próprio
   run (as migrations rodam no `migrate`);
5. confere `https://HOMOLOG_DOMAIN/api/health/ready`.

O `up -d --wait` aceita os serviços de uma execução (`volume-init`, `migrate`, `db-init`, `mongo-init`,
`minio-init`) que terminam com código 0: com o Compose 5.1.4 o comando terminou com sucesso tanto na
instalação do zero quanto na atualização sobre volumes antigos. Se o Compose do servidor acusar
`exited (0)` para algum deles, atualize o Compose; o fallback é `up -d --no-build` (sem `--wait`) e conferir
`docker compose ... ps -a` (os de uma execução em `Exited (0)`, o resto `healthy`).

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

**Rollback**: rode o workflow no commit anterior (ele implanta o `sha-<commit>`
daquele run) ou, à mão, no `.env.homolog`, fixe
`CREDLY_API_IMAGE=...:sha-<commit anterior>`, `CREDLY_MINIO_IMAGE` e `CREDLY_BACKUP_IMAGE` e rode
`up -d --no-build`.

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

Os backups ficam no volume `backup_data` (ou em `BACKUP_VOLUME`): não o remova. Se for resetar
dados que importam, rode `docker compose ... exec backup backup.sh` antes.

Não remova `caddy_data` (evite `down -v`): ele guarda os certificados, e
reemiti-los repetidamente esbarra no limite do Let's Encrypt. As credenciais do
Mongo só são aplicadas quando o volume é criado; para trocá-las, resete
`mongo_data`.

## Contêineres e credenciais de serviço

- **Sem root.** API, worker, beat, migrate e seed rodam com o uid 10001, filesystem somente leitura
  (só `/tmp`, em memória, é gravável), sem capabilities e com `no-new-privileges`. Postgres (70:70),
  Mongo (999:999), Redis (999:1000), MinIO (100:101) e o backup (10002:10002) também sobem direto como o
  usuário do serviço, sem root e sem capability nenhuma (o `user:` de cada um está no compose; nenhum
  depende do entrypoint da imagem para trocar o dono de `/data`). Duas exceções, ambas com o mínimo:
  o Caddy roda como root no container só para abrir 80/443, com a única capability `NET_BIND_SERVICE`; e o
  `volume-init` (abaixo) roda como root, sem rede, só com `CHOWN`, `DAC_READ_SEARCH` e `FOWNER`, e só
  para acertar o dono dos volumes e o modo legado do diretório AOF antes de os serviços subirem.
- **Usuários de serviço.** A API e o worker não usam mais a credencial root do Mongo nem do MinIO:
  conectam com `MONGO_APP_*` e `MINIO_APP_*`, criados pelos serviços `mongo-init` e `minio-init`. O
  root fica só no servidor do banco e nesses serviços de uma execução. O backup usa usuários próprios
  de leitura (`POSTGRES_BACKUP_*`, `MONGO_BACKUP_*`, `MINIO_BACKUP_*`).
- **Defaults recusados.** Com `CREDLY_ENVIRONMENT` diferente de `development`, a API, o worker, o beat e
  os seeds não sobem se `JWT_SECRET_KEY`, a senha do Postgres, a chave secreta do MinIO, o Mongo ou o
  Redis estiverem com os valores de desenvolvimento, curtos ou sem credencial.
- **HSTS** vem ligado fora de `development` (`CREDLY_SECURITY_HSTS_ENABLED=false` desliga).
- **Ambiente já em pé (atualização).** Antes do primeiro `up` com este compose, acrescente ao
  `.env.homolog` `POSTGRES_BACKUP_PASSWORD`, `MONGO_APP_PASSWORD`, `MONGO_BACKUP_PASSWORD`,
  `MINIO_APP_SECRET_KEY` e `MINIO_BACKUP_SECRET_KEY` (`openssl rand -hex 16`); os `*-init` criam os
  usuários nos bancos existentes. O Mongo ganha o volume `mongo_configdb`. O dono dos volumes é acertado
  sozinho pelo `volume-init`: **nenhum passo manual** (veja a seção a seguir).

### Volumes existentes e dono (`volume-init`)

A versão anterior rodava o Redis como root (`sh -c`) e gravou o AOF (`/data/appendonlydir`, modo 0700) como
root. Este compose sobe Postgres, Mongo, Redis, MinIO e backup sem root e sem capabilities, e esses
processos não conseguem consertar um volume que pertence a outro usuário: sem o init, o Redis reiniciava
com `chown: ./appendonlydir/...: Permission denied`, ficava `unhealthy` e a API, o worker e o beat nem
iniciavam.

O serviço `volume-init` roda **antes de todos** (Postgres, Mongo, Redis, MinIO e backup têm
`depends_on: volume-init: condition: service_completed_successfully`, então nenhum sobe sobre um volume
com dono errado) e faz, para cada volume de dados, uma única passada:

| Volume | Dono esperado | Quem usa |
|---|---|---|
| `postgres_data` | 70:70 | `db` |
| `mongo_data`, `mongo_configdb` | 999:999 | `mongo` |
| `redis_data` | 999:1000 | `redis` |
| `minio_data` | 100:101 | `minio` |
| `backup_data` | 10002:10002 | `backup` |

- **O que faz:** `find <volume> -xdev ( ! -user U -o ! -group G ) -exec chown -h U:G`. Só toca nas entradas
  com dono errado, não segue links simbólicos e não atravessa pontos de montagem. No Redis, também troca
  `/data/appendonlydir` de `0700` para `0755`: o deploy antigo deixa esse modo e apenas o `chown` dos AOFs
  não permite que o entrypoint endurecido atravesse o diretório. Fora desse diretório, não altera modos.
  Com tudo certo não muda nada. Cada execução imprime uma linha por volume, por exemplo
  `volume-init: /volumes/redis_data corrigido para 999:1000: 5 entradas, raiz era 999:1000 (0s)` ou
  `volume-init: /volumes/redis_data já é 999:1000, nada a corrigir (0s)`.
- **Idempotente:** roda a cada `up` (como o `migrate`); a segunda subida em cima da primeira só confere.
  Também cobre volumes novos e vazios, que o Docker pode criar como root.
- **Restrito:** root, `cap_drop: [ALL]` + `CHOWN` (trocar o dono), `DAC_READ_SEARCH` (atravessar o
  `appendonlydir`, 0700 de outro dono) e `FOWNER` (aplicar o `chmod 0755`), `network_mode: none`, sem porta,
  filesystem somente leitura, `no-new-privileges`, imagem `alpine:3.22`. Fora do modo do diretório AOF,
  não escreve nada nos volumes além do dono.
- **Custo:** medido com um volume do tipo do MinIO de 201 mil entradas (100 mil objetos, cada um uma pasta
  com `xl.meta`): cerca de 1 a 2 s para conferir quando já está certo e cerca de 2 s para corrigir todas as
  entradas (cache quente; disco frio ou NFS podem levar mais). Postgres, Mongo e Redis têm bem menos
  arquivos. O custo cresce de forma linear com o número de entradas (estimativa, não medida: um MinIO com
  milhões de objetos pode levar de dezenas de segundos a minutos por subida).
- **Fora do init, de propósito:** `caddy_data` e `caddy_config` (o Caddy roda como root no container) e o
  `BACKUP_VOLUME` quando for uma pasta do host.
- **Um volume persistente novo** precisa de uma linha `fix` no `volume-init` e de
  `depends_on: volume-init` no serviço; `tests/test_homolog_volume_init.py` quebra se faltar.

**`BACKUP_VOLUME`.** Pode ser um volume nomeado ou uma pasta absoluta do host:

- *Volume nomeado* (o padrão `backup_data`): coberto pelo init, nada a fazer.
- *Pasta do host* (`BACKUP_VOLUME=/mnt/backup/credly`): o init **não monta nem toca** nessa pasta (não
  existe `chown -R` em caminho do host: um erro de digitação apontaria o init para `/home` ou `/`). Quem
  cria a pasta entrega ao uid 10002 uma vez, sem `-R`:

  ```bash
  sudo install -d -o 10002 -g 10002 -m 750 /mnt/backup/credly   # ou, se ela já existe: sudo chown 10002:10002 <pasta>
  ```

  Se esquecer, o Docker cria a pasta como root, o serviço `backup` recusa subir com
  `... não é gravável pelo uid 10002 ...` (reinicia em laço, o `up --wait` falha) em vez de falhar todo
  backup à noite. O volume nomeado `backup_data` continua sendo criado, vazio e sem uso. Trocar o
  `BACKUP_VOLUME` não move os backups antigos; copie-os:
  `docker run --rm -v credly-homolog_backup_data:/de:ro -v /mnt/backup/credly:/para alpine:3.22 cp -a /de/. /para/`.

**Se falhar.** O `up` termina com `service "volume-init" didn't complete successfully: exit 1` e
nenhum serviço de dados sobe (por isso nada trava no meio, como o Redis fazia):

```bash
C="docker compose -f docker-compose.homolog.yml --env-file .env.homolog"
$C logs volume-init               # a mensagem do chown/find que falhou (e as linhas por volume que passaram)
$C ps -a volume-init              # Exited (0) = ok; Exited (1) = falhou
$C run --rm volume-init           # roda de novo (idempotente) depois de corrigir a causa
```

Causas esperadas: `Operation not permitted` ou `Read-only file system` quando o armazenamento do Docker é
um NFS com `root_squash` ou o volume foi montado somente leitura (acerte o dono no próprio servidor de
arquivos); disco cheio ou com erro de I/O. Se um serviço ainda acusar `Permission denied` depois de o
init terminar com 0, compare o usuário do processo com a tabela acima: `$C exec redis id` e
`docker run --rm -v credly-homolog_redis_data:/v:ro alpine:3.22 ls -ln /v`. Para um ajuste de emergência
equivalente, à mão, são necessários os dois passos:
`docker run --rm --user 0 -v credly-homolog_redis_data:/v alpine:3.22 sh -c 'chown -hR 999:1000 /v && [ ! -d /v/appendonlydir ] || chmod 755 /v/appendonlydir'`.

## Limitações conhecidas

- **Conexão do Postgres.** API, worker e beat conectam como `api_user`
  (`CREDLY_APP_DATABASE_URL`), um papel sem superusuário e sem BYPASSRLS; em
  `production` a aplicação se recusa a subir com outra credencial. O dono
  (`POSTGRES_USER`) só roda as migrations e o seed. O `migrate` define a senha do
  `api_user` a cada `up` (`POSTGRES_APP_PASSWORD`): para rotacioná-la, troque o
  valor no `.env.homolog` e rode `up -d` de novo. Login, aceite de convite e
  redefinição de senha, que acontecem antes de haver tenant, consultam por
  funções SECURITY DEFINER estreitas (`credly_auth_find_login`,
  `credly_reset_find_targets`, `credly_auth_profile`) ou por policy de token;
  nenhuma rota usa sessão fora do RLS. O dono precisa ser superusuário ou ter
  BYPASSRLS (como o do contêiner Postgres), porque as funções rodam com os
  privilégios dele; a migração recusa rodar sem isso.
- **OCR e previsões.** O `worker` (OCR com Tesseract e leitura do QR code da
  NFC-e na SEFAZ) e o `beat` (recálculo diário das previsões e varredura de leituras de OCR paradas) sobem com o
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
- [ ] `docker compose ... ps backup` saudável e `docker compose ... exec backup ls /backups` com o
      primeiro backup (runbook: `docs/backup-restauracao.md`)
- [ ] Nenhuma porta além de 80/443 aberta: `docker compose ... ps` mostra portas só no `caddy`
- [ ] App de homolog instalado pelo APK do workflow do `credly-web`: login, abrir
      viagem, enviar foto de comprovante e registrar despesa
