"""Token validation contracts independent of JWT and HTTP libraries."""
from typing import Any, Protocol
from uuid import UUID

from app.domain.auth import AuthenticatedUser


class TokenError(Exception):
    """Base class for rejected credentials; never includes the submitted token."""


class TokenExpiredError(TokenError):
    pass


class TokenSignatureError(TokenError):
    pass


class TokenMissingClaimError(TokenError):
    def __init__(self, claim: str):
        self.claim = claim
        super().__init__(f"Missing required claim: {claim}")


class TokenTypeError(TokenError):
    pass


class TokenClaimsError(TokenError):
    pass


class TokenMalformedError(TokenError):
    pass


class TokenAlgorithmError(TokenError):
    pass


class TokenNotYetValidError(TokenError):
    pass


class TokenConfigurationError(Exception):
    pass


class TokenDecoder(Protocol):
    def decode_token(self, token: str, *, expected_type: str = "access") -> dict[str, Any]: ...


class AuthenticateToken:
    def __init__(self, decoder: TokenDecoder):
        self.decoder = decoder

    def execute(self, token: str) -> AuthenticatedUser:
        claims = self.decoder.decode_token(token, expected_type="access")
        return AuthenticatedUser(
            id=UUID(claims["sub"]),
            tenant_id=UUID(claims["tenant_id"]) if claims["tenant_id"] is not None else None,
            role=claims["role"],
            # Tokens emitidos antes da coluna `token_version` não têm "tv": valem como 0.
            token_version=claims.get("tv", 0),
            session_id=claims.get("sid"),
        )
