#!/usr/bin/env bash
# Teste de restauração de ponta a ponta (precisa só de Docker + Compose v2; nada é publicado no host).
#
#   deploy/backup/test-restore.sh            # roda da raiz do repositório
#
# O que faz, com nomes únicos por execução (projeto compose "credlyrt<id>"):
#   1. sobe, pelo docker-compose.homolog.yml de verdade, db, mongo, minio, os três *-init e o
#      serviço `backup`, aplica as migrations e semeia dados de demonstração (viagens, despesas,
#      imagens das notas no MinIO, notificações no Mongo);
#   2. roda o backup.sh do serviço `backup` (sem cifra);
#   3. sobe instâncias DESCARTÁVEIS e vazias de Postgres, Mongo e MinIO, restaura o último backup
#      com restore.sh e confere as contagens com o MANIFEST.json;
#   4. compara origem x restauração por conta própria: linhas de cada tabela (com hash do
#      conteúdo), políticas de RLS, papéis, coleções do Mongo e chave/tamanho/ETag de cada objeto;
#   5. repete com cifra (age) + envio para um S3 externo (um segundo bucket do MinIO descartável)
#      e restaura a partir dele; confere que o backup cifrado não guarda texto claro;
#   6. prova as recusas: sem --yes nada muda, e um arquivo adulterado derruba a restauração.
# Ao sair (inclusive em erro) derruba containers, volumes, rede e imagens criadas por ele.
#
# Variáveis opcionais: CREDLY_API_IMAGE, CREDLY_MINIO_IMAGE, CREDLY_BACKUP_IMAGE (usa se já existirem
# localmente; senão compila), KEEP=1 (não derruba, para depurar).
set -Eeuo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
cd "$ROOT"
ID="rt$(date +%s)$RANDOM"
PROJECT="credly${ID}"
TMP=$(mktemp -d)
NET="${PROJECT}_data"
BUILT_IMAGES=()

: "${CREDLY_API_IMAGE:=credly-server:${ID}}"
: "${CREDLY_MINIO_IMAGE:=credly-minio:${ID}}"
: "${CREDLY_BACKUP_IMAGE:=credly-backup:${ID}}"
POSTGRES_IMAGE=postgres:16-alpine
MONGO_IMAGE=mongo:7-jammy
export CREDLY_API_IMAGE CREDLY_MINIO_IMAGE CREDLY_BACKUP_IMAGE

secret() { openssl rand -hex 16; }
pii_key() { openssl rand -base64 32 | tr '+/' '-_'; }  # 32 bytes em base64 url-safe
wait_for() { # <descrição> <comando...>
  local what=$1; shift
  for _ in $(seq 1 60); do "$@" > /dev/null 2>&1 && return 0; sleep 2; done
  fail "$what não ficou pronto"
}
say() { printf '\n=== %s\n' "$*"; }
fail() { printf 'FALHOU: %s\n' "$*" >&2; exit 1; }

cat > "$TMP/env" <<ENV
HOMOLOG_DOMAIN=homolog.localhost
S3_DOMAIN=s3.homolog.localhost
ACME_EMAIL=ops@example.com
JWT_SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_USER=credly
POSTGRES_PASSWORD=$(secret)
POSTGRES_DB=credly
POSTGRES_APP_PASSWORD=$(secret)
POSTGRES_BACKUP_PASSWORD=$(secret)
CREDLY_PII_ENCRYPTION_KEYS=k1:$(pii_key)
CREDLY_PII_BLIND_INDEX_KEY=$(pii_key)
MONGO_ROOT_USER=credlyroot
MONGO_ROOT_PASSWORD=$(secret)
MONGO_APP_PASSWORD=$(secret)
MONGO_BACKUP_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
MINIO_ROOT_USER=credly-root
MINIO_ROOT_PASSWORD=$(secret)
MINIO_APP_SECRET_KEY=$(secret)
MINIO_BACKUP_SECRET_KEY=$(secret)
CREDLY_SEED_PASSWORD=Seed-$(secret)
ENV
set -a; source "$TMP/env"; set +a
C=(docker compose -p "$PROJECT" -f docker-compose.homolog.yml --env-file "$TMP/env")

cleanup() {
  local status=$?
  if [[ "${KEEP:-0}" == 1 ]]; then
    echo "KEEP=1: mantendo projeto $PROJECT, containers ${ID}-*, rede e $TMP"
    exit $status
  fi
  say "limpeza"
  docker rm -f "${ID}-tgt-db" "${ID}-tgt-mongo" "${ID}-tgt-minio" > /dev/null 2>&1 || true
  "${C[@]}" down --volumes --remove-orphans > /dev/null 2>&1 || true
  docker volume rm -f "${ID}-tgt-db" "${ID}-tgt-mongo" "${ID}-tgt-minio" > /dev/null 2>&1 || true
  docker network rm "$NET" > /dev/null 2>&1 || true
  (( ${#BUILT_IMAGES[@]} )) && docker rmi -f "${BUILT_IMAGES[@]}" > /dev/null 2>&1 || true
  rm -rf "$TMP"
  exit $status
}
trap cleanup EXIT

ensure_image() { # <imagem> <dockerfile>
  if docker image inspect "$1" > /dev/null 2>&1; then return; fi
  say "compilando $1"
  docker build -q -f "$2" -t "$1" . > /dev/null
  BUILT_IMAGES+=("$1")
}
ensure_image "$CREDLY_API_IMAGE" Dockerfile
ensure_image "$CREDLY_MINIO_IMAGE" docker/minio/Dockerfile
ensure_image "$CREDLY_BACKUP_IMAGE" docker/backup/Dockerfile

# ---------------------------------------------------------------------------------------------
say "1. origem: serviços do compose de homologação ($PROJECT)"
# Sem --wait: o Compose às vezes acusa "exited (0)" para os serviços de uma execução (migrate, *-init).
# O `up` já espera as dependências `service_completed_successfully` antes de iniciar o `backup`.
"${C[@]}" up -d --no-build db mongo minio db-init mongo-init minio-init migrate backup
backup_healthy() { [[ "$("${C[@]}" ps backup --format '{{.Health}}')" == healthy ]]; }
wait_for "backup saudável" backup_healthy
"${C[@]}" ps --all --format '{{.Service}} {{.Status}}'
# O serviço faz um backup na subida (não há nenhum ainda); espera terminar antes de semear.
wait_for "backup inicial do serviço" "${C[@]}" exec -T backup test -s /backups/.state/last_success

say "   semeando dados (seed base, demonstração com imagens no MinIO, notificações no Mongo)"
seed() { CREDLY_ALLOW_DEMO_SEED=1 CREDLY_SEED_COMMAND="$1" "${C[@]}" run --rm --no-deps -T seed 2>&1 | tail -n 3; }
# O seed roda com CREDLY_ENVIRONMENT=production: prova que as credenciais de serviço passam na checagem.
seed "python -m app.db.seed"
seed "python -m app.db.seed_demo"
seed "python -m app.db.seed_notifications"

sql_src() { "${C[@]}" exec -T -e PGPASSWORD="$POSTGRES_PASSWORD" db psql -X -q -A -t -U credly -d credly "$@"; }
sql_tgt() { docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" "${ID}-tgt-db" psql -X -q -A -t -U credly -d credly "$@"; }
mongo_eval() { # <container> <js>  (usa o root do container informado)
  docker exec "$1" mongosh --quiet --host localhost -u "$MONGO_ROOT_USER" -p "$MONGO_ROOT_PASSWORD" \
    --authenticationDatabase admin --eval "$2"
}
MONGO_COUNT_JS='const d = db.getSiblingDB("credly"); const o = {};
  d.getCollectionNames().sort().forEach(n => { o[n] = d.getCollection(n).countDocuments({}); }); print(JSON.stringify(o));'
TABLE_HASH_SQL() { # imprime "tabela md5" para cada tabela do schema public
  cat <<'SQL'
SELECT tablename || ' ' || (xpath('/row/h/text()', query_to_xml(format(
  'SELECT md5(coalesce(string_agg(t::text, ''|'' ORDER BY t::text), '''')) AS h FROM %I.%I t', schemaname, tablename),
  false, true, '')))[1]::text FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename;
SQL
}
minio_listing() { # <container> <alias-endpoint> -> chave tamanho etag, ordenado
  docker exec -e MC_CONFIG_DIR=/tmp/.mc "$1" sh -c "mc alias set t http://localhost:9000 '$MINIO_ROOT_USER' '$MINIO_ROOT_PASSWORD' > /dev/null && mc ls -r --json t/credly-receipts" \
    | jq -r '[.key, .size, .etag] | @tsv' | sort
}

SRC_PG_HASHES=$(TABLE_HASH_SQL | sql_src -f -)
SRC_PG_TABLES=$(sql_src -c "SELECT count(*) FROM pg_tables WHERE schemaname='public'")
SRC_PG_ROWS=$(sql_src -c "SELECT sum((xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I', tablename), false, true, '')))[1]::text::bigint) FROM pg_tables WHERE schemaname='public'")
SRC_POLICIES=$(sql_src -c "SELECT count(*) FROM pg_policies")
SRC_ROLES=$(sql_src -c "SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolname IN ('api_user','credly_backup')")
SRC_MONGO=$(mongo_eval "${PROJECT}-mongo-1" "$MONGO_COUNT_JS")
SRC_MINIO=$(minio_listing "${PROJECT}-minio-1")
SRC_MONGO_DOCS=$(jq '[.[]] | add // 0' <<< "$SRC_MONGO")
SRC_MINIO_OBJECTS=$(grep -c . <<< "$SRC_MINIO" || true)
echo "   origem: $SRC_PG_TABLES tabelas / $SRC_PG_ROWS linhas, $SRC_POLICIES políticas RLS, papéis [$SRC_ROLES]"
echo "   origem: mongo $SRC_MONGO"
echo "   origem: $SRC_MINIO_OBJECTS objetos no bucket"
(( SRC_PG_ROWS > 50 )) || fail "a origem tem poucas linhas ($SRC_PG_ROWS): o teste seria vazio"
(( SRC_MONGO_DOCS > 0 )) || fail "a origem não tem documentos no Mongo"
(( SRC_MINIO_OBJECTS > 0 )) || fail "a origem não tem objetos no MinIO"
[[ "$SRC_ROLES" == "api_user,credly_backup" ]] || fail "papéis esperados ausentes na origem: [$SRC_ROLES]"

# ---------------------------------------------------------------------------------------------
say "2. backup sem cifra pelo serviço backup"
"${C[@]}" exec -T backup backup.sh
BK1=$("${C[@]}" exec -T backup sh -c 'ls /backups | grep -E "^[0-9]{8}T[0-9]{6}Z$" | sort | tail -n 1' | tr -d '\r')
"${C[@]}" exec -T backup ls -l "/backups/$BK1"
"${C[@]}" exec -T backup cat "/backups/$BK1/MANIFEST.json" | jq -c '.counts'
"${C[@]}" exec -T backup healthcheck.sh && echo "   healthcheck do backup: ok"
[[ "$("${C[@]}" exec -T backup sh -c "head -c 5 /backups/$BK1/postgres.dump")" == PGDMP ]] || fail "postgres.dump não é um dump custom"

# ---------------------------------------------------------------------------------------------
say "3. destino: instâncias descartáveis vazias"
docker run -d --name "${ID}-tgt-db" --network "$NET" -v "${ID}-tgt-db:/var/lib/postgresql/data" \
  -e POSTGRES_USER=credly -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" -e POSTGRES_DB=postgres "$POSTGRES_IMAGE" > /dev/null
docker run -d --name "${ID}-tgt-mongo" --network "$NET" -v "${ID}-tgt-mongo:/data/db" \
  -e MONGO_INITDB_ROOT_USERNAME="$MONGO_ROOT_USER" -e MONGO_INITDB_ROOT_PASSWORD="$MONGO_ROOT_PASSWORD" "$MONGO_IMAGE" > /dev/null
docker run -d --name "${ID}-tgt-minio" --network "$NET" -v "${ID}-tgt-minio:/data" \
  -e MINIO_ROOT_USER="$MINIO_ROOT_USER" -e MINIO_ROOT_PASSWORD="$MINIO_ROOT_PASSWORD" "$CREDLY_MINIO_IMAGE" server /data > /dev/null
wait_for "postgres de destino" docker exec "${ID}-tgt-db" pg_isready -U credly -d postgres
wait_for "mongo de destino" mongo_eval "${ID}-tgt-mongo" 'db.runCommand({ping: 1}).ok'
wait_for "minio de destino" docker exec "${ID}-tgt-minio" wget -q -O /dev/null http://localhost:9000/minio/health/live
docker exec -e MC_CONFIG_DIR=/tmp/.mc "${ID}-tgt-minio" sh -c "mc alias set t http://localhost:9000 '$MINIO_ROOT_USER' '$MINIO_ROOT_PASSWORD' > /dev/null && mc mb t/offsite > /dev/null"
sleep 3  # o postgres reinicia uma vez no fim do initdb

restore_run() { # <args do restore.sh> (variáveis extras via ambiente do chamador: EXTRA_DOCKER_ARGS)
  docker run --rm --network "$NET" -v "${PROJECT}_backup_data:/backups" ${EXTRA_DOCKER_ARGS:-} \
    -e RESTORE_POSTGRES_HOST="${ID}-tgt-db" -e RESTORE_POSTGRES_DB=credly -e RESTORE_POSTGRES_USER=credly \
    -e RESTORE_POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
    -e RESTORE_MONGO_URI="mongodb://${MONGO_ROOT_USER}:${MONGO_ROOT_PASSWORD}@${ID}-tgt-mongo:27017/?authSource=admin" \
    -e RESTORE_MINIO_ENDPOINT="http://${ID}-tgt-minio:9000" -e RESTORE_MINIO_ACCESS_KEY="$MINIO_ROOT_USER" \
    -e RESTORE_MINIO_SECRET_KEY="$MINIO_ROOT_PASSWORD" "$CREDLY_BACKUP_IMAGE" restore.sh "$@"
}

say "   sem --yes: só mostra o plano e não altera nada"
set +e; restore_run --from "$BK1" > "$TMP/plan.out" 2>&1; PLAN_STATUS=$?; set -e
cat "$TMP/plan.out"
[[ $PLAN_STATUS == 2 ]] || fail "restore.sh sem --yes deveria sair com 2 (saiu com $PLAN_STATUS)"
[[ "$(docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" "${ID}-tgt-db" psql -X -q -A -t -U credly -d postgres \
  -c "SELECT count(*) FROM pg_database WHERE datname='credly'")" == 0 ]] || fail "o plano criou o banco no destino"

say "   restaurando o backup $BK1"
RESTORE_START=$SECONDS
restore_run --from latest --yes
echo "   tempo da restauração completa (postgres + mongo + minio): $(( SECONDS - RESTORE_START ))s"

# ---------------------------------------------------------------------------------------------
say "4. origem x restauração, conferido de forma independente"
TGT_PG_HASHES=$(TABLE_HASH_SQL | sql_tgt -f -)
[[ "$SRC_PG_HASHES" == "$TGT_PG_HASHES" ]] || { diff <(echo "$SRC_PG_HASHES") <(echo "$TGT_PG_HASHES") || true; fail "conteúdo das tabelas difere"; }
echo "   postgres: $SRC_PG_TABLES tabelas, hash do conteúdo idêntico em todas"
[[ "$(sql_tgt -c "SELECT count(*) FROM pg_policies")" == "$SRC_POLICIES" ]] || fail "políticas de RLS diferem"
[[ "$(sql_tgt -c "SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolname IN ('api_user','credly_backup')")" == "api_user,credly_backup" ]] \
  || fail "papéis não foram recriados no destino"
[[ "$(sql_tgt -c "SELECT relforcerowsecurity FROM pg_class WHERE relname='user'")" == t ]] || fail "FORCE RLS da tabela user não sobreviveu"
echo "   postgres: $SRC_POLICIES políticas de RLS, FORCE RLS e papéis preservados"
TGT_MONGO=$(mongo_eval "${ID}-tgt-mongo" "$MONGO_COUNT_JS")
[[ "$(jq -cS . <<< "$SRC_MONGO")" == "$(jq -cS . <<< "$TGT_MONGO")" ]] || fail "coleções do Mongo diferem: $SRC_MONGO x $TGT_MONGO"
echo "   mongo: $TGT_MONGO"
TGT_MINIO=$(minio_listing "${ID}-tgt-minio")
[[ "$SRC_MINIO" == "$TGT_MINIO" ]] || { diff <(echo "$SRC_MINIO") <(echo "$TGT_MINIO") || true; fail "objetos do MinIO diferem"; }
echo "   minio: $SRC_MINIO_OBJECTS objetos com a mesma chave, tamanho e ETag"

# ---------------------------------------------------------------------------------------------
say "5. cifra (age) + S3 externo, e restauração a partir dele"
docker run --rm "$CREDLY_BACKUP_IMAGE" age-keygen > "$TMP/age.key" 2> /dev/null
RECIPIENT=$(grep -o 'age1[a-z0-9]*' "$TMP/age.key" | head -n 1)
chmod 0644 "$TMP/age.key"
"${C[@]}" run --rm --no-deps -T \
  -e BACKUP_AGE_RECIPIENT="$RECIPIENT" -e BACKUP_S3_BUCKET=offsite -e BACKUP_S3_PREFIX=credly -e BACKUP_S3_PROVIDER=Minio \
  -e BACKUP_S3_ENDPOINT="http://${ID}-tgt-minio:9000" -e BACKUP_S3_ACCESS_KEY_ID="$MINIO_ROOT_USER" \
  -e BACKUP_S3_SECRET_ACCESS_KEY="$MINIO_ROOT_PASSWORD" backup backup.sh
BK2=$("${C[@]}" run --rm --no-deps -T backup sh -c 'ls /backups | grep -E "^[0-9]{8}T[0-9]{6}Z$" | sort | tail -n 1' | tr -d '\r')
[[ "$BK2" != "$BK1" ]] || fail "o segundo backup não criou uma pasta nova"
"${C[@]}" run --rm --no-deps -T backup sh -c "ls /backups/$BK2" | tr '\n' ' '; echo
"${C[@]}" run --rm --no-deps -T backup sh -c "cd /backups/$BK2 && ls | grep -c '\.age$' && ! grep -l PGDMP postgres.dump.age && ! ls postgres.dump 2>/dev/null" \
  || fail "backup cifrado deixou texto claro"
echo "   backup cifrado: arquivos .age, sem texto claro"
OFFSITE_LS=$(docker exec -e MC_CONFIG_DIR=/tmp/.mc "${ID}-tgt-minio" sh -c "mc alias set t http://localhost:9000 '$MINIO_ROOT_USER' '$MINIO_ROOT_PASSWORD' > /dev/null && mc ls -r t/offsite/credly/$BK2/")
grep -q MANIFEST.json <<< "$OFFSITE_LS" || fail "o S3 externo não recebeu o backup $BK2"
echo "   S3 externo: $(grep -c . <<< "$OFFSITE_LS") arquivos em offsite/credly/$BK2/"

say "   restaurando do S3 externo (sem usar a cópia local), com a chave privada"
EXTRA_DOCKER_ARGS="-v $TMP/age.key:/run/age.key:ro -e BACKUP_AGE_IDENTITY_FILE=/run/age.key \
  -e BACKUP_S3_BUCKET=offsite -e BACKUP_S3_PREFIX=credly -e BACKUP_S3_PROVIDER=Minio \
  -e BACKUP_S3_ENDPOINT=http://${ID}-tgt-minio:9000 -e BACKUP_S3_ACCESS_KEY_ID=$MINIO_ROOT_USER \
  -e BACKUP_S3_SECRET_ACCESS_KEY=$MINIO_ROOT_PASSWORD" restore_run --offsite --from latest --yes
TGT_PG_HASHES2=$(TABLE_HASH_SQL | sql_tgt -f -)
[[ "$SRC_PG_HASHES" == "$TGT_PG_HASHES2" ]] || fail "conteúdo difere depois da restauração cifrada pelo S3 externo"
echo "   restauração cifrada a partir do S3 externo: conteúdo idêntico"

# ---------------------------------------------------------------------------------------------
say "6. recusas"
set +e; restore_run --from "$BK2" --yes > "$TMP/nokey.out" 2>&1; NOKEY_STATUS=$?; set -e
tail -n 1 "$TMP/nokey.out"
[[ $NOKEY_STATUS != 0 ]] && grep -q "BACKUP_AGE_IDENTITY_FILE" "$TMP/nokey.out" || fail "restauração cifrada sem a chave privada deveria ser recusada"
echo "   backup cifrado sem a chave privada: recusado"
"${C[@]}" run --rm --no-deps -T backup sh -c "echo adulterado >> /backups/$BK2/mongo.archive.gz.age"
set +e; EXTRA_DOCKER_ARGS="-v $TMP/age.key:/run/age.key:ro -e BACKUP_AGE_IDENTITY_FILE=/run/age.key" restore_run --from "$BK2" --yes > "$TMP/tamper.out" 2>&1; TAMPER_STATUS=$?; set -e
tail -n 2 "$TMP/tamper.out"
[[ $TAMPER_STATUS != 0 ]] && grep -q "checksum" "$TMP/tamper.out" || fail "restauração de arquivo adulterado não foi recusada"
echo "   arquivo adulterado: restauração recusada pelo checksum"

say "TESTE DE RESTAURAÇÃO: OK  (origem $PROJECT, backups $BK1 e $BK2)"
