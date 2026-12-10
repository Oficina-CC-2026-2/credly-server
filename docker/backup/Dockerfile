# Serviço de backup do Credly: backup diário de Postgres, MongoDB e MinIO. Contexto: raiz do
# repositório. Compilado e publicado como credly-backup pelo workflow de homologação.
# Runbook: docs/backup-restauracao.md
FROM alpine:3.22

RUN apk add --no-cache bash age jq mongodb-tools postgresql16-client rclone tar tzdata \
    && addgroup -S -g 10002 backup \
    && adduser -S -u 10002 -G backup -h /home/backup -s /sbin/nologin backup \
    && mkdir -p /backups \
    && chown backup:backup /backups

COPY --chmod=0555 deploy/backup/lib.sh deploy/backup/backup.sh deploy/backup/restore.sh \
     deploy/backup/scheduler.sh deploy/backup/healthcheck.sh /opt/credly-backup/

ENV PATH="/opt/credly-backup:${PATH}" \
    BACKUP_DIR=/backups \
    RCLONE_CONFIG=/tmp/rclone.conf

USER backup
VOLUME ["/backups"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 CMD ["healthcheck.sh"]
CMD ["scheduler.sh"]
