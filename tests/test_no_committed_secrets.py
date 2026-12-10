"""Nenhuma chave privada, JWT ou segredo de exemplo versionado (gitleaks limpo, M-baixo da avaliação)."""
import re
from pathlib import Path

from app.infrastructure.settings import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules", ".mypy_cache", ".ruff_cache"}
TEXT_SUFFIXES = {".py", ".md", ".toml", ".yml", ".yaml", ".json", ".txt", ".env", ".example", ".ini", ".sh", ".cfg", ".pem", ".key"}
# Montado em partes para este arquivo não conter o próprio padrão.
PRIVATE_KEY_MARKER = re.compile("-----BEGIN [A-Z ]*PRIV" + "ATE KEY-----")
KEY_FILE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks"}


def repository_files():
    for path in ROOT.rglob("*"):
        if path.is_file() and not (set(path.relative_to(ROOT).parts) & SKIPPED_DIRS):
            yield path


def test_no_private_key_or_key_file_is_versioned():
    key_files = [p.relative_to(ROOT).as_posix() for p in repository_files() if p.suffix in KEY_FILE_SUFFIXES]
    assert key_files == []
    with_key_block = [
        p.relative_to(ROOT).as_posix()
        for p in repository_files()
        if (p.suffix in TEXT_SUFFIXES or p.name.startswith(".env"))
        and PRIVATE_KEY_MARKER.search(p.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert with_key_block == []


def test_tls_test_material_is_generated_at_runtime_not_read_from_the_repository():
    from credly_test_support.tls import tls_material

    certificate, key = tls_material()
    assert ROOT not in key.parents and ROOT not in certificate.parents
    assert PRIVATE_KEY_MARKER.search(key.read_text(encoding="ascii"))
    assert key.stat().st_mode & 0o077 == 0  # só o dono lê a chave


def test_production_code_carries_no_jwt_shaped_example():
    jwt_shape = re.compile(r"eyJ[A-Za-z0-9_-]{10,}")
    for path in (ROOT / "app").rglob("*.py"):
        assert not jwt_shape.search(path.read_text(encoding="utf-8")), path
    schema = create_app(Settings(jwt_secret="x" * 40, _env_file=None)).openapi()
    assert not jwt_shape.search(str(schema))
