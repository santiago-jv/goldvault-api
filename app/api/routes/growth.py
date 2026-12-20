from __future__ import annotations

import hmac
import os
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from pydantic import Field

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable
from app.domain.enums import ApiScope
from app.security.guardrails import json_response
from app.services.analytics_service import capture_event
from app.services.retention_service import run_retention_sweep
from app.validation.schemas import StrictModel


class CreateFeedbackInput(StrictModel):
    category: str = Field(default="idea", pattern="^(idea|bug|other)$")
    message: str = Field(min_length=3, max_length=2000)
    app_version: str | None = Field(default=None, max_length=40)
    platform: str | None = Field(default=None, max_length=40)
    screen: str | None = Field(default=None, max_length=80)


def create_growth_router() -> APIRouter:
    router = APIRouter()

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
            auth_header[7:].strip()
            if auth_header.lower().startswith("bearer ")
            else cron_header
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
