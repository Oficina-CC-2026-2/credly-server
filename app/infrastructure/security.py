"""Password hashing only; never log passwords or password hashes."""
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


# Same algorithm and cost as real accounts, generated once per worker.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))
