from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# Swagger/ReDoc carregam JS/CSS de CDN; CSP restrito quebraria essas páginas.
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")

STRICT_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, hsts_enabled: bool = False) -> None:
        super().__init__(app)
        self.hsts_enabled = hsts_enabled

    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        headers = response.headers

        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        headers.setdefault("Cross-Origin-Resource-Policy", "same-site")

        if not request.url.path.startswith(DOCS_PATHS):
            headers.setdefault("Content-Security-Policy", STRICT_CSP)
            headers.setdefault("Cache-Control", "no-store")

        if self.hsts_enabled:
            headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

        return response