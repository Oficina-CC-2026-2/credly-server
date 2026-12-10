#!/usr/bin/env bash
# Processo principal do serviço `backup`: roda backup.sh todo dia às BACKUP_SCHEDULE_UTC (HH:MM, UTC;
# padrão 03:30, depois do recálculo das previsões às 02:00). Ao subir, faz um backup na hora se o
# último bem-sucedido tem mais de 24h (ou não existe). Falha: tenta de novo até
# BACKUP_MAX_ATTEMPTS vezes, com BACKUP_RETRY_DELAY_SECONDS entre elas; o healthcheck acusa a falta.
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SCHEDULE=${BACKUP_SCHEDULE_UTC:-03:30}
[[ "$SCHEDULE" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || die "BACKUP_SCHEDULE_UTC inválido: $SCHEDULE (use HH:MM)"

seconds_until_next() {
  local now target
  now=$(date -u +%s)
  target=$(date -u -d "$(date -u +%Y-%m-%d) $SCHEDULE:00" +%s)
  (( target > now )) || target=$(( target + 86400 ))
  echo $(( target - now ))
}

run_with_retries() {
  local attempt
  for (( attempt = 1; attempt <= ${BACKUP_MAX_ATTEMPTS:-3}; attempt++ )); do
    if "$(dirname "${BASH_SOURCE[0]}")/backup.sh"; then return 0; fi
    log "tentativa $attempt de ${BACKUP_MAX_ATTEMPTS:-3} falhou"
    if (( attempt < ${BACKUP_MAX_ATTEMPTS:-3} )); then
      sleep "${BACKUP_RETRY_DELAY_SECONDS:-900}" & wait $!
    fi
  done
  return 1
}

# Só roda o laço quando executado (e não quando carregado por um teste).
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  trap 'log "sinal recebido, encerrando"; exit 0' TERM INT
  # O volume nomeado `backup_data` é acertado pelo volume-init. Se BACKUP_VOLUME for uma pasta do host,
  # o dono é de quem a criou (o init não mexe em caminho do host): falhar já, com a instrução, em vez
  # de deixar todo backup falhar à noite com o container "saudável" durante a carência do primeiro.
  [[ -d "$BACKUP_DIR" && -w "$BACKUP_DIR" ]] \
    || die "$BACKUP_DIR não é gravável pelo uid $(id -u). Se BACKUP_VOLUME aponta para uma pasta do host, rode no host: chown $(id -u):$(id -g) <pasta> (ver docs/homologacao.md)"
  date -u +%s > "${BACKUP_STARTED_FILE:-/tmp/credly-backup-started}"
  last=0
  [[ -s "$BACKUP_STATE_DIR/last_success" ]] && last=$(< "$BACKUP_STATE_DIR/last_success")
  if (( $(date -u +%s) - last > 86400 )); then
    log "último backup bem-sucedido tem mais de 24h: rodando agora"
    run_with_retries || log "backup inicial não concluiu"
  fi
  while true; do
    wait_seconds=$(seconds_until_next)
    log "próximo backup às $SCHEDULE UTC (em ${wait_seconds}s)"
    sleep "$wait_seconds" & wait $!
    run_with_retries || log "backup do dia não concluiu"
  done
fi
