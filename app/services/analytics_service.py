from __future__ import annotations

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger("goldvault-api.analytics")

_DEFAULT_POSTHOG_HOST = "https://us.i.posthog.com"


def _posthog_config() -> tuple[str, str] | None:
    api_key = (os.environ.get("POSTHOG_API_KEY") or "").strip()
    if not api_key:
        return None
    host = (os.environ.get("POSTHOG_HOST") or _DEFAULT_POSTHOG_HOST).strip().rstrip("/")
    return api_key, host


async def capture_event(
    distinct_id: str,
    event: str,
    properties: dict[str, Any] | None = None,
) -> None:
    """Fire-and-forget PostHog server-side event capture. No-op when POSTHOG_API_KEY is unset."""
    cfg = _posthog_config()
    if not cfg or not distinct_id or not event:
        return
    api_key, host = cfg
    payload = {
        "api_key": api_key,
        "event": event,
        "distinct_id": distinct_id,
        "properties": {
            "source": "goldvault-api",
            **(properties or {}),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            await client.post(f"{host}/capture/", json=payload)
    except Exception as exc:
        logger.debug("[analytics] PostHog capture skipped (%s): %s", event, exc)


async def capture_exception(
    distinct_id: str,
    error_type: str,
    message: str,
    *,
    path: str | None = None,
    method: str | None = None,
) -> None:
    """Reports an unhandled API exception to PostHog Error Tracking."""
    await capture_event(
        distinct_id or "anonymous-api",
        "$exception",
        {
            "$exception_type": error_type,
            "$exception_message": message[:500],
            "path": path,
            "method": method,
        },
    )
