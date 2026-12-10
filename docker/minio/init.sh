#!/bin/sh
# Prepara o MinIO (serviço minio-init da homologação): bucket privado e dois usuários de serviço
# com o mínimo de acesso, para que nem a API nem o backup usem a credencial root.
#   MINIO_APP_*      leitura, escrita e remoção de objetos do bucket (API e worker)
#   MINIO_BACKUP_*   só leitura do bucket (serviço de backup)
# Idempotente: pode rodar a cada `up`; reaplica políticas e atualiza as senhas.
set -eu

: "${MINIO_ROOT_USER:?}" "${MINIO_ROOT_PASSWORD:?}" "${CREDLY_OBJECT_STORAGE_BUCKET:?}"
: "${MINIO_APP_ACCESS_KEY:?}" "${MINIO_APP_SECRET_KEY:?}" "${MINIO_BACKUP_ACCESS_KEY:?}" "${MINIO_BACKUP_SECRET_KEY:?}"
BUCKET=$CREDLY_OBJECT_STORAGE_BUCKET
export MC_CONFIG_DIR=${MC_CONFIG_DIR:-/tmp/.mc}
POLICY_DIR=$(mktemp -d)

mc alias set local "${MINIO_ENDPOINT:-http://minio:9000}" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" > /dev/null
mc mb --ignore-existing "local/$BUCKET"
mc anonymous set none "local/$BUCKET"

# ListBucket faz um objeto inexistente responder 404 (e não 403) ao HEAD da API.
cat > "$POLICY_DIR/credly-app.json" <<JSON
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["s3:GetBucketLocation","s3:ListBucket"],"Resource":["arn:aws:s3:::$BUCKET"]},
  {"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject"],"Resource":["arn:aws:s3:::$BUCKET/*"]}
]}
JSON
cat > "$POLICY_DIR/credly-backup.json" <<JSON
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["s3:GetBucketLocation","s3:ListBucket"],"Resource":["arn:aws:s3:::$BUCKET"]},
  {"Effect":"Allow","Action":["s3:GetObject"],"Resource":["arn:aws:s3:::$BUCKET/*"]}
]}
JSON

provision() { # <política> <access key> <secret key>
  mc admin policy create local "$1" "$POLICY_DIR/$1.json" > /dev/null
  mc admin user add local "$2" "$3" > /dev/null
  # Reanexar a mesma política já anexada devolve erro; qualquer outro erro derruba o script.
  if ! out=$(mc admin policy attach local "$1" --user "$2" 2>&1); then
    case "$out" in *"already"*) ;; *) echo "$out" >&2; exit 1 ;; esac
  fi
  echo "minio-init: usuário $2 com a política $1"
}

provision credly-app "$MINIO_APP_ACCESS_KEY" "$MINIO_APP_SECRET_KEY"
provision credly-backup "$MINIO_BACKUP_ACCESS_KEY" "$MINIO_BACKUP_SECRET_KEY"
rm -rf "$POLICY_DIR"
