from app.infrastructure.settings import Settings
from app.main import create_app


AUTH_PATHS = ("/auth/login", "/auth/refresh", "/auth/logout", "/auth/me")


def openapi_schema() -> dict:
    return create_app(Settings(
        jwt_secret="test-only-signing-key-with-at-least-32-bytes",
        _env_file=None,
    )).openapi()


def test_openapi_documents_every_auth_endpoint_and_schema_examples():
    schema = openapi_schema()

    assert all(path in schema["paths"] for path in AUTH_PATHS)
    assert not any(path.startswith("/test-") for path in schema["paths"])
    schema_names = (
        "LoginRequest",
        "TokenResponse",
        "RefreshRequest",
        "AccessTokenResponse",
        "MeResponse",
        "ErrorResponse",
    )
    for name in schema_names:
        assert schema["components"]["schemas"][name]["examples"]

    rendered = str(schema)
    assert "admin@empresaa.com" not in rendered
    assert "123456" not in rendered


def test_openapi_configures_bearer_authorization_for_protected_auth_route():
    schema = openapi_schema()
    bearer = schema["components"]["securitySchemes"]["BearerAuth"]

    assert bearer["type"] == "http"
    assert bearer["scheme"] == "bearer"
    assert schema["paths"]["/auth/me"]["get"]["security"] == [{"BearerAuth": []}]


def test_openapi_describes_auth_error_responses():
    paths = openapi_schema()["paths"]

    expected = {
        ("/auth/login", "post"): {"401", "429", "503"},
        ("/auth/refresh", "post"): {"401", "503"},
        ("/auth/logout", "post"): {"503"},
        ("/auth/me", "get"): {"401", "404", "503"},
    }
    for (path, method), statuses in expected.items():
        responses = paths[path][method]["responses"]
        assert statuses <= responses.keys()
        assert all(responses[status]["description"] for status in statuses)
