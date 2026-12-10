"""Ops: backup diário (Postgres, Mongo, MinIO), restauração e containers sem root.

Os scripts de `deploy/backup/` rodam aqui contra executáveis falsos (pg_dump, mongodump, rclone,
age...) em PATH, para provar a lógica de retenção, atomicidade, manifesto, cifra e envio externo sem
Docker. O teste com bancos de verdade é `deploy/backup/test-restore.sh` (ver docs/backup-restauracao.md).
"""
import json
import os
import re
import shutil
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "deploy" / "backup"
HOMOLOG = ROOT / "docker-compose.homolog.yml"
APP_SERVICES = ("api", "worker", "beat", "migrate", "seed")

needs_shell_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "jq", "sha256sum", "awk", "stat")),
    reason="os scripts de backup precisam de bash, jq, sha256sum, awk e stat",
)


def compose() -> dict:
    return yaml.safe_load(HOMOLOG.read_text(encoding="utf-8"))


def backup_id(days_ago: float = 0) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return moment.strftime("%Y%m%dT%H%M%SZ")


# --- executáveis falsos ---------------------------------------------------------------------

FAKES = {
    "psql": r"""#!/usr/bin/env bash
echo "psql $*" >> "$STUB_LOG"
[[ "${STUB_FAIL:-}" == psql ]] && exit 2
while IFS= read -r line; do
  case "$line" in
    *pg_export_snapshot*) echo "00000003-0000001B-1" ;;
    *jsonb_object_agg*) echo '{"user": 3, "trip": 2}' ;;
    '\q') exit 0 ;;
  esac
done
""",
    "pg_dump": r"""#!/usr/bin/env bash
echo "pg_dump $*" >> "$STUB_LOG"
[[ "${STUB_FAIL:-}" == pg_dump ]] && exit 3
printf 'PGDMP-falso'
""",
    "pg_dumpall": r"""#!/usr/bin/env bash
echo "pg_dumpall $*" >> "$STUB_LOG"
printf 'CREATE ROLE api_user;\n'
""",
    "mongodump": r"""#!/usr/bin/env bash
echo "mongodump $*" >> "$STUB_LOG"
[[ "${STUB_FAIL:-}" == mongodump ]] && { echo "falhou" >&2; exit 4; }
echo "2026-01-01T00:00:00.000+0000	done dumping credly.users (3 documents)" >&2
echo "2026-01-01T00:00:00.000+0000	done dumping credly.notifications (1 document)" >&2
printf 'MONGO-falso'
""",
    "age": r"""#!/usr/bin/env bash
echo "age $*" >> "$STUB_LOG"
if [[ "$1" == -d ]]; then
  shift 2   # -i <identidade>
  tail -c +5 "$1"
else
  printf 'AGE:'; cat
fi
""",
    "rclone": r"""#!/usr/bin/env bash
echo "rclone $*" >> "$STUB_LOG"
cmd=$1; shift
case "$cmd" in
  copy)
    src=$1; dst=$2
    if [[ $src == bkminio:* ]]; then
      mkdir -p "$dst/2026"; printf 'img-a' > "$dst/2026/a.jpg"; printf 'img-bb' > "$dst/b.jpg"
    elif [[ $dst == offsite:* ]]; then
      [[ -n "${STUB_FAIL_OFFSITE:-}" ]] && { echo "sem rede" >&2; exit 5; }
      target="$STUB_OFFSITE/${dst#offsite:}"; mkdir -p "$target"; cp -r "$src"/. "$target"/
    fi ;;
  lsf)
    remote=${@: -1}; path="$STUB_OFFSITE/${remote#offsite:}"
    if [[ -d "$path" ]]; then (cd "$path" && for d in */; do [[ -d "$d" ]] && echo "$d"; done); fi ;;
  purge) rm -rf "$STUB_OFFSITE/${1#offsite:}" ;;
esac
exit 0
""",
}


class Lab:
    def __init__(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in FAKES.items():
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.backups = tmp_path / "backups"
        self.backups.mkdir()
        self.offsite = tmp_path / "offsite"
        self.offsite.mkdir()
        self.log = tmp_path / "calls.log"
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "RCLONE_CONFIG": str(tmp_path / "rclone.conf"),
            "STUB_LOG": str(self.log),
            "STUB_OFFSITE": str(self.offsite),
            "BACKUP_DIR": str(self.backups),
            "BACKUP_POSTGRES_HOST": "db",
            "BACKUP_POSTGRES_DB": "credly",
            "BACKUP_POSTGRES_USER": "credly_backup",
            "BACKUP_POSTGRES_PASSWORD": "senha-do-pg",
            "BACKUP_MONGO_URI": "mongodb://credly_backup:senha-do-mongo@mongo:27017/?authSource=admin",
            "BACKUP_MONGO_DB": "credly",
            "BACKUP_MINIO_ENDPOINT": "http://minio:9000",
            "BACKUP_MINIO_ACCESS_KEY": "credly-backup",
            "BACKUP_MINIO_SECRET_KEY": "senha-do-minio",
            "BACKUP_MINIO_BUCKET": "credly-receipts",
        }

    def run(self, script, *args, extra=None, timeout=60):
        return subprocess.run(
            ["bash", str(SCRIPTS / script), *args], env={**self.env, **(extra or {})},
            capture_output=True, text=True, timeout=timeout,
        )

    def calls(self) -> str:
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def clear_calls(self) -> None:
        self.log.write_text("", encoding="utf-8")

    def fake_backup(self, ident: str) -> Path:
        folder = self.backups / ident
        folder.mkdir()
        (folder / "MANIFEST.json").write_text("{}", encoding="utf-8")
        return folder

    def finished(self) -> list[str]:
        return sorted(p.name for p in self.backups.iterdir() if not p.name.startswith("."))

    def leftovers(self) -> list[str]:
        return [p.name for p in self.backups.iterdir() if p.name.startswith((".partial", ".stage"))]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


# --- backup.sh ------------------------------------------------------------------------------


@needs_shell_tools
def test_backup_grava_conjunto_completo_com_manifesto_e_checksums(lab):
    result = lab.run("backup.sh")
    assert result.returncode == 0, result.stderr

    (name,) = lab.finished()
    folder = lab.backups / name
    assert re.fullmatch(r"\d{8}T\d{6}Z", name)
    assert sorted(p.name for p in folder.iterdir()) == [
        "MANIFEST.json", "SHA256SUMS", "globals.sql", "minio.tar", "mongo.archive.gz", "postgres.dump",
    ]
    manifest = json.loads((folder / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["id"] == name
    assert manifest["encrypted"] is False
    assert manifest["counts"] == {
        "postgres": {"user": 3, "trip": 2},
        "mongo": {"credly.users": 3, "credly.notifications": 1},
        "minio": {"objects": 2, "bytes": 11},
    }
    assert set(manifest["files"]) == {"globals.sql", "minio.tar", "mongo.archive.gz", "postgres.dump"}
    checked = subprocess.run(["sha256sum", "--check", "--quiet", "SHA256SUMS"], cwd=folder,
                             capture_output=True, text=True)
    assert checked.returncode == 0, checked.stderr
    assert (folder / "postgres.dump").read_bytes() == b"PGDMP-falso"

    calls = lab.calls()
    assert "--format=custom" in calls and "--snapshot=00000003-0000001B-1" in calls
    assert "--globals-only --no-role-passwords" in calls
    assert "--archive --gzip" in calls and "--db=credly" in calls
    # nenhuma pasta temporária sobra, e o healthcheck passa a ter um sucesso para olhar
    assert lab.leftovers() == []
    assert (lab.backups / ".state" / "last_success").read_text(encoding="utf-8").strip().isdigit()


@needs_shell_tools
@pytest.mark.parametrize("tool", ["psql", "pg_dump", "mongodump"])
def test_backup_que_falha_nao_deixa_pasta_pela_metade_nem_marca_sucesso(lab, tool):
    result = lab.run("backup.sh", extra={"STUB_FAIL": tool})

    assert result.returncode != 0
    assert lab.finished() == []
    assert lab.leftovers() == []
    state = lab.backups / ".state"
    assert not (state / "last_success").exists()
    assert (state / "last_run").read_text(encoding="utf-8").split()[1] == "failed"


@needs_shell_tools
def test_backup_exige_as_variaveis_de_origem(lab):
    env = dict(lab.env)
    del env["BACKUP_MINIO_SECRET_KEY"]
    result = subprocess.run(["bash", str(SCRIPTS / "backup.sh")], env=env, capture_output=True, text=True)

    assert result.returncode != 0
    assert "BACKUP_MINIO_SECRET_KEY" in result.stderr
    assert lab.finished() == []


@needs_shell_tools
def test_backup_cifrado_guarda_so_arquivos_age(lab):
    result = lab.run("backup.sh", extra={"BACKUP_AGE_RECIPIENT": "age1primeiro, age1segundo"})
    assert result.returncode == 0, result.stderr

    (name,) = lab.finished()
    folder = lab.backups / name
    assert sorted(p.name for p in folder.iterdir()) == [
        "MANIFEST.json", "SHA256SUMS", "globals.sql.age", "minio.tar.age",
        "mongo.archive.gz.age", "postgres.dump.age",
    ]
    assert (folder / "postgres.dump.age").read_bytes() == b"AGE:PGDMP-falso"
    assert json.loads((folder / "MANIFEST.json").read_text(encoding="utf-8"))["encrypted"] is True
    assert "age -r age1primeiro -r age1segundo" in lab.calls()


@needs_shell_tools
def test_retencao_apaga_so_o_que_passou_do_prazo_e_nunca_os_mais_novos(lab):
    ids = {days: backup_id(days) for days in (1, 3, 10, 20, 30, 40)}
    for ident in ids.values():
        lab.fake_backup(ident)
    incomplete = backup_id(50)  # sem MANIFEST.json: não é backup, não entra na conta nem é apagado
    (lab.backups / incomplete).mkdir()

    result = lab.run("backup.sh", extra={"BACKUP_RETENTION_DAYS": "14", "BACKUP_MIN_KEEP": "3"})
    assert result.returncode == 0, result.stderr

    remaining = lab.finished()
    for kept in (1, 3, 10):  # 10 dias é o 4o mais novo, mas ainda está dentro dos 14 dias
        assert ids[kept] in remaining
    for removed in (20, 30, 40):
        assert ids[removed] not in remaining
    assert incomplete in remaining
    assert len(remaining) == 5  # o novo, 1d, 3d, 10d e a pasta incompleta


@needs_shell_tools
def test_retencao_nunca_apaga_o_minimo_mesmo_com_tudo_vencido(lab):
    old = [lab.fake_backup(backup_id(days)) for days in (100, 200, 300, 400)]

    pruned = subprocess.run(
        ["bash", "-c", f"source {SCRIPTS / 'lib.sh'}; local_ids | expired_ids"],
        env={**lab.env, "BACKUP_RETENTION_DAYS": "7", "BACKUP_MIN_KEEP": "3"},
        capture_output=True, text=True,
    )

    assert pruned.stdout.split() == [old[3].name]  # só o 4o mais novo; os 3 mais novos ficam


@needs_shell_tools
def test_envio_externo_copia_o_backup_e_aplica_a_retencao_no_destino(lab):
    remote_root = lab.offsite / "bucket-externo" / "credly"
    remote_ids = {days: backup_id(days) for days in (2, 30, 60, 90)}
    for ident in remote_ids.values():
        (remote_root / ident).mkdir(parents=True)
    extra = {
        "BACKUP_S3_BUCKET": "bucket-externo", "BACKUP_S3_ACCESS_KEY_ID": "AKIA", "BACKUP_S3_SECRET_ACCESS_KEY": "s",
        "BACKUP_RETENTION_DAYS": "14", "BACKUP_MIN_KEEP": "2",
    }

    result = lab.run("backup.sh", extra=extra)
    assert result.returncode == 0, result.stderr

    (local,) = lab.finished()
    sent = remote_root / local
    assert (sent / "MANIFEST.json").is_file() and (sent / "postgres.dump").is_file()
    # mínimo de 2: o novo e o de 2 dias ficam; 30, 60 e 90 dias passaram do prazo de 14
    assert sorted(p.name for p in remote_root.iterdir()) == sorted([local, remote_ids[2]])
    assert "SEM cifra" in result.stderr  # enviar sem age é permitido, mas avisa


@needs_shell_tools
def test_falha_no_envio_externo_reprova_a_execucao_mas_mantem_a_copia_local(lab):
    extra = {
        "BACKUP_S3_BUCKET": "bucket-externo", "BACKUP_S3_ACCESS_KEY_ID": "AKIA", "BACKUP_S3_SECRET_ACCESS_KEY": "s",
        "STUB_FAIL_OFFSITE": "1",
    }

    result = lab.run("backup.sh", extra=extra)

    assert result.returncode != 0
    assert len(lab.finished()) == 1  # o backup local existe e é restaurável
    state = lab.backups / ".state"
    assert not (state / "last_success").exists()  # mas o healthcheck passa a acusar
    assert (state / "last_run").read_text(encoding="utf-8").split()[1] == "failed"


# --- restore.sh -----------------------------------------------------------------------------

RESTORE_ENV = {
    "RESTORE_POSTGRES_HOST": "alvo-db", "RESTORE_POSTGRES_DB": "credly", "RESTORE_POSTGRES_USER": "credly",
    "RESTORE_POSTGRES_PASSWORD": "x", "RESTORE_MONGO_URI": "mongodb://u:p@alvo-mongo/?authSource=admin",
    "RESTORE_MINIO_ENDPOINT": "http://alvo-minio:9000", "RESTORE_MINIO_ACCESS_KEY": "a", "RESTORE_MINIO_SECRET_KEY": "s",
}


@needs_shell_tools
def test_restore_sem_yes_so_mostra_o_plano_e_nao_toca_em_nada(lab):
    assert lab.run("backup.sh").returncode == 0
    lab.clear_calls()

    result = lab.run("restore.sh", "--from", "latest", extra=RESTORE_ENV)

    assert result.returncode == 2
    assert "nada foi alterado" in result.stderr and "alvo-db" in result.stderr
    assert lab.calls() == ""  # nenhum psql/pg_restore/mongorestore/rclone foi chamado


@needs_shell_tools
def test_restore_recusa_backup_adulterado_antes_de_qualquer_alteracao(lab):
    assert lab.run("backup.sh").returncode == 0
    (name,) = lab.finished()
    with (lab.backups / name / "mongo.archive.gz").open("ab") as handle:
        handle.write(b"adulterado")
    lab.clear_calls()

    result = lab.run("restore.sh", "--from", name, "--yes", extra=RESTORE_ENV)

    assert result.returncode != 0
    assert "checksum" in result.stderr
    assert lab.calls() == ""


@needs_shell_tools
def test_restore_de_backup_cifrado_exige_a_chave_privada_antes_de_comecar(lab):
    assert lab.run("backup.sh", extra={"BACKUP_AGE_RECIPIENT": "age1abc"}).returncode == 0
    lab.clear_calls()

    result = lab.run("restore.sh", "--from", "latest", "--yes", extra=RESTORE_ENV)

    assert result.returncode != 0
    assert "BACKUP_AGE_IDENTITY_FILE" in result.stderr
    assert lab.calls() == ""


@needs_shell_tools
def test_restore_recusa_pasta_que_nao_e_um_backup_completo(lab):
    ident = backup_id(1)
    (lab.backups / ident).mkdir()

    result = lab.run("restore.sh", "--from", ident, "--yes", extra=RESTORE_ENV)

    assert result.returncode != 0
    assert "MANIFEST.json" in result.stderr


@needs_shell_tools
def test_restore_nao_recria_papeis_superusuario_do_cluster_de_origem(lab):
    globals_sql = (
        "CREATE ROLE api_user;\n"
        "ALTER ROLE api_user WITH NOSUPERUSER LOGIN;\n"
        "CREATE ROLE credly;\n"
        "ALTER ROLE credly WITH SUPERUSER LOGIN;\n"
        "CREATE ROLE credly_backup;\n"
        "GRANT pg_read_all_data TO credly_backup WITH INHERIT TRUE GRANTED BY credly;\n"
        "GRANT api_user TO credly;\n"
    )
    filtered = subprocess.run(
        ["bash", "-c", f"source {SCRIPTS / 'lib.sh'}; "
                       f"eval \"$(sed -n '/^filter_globals() {{/,/^}}/p' {SCRIPTS / 'restore.sh'})\"; filter_globals"],
        input=globals_sql, env=lab.env, capture_output=True, text=True,
    )

    assert filtered.returncode == 0, filtered.stderr
    assert filtered.stdout.splitlines() == [
        "CREATE ROLE api_user;", "ALTER ROLE api_user WITH NOSUPERUSER LOGIN;", "CREATE ROLE credly_backup;",
    ]


# --- scheduler.sh e healthcheck.sh ----------------------------------------------------------


@needs_shell_tools
def test_agendador_calcula_a_espera_ate_o_proximo_horario_utc(lab):
    def wait_for(schedule: datetime) -> int:
        result = subprocess.run(
            ["bash", "-c", f"source {SCRIPTS / 'scheduler.sh'}; seconds_until_next"],
            env={**lab.env, "BACKUP_SCHEDULE_UTC": schedule.strftime("%H:%M")}, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        return int(result.stdout.strip())

    assert 55 <= wait_for(datetime.now(timezone.utc) + timedelta(minutes=2)) <= 125
    # um horário que já passou hoje vale para amanhã, não para "agora"
    assert 86400 - 185 <= wait_for(datetime.now(timezone.utc) - timedelta(minutes=2)) <= 86400 - 55


@needs_shell_tools
@pytest.mark.parametrize("schedule", ["25:00", "3:30", "03:60", "meia-noite"])
def test_agendador_recusa_horario_invalido(lab, schedule):
    result = lab.run("scheduler.sh", extra={"BACKUP_SCHEDULE_UTC": schedule}, timeout=10)

    assert result.returncode != 0
    assert "BACKUP_SCHEDULE_UTC" in result.stderr


@needs_shell_tools
def test_healthcheck_reflete_a_idade_do_ultimo_backup_bom(lab, tmp_path):
    started = tmp_path / "started"
    extra = {"BACKUP_STARTED_FILE": str(started), "BACKUP_MAX_AGE_HOURS": "36"}
    state = lab.backups / ".state"
    state.mkdir()

    # nenhum backup e o container acabou de subir: dentro da carência do primeiro backup
    started.write_text(str(int(time.time())), encoding="utf-8")
    assert lab.run("healthcheck.sh", extra=extra).returncode == 0
    # nenhum backup e a carência acabou: falha
    started.write_text(str(int(time.time()) - 3 * 3600), encoding="utf-8")
    assert lab.run("healthcheck.sh", extra=extra).returncode == 1
    # backup de ontem: saudável
    (state / "last_success").write_text(str(int(time.time()) - 24 * 3600), encoding="utf-8")
    assert lab.run("healthcheck.sh", extra=extra).returncode == 0
    # backup de 2 dias atrás: o backup diário parou
    (state / "last_success").write_text(str(int(time.time()) - 48 * 3600), encoding="utf-8")
    failed = lab.run("healthcheck.sh", extra=extra)
    assert failed.returncode == 1 and "48h" in failed.stderr


# --- compose, Dockerfile, documentação ------------------------------------------------------


def test_compose_de_homologacao_tem_o_servico_de_backup_diario():
    definition = compose()
    backup = definition["services"]["backup"]

    assert backup["build"]["dockerfile"] == "docker/backup/Dockerfile"
    for name in ("BACKUP_SCHEDULE_UTC", "BACKUP_RETENTION_DAYS", "BACKUP_AGE_RECIPIENT", "BACKUP_S3_BUCKET"):
        assert name in backup["environment"], name
    assert any(str(volume).endswith(":/backups") for volume in backup["volumes"])
    for dependency in ("db", "mongo", "minio", "db-init", "mongo-init", "minio-init"):
        assert dependency in backup["depends_on"], dependency
    assert "backup_data" in definition["volumes"]
    assert backup["restart"] == "unless-stopped"


def test_servico_de_backup_nao_usa_credencial_root_de_nenhum_banco():
    env = compose()["services"]["backup"]["environment"]
    rendered = json.dumps(env)

    assert "MONGO_ROOT" not in rendered and "MINIO_ROOT" not in rendered
    assert "${POSTGRES_PASSWORD" not in rendered  # só POSTGRES_BACKUP_PASSWORD
    assert env["BACKUP_POSTGRES_USER"].startswith("${POSTGRES_BACKUP_USER")


@pytest.mark.parametrize("service", APP_SERVICES)
def test_servicos_da_aplicacao_rodam_sem_root_e_com_filesystem_restrito(service):
    definition = compose()["services"][service]

    assert definition["user"] == "10001:10001"
    assert definition["read_only"] is True
    assert definition["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in definition["security_opt"]
    assert any(str(entry).startswith("/tmp") for entry in definition["tmpfs"])


def test_celery_beat_grava_a_agenda_no_tmpfs_porque_o_filesystem_e_somente_leitura():
    assert "--schedule=/tmp/celerybeat-schedule" in compose()["services"]["beat"]["command"]


def test_servicos_de_dados_tambem_perdem_privilegios():
    services = compose()["services"]
    for name in ("db", "mongo", "redis", "minio", "caddy", "backup", "db-init", "mongo-init", "minio-init"):
        definition = services[name]
        assert definition["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in definition["security_opt"], name
    assert services["db"]["user"] == "70:70" and services["mongo"]["user"] == "999:999"
    assert services["backup"]["user"] == "10002:10002"
    assert services["caddy"]["cap_add"] == ["NET_BIND_SERVICE"]


def test_redis_sobe_pelo_entrypoint_da_imagem_e_nao_por_sh_c_como_root():
    command = compose()["services"]["redis"]["command"]

    assert command[0] == "redis-server" and "sh" not in command
    assert "--requirepass" in command


def test_api_e_worker_usam_usuarios_de_servico_e_nao_a_credencial_root():
    environment = compose()["x-api-environment"]

    assert "MONGO_ROOT" not in environment["CREDLY_MONGO_URL"]
    assert "MONGO_APP_PASSWORD" in environment["CREDLY_MONGO_URL"]
    assert "MINIO_ROOT" not in environment["CREDLY_OBJECT_STORAGE_ACCESS_KEY"]
    assert "MINIO_ROOT" not in environment["CREDLY_OBJECT_STORAGE_SECRET_KEY"]


def test_senhas_e_chaves_do_compose_de_homologacao_nao_tem_valor_padrao():
    text = HOMOLOG.read_text(encoding="utf-8")
    with_default = re.findall(r"\$\{([A-Z_]*(?:PASSWORD|SECRET)[A-Z_]*):-([^}]+)\}", text)

    assert with_default == [], with_default


def test_toda_variavel_obrigatoria_do_compose_esta_no_exemplo_de_ambiente():
    text = HOMOLOG.read_text(encoding="utf-8")
    example = (ROOT / ".env.homolog.example").read_text(encoding="utf-8")
    required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", text))

    missing = sorted(name for name in required if not re.search(rf"^{name}=", example, re.M))
    assert missing == []
    for name in ("BACKUP_RETENTION_DAYS", "BACKUP_AGE_RECIPIENT", "BACKUP_S3_BUCKET", "BACKUP_VOLUME"):
        assert re.search(rf"^#?\s*{name}=", example, re.M), name


def test_dockerfile_da_aplicacao_termina_sem_root_depois_de_copiar_o_codigo():
    lines = [line.strip() for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()]
    user_line = max(i for i, line in enumerate(lines) if line.startswith("USER "))
    last_copy = max(i for i, line in enumerate(lines) if line.startswith("COPY "))

    assert lines[user_line] == "USER credly"
    assert user_line > last_copy
    assert any("useradd" in line and "10001" in line for line in lines) or any(
        "--uid 10001" in line for line in lines
    )


def test_imagem_de_backup_roda_sem_root_com_healthcheck():
    text = (ROOT / "docker" / "backup" / "Dockerfile").read_text(encoding="utf-8")

    assert re.search(r"^USER backup$", text, re.M)
    assert "HEALTHCHECK" in text and 'CMD ["scheduler.sh"]' in text
    for tool in ("postgresql16-client", "mongodb-tools", "rclone", "age", "jq"):
        assert tool in text, tool


def test_workflow_de_homologacao_publica_a_imagem_de_backup():
    workflow = (ROOT / ".github" / "workflows" / "homolog.yml").read_text(encoding="utf-8")

    assert "credly-backup" in workflow and "docker/backup/Dockerfile" in workflow


def test_teste_de_restauracao_e_o_runbook_existem_e_se_referenciam():
    script = SCRIPTS / "test-restore.sh"
    runbook = (ROOT / "docs" / "backup-restauracao.md").read_text(encoding="utf-8")

    assert script.is_file() and os.access(script, os.X_OK)
    assert "deploy/backup/test-restore.sh" in runbook
    for topic in ("RPO", "RTO", "BACKUP_RETENTION_DAYS", "restore.sh", "age-keygen"):
        assert topic in runbook, topic
    for name in ("backup.sh", "restore.sh", "scheduler.sh", "healthcheck.sh", "lib.sh"):
        assert os.access(SCRIPTS / name, os.X_OK), name
