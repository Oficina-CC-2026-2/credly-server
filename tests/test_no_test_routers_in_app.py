"""Rotas que só servem a teste não vivem em app/ e nunca chegam à API (nem em development)."""
import ast
import sys
from pathlib import Path

import pytest

from app.infrastructure.settings import Settings
from app.main import create_app
from credly_test_support.routes import route_paths

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"


def test_app_has_no_test_modules():
    assert sorted(path.relative_to(ROOT).as_posix() for path in APP.rglob("test_*.py")) == []
    assert not [name for name in sys.modules if name.startswith("app.") and name.rsplit(".", 1)[-1].startswith("test_")]


def test_app_declares_no_router_with_a_test_prefix():
    offenders = []
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "APIRouter"):
                continue
            for keyword in node.keywords:
                if keyword.arg == "prefix" and isinstance(keyword.value, ast.Constant) \
                        and str(keyword.value.value).startswith("/test"):
                    offenders.append(f"{path.relative_to(ROOT)}: {keyword.value.value}")
    assert offenders == []


def test_app_never_imports_from_tests():
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "credly_test_support" not in text, path
        assert "from tests" not in text and "import tests" not in text, path


@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_application_in_every_environment_exposes_no_test_routes(environment):
    app = create_app(Settings(environment=environment, jwt_secret="x" * 40, _env_file=None))
    paths = route_paths(app)
    assert len(paths) > 50  # percorreu a API de verdade, não só as rotas do Starlette
    assert not [path for path in paths if path.startswith("/test")]
    if environment != "production":
        assert not [path for path in app.openapi()["paths"] if path.startswith("/test")]


def test_the_support_routers_still_exist_for_the_tests_that_use_them():
    from credly_test_support.rbac_router import router as rbac_router
    from credly_test_support.tenant_router import router as tenant_router

    assert {route.path for route in rbac_router.routes} == {
        "/test-s1-05/colaborador", "/test-s1-05/admin",
        "/test-s1-05/financeiro", "/test-s1-05/super-admin",
    }
    assert {route.path for route in tenant_router.routes} == {
        "/test-s1-06/users", "/test-s1-06/users/{user_id}",
    }
