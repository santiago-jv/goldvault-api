from __future__ import annotations

from fastapi import APIRouter

from app.api.dependencies import authenticate_request
from app.api.routes.accounts import create_accounts_router
from app.api.routes.bootstrap_profile import create_bootstrap_profile_router
from app.api.routes.budgets import create_budgets_router
from app.api.routes.credit_cards import create_credit_cards_router
from app.api.routes.fx_webhooks import create_fx_webhooks_router
from app.api.routes.goals import create_goals_router
from app.api.routes.growth import create_growth_router
from app.api.routes.loans import create_loans_router
from app.api.routes.movements import create_movements_router
from app.api.routes.recurring import create_recurring_router
from app.api.routes.spaces import create_spaces_router
from app.api.routes.summary import create_summary_router
from app.api.routes.transfers import create_transfers_router
from app.domain.enums import DEFAULT_USD_COP_RATE, NON_EXPENSE_TYPES
from app.services.fx_service import fetch_historical_fx_rate, fetch_live_fx_rate
from app.services.ledger_service import resolve_default_space
from app.validation.schemas import current_iso_date

__all__ = [
    "DEFAULT_USD_COP_RATE",
    "NON_EXPENSE_TYPES",
    "authenticate_request",
    "create_api_router",
    "current_iso_date",
    "fetch_historical_fx_rate",
    "fetch_live_fx_rate",
    "resolve_default_space",
]


def create_api_router() -> APIRouter:
    """Assembles all domain-segregated API v1 routers under the /api/v1 prefix."""
    router = APIRouter(prefix="/api/v1")
    router.include_router(create_bootstrap_profile_router())
    router.include_router(create_spaces_router())
    router.include_router(create_accounts_router())
    router.include_router(create_credit_cards_router())
    router.include_router(create_loans_router())
    router.include_router(create_transfers_router())
    router.include_router(create_budgets_router())
    router.include_router(create_recurring_router())
    router.include_router(create_fx_webhooks_router())
    router.include_router(create_summary_router())
    router.include_router(create_movements_router())
    router.include_router(create_goals_router())
    router.include_router(create_growth_router())
    return router
