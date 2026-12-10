import time
from uuid import uuid4

import jwt
import pytest

from app.core.security import (
    TokenExpiredError,
    TokenMissingClaimError,
    TokenSignatureError,
    TokenTypeError,
    TokenClaimsError,
)
from app.domain.auth import AuthUser
from app.infrastructure.tokens import TokenService, ACCESS_TOKEN_SECONDS, REFRESH_TOKEN_SECONDS


SECRET = "test-only-signing-key-with-at-least-32-bytes"


@pytest.fixture
def service():
    return TokenService(secret=SECRET)


@pytest.fixture
def user():
    return AuthUser(id=uuid4(), tenant_id=uuid4(), role="colaborador", is_active=True, password_hash="hash")


@pytest.fixture
def super_admin():
    return AuthUser(id=uuid4(), tenant_id=None, role="super_admin", is_active=True, password_hash="hash")


def test_token_contains_required_claims(service, user):
    token = service.create_access_token(user)
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")
    
    assert "sub" in claims
    assert claims["sub"] == str(user.id)
    assert "tenant_id" in claims
    assert claims["tenant_id"] == str(user.tenant_id)
    assert "role" in claims
    assert claims["role"] == "colaborador"
    assert "type" in claims
    assert claims["type"] == "access"
    assert "iat" in claims
    assert "exp" in claims
    assert claims["exp"] - claims["iat"] == ACCESS_TOKEN_SECONDS


def test_expired_token_is_rejected(service, user, monkeypatch):
    # Monkeypatch datetime.now in tokens.py to generate an already expired token
    import datetime
    
    class FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) - datetime.timedelta(seconds=ACCESS_TOKEN_SECONDS + 10)
            
    monkeypatch.setattr("app.infrastructure.tokens.datetime", FakeDatetime)
    
    token = service.create_access_token(user)
    
    with pytest.raises(TokenExpiredError):
        service.decode_token(token, expected_type="access")


def test_adulterated_signature_is_rejected(service, user):
    token = service.create_access_token(user)
    
    # Troca o primeiro caractere da assinatura. O último não serve: num HS256 de
    # 43 caracteres ele carrega só 4 bits úteis, e trocá-lo por "A"/"B" às vezes
    # só mexe nos bits de preenchimento e decodifica para os mesmos bytes (~7% das
    # execuções deixavam a assinatura válida e o teste falhava sem motivo).
    token_parts = token.split(".")
    sig = token_parts[2]
    modified_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
    adulterated_token = f"{token_parts[0]}.{token_parts[1]}.{modified_sig}"
    
    with pytest.raises(TokenSignatureError):
        service.decode_token(adulterated_token, expected_type="access")


def test_missing_claim_is_rejected(service, user):
    token = service.create_access_token(user)
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")
    
    # Remove a required claim
    del claims["role"]
    
    # Re-sign without the role
    bad_token = jwt.encode(claims, SECRET, algorithm="HS256")
    
    with pytest.raises(TokenMissingClaimError) as exc:
        service.decode_token(bad_token, expected_type="access")
    
    assert exc.value.claim == "role"


def test_refresh_token_sent_as_access_is_rejected(service, user):
    refresh_token = service.create_refresh_token(user)
    
    with pytest.raises(TokenTypeError) as exc:
        service.decode_token(refresh_token, expected_type="access")
        
    assert "Unexpected token type" in str(exc.value)


def test_super_admin_has_null_tenant_and_passes(service, super_admin):
    token = service.create_access_token(super_admin)
    
    claims = service.decode_token(token, expected_type="access")
    
    assert claims["tenant_id"] is None
    assert claims["role"] == "super_admin"


def test_super_admin_with_tenant_is_rejected(service):
    # A super admin with a tenant should fail validation during creation or decoding
    invalid_admin = AuthUser(id=uuid4(), tenant_id=uuid4(), role="super_admin", is_active=True, password_hash="hash")
    
    with pytest.raises(TokenClaimsError) as exc:
        service.create_access_token(invalid_admin)
        
    assert "Super admin must have null tenant_id" in str(exc.value)


def test_gestor_is_not_a_role(service, user):
    """"gestor" é o `admin` na interface; não existe como papel (nem no enum do banco)."""
    from app.db.postgres.models import UserRole
    from app.infrastructure.tokens import ROLES

    assert ROLES == {role.value for role in UserRole}
    assert "gestor" not in ROLES

    gestor = AuthUser(id=uuid4(), tenant_id=uuid4(), role="gestor", is_active=True, password_hash="hash")
    with pytest.raises(TokenClaimsError, match="Invalid role"):
        service.create_access_token(gestor)

    # token com a assinatura certa (segredo conhecido) mas papel inexistente: recusado na leitura
    claims = jwt.decode(service.create_access_token(user), SECRET, algorithms=["HS256"],
                        audience="costly-api", issuer="costly")
    claims["role"] = "gestor"
    forged = jwt.encode(claims, SECRET, algorithm="HS256")
    with pytest.raises(TokenClaimsError, match="Invalid role"):
        service.decode_token(forged, expected_type="access")
