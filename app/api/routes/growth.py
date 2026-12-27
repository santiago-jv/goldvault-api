from __future__ import annotations

import hmac
import os
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from pydantic import Field, field_validator

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable
from app.domain.enums import ApiScope
from app.security.guardrails import json_response, validate_public_https_url
from app.services.analytics_service import capture_event
from app.services.push_service import (
    dispatch_push_to_user,
    get_vapid_public_key,
    is_web_push_configured,
)
from app.services.retention_service import run_retention_sweep
from app.validation.schemas import StrictModel


class CreateFeedbackInput(StrictModel):
    category: str = Field(default="idea", pattern="^(idea|bug|other)$")
    message: str = Field(min_length=3, max_length=2000)
    app_version: str | None = Field(default=None, max_length=40)
    platform: str | None = Field(default=None, max_length=40)
    screen: str | None = Field(default=None, max_length=80)


class UpsertPushSubscriptionInput(StrictModel):
    kind: str = Field(default="web_push", pattern="^(web_push|fcm)$")
    endpoint: str = Field(min_length=10, max_length=2000)
    p256dh: str | None = Field(default=None, max_length=500)
    auth: str | None = Field(default=None, max_length=500)
    platform: str | None = Field(default=None, max_length=40)
    user_agent: str | None = Field(default=None, max_length=300)

    @field_validator("endpoint")
    @classmethod
    def check_endpoint_url(cls, value: str) -> str:
        return validate_public_https_url(value)


class DeletePushSubscriptionInput(StrictModel):
    endpoint: str | None = Field(default=None, max_length=2000)


def create_growth_router() -> APIRouter:
    router = APIRouter()

    @router.get("/push/config")
    async def push_config(request: Request) -> Response:
        rate = get_rate(request)
        pub = get_vapid_public_key()
        return json_response(
            {
                "ok": True,
                "enabled": is_web_push_configured(),
                "vapid_public_key": pub or None,
            },
            200,
            rate,
        )

    @router.post("/push/subscriptions")
    async def register_push_subscription(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, UpsertPushSubscriptionInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        if parsed.kind == "web_push" and (not parsed.p256dh or not parsed.auth):
            return json_response(
                {"ok": False, "error": "p256dh and auth keys are required for web_push."},
                400,
                rate,
            )
        saved = await store.upsert_push_subscription(
            {
                "user_id": auth.user_id,
                "kind": parsed.kind,
                "endpoint": parsed.endpoint,
                "p256dh": parsed.p256dh,
                "auth": parsed.auth,
                "platform": parsed.platform,
                "user_agent": parsed.user_agent,
            }
        )
        background_tasks.add_task(
            capture_event,
            auth.user_id,
            "push_enabled",
            {"kind": parsed.kind, "platform": parsed.platform},
        )
        return json_response({"ok": True, "subscription": saved}, 201, rate)

    @router.delete("/push/subscriptions")
    async def unregister_push_subscription(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        endpoint = (request.query_params.get("endpoint") or "").strip() or None
        deleted = await store.delete_push_subscription(auth.user_id, endpoint)
        return json_response({"ok": True, "deleted": deleted}, 200, rate)

    @router.post("/push/test")
    async def test_push_notification(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        if not is_web_push_configured():
            return json_response(
                {"ok": False, "error": "Web Push VAPID keys are not configured on the server."},
                503,
                rate,
            )
        sent = await dispatch_push_to_user(
            store,
            auth.user_id,
            title="GoldVault · Notificaciones activas",
            body="Recibirás alertas de cuotas próximas y tu resumen de ciclo.",
            url=request.state.config.app_url,
            tag="goldvault-test",
        )
        return json_response({"ok": True, "sent_count": sent}, 200, rate)

    @router.post("/feedback")
    async def submit_feedback(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateFeedbackInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)

        saved = await store.create_feedback(
            {
                "user_id": auth.user_id,
                "category": parsed.category,
                "message": parsed.message.strip(),
                "app_version": parsed.app_version,
                "platform": parsed.platform,
                "screen": parsed.screen,
            }
        )
        background_tasks.add_task(
            capture_event,
            auth.user_id,
            "feedback_submitted",
            {
                "category": parsed.category,
                "app_version": parsed.app_version,
                "platform": parsed.platform,
            },
        )
        return json_response({"ok": True, "feedback": saved}, 201, rate)

    @router.post("/internal/retention/run")
    async def trigger_retention_sweep(request: Request) -> Response:
        rate = get_rate(request)
        expected = (os.environ.get("CRON_SECRET") or "").strip()
        if not expected:
            return json_response(
                {"ok": False, "error": "Retention cron secret is not configured."},
                503,
                rate,
            )
        auth_header = (request.headers.get("authorization") or "").strip()
        cron_header = (request.headers.get("x-cron-secret") or "").strip()
        provided = (
            auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else cron_header
        )
        if not provided or not hmac.compare_digest(provided, expected):
            return json_response({"ok": False, "error": "Unauthorized."}, 401, rate)

        store = request.state.store
        if store is None:
            return store_unavailable(rate)
        dry_run = (request.query_params.get("dry_run") or "").lower() in {"1", "true", "yes"}
        result = await run_retention_sweep(
            store,
            today=date.today(),
            app_url=request.state.config.app_url,
            dry_run=dry_run,
        )
        return json_response(result, 200, rate)

    return router
