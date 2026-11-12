from fastapi import APIRouter, Request, Response

from app.presentation.http.schemas import ReadinessResponse, StatusResponse


def create_system_router() -> APIRouter:
    router = APIRouter(tags=["system"])

    @router.get("/", response_model=StatusResponse)
    async def read_root() -> StatusResponse:
        return StatusResponse(status="ok")

    @router.get("/health", response_model=StatusResponse)
    async def health_check() -> StatusResponse:
        return StatusResponse(status="healthy")

    @router.get("/health/ready", response_model=ReadinessResponse,
                responses={503: {"model": ReadinessResponse}})
    async def readiness_check(request: Request, response: Response) -> ReadinessResponse:
        health = getattr(request.app.state, "dependency_health", None)
        checks = await health.check() if health is not None else {}
        ready = bool(checks) and all(checks.values())
        if not ready:
            response.status_code = 503
        return ReadinessResponse(
            status="ready" if ready else "unavailable",
            checks={name: "ok" if ok else "error" for name, ok in checks.items()},
        )

    return router
