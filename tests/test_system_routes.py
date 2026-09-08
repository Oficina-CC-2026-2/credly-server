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
