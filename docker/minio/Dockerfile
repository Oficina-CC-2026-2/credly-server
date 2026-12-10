# Build the official open-source MinIO binaries locally. This avoids depending
# on a MinIO container registry that may require authentication.
FROM golang:1.24.8-alpine AS builder

RUN apk add --no-cache git

ARG MINIO_VERSION=RELEASE.2025-10-15T17-29-55Z
ARG MC_VERSION=RELEASE.2025-08-13T08-35-41Z

ENV CGO_ENABLED=0 GOBIN=/out

RUN go install github.com/minio/minio@${MINIO_VERSION} \
    && go install github.com/minio/mc@${MC_VERSION}

FROM alpine:3.22

# uid 100 e gid 101 são os que o Alpine já atribuía a `minio`; fixados porque o docker-compose.homolog.yml
# (user: "100:101") e o serviço volume-init acertam o dono do volume de dados com esses números.
RUN apk add --no-cache ca-certificates \
    && addgroup -S -g 101 minio \
    && adduser -S -u 100 -G minio minio \
    && mkdir -p /data \
    && chown minio:minio /data

COPY --from=builder /out/minio /usr/local/bin/minio
COPY --from=builder /out/mc /usr/local/bin/mc
# Usado só pelo serviço minio-init da homologação (bucket + usuários de serviço).
COPY --chmod=0555 docker/minio/init.sh /usr/local/bin/credly-minio-init

USER minio
VOLUME ["/data"]
EXPOSE 9000 9001
ENTRYPOINT ["minio"]
CMD ["server", "/data", "--console-address", ":9001"]
