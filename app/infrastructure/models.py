"""Compatibility exports; canonical PostgreSQL models live in app.db."""
from app.db.postgres.models import Base, Tenant, User, UserRole

__all__ = ["Base", "Tenant", "User", "UserRole"]
