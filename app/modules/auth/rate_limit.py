"""Compatibility import; Redis belongs to infrastructure."""
from app.infrastructure.rate_limit import LoginRateLimiter

__all__ = ["LoginRateLimiter"]
