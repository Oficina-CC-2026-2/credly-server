#!/usr/bin/env bash
# Restaura um backup do Credly em instâncias de destino e confere as contagens com o MANIFEST.json.
# Runbook: docs/backup-restauracao.md.
#
#   restore.sh [--from <id|latest|caminho>] [--offsite] [--postgres] [--mongo] [--minio] --yes
#
# Sem --yes só mostra o plano e sai com 2 (nada é alterado). Sem componentes, restaura os três.
# O destino vem das variáveis RESTORE_* (nunca das BACKUP_*, para não restaurar sobre a origem
# por engano):
#   RESTORE_POSTGRES_HOST/PORT/DB/USER/PASSWORD  (usuário com CREATEDB e CREATEROLE; o banco é recriado)
#   RESTORE_MONGO_URI                            (usuário root/restore; as coleções são substituídas)
#   RESTORE_MINIO_ENDPOINT/ACCESS_KEY/SECRET_KEY e RESTORE_MINIO_BUCKET (padrão: o bucket do manifesto)
# Backup cifrado: BACKUP_AGE_IDENTITY_FILE com a chave privada do age.
set -Eeuo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SOURCE=latest OFFSITE=0 CONFIRMED=0 WANT_PG=0 WANT_MONGO=0 WANT_MINIO=0
while (( $# )); do
  case "$1" in
    --from) SOURCE=${2:?--from exige um valor}; shift ;;
    --offsite) OFFSITE=1 ;;
    --postgres) WANT_PG=1 ;;
    --mongo) WANT_MONGO=1 ;;
    --minio) WANT_MINIO=1 ;;
    --yes) CONFIRMED=1 ;;
    -h|--help) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "argumento desconhecido: $1" ;;
  esac
  shift
done
if (( WANT_PG + WANT_MONGO + WANT_MINIO == 0 )); then WANT_PG=1 WANT_MONGO=1 WANT_MINIO=1; fi

# Área de trabalho (extração do tar do MinIO): fora do /tmp, que fica em memória no container.
WORK=$(mktemp -d "${RESTORE_WORK_DIR:-$BACKUP_DIR}/.restore.XXXXXX")
trap 'rm -rf -- "$WORK"' EXIT

resolve_offsite_dir() {
  setup_offsite
  local id=$SOURCE candidate
  if [[ "$id" == latest ]]; then
    id=
    while read -r candidate; do
      if rclone lsf "$OFFSITE_DEST/$candidate" --include MANIFEST.json | grep -q MANIFEST.json; then id=$candidate; break; fi
    done < <(rclone lsf --dirs-only "$OFFSITE_DEST" | tr -d '/' | grep -E "$BACKUP_ID_RE" | sort -r)
    [[ -n "$id" ]] || die "nenhum backup completo no S3 externo"
  fi
  log "offsite: baixando $id"
  rclone copy "$OFFSITE_DEST/$id" "$WORK/fetched/$id" --quiet
  DIR="$WORK/fetched/$id"
}

if (( OFFSITE )); then
  resolve_offsite_dir
elif [[ "$SOURCE" == latest ]]; then
  id=$(latest_local_id); [[ -n "$id" ]] || die "nenhum backup completo em $BACKUP_DIR"
  DIR="$BACKUP_DIR/$id"
elif [[ -d "$SOURCE" ]]; then
  DIR=$SOURCE
else
  DIR="$BACKUP_DIR/$SOURCE"
fi
[[ -f "$DIR/MANIFEST.json" ]] || die "$DIR não é um backup completo (sem MANIFEST.json)"
MANIFEST="$DIR/MANIFEST.json"
BACKUP_ID=$(jq -r .id "$MANIFEST")
SFX=$(jq -r 'if .encrypted then ".age" else "" end' "$MANIFEST")
RESTORE_MINIO_BUCKET=${RESTORE_MINIO_BUCKET:-$(jq -r .sources.minio_bucket "$MANIFEST")}
# Antes de qualquer alteração: um backup cifrado sem a chave não pode nem começar.
if [[ -n "$SFX" && ! -r "${BACKUP_AGE_IDENTITY_FILE:-}" ]]; then
  die "backup cifrado: aponte BACKUP_AGE_IDENTITY_FILE para a chave privada do age"
fi

log "backup $BACKUP_ID ($(jq -r .created_at "$MANIFEST")), cifrado: $(jq -r .encrypted "$MANIFEST")"
(( WANT_PG )) && require_var RESTORE_POSTGRES_HOST RESTORE_POSTGRES_DB RESTORE_POSTGRES_USER RESTORE_POSTGRES_PASSWORD
(( WANT_MONGO )) && require_var RESTORE_MONGO_URI
(( WANT_MINIO )) && require_var RESTORE_MINIO_ENDPOINT RESTORE_MINIO_ACCESS_KEY RESTORE_MINIO_SECRET_KEY

if (( ! CONFIRMED )); then
  log "PLANO (nada foi alterado; repita com --yes para executar):"
  (( WANT_PG )) && log "  postgres: RECRIAR o banco $RESTORE_POSTGRES_DB em $RESTORE_POSTGRES_HOST e restaurar"
  (( WANT_MONGO )) && log "  mongo: substituir as coleções de $(jq -r .sources.mongo_db "$MANIFEST") no destino"
  (( WANT_MINIO )) && log "  minio: copiar os objetos para o bucket $RESTORE_MINIO_BUCKET em $RESTORE_MINIO_ENDPOINT"
  exit 2
fi

log "conferindo checksums"
# `-c` sem opções extras: o sha256sum do BusyBox (imagem do backup) não aceita --check/--quiet.
if ! checked=$( cd "$DIR" && sha256sum -c SHA256SUMS 2>&1 ); then
  grep -v ': OK$' <<< "$checked" >&2 || true
  die "checksum não confere: backup corrompido ou adulterado"
fi

FAILED=0
compare_counts() { # <nome> <esperado.json> <obtido.json>
  if jq -en --argjson a "$2" --argjson b "$3" '$a == $b' > /dev/null; then
    log "$1: contagens conferem ($(jq -c . <<< "$3"))"
  else
    log "ERRO $1: contagens divergem"
    log "  esperado: $(jq -c . <<< "$2")"
    log "  obtido:   $(jq -c . <<< "$3")"
    FAILED=1
  fi
}

PG_COUNT_SQL="SELECT coalesce(jsonb_object_agg(tablename, c), '{}'::jsonb) FROM (
  SELECT tablename, (xpath('/row/c/text()', query_to_xml(
    format('SELECT count(*) AS c FROM %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint AS c
  FROM pg_tables WHERE schemaname = 'public') t;"

# globals.sql traz todos os papéis do cluster de origem. Não recriamos superusuários (o do destino
# já existe, com a senha do destino): tudo que cria, altera ou concede a um papel SUPERUSER sai.
filter_globals() {
  awk '{ line[NR] = $0 }
       /^ALTER ROLE [^ ]+ WITH SUPERUSER/ { superuser[$3] = 1 }
       END { for (i = 1; i <= NR; i++) {
               skip = 0
               for (r in superuser)
                 if (line[i] ~ ("^(CREATE|ALTER) ROLE " r "( |;)") || line[i] ~ (" TO " r "( |;)") || line[i] ~ ("GRANTED BY " r "( |;)")) skip = 1
               if (!skip) print line[i]
             } }'
}

restore_postgres() {
  export PGPASSWORD=$RESTORE_POSTGRES_PASSWORD
  local host=(-h "$RESTORE_POSTGRES_HOST" -p "${RESTORE_POSTGRES_PORT:-5432}" -U "$RESTORE_POSTGRES_USER")
  log "postgres: recriando o banco $RESTORE_POSTGRES_DB"
  psql "${host[@]}" -d postgres -X -q -v ON_ERROR_STOP=1 \
    -c "DROP DATABASE IF EXISTS \"$RESTORE_POSTGRES_DB\" WITH (FORCE)" \
    -c "CREATE DATABASE \"$RESTORE_POSTGRES_DB\""
  if [[ -f "$DIR/globals.sql$SFX" ]]; then
    # Papéis (api_user etc.). Os que já existem no destino geram "already exists": é esperado.
    decode_file "$DIR/globals.sql$SFX" | filter_globals | psql "${host[@]}" -d postgres -X -q -v ON_ERROR_STOP=0 > /dev/null 2> "$WORK/globals.err" || true
    log "postgres: papéis aplicados ($(grep -vc 'already exists' "$WORK/globals.err" || true) avisos além de \"já existe\")"
  fi
  log "postgres: pg_restore"
  decode_file "$DIR/postgres.dump$SFX" | pg_restore "${host[@]}" -d "$RESTORE_POSTGRES_DB" --no-owner --exit-on-error
  local counts
  counts=$(psql "${host[@]}" -d "$RESTORE_POSTGRES_DB" -X -q -A -t -c "$PG_COUNT_SQL")
  compare_counts postgres "$(jq -c .counts.postgres "$MANIFEST")" "$counts"
}

restore_mongo() {
  log "mongo: mongorestore"
  local log_file="$WORK/mongorestore.log"
  decode_file "$DIR/mongo.archive.gz$SFX" \
    | mongorestore --uri="$RESTORE_MONGO_URI" --archive --gzip --drop 2> "$log_file" \
    || { tail -n 5 "$log_file" >&2; die "mongo: mongorestore falhou"; }
  # "finished restoring credly.expense_notifications (12 documents, 0 failures)"
  local counts
  counts=$(sed -n 's/.*finished restoring \([^ ]*\) (\([0-9]*\) document.*/\1 \2/p' "$log_file" \
    | jq -Rn '[inputs | split(" ") | {(.[0]): (.[1] | tonumber)}] | add // {}')
  compare_counts mongo "$(jq -c .counts.mongo "$MANIFEST")" "$counts"
}

restore_minio() {
  log "minio: copiando objetos para o bucket $RESTORE_MINIO_BUCKET"
  setup_s3_remote rsminio Minio "$RESTORE_MINIO_ENDPOINT" "$RESTORE_MINIO_ACCESS_KEY" "$RESTORE_MINIO_SECRET_KEY"
  export RCLONE_CONFIG_RSMINIO_NO_CHECK_BUCKET=false   # aqui o mkdir precisa criar o bucket
  mkdir -p "$WORK/minio"
  decode_file "$DIR/minio.tar$SFX" | tar -C "$WORK/minio" -xf -
  rclone mkdir "rsminio:$RESTORE_MINIO_BUCKET"
  rclone copy "$WORK/minio" "rsminio:$RESTORE_MINIO_BUCKET" --transfers 8 --checkers 8 --quiet
  local counts
  counts=$(rclone size --json "rsminio:$RESTORE_MINIO_BUCKET" | jq -c '{objects: .count, bytes: .bytes}')
  compare_counts minio "$(jq -c .counts.minio "$MANIFEST")" "$counts"
}

(( WANT_PG )) && restore_postgres
(( WANT_MONGO )) && restore_mongo
(( WANT_MINIO )) && restore_minio

if (( FAILED )); then die "restauração terminou com divergências"; fi
log "restauração do backup $BACKUP_ID concluída e conferida"
