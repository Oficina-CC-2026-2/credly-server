#!/usr/bin/env bash
# Saudável = o último backup bem-sucedido tem menos de BACKUP_MAX_AGE_HOURS horas. Enquanto o
# primeiro backup ainda não terminou, o container conta como saudável por BACKUP_FIRST_RUN_GRACE_SECONDS.
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

now=$(date -u +%s)
if [[ -s "$BACKUP_STATE_DIR/last_success" ]]; then
  last=$(< "$BACKUP_STATE_DIR/last_success")
  age=$(( now - last ))
  if (( age <= BACKUP_MAX_AGE_HOURS * 3600 )); then exit 0; fi
  echo "último backup bem-sucedido há $(( age / 3600 ))h (limite ${BACKUP_MAX_AGE_HOURS}h)" >&2
  exit 1
fi

started_file=${BACKUP_STARTED_FILE:-/tmp/credly-backup-started}
if [[ -s "$started_file" ]] && (( now - $(< "$started_file") <= ${BACKUP_FIRST_RUN_GRACE_SECONDS:-7200} )); then exit 0; fi
echo "nenhum backup bem-sucedido ainda" >&2
exit 1
