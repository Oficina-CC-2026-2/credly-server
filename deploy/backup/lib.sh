#!/usr/bin/env bash
# Funções comuns do backup e da restauração do Credly (carregado por backup.sh,
# restore.sh, scheduler.sh e healthcheck.sh). Runbook: docs/backup-restauracao.md.

: "${BACKUP_DIR:=/backups}"
: "${BACKUP_RETENTION_DAYS:=14}"
: "${BACKUP_MIN_KEEP:=3}"
: "${BACKUP_MAX_AGE_HOURS:=36}"

BACKUP_STATE_DIR="$BACKUP_DIR/.state"
BACKUP_ID_RE='^[0-9]{8}T[0-9]{6}Z$'

log() { printf '%s [backup] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "ERRO: $*"; exit 1; }

require_var() {
  local name
  for name in "$@"; do
    [[ -n "${!name:-}" ]] || die "variável $name não definida"
  done
}

# 20261209T033000Z -> epoch (UTC)
id_to_epoch() {
  local id=$1
  date -u -d "${id:0:4}-${id:4:2}-${id:6:2} ${id:9:2}:${id:11:2}:${id:13:2}" +%s
}

# Lê ids de backup (um por linha) e imprime os que passaram da retenção. Os BACKUP_MIN_KEEP
# mais novos nunca entram: uma pane longa do backup não pode apagar o último backup bom.
expired_ids() {
  local cutoff index=0 id
  cutoff=$(( $(date -u +%s) - BACKUP_RETENTION_DAYS * 86400 ))
  while read -r id; do
    index=$(( index + 1 ))
    if (( index > BACKUP_MIN_KEEP )) && (( $(id_to_epoch "$id") < cutoff )); then
      printf '%s\n' "$id"
    fi
  done < <(grep -E "$BACKUP_ID_RE" | sort -r)
}

# Ids dos backups completos (têm MANIFEST.json) na pasta local, do mais novo ao mais antigo.
local_ids() {
  local dir
  for dir in "$BACKUP_DIR"/*/; do
    [[ -f "$dir/MANIFEST.json" ]] || continue
    basename "$dir"
  done | grep -E "$BACKUP_ID_RE" | sort -r || true
}

latest_local_id() { local_ids | head -n 1; }

prune_local() {
  local id
  while read -r id; do
    [[ -n "$id" ]] || continue
    log "retenção: removendo backup local $id"
    rm -rf -- "${BACKUP_DIR:?}/$id"
  done < <(local_ids | expired_ids)
}

# --- cifra opcional (age, chave pública no servidor; a privada fica fora dele) ---------------

encrypting() { [[ -n "${BACKUP_AGE_RECIPIENT:-}" ]]; }
encrypted_suffix() { if encrypting; then printf '.age'; fi; }

encrypt_stream() {
  if encrypting; then
    local args=() recipient
    IFS=',' read -ra recipients <<< "$BACKUP_AGE_RECIPIENT"
    for recipient in "${recipients[@]}"; do
      recipient=${recipient// /}
      [[ -n "$recipient" ]] && args+=(-r "$recipient")
    done
    age "${args[@]}"
  else
    cat
  fi
}

# Escreve o conteúdo original de um arquivo do backup (decifra se terminar em .age).
decode_file() {
  local file=$1
  if [[ "$file" == *.age ]]; then
    [[ -n "${BACKUP_AGE_IDENTITY_FILE:-}" && -r "$BACKUP_AGE_IDENTITY_FILE" ]] \
      || die "backup cifrado: aponte BACKUP_AGE_IDENTITY_FILE para a chave privada do age"
    age -d -i "$BACKUP_AGE_IDENTITY_FILE" "$file"
  else
    cat "$file"
  fi
}

# --- remotos S3 do rclone, configurados por variável de ambiente (nada em disco) -------------

# setup_s3_remote <nome> <provider> <endpoint|""> <access_key> <secret_key> [region]
setup_s3_remote() {
  local name=${1^^} provider=$2 endpoint=$3 access=$4 secret=$5 region=${6:-us-east-1}
  export "RCLONE_CONFIG_${name}_TYPE=s3" \
         "RCLONE_CONFIG_${name}_PROVIDER=$provider" \
         "RCLONE_CONFIG_${name}_ACCESS_KEY_ID=$access" \
         "RCLONE_CONFIG_${name}_SECRET_ACCESS_KEY=$secret" \
         "RCLONE_CONFIG_${name}_REGION=$region" \
         "RCLONE_CONFIG_${name}_ENV_AUTH=false" \
         "RCLONE_CONFIG_${name}_NO_CHECK_BUCKET=true"
  [[ -n "$endpoint" ]] && export "RCLONE_CONFIG_${name}_ENDPOINT=$endpoint"
  [[ "$provider" == "Minio" ]] && export "RCLONE_CONFIG_${name}_FORCE_PATH_STYLE=true"
  export RCLONE_CONFIG="${RCLONE_CONFIG:-/tmp/rclone.conf}"
  [[ -e "$RCLONE_CONFIG" ]] || : > "$RCLONE_CONFIG"   # a configuração vem do ambiente; o arquivo só evita o aviso
  return 0
}

offsite_enabled() { [[ -n "${BACKUP_S3_BUCKET:-}" ]]; }

setup_offsite() {
  require_var BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY
  setup_s3_remote offsite "${BACKUP_S3_PROVIDER:-AWS}" "${BACKUP_S3_ENDPOINT:-}" \
    "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY" "${BACKUP_S3_REGION:-us-east-1}"
  OFFSITE_DEST="offsite:${BACKUP_S3_BUCKET}/${BACKUP_S3_PREFIX:-credly}"
}

# --- estado (lido pelo healthcheck) ----------------------------------------------------------

write_state() { # <ok|failed> [mensagem]
  mkdir -p "$BACKUP_STATE_DIR"
  printf '%s %s %s\n' "$(date -u +%s)" "$1" "${2:-}" > "$BACKUP_STATE_DIR/last_run"
  if [[ "$1" == ok ]]; then
    date -u +%s > "$BACKUP_STATE_DIR/last_success"
  fi
}
