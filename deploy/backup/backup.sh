#!/usr/bin/env bash
# Um backup completo e verificável do Credly: Postgres (pg_dump custom), MongoDB (mongodump)
# e o bucket do MinIO (cópia do bucket empacotada em tar). Runbook: docs/backup-restauracao.md.
#
# Resultado: $BACKUP_DIR/<AAAAMMDDTHHMMSSZ>/
#   postgres.dump  globals.sql  mongo.archive.gz  minio.tar  MANIFEST.json  SHA256SUMS
# (com sufixo .age nos arquivos de dados quando BACKUP_AGE_RECIPIENT está definido).
# A pasta só ganha o nome final depois de tudo gravado e conferido; falha não deixa backup pela metade.
set -Eeuo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

require_var BACKUP_POSTGRES_HOST BACKUP_POSTGRES_DB BACKUP_POSTGRES_USER BACKUP_POSTGRES_PASSWORD \
  BACKUP_MONGO_URI BACKUP_MONGO_DB \
  BACKUP_MINIO_ENDPOINT BACKUP_MINIO_ACCESS_KEY BACKUP_MINIO_SECRET_KEY BACKUP_MINIO_BUCKET

BACKUP_ID=$(date -u +%Y%m%dT%H%M%SZ)
PARTIAL="$BACKUP_DIR/.partial-$BACKUP_ID"
STAGE="$BACKUP_DIR/.stage-$BACKUP_ID"
SFX=$(encrypted_suffix)
PG_HOST=(-h "$BACKUP_POSTGRES_HOST" -p "${BACKUP_POSTGRES_PORT:-5432}" -U "$BACKUP_POSTGRES_USER")
PG_CONN=("${PG_HOST[@]}" -d "$BACKUP_POSTGRES_DB")
export PGPASSWORD=$BACKUP_POSTGRES_PASSWORD

cleanup() {
  local status=$?
  rm -rf -- "$PARTIAL" "$STAGE"
  if (( status != 0 )); then
    write_state failed "backup $BACKUP_ID falhou (status $status)"
    log "backup $BACKUP_ID FALHOU"
  fi
}
trap cleanup EXIT

# Contagem de linhas por tabela, numa linha de JSON, dentro do mesmo snapshot do pg_dump.
PG_COUNT_SQL="SELECT coalesce(jsonb_object_agg(tablename, c), '{}'::jsonb) FROM (
  SELECT tablename, (xpath('/row/c/text()', query_to_xml(
    format('SELECT count(*) AS c FROM %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint AS c
  FROM pg_tables WHERE schemaname = 'public') t;"

backup_postgres() {
  local snapshot counts
  log "postgres: pg_dump (formato custom) de $BACKUP_POSTGRES_DB@$BACKUP_POSTGRES_HOST"
  # Uma transação REPEATABLE READ exporta o snapshot; o pg_dump e a contagem leem o mesmo estado.
  coproc SNAP { psql "${PG_CONN[@]}" -X -q -A -t -v ON_ERROR_STOP=1; }
  printf 'BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n' >&"${SNAP[1]}"
  read -r -t 60 snapshot <&"${SNAP[0]}" || die "postgres: não foi possível abrir o snapshot (conexão/credencial?)"
  pg_dump "${PG_CONN[@]}" --format=custom --snapshot="$snapshot" --no-password \
    | encrypt_stream > "$PARTIAL/postgres.dump$SFX"
  printf '%s\n' "$PG_COUNT_SQL" >&"${SNAP[1]}"
  read -r -t 600 counts <&"${SNAP[0]}" || die "postgres: contagem de linhas falhou"
  printf 'COMMIT;\n\\q\n' >&"${SNAP[1]}"
  wait "$SNAP_PID" || true
  PG_COUNTS=$counts
  # Papéis (api_user etc.) não fazem parte do dump do banco; sem senhas.
  pg_dumpall "${PG_HOST[@]}" -l "$BACKUP_POSTGRES_DB" --globals-only --no-role-passwords --no-password \
    | encrypt_stream > "$PARTIAL/globals.sql$SFX"
}

backup_mongo() {
  log "mongo: mongodump do banco $BACKUP_MONGO_DB"
  local log_file="$PARTIAL/.mongodump.log"
  mongodump --uri="$BACKUP_MONGO_URI" --db="$BACKUP_MONGO_DB" --archive --gzip 2> "$log_file" \
    | encrypt_stream > "$PARTIAL/mongo.archive.gz$SFX" || { tail -n 5 "$log_file" >&2; die "mongo: mongodump falhou"; }
  # "done dumping credly.expense_notifications (12 documents)"
  MONGO_COUNTS=$(sed -n 's/.*done dumping \([^ ]*\) (\([0-9]*\) document.*/\1 \2/p' "$log_file" \
    | jq -Rn '[inputs | split(" ") | {(.[0]): (.[1] | tonumber)}] | add // {}')
  rm -f "$log_file"
}

backup_minio() {
  log "minio: cópia do bucket $BACKUP_MINIO_BUCKET"
  setup_s3_remote bkminio Minio "$BACKUP_MINIO_ENDPOINT" "$BACKUP_MINIO_ACCESS_KEY" "$BACKUP_MINIO_SECRET_KEY"
  mkdir -p "$STAGE"
  rclone copy "bkminio:$BACKUP_MINIO_BUCKET" "$STAGE" --transfers 8 --checkers 8 --quiet
  tar -C "$STAGE" -cf - . | encrypt_stream > "$PARTIAL/minio.tar$SFX"
  MINIO_COUNTS=$(find "$STAGE" -type f -exec stat -c %s {} + \
    | awk 'BEGIN{n=0;b=0}{n++;b+=$1}END{printf "{\"objects\":%d,\"bytes\":%d}", n, b}')
  rm -rf -- "$STAGE"
}

write_manifest() {
  local file name files='{}'
  for file in "$PARTIAL"/*; do
    name=$(basename "$file")
    files=$(jq -c --arg name "$name" --argjson bytes "$(stat -c %s "$file")" \
      --arg sha "$(sha256sum "$file" | cut -d' ' -f1)" '. + {($name): {bytes: $bytes, sha256: $sha}}' <<< "$files")
  done
  jq -n --arg id "$BACKUP_ID" --arg created "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --argjson encrypted "$(encrypting && echo true || echo false)" \
    --argjson files "$files" --argjson pg "$PG_COUNTS" --argjson mongo "$MONGO_COUNTS" --argjson minio "$MINIO_COUNTS" \
    --arg bucket "$BACKUP_MINIO_BUCKET" --arg mongodb "$BACKUP_MONGO_DB" --arg pgdb "$BACKUP_POSTGRES_DB" \
    '{version: 1, id: $id, created_at: $created, encrypted: $encrypted,
      sources: {postgres_db: $pgdb, mongo_db: $mongodb, minio_bucket: $bucket},
      files: $files, counts: {postgres: $pg, mongo: $mongo, minio: $minio}}' > "$PARTIAL/MANIFEST.json"
  # A lista de nomes é expandida antes de o shell criar o SHA256SUMS, que não entra nele.
  ( cd "$PARTIAL" && names=(*) && sha256sum -- "${names[@]}" > SHA256SUMS )
}

upload_offsite() {
  setup_offsite
  encrypting || log "AVISO: enviando para o S3 externo SEM cifra (defina BACKUP_AGE_RECIPIENT)"
  log "offsite: enviando $BACKUP_ID para ${OFFSITE_DEST#*:}"
  # O MANIFEST.json vai por último: um destino sem ele é um envio incompleto.
  rclone copy "$BACKUP_DIR/$BACKUP_ID" "$OFFSITE_DEST/$BACKUP_ID" --exclude MANIFEST.json --exclude SHA256SUMS --quiet
  rclone copy "$BACKUP_DIR/$BACKUP_ID" "$OFFSITE_DEST/$BACKUP_ID" --include MANIFEST.json --include SHA256SUMS --quiet
  local id
  while read -r id; do
    [[ -n "$id" ]] || continue
    log "offsite: retenção removendo $id"
    rclone purge "$OFFSITE_DEST/$id" --quiet
  done < <(rclone lsf --dirs-only "$OFFSITE_DEST" | tr -d '/' | expired_ids)
}

mkdir -p "$PARTIAL"
log "iniciando backup $BACKUP_ID (cifra: $(encrypting && echo age || echo não); offsite: $(offsite_enabled && echo sim || echo não))"
# Ordem importa: o MinIO por último garante que todo objeto citado pelas linhas do banco exista na cópia.
backup_postgres
backup_mongo
backup_minio
write_manifest
mv -- "$PARTIAL" "$BACKUP_DIR/$BACKUP_ID"
log "backup $BACKUP_ID gravado em $BACKUP_DIR/$BACKUP_ID"

if offsite_enabled; then upload_offsite; fi
prune_local
write_state ok "backup $BACKUP_ID"
log "backup $BACKUP_ID concluído"
