# Backup e restauração

O serviço `backup` do `docker-compose.homolog.yml` (o mesmo arquivo serve a homologação e a produção)
copia todo dia os três lugares onde o Credly guarda dados: o Postgres (viagens, despesas, usuários,
políticas), o MongoDB (notificações) e o bucket do MinIO (imagens das notas). Redis fica de fora de
propósito: só tem cache, filas do Celery e a lista de tokens revogados.

## O que é gravado

Cada execução cria uma pasta `AAAAMMDDTHHMMSSZ` (UTC) em `/backups` do container:

| Arquivo | Conteúdo | Como |
|---|---|---|
| `postgres.dump` | banco do Credly, com RLS, políticas e permissões | `pg_dump --format=custom` num snapshot consistente |
| `globals.sql` | papéis do cluster (`api_user` etc.), sem senhas | `pg_dumpall --globals-only --no-role-passwords` |
| `mongo.archive.gz` | banco `credly` do Mongo | `mongodump --archive --gzip` |
| `minio.tar` | todos os objetos do bucket | cópia do bucket (`rclone`) empacotada em tar |
| `MANIFEST.json` | id, data, cifrado ou não, tamanho e SHA-256 de cada arquivo, **contagens** (linhas por tabela, documentos por coleção, objetos e bytes do bucket) | |
| `SHA256SUMS` | checksums para `sha256sum -c` | |

A pasta só ganha o nome final quando tudo foi gravado e conferido; uma falha não deixa backup pela
metade. A ordem é Postgres, Mongo, MinIO: assim todo objeto citado por uma linha do banco existe na
cópia do bucket (o contrário, um objeto sem linha, é só lixo inofensivo).

Os três usam usuários de **leitura**, nunca o root: `credly_backup` no Postgres (`pg_read_all_data` +
`BYPASSRLS`, sem ser superusuário, porque o dump precisa ver todas as linhas apesar do RLS),
`credly_backup` no Mongo (papel `backup`) e `credly-backup` no MinIO (política só de leitura do bucket).
Os serviços de uma execução `db-init`, `mongo-init` e `minio-init` criam esses usuários, de forma
idempotente, a cada `up`.

## Agendar

Não há cron do host: o próprio serviço `backup` agenda.

- Roda todo dia às `BACKUP_SCHEDULE_UTC` (padrão `03:30` UTC, depois do recálculo das previsões às
  02:00 UTC). Ao subir, se o último backup bom tem mais de 24 h (ou não existe), faz um na hora.
- Se falha, tenta de novo (`BACKUP_MAX_ATTEMPTS`=3, a cada `BACKUP_RETRY_DELAY_SECONDS`=900).
- `docker compose ps backup` mostra `unhealthy` quando o último backup bom passou de
  `BACKUP_MAX_AGE_HOURS` (36 h). Esse é o alarme: o deploy (`up --wait`) e qualquer monitor de containers
  o enxergam. Detalhes do que deu errado: `docker compose logs backup`.
- Backup na hora (por exemplo antes de uma mudança arriscada):

  ```bash
  C="docker compose -f docker-compose.homolog.yml --env-file .env.homolog"
  $C exec backup backup.sh
  $C exec backup ls /backups
  ```

### Variáveis (todas opcionais, em `.env.homolog`)

| Variável | Padrão | Uso |
|---|---|---|
| `BACKUP_SCHEDULE_UTC` | `03:30` | Hora diária (HH:MM, UTC) |
| `BACKUP_RETENTION_DAYS` | `14` | Backups mais velhos que isto são apagados |
| `BACKUP_MIN_KEEP` | `3` | Os N mais novos nunca são apagados, mesmo vencidos (uma pane longa não apaga o último backup bom) |
| `BACKUP_MAX_AGE_HOURS` | `36` | Idade do último backup bom a partir da qual o container fica `unhealthy` |
| `BACKUP_VOLUME` | `backup_data` | Volume nomeado (o dono, uid 10002, é acertado pelo serviço `volume-init`), ou **pasta absoluta do host**, de preferência em outro disco: neste caso o `volume-init` não toca na pasta e ela precisa pertencer ao uid 10002 (`sudo install -d -o 10002 -g 10002 -m 750 <pasta>`); sem isso o `backup` recusa subir. Ver "Volumes existentes e dono" em `docs/homologacao.md` |
| `BACKUP_AGE_RECIPIENT` | vazio | Chave pública `age1...` (vários, separados por vírgula): liga a cifra |
| `BACKUP_S3_BUCKET`, `BACKUP_S3_PREFIX`, `BACKUP_S3_PROVIDER`, `BACKUP_S3_ENDPOINT`, `BACKUP_S3_REGION`, `BACKUP_S3_ACCESS_KEY_ID`, `BACKUP_S3_SECRET_ACCESS_KEY` | vazio | Cópia em bucket S3 externo (AWS, Backblaze B2, Wasabi, outro MinIO). Sem `BACKUP_S3_BUCKET`, fica só local |

A retenção vale igualmente para a pasta local e para o bucket externo.

### Cifra opcional (age)

O servidor guarda só a chave **pública**; a privada fica fora dele (cofre de senhas, outra máquina).

```bash
age-keygen -o credly-backup.key        # imprime "Public key: age1..."; guarde o arquivo fora do servidor
# .env.homolog:  BACKUP_AGE_RECIPIENT=age1...
```

Com a cifra ligada, `postgres.dump`, `globals.sql`, `mongo.archive.gz` e `minio.tar` ganham o sufixo
`.age`. Sem a chave privada o backup não abre: **perder a chave é perder o backup**. Enviar para S3
externo sem cifra é permitido, mas o log avisa.

### S3 externo

Com `BACKUP_S3_BUCKET` definido, depois de gravar localmente o backup é enviado para
`s3://BUCKET/PREFIX/<id>/` (o `MANIFEST.json` por último; um destino sem ele é um envio incompleto) e a
retenção é aplicada lá. Se o envio falha, a execução conta como falha (o `backup` fica `unhealthy`),
mas a cópia local permanece e é restaurável. Crie uma credencial só desse bucket, com permissão de
listar, gravar e remover.

## Restaurar

Prefira restaurar numa instância **nova e vazia**. O script nunca age sem `--yes` (sem ele só mostra o
plano e sai com código 2), confere os checksums antes de tocar em qualquer coisa e, no fim, compara as
contagens restauradas com as do `MANIFEST.json`; qualquer divergência termina com erro.

```bash
# 1. Pare quem escreve (na instância que será sobrescrita)
$C stop api worker beat

# 2. Aponte para o destino com as variáveis RESTORE_* (nunca as BACKUP_*, para não restaurar sobre a origem)
#    e rode a partir da imagem do backup, com o volume de backups montado:
docker run --rm --network credly-homolog_data -v credly-homolog_backup_data:/backups \
  -e RESTORE_POSTGRES_HOST=db -e RESTORE_POSTGRES_DB=credly \
  -e RESTORE_POSTGRES_USER=credly -e RESTORE_POSTGRES_PASSWORD=... \
  -e RESTORE_MONGO_URI='mongodb://root:...@mongo:27017/?authSource=admin' \
  -e RESTORE_MINIO_ENDPOINT=http://minio:9000 -e RESTORE_MINIO_ACCESS_KEY=... -e RESTORE_MINIO_SECRET_KEY=... \
  ghcr.io/oficina-cc-2026-2/credly-backup:homolog \
  restore.sh --from latest --yes
```

- `--from <id|latest|caminho>` escolhe o backup; `--postgres`, `--mongo` e `--minio` restauram só o
  componente pedido (padrão: os três).
- **Postgres**: o banco de destino é derrubado e recriado, os papéis do cluster são recriados (menos
  os superusuários) e o dump é aplicado com `pg_restore`. Depois da restauração, rode `$C up -d` para
  o `db-init` reaplicar a senha do `credly_backup` e o `migrate` conferir o schema e redefinir a senha do `api_user` (o dump dos papéis não leva senhas).
- **Mongo**: as coleções do dump substituem as do destino (`--drop`).
- **MinIO**: os objetos são copiados para o bucket (criado se faltar); objetos que já estavam lá e não
  estão no backup ficam.
- **Backup cifrado**: `-v /caminho/credly-backup.key:/run/age.key:ro -e BACKUP_AGE_IDENTITY_FILE=/run/age.key`.
- **A partir do S3 externo** (disco do servidor perdido): acrescente `--offsite` e as variáveis
  `BACKUP_S3_*` ao `docker run`; `--from latest` pega o backup completo mais novo do bucket.
- Depois: `$C up -d --wait`, confira `https://HOMOLOG_DOMAIN/api/health/ready` e entre com um usuário.

Perdeu só um pedaço (uma tabela, um objeto)? Restaure numa instância descartável e copie de lá; não
sobrescreva a produção para recuperar uma linha.

## Testar a restauração

Backup que nunca foi restaurado não é backup. O script abaixo faz o teste inteiro com containers e
volumes próprios (nomes únicos, nenhuma porta publicada no host) e limpa tudo ao terminar:

```bash
deploy/backup/test-restore.sh      # da raiz do repositório; precisa de Docker e Compose v2
```

Ele sobe, pelo compose de homologação, Postgres, Mongo, MinIO, os `*-init` e o serviço `backup`;
aplica as migrations e semeia dados de demonstração (viagens, despesas, imagens de notas, notificações);
faz um backup, sobe instâncias novas e vazias, restaura e compara origem e restauração por conta
própria (hash do conteúdo de cada tabela, políticas de RLS, papéis, coleções do Mongo, chave, tamanho e
ETag de cada objeto). Repete com cifra e S3 externo, restaurando a partir dele, e prova que um arquivo
adulterado e um backup cifrado sem a chave são recusados. Termina com `TESTE DE RESTAURAÇÃO: OK`.

Rode **todo mês** e depois de qualquer mudança no schema, no `Dockerfile` do backup ou nas versões dos
bancos. Os testes unitários (`uv run pytest tests/test_ops_backup.py`) cobrem a lógica dos scripts
(retenção, atomicidade, cifra, envio externo, recusas) sem Docker.

## RPO e RTO

- **RPO (quanto dado se perde): até 24 h** com a configuração padrão, porque há um backup por dia. Se o
  backup de um dia falha, o alarme (`unhealthy`) só dispara depois de 36 h; até lá o RPO pode chegar a
  esse valor. Para reduzir, agende mais cedo/mais vezes (por exemplo dois serviços com horários
  diferentes) ou use um destino com versão; menos de 24 h exige replicação contínua (WAL), que não
  está implementada.
- **RTO (quanto tempo para voltar)**: é o tempo de subir uma instância nova (minutos) mais o de
  restauração, que cresce com o volume de dados: `pg_restore` e a cópia do bucket dominam. Com os dados
  de demonstração do teste (13 tabelas, cerca de 2,3 mil linhas, 25 documentos no Mongo e 971 imagens,
  36 MB) a restauração completa dos três levou cerca de 5 s numa máquina local; o `test-restore.sh`
  imprime o tempo de cada execução. Extrapole pelo tamanho do bucket e meça com dados reais de
  homologação antes de prometer um RTO (some o tempo de decidir e de subir a instância nova).

## Limites conhecidos

- **Mesmo host**: o volume padrão `backup_data` mora no mesmo disco dos bancos; só protege de erro
  humano e corrupção lógica. Contra perda do servidor, use `BACKUP_VOLUME` em outro disco e/ou o S3
  externo (com cifra).
- **Os três não são um único instante**: Postgres, Mongo e MinIO são copiados em sequência (alguns
  segundos a minutos). A ordem garante que nenhuma linha aponte para um objeto ausente.
- **LGPD**: dados apagados ou anonimizados no sistema continuam nos backups até a retenção vencer
  (`BACKUP_RETENTION_DAYS`). Na restauração, reaplique os pedidos de eliminação posteriores ao backup.
- **Espaço**: cada backup guarda uma cópia completa do bucket; o espaço é `retenção × (banco + bucket)`.
- **Redis** não é copiado; **`caddy_data`** (certificados) também não: o Caddy reemite sozinho.
