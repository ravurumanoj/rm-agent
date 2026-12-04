from __future__ import annotations

from typing import Any

from app.config import settings
from app.services.network import configure_network_environment
from app.utils.logger import logger

try:
    import unique_sdk  # type: ignore[reportMissingImports]
except Exception:
    unique_sdk = None

# This runs before every SDK call, so what it set is logged once per process rather than every time. Which API
# base and version a deployment ended up on is the first thing to check when Unique calls behave unexpectedly.
_configured_once = False


def configure_unique_sdk(*, sdk_module: Any | None = None, settings_obj: Any | None = None) -> Any:
    """Configure unique_sdk once using canonical settings and return the module."""
    sdk = sdk_module or unique_sdk
    cfg = settings_obj or settings

    if sdk is None:
        raise RuntimeError("unique-sdk is not installed")

    if not cfg.UNIQUE_APP_ID or not cfg.UNIQUE_APP_KEY:
        raise RuntimeError("Missing required Unique settings: UNIQUE_APP_ID, UNIQUE_APP_KEY")

    sdk.api_key = cfg.UNIQUE_APP_KEY
    sdk.app_id = cfg.UNIQUE_APP_ID

    optional = {
        "api_base": cfg.UNIQUE_API_BASE_URL,
        "api_version": cfg.UNIQUE_API_VERSION,
        "company_id": cfg.UNIQUE_COMPANY_ID,
        "user_id": cfg.UNIQUE_USER_ID,
    }
    for attr, value in optional.items():
        if value and hasattr(sdk, attr):
            setattr(sdk, attr, value)

    global _configured_once
    if not _configured_once:
        _configured_once = True
        # Never the app key: only whether one is set, and what it points at.
        logger.info(
            "[UNIQUE] sdk_configured app_id=%s api_base=%s api_version=%s default_company_id=%s default_user_id=%s "
            "endpoints=%s",
            cfg.UNIQUE_APP_ID, cfg.UNIQUE_API_BASE_URL or "sdk default", cfg.UNIQUE_API_VERSION or "sdk default",
            bool(cfg.UNIQUE_COMPANY_ID), bool(cfg.UNIQUE_USER_ID),
            sorted(name for name in ("Message", "MessageLog", "MCP", "Elicitation", "Integrated")
                   if hasattr(sdk, name)),
        )

    configure_network_environment()
    return sdk