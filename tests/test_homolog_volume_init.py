"""Atualização de homologação sobre volumes existentes: o serviço `volume-init`.

A versão anterior (main) rodava o Redis como root e gravou o AOF como root; o compose novo roda Postgres,
Mongo, Redis, MinIO e backup sem root e sem capabilities, então nenhum deles consegue consertar o dono de
um volume antigo (o Redis ficava `unhealthy` com `chown: ... Permission denied` e a API, o worker e o beat
nem iniciavam). O `volume-init` roda antes, como root com o mínimo de capabilities, e acerta o dono.

Estes testes leem o compose e garantem a cadeia: o init existe e é restrito, todo volume persistente está
coberto por ele e todo serviço que o monta espera o init terminar. `violations()` recebe o compose já
carregado, então os testes abaixo também a exercitam contra cópias quebradas de propósito. Para apontar o
conjunto inteiro para outro arquivo (por exemplo, o compose antigo):

    git show HEAD:docker-compose.homolog.yml > /tmp/antigo.yml
    HOMOLOG_COMPOSE_FILE=/tmp/antigo.yml uv run pytest -q tests/test_homolog_volume_init.py
"""
import copy
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = Path(os.environ.get("HOMOLOG_COMPOSE_FILE", ROOT / "docker-compose.homolog.yml"))

INIT = "volume-init"
# Volumes de dados que precisam estar cobertos pelo init (um volume persistente novo entra aqui e no init).
PERSISTENT_VOLUMES = {"postgres_data", "mongo_data", "mongo_configdb", "redis_data", "minio_data", "backup_data"}
# O Caddy roda como root no container: o volume dele já é de root, não há dono a acertar.
ROOT_OWNED_VOLUMES = {"caddy_data", "caddy_config"}
# CHOWN troca o dono; DAC_READ_SEARCH atravessa diretórios 0700 de outro dono (appendonlydir do Redis).
INIT_CAPABILITIES = {"CHOWN", "DAC_READ_SEARCH", "FOWNER"}
SERVICES_WITH_PERSISTENT_DATA = {
    "db": "postgres_data", "mongo": "mongo_data", "redis": "redis_data", "minio": "minio_data", "backup": "backup_data",
}
COMPLETED = "service_completed_successfully"


def load(path: Path = COMPOSE_FILE) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


VOLUME_ENTRY = re.compile(r"(\$\{[^}]+\}|[^:]+):([^:]+)(?::[a-z,]+)?")


def split_volume(entry: str) -> tuple[str, str]:
    """(origem literal, ponto de montagem) de uma entrada `origem:destino[:modo]` de volumes."""
    match = VOLUME_ENTRY.fullmatch(entry)
    return (match.group(1), match.group(2)) if match else (entry, "")


def resolved_source(entry: str) -> str:
    """Origem do volume, resolvendo `${VAR:-padrão}` para o padrão (BACKUP_VOLUME vira backup_data)."""
    source = split_volume(entry)[0]
    match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]+)\}", source)
    return match.group(1) if match else source


def named_mounts(service: dict, volumes: dict) -> dict[str, str]:
    """{volume nomeado: ponto de montagem} dos volumes de dados do serviço (ignora bind mounts)."""
    return {
        resolved_source(entry): split_volume(entry)[1]
        for entry in service.get("volumes", [])
        if resolved_source(entry) in volumes
    }


def user_of(service: dict) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d+):(\d+)", str(service.get("user", "")))
    return (int(match.group(1)), int(match.group(2))) if match else None


def depends_on_init(service: dict) -> bool:
    return (service.get("depends_on") or {}).get(INIT, {}).get("condition") == COMPLETED


def init_owners(init: dict) -> dict[str, tuple[int, int]]:
    """{ponto de montagem: (uid, gid)} lido das linhas `fix <pasta> <uid> <gid>` do script do init."""
    script = "\n".join(init.get("command", []))
    return {path: (int(uid), int(gid)) for path, uid, gid in re.findall(r"^fix (\S+) (\d+) (\d+)$", script, re.M)}


def init_violations(init: dict, volumes: dict) -> list[str]:
    """O init é a única parte da stack de dados que roda como root: restrito ao mínimo, sem rede."""
    problems = []
    if str(init.get("user")) not in ("0:0", "0", "root"):
        problems.append(f"{INIT} precisa rodar como root para trocar o dono")
    if init.get("cap_drop") != ["ALL"]:
        problems.append(f"{INIT} precisa de cap_drop: [ALL]")
    capabilities = set(init.get("cap_add", []))
    if "CHOWN" not in capabilities or not capabilities <= INIT_CAPABILITIES:
        problems.append(f"{INIT} só pode ter {sorted(INIT_CAPABILITIES)} (e precisa de CHOWN); tem {sorted(capabilities)}")
    if "no-new-privileges:true" not in init.get("security_opt", []):
        problems.append(f"{INIT} sem no-new-privileges")
    if init.get("read_only") is not True:
        problems.append(f"{INIT} precisa de filesystem somente leitura")
    if init.get("network_mode") != "none" or init.get("networks"):
        problems.append(f"{INIT} não pode ter rede")
    if init.get("ports"):
        problems.append(f"{INIT} não pode publicar porta")
    if init.get("restart") != "no":
        problems.append(f'{INIT} é de uma execução: restart: "no"')
    if not re.fullmatch(r"alpine:\d+\.\d+", str(init.get("image"))):
        problems.append(f"{INIT} usa imagem {init.get('image')}: fixe a tag do alpine (sem latest)")

    # Só volumes nomeados literais: o init nunca recebe caminho do host (BACKUP_VOLUME no host não é tocado).
    for entry in init.get("volumes", []):
        if split_volume(entry)[0] not in volumes:
            problems.append(f"{INIT} monta {entry}, que não é um volume nomeado literal do compose")
    mounted = set(named_mounts(init, volumes).values())
    owners = init_owners(init)
    for target in sorted(mounted - set(owners)):
        problems.append(f"{INIT} monta {target} mas não tem `fix {target} <uid> <gid>`")
    for target in sorted(set(owners) - mounted):
        problems.append(f"`fix {target}` no {INIT} não corresponde a nenhum volume montado")
    return problems


def violations(compose: dict) -> list[str]:
    services, volumes = compose.get("services", {}), compose.get("volumes") or {}
    problems = []
    init = services.get(INIT)
    if init is None:
        problems.append(f"serviço {INIT} não existe")
        init = {}
    else:
        problems += init_violations(init, volumes)
    init_mounts = named_mounts(init, volumes)
    owners = init_owners(init)

    # Todo volume de dados de um serviço está coberto pelo init, e o serviço espera o init terminar.
    for name, service in services.items():
        if name == INIT:
            continue
        for volume in named_mounts(service, volumes):
            if volume in ROOT_OWNED_VOLUMES:
                continue
            if volume not in init_mounts:
                problems.append(f"{name} monta {volume}, que o {INIT} não cobre")
                continue
            if not depends_on_init(service):
                problems.append(f"{name} monta {volume} sem depends_on: {INIT} ({COMPLETED})")
            owner, expected = user_of(service), owners.get(init_mounts[volume])
            if owner is None:
                problems.append(f"{name} precisa de `user: uid:gid` numérico (dono de {volume})")
            elif owner != expected:
                problems.append(f"{name} roda como {owner} mas o {INIT} acerta {volume} para {expected}")
    for volume in sorted(PERSISTENT_VOLUMES - set(init_mounts)):
        problems.append(f"volume persistente {volume} fora do {INIT}")

    # Redis: sem root e sem capability nenhuma (o init já deixou o volume dele).
    redis = services.get("redis", {})
    if redis.get("cap_add"):
        problems.append("redis não pode ter cap_add")
    if redis.get("cap_drop") != ["ALL"]:
        problems.append("redis precisa de cap_drop: [ALL]")
    if user_of(redis) is None or user_of(redis)[0] == 0:
        problems.append("redis precisa rodar como usuário numérico não root")
    return problems


def test_compose_atual_cumpre_a_cadeia_do_volume_init():
    assert violations(load()) == []


def test_volume_init_roda_como_root_com_o_minimo_e_sem_rede():
    init = load()["services"][INIT]

    assert init["user"] == "0:0"
    assert init["cap_drop"] == ["ALL"]
    assert set(init["cap_add"]) == INIT_CAPABILITIES
    assert init["network_mode"] == "none"
    assert "ports" not in init and "networks" not in init
    assert init["read_only"] is True
    assert init["restart"] == "no"


def test_alpine_do_init_e_o_mesmo_das_imagens_do_projeto():
    image = load()["services"][INIT]["image"]
    for dockerfile in ("docker/minio/Dockerfile", "docker/backup/Dockerfile"):
        text = (ROOT / dockerfile).read_text(encoding="utf-8")
        assert f"FROM {image}" in text, f"{dockerfile} usa outra base além de {image}"


@pytest.mark.parametrize(("service", "volume"), sorted(SERVICES_WITH_PERSISTENT_DATA.items()))
def test_servico_de_dados_espera_o_init_e_usa_o_dono_que_o_init_acerta(service, volume):
    compose = load()
    definition = compose["services"][service]
    mounts = named_mounts(definition, compose["volumes"])

    assert volume in mounts
    assert depends_on_init(definition)
    assert user_of(definition) == init_owners(compose["services"][INIT])[f"/volumes/{volume}"]


def test_mongo_cobre_dados_e_configdb():
    compose = load()
    mounts = named_mounts(compose["services"]["mongo"], compose["volumes"])

    assert set(mounts) == {"mongo_data", "mongo_configdb"}
    assert set(init_owners(compose["services"][INIT]).values()) >= {(999, 999)}


def test_backup_volume_do_host_nao_e_tocado_pelo_init():
    compose = load()
    backup = [entry for entry in compose["services"]["backup"]["volumes"] if entry.endswith(":/backups")]
    init_volumes = compose["services"][INIT]["volumes"]

    # O backup aceita volume nomeado ou pasta do host (BACKUP_VOLUME); o init só monta o volume nomeado.
    assert backup == ["${BACKUP_VOLUME:-backup_data}:/backups"]
    assert not any("BACKUP_VOLUME" in entry or entry.startswith(("/", ".")) for entry in init_volumes)
    assert "backup_data:/volumes/backup_data" in init_volumes


def test_script_do_init_nao_segue_links_nem_atravessa_montagens_e_corrige_o_modo_do_redis():
    script = "\n".join(load()["services"][INIT]["command"])

    assert "chown -h" in script and "-xdev" in script
    assert "chown -R" not in script
    assert "fix_mode /volumes/redis_data/appendonlydir 755" in script
    assert 'chmod "$$2" "$$1"' in script


def test_dono_do_minio_e_o_mesmo_no_compose_e_no_dockerfile():
    text = (ROOT / "docker" / "minio" / "Dockerfile").read_text(encoding="utf-8")
    uid, gid = user_of(load()["services"]["minio"])

    assert re.search(rf"addgroup -S -g {gid} minio", text)
    assert re.search(rf"adduser -S -u {uid} -G minio minio", text)


def test_caddy_fica_fora_do_init_porque_roda_como_root():
    compose = load()
    caddy_volumes = set(named_mounts(compose["services"]["caddy"], compose["volumes"]))

    assert caddy_volumes == ROOT_OWNED_VOLUMES
    assert not caddy_volumes & set(named_mounts(compose["services"][INIT], compose["volumes"]))
    assert str(compose["services"]["caddy"].get("user", "root")) in ("root", "0", "0:0")


# --- a verificação pega as regressões (cópias quebradas de propósito) -------------------------


def broken(change) -> list[str]:
    compose = copy.deepcopy(load())
    change(compose)
    return violations(compose)


def test_sem_o_servico_volume_init_a_verificacao_falha():
    problems = broken(lambda c: c["services"].pop(INIT))

    assert f"serviço {INIT} não existe" in problems
    assert "db monta postgres_data, que o volume-init não cobre" in problems


@pytest.mark.parametrize("service", sorted(SERVICES_WITH_PERSISTENT_DATA))
def test_servico_que_nao_espera_o_init_e_apontado(service):
    problems = broken(lambda c: c["services"][service].pop("depends_on"))

    assert any(f"{service} monta" in problem and "sem depends_on" in problem for problem in problems), problems


def test_volume_persistente_novo_sem_cobertura_quebra_o_teste():
    def add_volume(compose):
        compose["volumes"]["relatorios_data"] = None
        compose["services"]["worker"]["volumes"] = ["relatorios_data:/relatorios"]

    assert "worker monta relatorios_data, que o volume-init não cobre" in broken(add_volume)


def test_volume_removido_do_init_e_apontado():
    def drop_redis(compose):
        compose["services"][INIT]["volumes"] = [
            entry for entry in compose["services"][INIT]["volumes"] if not entry.startswith("redis_data:")
        ]

    problems = broken(drop_redis)
    assert any("redis monta redis_data, que o volume-init não cobre" == problem for problem in problems), problems
    assert "volume persistente redis_data fora do volume-init" in problems


def test_redis_com_capabilities_ou_como_root_e_apontado():
    def regress(compose):
        compose["services"]["redis"]["cap_add"] = ["CHOWN", "SETUID", "SETGID"]
        del compose["services"]["redis"]["user"]

    problems = broken(regress)
    assert "redis não pode ter cap_add" in problems
    assert "redis precisa rodar como usuário numérico não root" in problems


def test_init_com_capability_a_mais_ou_com_rede_e_apontado():
    def widen(compose):
        compose["services"][INIT]["cap_add"] = ["CHOWN", "DAC_OVERRIDE", "NET_ADMIN"]
        del compose["services"][INIT]["network_mode"]
        compose["services"][INIT]["ports"] = ["80:80"]

    problems = broken(widen)
    assert any("só pode ter" in problem for problem in problems)
    assert f"{INIT} não pode ter rede" in problems
    assert f"{INIT} não pode publicar porta" in problems


def test_dono_divergente_entre_servico_e_init_e_apontado():
    problems = broken(lambda c: c["services"]["redis"].update(user="0:0"))

    assert any("redis roda como (0, 0) mas o volume-init acerta redis_data" in problem for problem in problems)


def test_bind_mount_no_init_e_apontado():
    problems = broken(lambda c: c["services"][INIT]["volumes"].append("${BACKUP_VOLUME:-backup_data}:/volumes/host"))

    assert any("não é um volume nomeado literal" in problem for problem in problems), problems


# --- o script do init, de verdade ------------------------------------------------------------

needs_posix_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "find", "chown", "stat", "wc")),
    reason="precisa de bash, find, chown, stat e wc",
)


def run_init_fix(tmp_path: Path, uid: int, gid: int) -> subprocess.CompletedProcess:
    """Roda a função `fix` do compose (a mesma que o contêiner executa) numa pasta de teste."""
    script = "\n".join(load()["services"][INIT]["command"]).replace("$$", "$")
    function_only = "\n".join(
        line
        for line in script.splitlines()
        if not line.startswith(("fix /volumes/", "fix_mode /volumes/"))
    )
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    calls = tmp_path / "chown-calls"
    (stub / "chown").write_text(f'#!/bin/sh\necho "chown $*" >> "{calls}"\n', encoding="utf-8")
    (stub / "chown").chmod(0o755)
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True, exist_ok=True)
    (data / "sub" / "arquivo").write_text("x", encoding="utf-8")
    return subprocess.run(
        ["bash", "-c", f"{function_only}\nfix '{data}' {uid} {gid}"],
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=30,
    )


def run_init_fix_mode(tmp_path: Path, mode: str) -> subprocess.CompletedProcess:
    """Roda a função de modo do compose sobre um appendonlydir 0700 real."""
    script = "\n".join(load()["services"][INIT]["command"]).replace("$$", "$")
    function_only = "\n".join(
        line
        for line in script.splitlines()
        if not line.startswith(("fix /volumes/", "fix_mode /volumes/"))
    )
    appendonlydir = tmp_path / "appendonlydir"
    if not appendonlydir.exists():
        appendonlydir.mkdir()
        appendonlydir.chmod(0o700)
    return subprocess.run(
        ["bash", "-c", f"{function_only}\nfix_mode '{appendonlydir}' {mode}"],
        capture_output=True,
        text=True,
        timeout=30,
    )


@needs_posix_tools
def test_script_nao_mexe_em_nada_quando_o_dono_ja_esta_certo(tmp_path):
    result = run_init_fix(tmp_path, os.getuid(), os.getgid())

    assert result.returncode == 0, result.stderr
    assert "nada a corrigir" in result.stdout
    assert not (tmp_path / "chown-calls").exists()


@needs_posix_tools
def test_script_corrige_so_o_que_esta_errado_sem_seguir_links(tmp_path):
    wrong_uid = os.getuid() + 1
    result = run_init_fix(tmp_path, wrong_uid, os.getgid())

    assert result.returncode == 0, result.stderr
    # pasta raiz, subpasta e arquivo: três entradas, corrigidas num `chown -h` em lote
    assert "corrigido para" in result.stdout and "3 entradas" in result.stdout
    calls = (tmp_path / "chown-calls").read_text(encoding="utf-8")
    assert f"chown -h {wrong_uid}:{os.getgid()} " in calls


@needs_posix_tools
def test_script_corrige_appendonlydir_0700_e_depois_e_idempotente(tmp_path):
    first = run_init_fix_mode(tmp_path, "755")
    assert first.returncode == 0, first.stderr
    assert (tmp_path / "appendonlydir").stat().st_mode & 0o777 == 0o755
    assert "corrigido de 700 para 755" in first.stdout

    second = run_init_fix_mode(tmp_path, "755")
    assert second.returncode == 0, second.stderr
    assert "já é 755" in second.stdout


# --- BACKUP_VOLUME apontando para uma pasta do host ------------------------------------------


@needs_posix_tools
@pytest.mark.skipif(os.geteuid() == 0, reason="root escreve em qualquer pasta")
def test_backup_recusa_subir_em_pasta_sem_permissao_de_escrita_e_explica(tmp_path):
    readonly = tmp_path / "pasta-do-host"
    readonly.mkdir()
    readonly.chmod(0o555)
    try:
        for backup_dir in (readonly, tmp_path / "inexistente"):
            result = subprocess.run(
                ["bash", str(ROOT / "deploy" / "backup" / "scheduler.sh")],
                env={**os.environ, "BACKUP_DIR": str(backup_dir)}, capture_output=True, text=True, timeout=10,
            )

            assert result.returncode != 0
            assert "não é gravável" in result.stderr and "BACKUP_VOLUME" in result.stderr and "chown" in result.stderr
    finally:
        readonly.chmod(0o755)
