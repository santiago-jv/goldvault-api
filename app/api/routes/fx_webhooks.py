from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.domain.enums import ApiScope, CurrencyCode
from app.security.guardrails import generate_secure_id, json_response
from app.types import FxRateRecord, WebhookRecord
from app.validation.schemas import CreateFxRateInput, CreateWebhookInput, is_safe_id


def create_fx_webhooks_router() -> APIRouter:
    router = APIRouter()

    @router.get("/fx")
    async def get_fx_rate(request: Request, background_tasks: BackgroundTasks) -> Response:
        import app.api.router as router_mod

        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        base = (request.query_params.get("base") or CurrencyCode.USD).upper()
        quote_ccy = (request.query_params.get("quote") or CurrencyCode.COP).upper()
        today = today_iso()
        rate_date = request.query_params.get("date") or today
        stored = await store.get_fx_rate(auth.user_id, rate_date, base, quote_ccy)
        if stored:
            return json_response(
                {
                    "ok": True,
                    "base": stored["base"],
                    "quote": stored["quote"],
                    "date": stored["rate_date"],
                    "requested_date": rate_date,
                    "as_of": stored["rate_date"],
                    "is_live_fallback": False,
                    "rate": float(stored["rate"]),
                    "source": stored.get("source", "manual"),
                },
                200,
                rate,
            )
        if rate_date < today:
            hist = await router_mod.fetch_historical_fx_rate(rate_date, base, quote_ccy)
            if hist is not None:
                hist_rate, hist_src = hist
                return json_response(
                    {
                        "ok": True,
                        "base": base,
                        "quote": quote_ccy,
                        "date": rate_date,
                        "requested_date": rate_date,
                        "as_of": rate_date,
                        "is_live_fallback": False,
                        "rate": hist_rate,
                        "source": hist_src,
                    },
                    200,
                    rate,
                )
            return json_response(
                {
                    "ok": False,
                    "error": (
                        f"No historical FX rate available for {base}/{quote_ccy} on {rate_date}. "
                        "Pin one with POST /api/v1/fx."
                    ),
                },
                404,
                rate,
            )

        live_rate, src = await router_mod.fetch_live_fx_rate(base, quote_ccy)
        return json_response(
            {
                "ok": True,
                "base": base,
                "quote": quote_ccy,
                "date": today,
                "requested_date": rate_date,
                "as_of": today,
                "is_live_fallback": rate_date != today,
                "rate": live_rate,
                "source": src,
            },
            200,
            rate,
        )

    @router.post("/fx")
    async def set_fx_rate(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateFxRateInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        fx_rec: FxRateRecord = {
            "user_id": auth.user_id,
            "rate_date": parsed.date,
            "base": parsed.base,
            "quote": parsed.quote,
            "rate": parsed.rate,
            "source": parsed.source,
        }
        saved = await store.upsert_fx_rate(fx_rec)
        return json_response(
            {
                "ok": True,
                "fx": {
                    "date": saved["rate_date"],
                    "base": saved["base"],
                    "quote": saved["quote"],
                    "rate": float(saved["rate"]),
                    "source": saved["source"],
                },
            },
            201,
            rate,
        )

    @router.get("/webhooks")
    async def list_webhooks(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        hooks = await store.list_webhooks(auth.user_id)
        return json_response({"ok": True, "webhooks": hooks}, 200, rate)

    @router.post("/webhooks")
    async def create_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateWebhookInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        hook: WebhookRecord = {
            "id": generate_secure_id("wh"),
            "user_id": auth.user_id,
            "url": parsed.url,
            "events": [str(ev) for ev in parsed.events],
            "active": True,
        }
        saved = await store.insert_webhook(hook)
        return json_response({"ok": True, "webhook": saved}, 201, rate)

    @router.delete("/webhooks/{webhook_id}")
    async def delete_webhook(
        webhook_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(webhook_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid webhook identifier."}, 400, rate)
        deleted = await store.delete_webhook(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Webhook not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
