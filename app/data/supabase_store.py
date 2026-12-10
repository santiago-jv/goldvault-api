from __future__ import annotations

import calendar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app.security.guardrails import constant_time_equal
from app.types import (
    ApiKeyRecord,
    GoalRecord,
    MovementRecord,
    ProfileRecord,
    PublicApiKeyRecord,
    SpaceRecord,
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def month_date_bounds(ym: str) -> tuple[str, str]:
    """Returns exact inclusive (YYYY-MM-01, YYYY-MM-DD) bounds so 28/29/30-day months never fail in PostgreSQL."""
    year_str, month_str = ym.split("-")
    year, month = int(year_str), int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


class SupabaseStore:
    """
    Production Supabase PostgREST + Auth store using async httpx.
    Every query is URL-encoded and strictly scoped by verified `user_id`.
    """

    def __init__(self, supabase_url: str, service_role_key: str) -> None:
        self._base_url = supabase_url.rstrip("/")
        self._service_role_key = service_role_key

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = {
            "apikey": self._service_role_key,
            "Authorization": f"Bearer {self._service_role_key}",
            "Content-Type": "application/json",
        }
        if extra:
            base.update(extra)
        return base

    async def _request(
        self,
        method: str,
        path: str,
        *,
        extra_headers: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.request(
                method,
                f"{self._base_url}/rest/v1/{path}",
                headers=self._headers(extra_headers),
                json=json_body,
            )
        if not res.is_success:
            raise RuntimeError(f"Supabase PostgREST error ({res.status_code}): {res.text[:200]}")
        if res.status_code == 204 or not res.content:
            return None
        return res.json()

    async def verify_supabase_jwt(self, access_token: str) -> dict[str, str] | None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(
                f"{self._base_url}/auth/v1/user",
                headers={
                    "apikey": self._service_role_key,
                    "Authorization": f"Bearer {access_token}",
                },
            )
        if not res.is_success:
            return None
        data = res.json()
        user_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(user_id, str) or not user_id:
            return None
        return {"user_id": user_id}

    async def find_api_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        rows: list[ApiKeyRecord] = await self._request(
            "GET",
            f"api_keys?key_hash=eq.{quote(key_hash, safe='')}"
            "&select=id,user_id,name,key_prefix,key_hash,scopes,expires_at,revoked_at,last_used_at,created_at&limit=1",
        )
        if not rows:
            return None
        record = rows[0]
        if not constant_time_equal(record["key_hash"], key_hash):
            return None
        return record

    async def touch_api_key_last_used(self, key_id: str) -> None:
        await self._request(
            "PATCH",
            f"api_keys?id=eq.{quote(key_id, safe='')}",
            extra_headers={"Prefer": "return=minimal"},
            json_body={"last_used_at": _now_iso()},
        )

    async def list_api_keys(self, user_id: str) -> list[PublicApiKeyRecord]:
        rows: list[PublicApiKeyRecord] = await self._request(
            "GET",
            f"api_keys?user_id=eq.{quote(user_id, safe='')}"
            "&select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at"
            "&order=created_at.desc",
        )
        return rows

    async def insert_api_key(self, record: dict[str, Any]) -> PublicApiKeyRecord:
        rows: list[PublicApiKeyRecord] = await self._request(
            "POST",
            "api_keys?select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at",
            extra_headers={"Prefer": "return=representation"},
            json_body=record,
        )
        if not rows:
            raise RuntimeError("Failed to create API key")
        return rows[0]

    async def rotate_api_key(
        self, user_id: str, key_id: str, new_prefix: str, new_hash: str
    ) -> PublicApiKeyRecord | None:
        rows: list[PublicApiKeyRecord] = await self._request(
            "PATCH",
            f"api_keys?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(key_id, safe='')}"
            "&select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at",
            extra_headers={"Prefer": "return=representation"},
            json_body={"key_prefix": new_prefix, "key_hash": new_hash, "revoked_at": None},
        )
        return rows[0] if rows else None

    async def revoke_api_key(self, user_id: str, key_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "PATCH",
            f"api_keys?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(key_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
            json_body={"revoked_at": _now_iso()},
        )
        return len(rows) > 0

    async def delete_api_key(self, user_id: str, key_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"api_keys?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(key_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    async def get_profile(self, user_id: str) -> ProfileRecord | None:
        rows: list[ProfileRecord] = await self._request(
            "GET",
            f"profiles?user_id=eq.{quote(user_id, safe='')}&select=user_id,display_name,avatar,updated_at&limit=1",
        )
        return rows[0] if rows else None

    async def upsert_profile(self, profile: ProfileRecord) -> ProfileRecord:
        rows: list[ProfileRecord] = await self._request(
            "POST",
            "profiles?on_conflict=user_id",
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            json_body={**profile, "updated_at": _now_iso()},
        )
        return rows[0] if rows else profile

    async def list_spaces(self, user_id: str) -> list[SpaceRecord]:
        uid = quote(user_id, safe="")
        try:
            rows: list[SpaceRecord] = await self._request(
                "GET",
                f"spaces?user_id=eq.{uid}"
                "&select=id,user_id,name,emoji,categories,accounts,credit_cards,sources,frequents,budgets,rec_skipped,updated_at"
                "&order=created_at.asc",
            )
            return rows
        except RuntimeError as exc:
            if "credit_cards" in str(exc):
                legacy: list[SpaceRecord] = await self._request(
                    "GET",
                    f"spaces?user_id=eq.{uid}"
                    "&select=id,user_id,name,emoji,categories,accounts,sources,frequents,budgets,rec_skipped,updated_at"
                    "&order=created_at.asc",
                )
                return [{**s, "credit_cards": s.get("credit_cards", [])} for s in legacy]
            raise

    async def upsert_space(self, space: SpaceRecord) -> SpaceRecord:
        payload = {**space, "updated_at": _now_iso()}
        try:
            rows: list[SpaceRecord] = await self._request(
                "POST",
                "spaces?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else space
        except RuntimeError as exc:
            if "credit_cards" in str(exc):
                legacy_payload = {k: v for k, v in payload.items() if k != "credit_cards"}
                rows = await self._request(
                    "POST",
                    "spaces?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return rows[0] if rows else space
            raise

    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        updated_since: str | None = None,
        limit: int = 500,
    ) -> list[MovementRecord]:
        def build_qs(include_payment_method: bool) -> str:
            select_cols = (
                "id,user_id,space_id,date,type,desc,amount,category,account,payment_method,"
                "status,goal_id,source,orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,"
                "auto_reviewed,created_at,updated_at"
                if include_payment_method
                else "id,user_id,space_id,date,type,desc,amount,category,account,"
                "status,goal_id,source,orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,"
                "auto_reviewed,created_at,updated_at"
            )
            params: list[tuple[str, str]] = [
                ("user_id", f"eq.{user_id}"),
                ("select", select_cols),
                ("order", "date.desc,created_at.desc"),
            ]
            if space_id:
                params.append(("space_id", f"eq.{space_id}"))
            if ym:
                start_date, end_date = month_date_bounds(ym)
                params.append(("date", f"gte.{start_date}"))
                params.append(("date", f"lte.{end_date}"))
            if movement_type:
                params.append(("type", f"eq.{movement_type}"))
            if status:
                params.append(("status", f"eq.{status}"))
            if updated_since:
                params.append(("updated_at", f"gte.{updated_since}"))
            params.append(("limit", str(limit)))
            return urlencode(params)

        try:
            rows: list[MovementRecord] = await self._request("GET", f"movements?{build_qs(True)}")
            return rows
        except RuntimeError as exc:
            if "payment_method" in str(exc):
                legacy: list[MovementRecord] = await self._request(
                    "GET", f"movements?{build_qs(False)}"
                )
                return [{**m, "payment_method": m.get("payment_method", "account")} for m in legacy]
            raise

    async def create_movement(self, movement: MovementRecord) -> MovementRecord:
        try:
            rows: list[MovementRecord] = await self._request(
                "POST",
                "movements",
                extra_headers={"Prefer": "return=representation"},
                json_body=movement,
            )
        except RuntimeError as exc:
            if "payment_method" in str(exc):
                legacy_body = {k: v for k, v in movement.items() if k != "payment_method"}
                rows = await self._request(
                    "POST",
                    "movements",
                    extra_headers={"Prefer": "return=representation"},
                    json_body=legacy_body,
                )
            else:
                raise
        if not rows:
            raise RuntimeError("Failed to persist movement record")
        return rows[0]

    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord:
        payload = {**movement, "updated_at": _now_iso()}
        try:
            rows: list[MovementRecord] = await self._request(
                "POST",
                "movements?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else movement
        except RuntimeError as exc:
            if "payment_method" in str(exc):
                legacy_payload = {k: v for k, v in payload.items() if k != "payment_method"}
                rows = await self._request(
                    "POST",
                    "movements?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return rows[0] if rows else movement
            raise

    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None:
        rows: list[MovementRecord] = await self._request(
            "PATCH",
            f"movements?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(movement_id, safe='')}",
            extra_headers={"Prefer": "return=representation"},
            json_body={**patch, "updated_at": _now_iso()},
        )
        return rows[0] if rows else None

    async def delete_movement(self, user_id: str, movement_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"movements?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(movement_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    async def list_goals(self, user_id: str, space_id: str | None = None) -> list[GoalRecord]:
        params = [
            ("user_id", f"eq.{user_id}"),
            ("select", "id,user_id,space_id,name,target,achieved_at,updated_at"),
            ("order", "created_at.asc"),
        ]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        rows: list[GoalRecord] = await self._request("GET", f"goals?{urlencode(params)}")
        return rows

    async def create_goal(self, goal: GoalRecord) -> GoalRecord:
        rows: list[GoalRecord] = await self._request(
            "POST",
            "goals",
            extra_headers={"Prefer": "return=representation"},
            json_body=goal,
        )
        if not rows:
            raise RuntimeError("Failed to persist goal record")
        return rows[0]

    async def upsert_goal(self, goal: GoalRecord) -> GoalRecord:
        rows: list[GoalRecord] = await self._request(
            "POST",
            "goals?on_conflict=user_id,id",
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            json_body={**goal, "updated_at": _now_iso()},
        )
        return rows[0] if rows else goal

    async def delete_goal(self, user_id: str, goal_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"goals?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(goal_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0
