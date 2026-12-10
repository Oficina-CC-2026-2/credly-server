"""O uv.lock não volta para versões com vulnerabilidade publicada (pip-audit da avaliação).

Piso = menor versão que fecha todas as advisories conhecidas do pacote em 2026-12 (veja o
relatório da fatia deps-lows). O teste lê o uv.lock, que é o que o CI e o Docker instalam,
e o pyproject, que impede o resolvedor de descer de novo.
"""
import asyncio
import tomllib
from pathlib import Path

import httpx
import pytest
from packaging.version import Version

from app.infrastructure.settings import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
LOCK = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
LOCKED = {package["name"]: Version(package["version"]) for package in LOCK["package"]}

# pacote -> (piso, o que o piso corrige)
FLOORS = {
    "pillow": ("13.0.0", "59 avisos distintos no decodificador de imagens (o OCR abre arquivos do usuário)"),
    "pyjwt": ("2.15.0", "17 avisos distintos na validação de tokens"),
    "starlette": ("1.3.1", "7 avisos distintos do framework HTTP (a 0.38 era a faixa vulnerável)"),
    "python-dotenv": ("1.2.2", "CVE-2026-28684"),
    "pytest": ("9.0.3", "CVE-2025-71176 (dependência de desenvolvimento)"),
    "pymongo": ("4.18.3", "CVE-2026-106435"),
    "python-multipart": ("0.0.27", "PYSEC-2026-3039 (o piso do pyproject era 0.0.9)"),
    "certifi": ("2026.10.18", "PYSEC-2026-4320"),
    "dnspython": ("2.9.2", "CVE-2026-114605 e CVE-2026-128089"),
}


@pytest.mark.parametrize(("package", "floor"), [(name, spec[0]) for name, spec in FLOORS.items()])
def test_locked_version_is_at_or_above_the_patched_floor(package, floor):
    assert package in LOCKED, f"{package} saiu do uv.lock; remova o piso se a dependência deixou de existir"
    assert LOCKED[package] >= Version(floor), f"{package} {LOCKED[package]} < {floor}: {FLOORS[package][1]}"


def test_fastapi_is_a_release_that_accepts_the_patched_starlette():
    """O FastAPI 0.115.0 exigia starlette<0.39, que é justamente a faixa vulnerável."""
    assert LOCKED["fastapi"] >= Version("0.134.0")


def test_transitive_floors_are_pinned_in_pyproject_so_the_resolver_cannot_go_back():
    constraints = {item.split(">=")[0]: item.split(">=")[1] for item in PYPROJECT["tool"]["uv"]["constraint-dependencies"]}
    for package in ("certifi", "dnspython", "pymongo", "starlette"):
        assert Version(constraints[package]) >= Version(FLOORS[package][0])


def test_pytest_no_longer_needs_the_old_starlette_warning_filter():
    """Starlette 1.x importa python_multipart direto: o filtro do 0.38 ficou sem objeto."""
    options = PYPROJECT["tool"]["pytest"]["ini_options"]
    assert "filterwarnings" not in options


def test_json_body_needs_the_json_content_type_after_the_fastapi_upgrade():
    """Mudança de contrato do FastAPI novo: corpo JSON só vale com `Content-Type: application/json`.

    Antes, `text/plain` ou a ausência do cabeçalho ainda eram lidos como JSON. O painel e o app
    já enviam o cabeçalho (api-client.ts), então nada quebra; clientes soltos precisam enviá-lo.
    """
    app = create_app(Settings(jwt_secret="x" * 40, _env_file=None))

    async def post(headers: dict[str, str]) -> int:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/auth/refresh", content=b'{"refresh_token": "abc"}', headers=headers)
            return response.status_code

    assert asyncio.run(post({"Content-Type": "text/plain"})) == 422
    assert asyncio.run(post({})) == 422
    assert asyncio.run(post({"Content-Type": "application/json"})) != 422
