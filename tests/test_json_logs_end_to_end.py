"""Logs em JSON de ponta a ponta: API, worker e beat, sem linha de texto solta.

Antes só os eventos da aplicação eram JSON. O Uvicorn escrevia as linhas de partida em texto, e o
Celery imprimia o banner, a tabela de tarefas e o "Warm shutdown" direto no console. Quem lê esses
logs com um coletor (uma linha, um JSON) perdia ou quebrava nessas linhas.

- Uvicorn: `--log-config app/infrastructure/uvicorn_logging.json` (JSON + filtro de dados pessoais).
- Celery: `--quiet` tira o banner; as mensagens de parada passam pelo logging.
Os testes sobem os processos de verdade e conferem cada linha de stdout e stderr.
"""
import json
import logging
import logging.config
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LOG_CONFIG = "app/infrastructure/uvicorn_logging.json"
REAL_DATABASES = os.getenv("S503_REAL_DATABASES") == "1"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def clean_env(**extra: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "VIRTUAL_ENV") if key in os.environ}
    env.update({"PYTHONUNBUFFERED": "1", **extra})
    return env


def not_json(output: str) -> list[str]:
    bad = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            assert isinstance(json.loads(line), dict)
        except (ValueError, AssertionError):
            bad.append(line)
    return bad


def messages(output: str) -> list[str]:
    return [json.loads(line)["message"] for line in output.splitlines() if line.strip()]


def run_until(command: list[str], ready, env: dict[str, str], *, timeout: float = 40.0) -> str:
    """Sobe o processo, espera `ready()` ser verdadeiro, manda SIGTERM e devolve stdout+stderr."""
    process = subprocess.Popen(
        command, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and process.poll() is None:
            if ready():
                break
            time.sleep(0.2)
        else:
            if process.poll() is None:
                raise AssertionError("o processo não ficou pronto a tempo")
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            output, _ = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
    return output


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


# ------------------------------------------------------------------ configuração do Uvicorn


@pytest.fixture
def restore_logging():
    names = ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (list(logging.getLogger(name).handlers), logging.getLogger(name).level,
               logging.getLogger(name).propagate, logging.getLogger(name).disabled)
        for name in names
    }
    yield
    for name, (handlers, level, propagate, disabled) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled


def test_uvicorn_log_config_sends_startup_and_access_through_the_json_formatter(
    capsys, restore_logging
):
    config = json.loads((ROOT / LOG_CONFIG).read_text(encoding="utf-8"))
    logging.config.dictConfig(config)

    logging.getLogger("uvicorn.error").info("Started server process [1]")
    logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /x?cpf=529.982.247-25 HTTP/1.1" 200')

    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert out.err == "" and len(lines) == 2
    first, access = (json.loads(line) for line in lines)
    assert first["logger"] == "uvicorn.error" and first["component"] == "api"
    assert first["message"] == "Started server process [1]"
    assert access["logger"] == "uvicorn.access"
    assert "529.982.247-25" not in out.out  # o filtro de dados pessoais vale também aqui


def test_the_uvicorn_log_config_is_the_one_the_deploy_files_use():
    for name in ("Dockerfile", "docker-compose.yml", "docker-compose.homolog.yml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for match in re.finditer(r"uvicorn[^\n]*", text):
            line = match.group(0)
            if "app.main:app" in line or '"app.main:app"' in line:
                # o comando pode quebrar em várias linhas (lista do compose): olha o bloco do comando
                block = text[match.start():match.start() + 400]
                assert LOG_CONFIG in block, f"{name}: uvicorn sem --log-config {LOG_CONFIG}"


def test_every_celery_command_of_the_deploy_files_is_quiet():
    for name in ("docker-compose.yml", "docker-compose.homolog.yml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        commands = [m.start() for m in re.finditer(r"celery", text) if "-A" in text[m.start():m.start() + 60]]
        assert commands, f"{name}: nenhum comando celery encontrado"
        for position in commands:
            assert "--quiet" in text[position:position + 120], f"{name}: celery sem --quiet"


# ------------------------------------------------------------------ processos de verdade


@pytest.mark.parametrize("reload", [False, True], ids=["sem-reload", "com-reload"])
def test_api_process_writes_only_json_lines(reload):
    port = free_port()
    command = [
        sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
        "--no-server-header", "--log-config", LOG_CONFIG,
    ]
    if reload:
        command.append("--reload")
    output = run_until(command, lambda: http_ok(f"http://127.0.0.1:{port}/health"), clean_env())

    assert not_json(output) == []
    texts = messages(output)
    assert "Application startup complete." in texts
    assert any(text.startswith("Uvicorn running on") for text in texts)
    assert any(text == "request_completed" for text in texts)
    assert not any("GET /health" in text for text in texts)  # o access log do Uvicorn segue desligado


@pytest.mark.skipif(not REAL_DATABASES, reason="Exige Redis real (S503_REAL_DATABASES=1)")
def test_worker_process_writes_only_json_lines_including_the_shutdown_message():
    env = clean_env(**{key: value for key, value in os.environ.items() if key.startswith("CREDLY_")})
    command = [
        sys.executable, "-m", "celery", "--quiet", "-A", "app.modules.ocr.worker:celery_app",
        "worker", "--loglevel=info", "--concurrency=1",
    ]
    started = time.monotonic()
    output = run_until(command, lambda: time.monotonic() - started > 6, env)

    assert output.strip(), "o worker não escreveu nada"
    assert not_json(output) == []
    assert any("ready." in text for text in messages(output))
    assert any("Warm shutdown" in text for text in messages(output))  # `docker stop` também é JSON


@pytest.mark.skipif(not REAL_DATABASES, reason="Exige Redis real (S503_REAL_DATABASES=1)")
def test_beat_process_writes_only_json_lines(tmp_path):
    env = clean_env(**{key: value for key, value in os.environ.items() if key.startswith("CREDLY_")})
    command = [
        sys.executable, "-m", "celery", "--quiet", "-A", "app.modules.analytics.worker:celery_app",
        "beat", "--loglevel=info", f"--schedule={tmp_path / 'schedule'}",
    ]
    started = time.monotonic()
    output = run_until(command, lambda: time.monotonic() - started > 4, env)

    assert output.strip()
    assert not_json(output) == []


def test_control_without_the_log_config_the_dev_reloader_writes_text_lines():
    """Controle: sem o `--log-config`, o processo que supervisiona o `--reload` (que ainda não
    importou a app, então não tem o formatador JSON) escreve 3 linhas em texto. É o que o
    testador de integração viu no compose de desenvolvimento."""
    port = free_port()
    command = [
        sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
        "--reload",
    ]
    output = run_until(command, lambda: http_ok(f"http://127.0.0.1:{port}/health"), clean_env())

    text_lines = not_json(output)
    assert len(text_lines) >= 3
    assert any("Uvicorn running on" in line for line in text_lines)


def test_celery_console_messages_go_through_logging(capfd, caplog):
    import app.modules.ocr.worker  # noqa: F401  (instala o redirecionamento ao importar)
    from celery.apps import worker as celery_worker

    with caplog.at_level(logging.INFO, logger="celery.worker"):
        celery_worker.safe_say("worker: Warm shutdown (MainProcess)")

    assert capfd.readouterr().err == ""
    assert "worker: Warm shutdown (MainProcess)" in caplog.text
