"""Compatibility imports; HTTP handling belongs to presentation."""
from app.presentation.http.auth import LoginRequest, TokenResponse, login, router

__all__ = ["LoginRequest", "TokenResponse", "login", "router"]
