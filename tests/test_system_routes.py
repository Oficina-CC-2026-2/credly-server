import asyncio

import httpx
from fastapi import FastAPI

from app.infrastructure.settings import Settings
from app.main import create_app


def request(application: FastAPI, path: str) -> httpx.Response:
    async def send_request() -> httpx.Response:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.get(path)

    return asyncio.run(send_request())


def test_root_reports_api_status() -> None:
    response = request(create_app(), "/")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_reports_healthy_status() -> None:
    response = request(create_app(), "/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_app_factory_accepts_explicit_settings() -> None:
    application = create_app(
        Settings(app_name="Credly Test Server", app_version="9.9.9")
    )

    assert application.title == "Credly Test Server"
    assert application.version == "9.9.9"


class FakeDependencyHealth:
    def __init__(self, checks: dict[str, bool]) -> None:
        self.checks = checks

    async def check(self) -> dict[str, bool]:
        return self.checks


def test_readiness_reports_every_dependency_when_all_are_up() -> None:
    application = create_app()
    application.state.dependency_health = FakeDependencyHealth(
        {"postgres": True, "mongodb": True, "redis": True, "object_storage": True}
    )

    response = request(application, "/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {
        "postgres": "ok", "mongodb": "ok", "redis": "ok", "object_storage": "ok",
    }}


def test_readiness_fails_when_a_dependency_is_down() -> None:
    application = create_app()
    application.state.dependency_health = FakeDependencyHealth(
        {"postgres": True, "mongodb": True, "redis": False, "object_storage": True}
    )

    response = request(application, "/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
    assert response.json()["checks"]["redis"] == "error"


def test_readiness_fails_before_dependencies_are_wired() -> None:
    response = request(create_app(), "/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {}}
