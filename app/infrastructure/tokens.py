"""HS256 implementation; only this adapter knows PyJWT."""
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import jwt
from jwt.utils import base64url_decode, base64url_encode

from app.application.auth import Tokens
from app.application.tokens import (
    TokenAlgorithmError, TokenClaimsError, TokenConfigurationError, TokenExpiredError,
    TokenMalformedError, TokenMissingClaimError, TokenNotYetValidError,
    TokenSignatureError, TokenTypeError,
)
from app.domain.auth import AuthUser

ACCESS_TOKEN_SECONDS = 300
REFRESH_TOKEN_SECONDS = 604800
# Os mesmos papéis do enum do banco (`UserRole`). Não existe papel "gestor": na interface e nos
# documentos "gestor" é o `admin`, que aprova e rejeita viagens. Um token com `role: gestor` não
# corresponde a nenhum usuário possível, então é recusado em vez de aceito e negado rota a rota.
ROLES = frozenset({"colaborador", "financeiro", "admin", "super_admin"})
REQUIRED_CLAIMS = ("sub", "tenant_id", "role", "type", "iat", "exp")


class TokenService:
    def __init__(self, secret: str, issuer: str = "costly", audience: str = "costly-api",
                 access_token_seconds: int = ACCESS_TOKEN_SECONDS,
                 refresh_token_seconds: int = REFRESH_TOKEN_SECONDS):
        if not isinstance(secret, str) or len(secret.encode()) < 32:
            raise TokenConfigurationError("JWT_SECRET_KEY must contain at least 32 bytes")
        self._secret = secret
        self.issuer = issuer
        self.audience = audience
        self.access_token_seconds = access_token_seconds
        self.refresh_token_seconds = refresh_token_seconds

    @staticmethod
    def _validate_identity(claims: dict[str, Any]) -> None:
        role = claims["role"]
        if not isinstance(role, str) or role not in ROLES:
            raise TokenClaimsError("Invalid role")
        identifiers = [claims["sub"]]
        if role == "super_admin":
            if claims["tenant_id"] is not None:
                raise TokenClaimsError("Super admin must have null tenant_id")
        else:
            identifiers.append(claims["tenant_id"])
        for identifier in identifiers:
            if not isinstance(identifier, str):
                raise TokenClaimsError("Invalid identity UUID")
            try:
                UUID(identifier)
            except ValueError:
                raise TokenClaimsError("Invalid identity UUID") from None

    def _create(self, user: AuthUser, kind: str, lifetime: int, session_id: str | None = None,
                remember_me: bool = False) -> str:
        now = int(datetime.now(timezone.utc).timestamp())
        session_id = session_id or str(uuid4())
        claims = {
            "sub": str(user.id),
            "tenant_id": str(user.tenant_id) if user.tenant_id is not None else None,
            "role": user.role, "type": kind, "iat": now, "exp": now + lifetime,
            "iss": self.issuer, "aud": self.audience, "jti": str(uuid4()),
            # `sid` liga os access e refresh tokens de um mesmo login: revogar a sessão
            # (logout, reuso de refresh) derruba todos eles de uma vez.
            "tv": user.token_version, "sid": session_id,
        }
        if remember_me:
            # "Manter-me conectado" do painel: acompanha a cadeia de refresh tokens para que a
            # rotação continue gravando o cookie persistente em vez de um cookie de sessão.
            claims["rm"] = True
        self._validate_identity(claims)
        return jwt.encode(claims, self._secret, algorithm="HS256")

    def create_access_token(self, user: AuthUser, session_id: str | None = None) -> str:
        return self._create(user, "access", self.access_token_seconds, session_id)

    def create_refresh_token(self, user: AuthUser, session_id: str | None = None,
                             remember_me: bool = False) -> str:
        return self._create(user, "refresh", self.refresh_token_seconds, session_id, remember_me)

    def issue(self, user: AuthUser, remember_me: bool = False) -> Tokens:
        session_id = str(uuid4())
        return Tokens(access_token=self.create_access_token(user, session_id),
                      refresh_token=self.create_refresh_token(user, session_id, remember_me),
                      expires_in=self.access_token_seconds,
                      session_id=session_id, remember_me=remember_me,
                      csrf_token=self.csrf_token(session_id))

    def csrf_token(self, session_id: str) -> str:
        """Token CSRF do painel: HMAC da sessão, sem estado no servidor.

        Só quem recebeu a resposta de login/refresh (ou leu o cookie legível da própria
        origem) o conhece; um site de outra origem não consegue calculá-lo nem forçar o
        navegador a enviá-lo no cabeçalho X-CSRF-Token.
        """
        return hmac.new(
            self._secret.encode(), b"credly-csrf:" + session_id.encode(), hashlib.sha256,
        ).hexdigest()

    def decode_token(self, token: str, *, expected_type: str = "access") -> dict[str, Any]:
        if expected_type not in ("access", "refresh"):
            raise ValueError("expected_type must be access or refresh")
        if not isinstance(token, str) or not token:
            raise TokenMalformedError("Malformed token")
        try:
            claims = jwt.decode(
                token, self._secret, algorithms=["HS256"],
                issuer=self.issuer, audience=self.audience,
                # PyJWT treats null as absent. tenant_id is checked separately below.
                options={"require": [name for name in REQUIRED_CLAIMS if name != "tenant_id"]},
            )
        except jwt.ExpiredSignatureError:
            raise TokenExpiredError("Token expired") from None
        except jwt.InvalidSignatureError:
            raise TokenSignatureError("Invalid signature") from None
        except jwt.MissingRequiredClaimError as exc:
            raise TokenMissingClaimError(exc.claim) from None
        except jwt.InvalidAlgorithmError:
            raise TokenAlgorithmError("Unsupported algorithm") from None
        except jwt.ImmatureSignatureError:
            raise TokenNotYetValidError("Token not yet valid") from None
        except jwt.DecodeError:
            raise TokenMalformedError("Malformed token") from None
        except jwt.InvalidTokenError:
            raise TokenClaimsError("Invalid claims") from None
        # Reject alternate textual encodings of the same signature (unused base64 bits).
        signature = token.rsplit(".", 1)[1].encode("ascii")
        if base64url_encode(base64url_decode(signature)) != signature:
            raise TokenSignatureError("Invalid signature encoding")
        for name in REQUIRED_CLAIMS:
            if name not in claims:
                raise TokenMissingClaimError(name)
        self._validate_identity(claims)
        if claims["type"] not in ("access", "refresh"):
            raise TokenTypeError("Invalid token type")
        if claims["type"] != expected_type:
            raise TokenTypeError("Unexpected token type")
        if any(type(claims[name]) is not int for name in ("iat", "exp")):
            raise TokenClaimsError("Token timestamps must be integers")
        if claims["exp"] <= claims["iat"]:
            raise TokenClaimsError("Invalid token lifetime")
        if "tv" in claims and (type(claims["tv"]) is not int or claims["tv"] < 0):
            raise TokenClaimsError("Invalid token version")
        if "rm" in claims and type(claims["rm"]) is not bool:
            raise TokenClaimsError("Invalid remember_me")
        for claim in ("jti", "sid"):
            if claim in claims:
                if not isinstance(claims[claim], str):
                    raise TokenClaimsError(f"Invalid {claim}")
                try:
                    UUID(claims[claim])
                except ValueError:
                    raise TokenClaimsError(f"Invalid {claim}") from None
        return claims
