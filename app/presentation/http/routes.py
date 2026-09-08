from fastapi import APIRouter

from app.presentation.http.schemas import StatusResponse


def create_system_router() -> APIRouter:
    router = APIRouter(tags=["system"])

    @router.get("/", response_model=StatusResponse)
    async def read_root() -> StatusResponse:
        return StatusResponse(status="ok")

    @router.get("/health", response_model=StatusResponse)
    async def health_check() -> StatusResponse:
        return StatusResponse(status="healthy")

    return router
