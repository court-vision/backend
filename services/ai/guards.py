"""
The check that runs before any model call: the kill switch.
"""

from __future__ import annotations

from cv_core.errors import ServiceUnavailableError
from core.settings import settings


def ensure_enabled() -> None:
    if not settings.ai_enabled:
        raise ServiceUnavailableError("AI_DISABLED", "The assistant is turned off", log_level="info")
