"""Public security API; concrete adapters remain in infrastructure."""
from app.application.tokens import (
    TokenAlgorithmError, TokenClaimsError, TokenConfigurationError, TokenError,
    TokenExpiredError, TokenMalformedError, TokenMissingClaimError,
    TokenNotYetValidError, TokenSignatureError, TokenTypeError,
)
from app.domain.auth import AuthUser
from app.infrastructure.security import DUMMY_PASSWORD_HASH, hash_password, verify_password
from app.infrastructure.settings import get_settings
from app.infrastructure.tokens import TokenService


def _token_service() -> TokenService:
    settings = get_settings()
    if settings.jwt_secret is None:
        raise TokenConfigurationError("Configure JWT_SECRET_KEY")
    return TokenService(
        settings.jwt_secret.get_secret_value(),
        settings.jwt_issuer,
        settings.jwt_audience,
        settings.access_token_ttl_seconds,
        settings.refresh_token_ttl_seconds,
    )


def create_access_token(user: AuthUser) -> str:
    return _token_service().create_access_token(user)


def create_refresh_token(user: AuthUser) -> str:
    return _token_service().create_refresh_token(user)


def decode_token(token: str, *, expected_type: str = "access") -> dict:
    """Access validation by default; refresh use must be explicitly requested."""
    return _token_service().decode_token(token, expected_type=expected_type)


__all__ = [
    "DUMMY_PASSWORD_HASH", "hash_password", "verify_password",
    "create_access_token", "create_refresh_token", "decode_token",
    "TokenError", "TokenExpiredError", "TokenSignatureError", "TokenMissingClaimError",
    "TokenTypeError", "TokenClaimsError", "TokenMalformedError", "TokenAlgorithmError",
    "TokenNotYetValidError", "TokenConfigurationError",
]
