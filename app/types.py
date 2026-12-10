from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypedDict

MovementType = Literal["expense", "income", "saving"]
MovementStatus = Literal["paid", "pending", "cancelled"]
PaymentMethod = Literal["account", "credit_card"]
ApiScope = Literal["read", "write"]


class ApiKeyRecord(TypedDict):
    id: str
    user_id: str
    name: str
    key_prefix: str
    key_hash: str
    scopes: list[str]
    expires_at: str | None
    revoked_at: str | None
    last_used_at: str | None
    created_at: str


class PublicApiKeyRecord(TypedDict):
    id: str
    name: str
    key_prefix: str
    scopes: list[str]
    expires_at: str | None
    revoked_at: str | None
    last_used_at: str | None
    created_at: str


class ProfileRecord(TypedDict, total=False):
    user_id: str
    display_name: str | None
    avatar: str | None
    updated_at: str


class CategoryDict(TypedDict):
    name: str
    icon: str


class SpaceRecord(TypedDict, total=False):
    id: str
    user_id: str
    name: str
    emoji: str
    categories: list[CategoryDict]
    accounts: list[str]
    credit_cards: list[str]
    sources: list[str]
    frequents: list[dict[str, Any]]
    budgets: dict[str, int]
    rec_skipped: list[str]
    updated_at: str


class MovementRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    date: str
    type: MovementType
    desc: str | None
    amount: int
    category: str | None
    account: str | None
    payment_method: PaymentMethod
    status: MovementStatus
    goal_id: str | None
    source: str | None
    orig_currency: str | None
    orig_amount: float | None
    fx_rate: float | None
    auto_bank: str | None
    auto_raw: str | None
    auto_reviewed: bool
    created_at: str
    updated_at: str


class GoalRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    name: str
    target: int
    achieved_at: str | None
    updated_at: str


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    auth_method: Literal["api-key", "jwt"]
    scopes: list[str]
    raw_token: str
    key_id: str | None = None
    key_name: str | None = None


class GoldVaultStore(Protocol):
    async def verify_supabase_jwt(self, access_token: str) -> dict[str, str] | None: ...
    async def find_api_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None: ...
    async def touch_api_key_last_used(self, key_id: str) -> None: ...
    async def list_api_keys(self, user_id: str) -> list[PublicApiKeyRecord]: ...
    async def insert_api_key(self, record: dict[str, Any]) -> PublicApiKeyRecord: ...
    async def rotate_api_key(
        self, user_id: str, key_id: str, new_prefix: str, new_hash: str
    ) -> PublicApiKeyRecord | None: ...
    async def revoke_api_key(self, user_id: str, key_id: str) -> bool: ...
    async def delete_api_key(self, user_id: str, key_id: str) -> bool: ...
    async def get_profile(self, user_id: str) -> ProfileRecord | None: ...
    async def upsert_profile(self, profile: ProfileRecord) -> ProfileRecord: ...
    async def list_spaces(self, user_id: str) -> list[SpaceRecord]: ...
    async def upsert_space(self, space: SpaceRecord) -> SpaceRecord: ...
    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        updated_since: str | None = None,
        limit: int = 200,
    ) -> list[MovementRecord]: ...
    async def create_movement(self, movement: MovementRecord) -> MovementRecord: ...
    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord: ...
    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None: ...
    async def delete_movement(self, user_id: str, movement_id: str) -> bool: ...
    async def list_goals(self, user_id: str, space_id: str | None = None) -> list[GoalRecord]: ...
    async def create_goal(self, goal: GoalRecord) -> GoalRecord: ...
    async def upsert_goal(self, goal: GoalRecord) -> GoalRecord: ...
    async def delete_goal(self, user_id: str, goal_id: str) -> bool: ...
