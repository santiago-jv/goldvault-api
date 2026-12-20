from __future__ import annotations

import httpx

from app.domain.enums import DEFAULT_USD_COP_RATE, CurrencyCode
from app.types import FxStore


async def fetch_live_fx_rate(
    base: str = CurrencyCode.USD, quote_ccy: str = CurrencyCode.COP
) -> tuple[float, str]:
    if base == quote_ccy:
        return 1.0, "identity"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(f"https://open.er-api.com/v6/latest/{base}")
        if res.is_success:
            data = res.json()
            rate = data.get("rates", {}).get(quote_ccy) if isinstance(data, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                return float(rate), "open.er-api.com"
    except Exception:
        pass
    fallback = (
        DEFAULT_USD_COP_RATE if base == CurrencyCode.USD and quote_ccy == CurrencyCode.COP else 1.0
    )
    return fallback, "fallback"


async def fetch_historical_fx_rate(
    rate_date: str, base: str = CurrencyCode.USD, quote_ccy: str = CurrencyCode.COP
) -> tuple[float, str] | None:
    if base == quote_ccy:
        return 1.0, "identity"
    base_l = base.lower()
    quote_l = quote_ccy.lower()
    url = f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{rate_date}/v1/currencies/{base_l}.json"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(url)
        if res.is_success:
            data = res.json()
            rate = data.get(base_l, {}).get(quote_l) if isinstance(data, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                return float(rate), "currency-api (historical)"
    except Exception:
        pass
    return None


async def resolve_usd_cop_rate(store: FxStore, user_id: str, ref_date: str) -> float:
    stored_fx = await store.get_fx_rate(user_id, ref_date, CurrencyCode.USD, CurrencyCode.COP)
    if stored_fx is not None and float(stored_fx["rate"]) > 0:
        return float(stored_fx["rate"])
    live_rate, _ = await fetch_live_fx_rate(CurrencyCode.USD, CurrencyCode.COP)
    return float(live_rate) if live_rate > 0 else DEFAULT_USD_COP_RATE
