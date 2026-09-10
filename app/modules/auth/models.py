"""Compatibility imports; ORM models belong to infrastructure."""
from app.infrastructure.models import Base, Tenant, User

__all__ = ["Base", "Tenant", "User"]
