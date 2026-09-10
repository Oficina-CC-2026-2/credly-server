"""Compatibility API required by the original authentication issue."""
from app.infrastructure.security import DUMMY_PASSWORD_HASH, hash_password, verify_password

__all__ = ["DUMMY_PASSWORD_HASH", "hash_password", "verify_password"]
