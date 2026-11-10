"""Compatibility imports; ORM models belong to infrastructure."""
from app.db.postgres.models import Base, Tenant, User, UserRole

__all__ = ["Base", "Tenant", "User", "UserRole"]
