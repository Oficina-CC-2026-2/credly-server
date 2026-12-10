from fastapi.testclient import TestClient

from app.infrastructure.settings import Settings
from app.main import create_app


def make_client(**overrides) -> TestClient:
    # Sem "with", o lifespan não roda: não precisa de Redis/Postgres.
    overrides.setdefault("environment", "test")
    return TestClient(create_app(Settings(_env_file=None, **overrides)))


def test_headers_basicos_em_rota_da_api():
    r = make_client().get("/rota-que-nao-existe")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert "default-src 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Cache-Control"] == "no-store"


def test_docs_sem_csp_restrito():
    r = make_client().get("/openapi.json")
    assert r.status_code == 200
    assert "Content-Security-Policy" not in r.headers
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_hsts_desligado_por_padrao_em_development():
    r = make_client(environment="development").get("/rota-que-nao-existe")
    assert "Strict-Transport-Security" not in r.headers


def test_hsts_ligado_por_padrao_fora_de_development():
    for environment in ("test", "production"):
        r = make_client(environment=environment).get("/rota-que-nao-existe")
        assert r.headers["Strict-Transport-Security"].startswith("max-age=31536000"), environment
        assert "includeSubDomains" in r.headers["Strict-Transport-Security"]


def test_hsts_ligado_por_flag():
    r = make_client(environment="development", security_hsts_enabled=True).get("/rota-que-nao-existe")
    assert r.headers["Strict-Transport-Security"].startswith("max-age=31536000")


def test_hsts_pode_ser_desligado_explicitamente_fora_de_development():
    r = make_client(environment="production", security_hsts_enabled=False).get("/rota-que-nao-existe")
    assert "Strict-Transport-Security" not in r.headers


def test_hsts_segue_a_variavel_de_ambiente(monkeypatch):
    monkeypatch.setenv("CREDLY_ENVIRONMENT", "production")
    assert Settings(_env_file=None).security_hsts_enabled is True
    monkeypatch.setenv("CREDLY_SECURITY_HSTS_ENABLED", "false")
    assert Settings(_env_file=None).security_hsts_enabled is False


def test_cors_continua_funcionando_com_headers():
    r = make_client().options("/auth/login", headers={
        "Origin": "http://localhost:8081",
        "Access-Control-Request-Method": "POST",
    })
    assert r.headers.get("access-control-allow-origin") == "http://localhost:8081"