from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from pywebpush import WebPushException, webpush  # type: ignore[import-untyped]

from app.security.guardrails import validate_public_https_url

logger = logging.getLogger("goldvault-api.push")

_DEFAULT_VAPID_SUBJECT = "mailto:hola@goldvault.app"


def get_vapid_public_key() -> str:
    return (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()


def _vapid_private_key() -> str:
    return (os.environ.get("VAPID_PRIVATE_KEY") or "").strip()


def _vapid_subject() -> str:
    return (os.environ.get("VAPID_SUBJECT") or _DEFAULT_VAPID_SUBJECT).strip()


def is_web_push_configured() -> bool:
    return bool(get_vapid_public_key() and _vapid_private_key())


def _send_web_push_sync(
    subscription: dict[str, Any],
    payload_json: str,
    private_key: str,
    subject: str,
) -> str:
    sub_info = {
        "endpoint": str(subscription.get("endpoint") or ""),
        "keys": {
            "p256dh": str(subscription.get("p256dh") or ""),
            "auth": str(subscription.get("auth") or ""),
        },
    }
    try:
        webpush(
            subscription_info=sub_info,
            data=payload_json,
            vapid_private_key=private_key,
            vapid_claims={"sub": subject},
            ttl=86400,
        )
        return "sent"
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in {404, 410}:
            return "expired"
        logger.warning("[push] WebPushException (%s): %s", status, exc)
        return "failed"
    except Exception as exc:
        logger.warning("[push] Unexpected web push error: %s", exc)
        return "failed"


async def dispatch_push_to_user(
    store: Any,
    user_id: str,
    *,
    title: str,
    body: str,
    url: str = "https://goldvault-app.vercel.app",
    tag: str = "goldvault-general",
) -> int:
    """Dispatches a Web Push notification to all active subscriptions of user_id."""
    if not is_web_push_configured():
        return 0
    subs: list[dict[str, Any]] = await store.list_push_subscriptions(user_id)
    if not subs:
        return 0
    payload_json = json.dumps(
        {"title": title, "body": body, "url": url, "tag": tag},
        ensure_ascii=False,
    )
    private_key = _vapid_private_key()
    subject = _vapid_subject()
    sent = 0
    for sub in subs:
        if sub.get("kind", "web_push") != "web_push":
            continue
        endpoint = str(sub.get("endpoint") or "")
        if not endpoint:
            continue
        try:
            validate_public_https_url(endpoint)
        except ValueError:
            logger.warning("[push] Skipping unsafe push endpoint for user %s", user_id)
            continue
        outcome = await asyncio.to_thread(
            _send_web_push_sync, sub, payload_json, private_key, subject
        )
        if outcome == "sent":
            sent += 1
        elif outcome == "expired":
            await store.delete_push_subscription(user_id, endpoint)
    return sent
