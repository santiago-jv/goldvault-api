from __future__ import annotations

import calendar
import json
import secrets
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app.domain.enums import (
    LEGACY_DB_STATUSES,
    LEGACY_DB_TYPES,
    MovementStatus,
    MovementType,
)
from app.security.guardrails import constant_time_equal
from app.types import (
    AccountRecord,
    ApiKeyRecord,
    CreditCardRecord,
    FxRateRecord,
    GoalRecord,
    LoanRecord,
    MovementRecord,
    ProfileRecord,
    PublicApiKeyRecord,
    RecurringRecord,
    SpaceRecord,
    WebhookRecord,
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def month_date_bounds(ym: str) -> tuple[str, str]:
    """Returns exact inclusive (YYYY-MM-01, YYYY-MM-DD) bounds so 28/29/30-day months never fail in PostgreSQL."""
    year_str, month_str = ym.split("-")
    year, month = int(year_str), int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


_EXTENDED_MOVEMENT_COLS = (
    "id,user_id,space_id,date,due_date,type,desc,amount,category,account,payment_method,"
    "status,goal_id,source,external_ref,idempotency_key,installments,"
    "orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,auto_reviewed,deleted_at,created_at,updated_at"
)
_LEGACY_MOVEMENT_COLS = (
    "id,user_id,space_id,date,type,desc,amount,category,account,payment_method,"
    "status,goal_id,source,orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,"
    "auto_reviewed,created_at,updated_at"
)
_NEW_MOVEMENT_KEYS = {"due_date", "external_ref", "idempotency_key", "installments", "deleted_at"}
_GV_META_TYPE = "_gv_type"
_GV_META_STATUS = "_gv_status"
_GV_ACCT_META_PREFIX = "\n<!--gv_acct_meta:"
_GV_ACCT_META_SUFFIX = "-->"


def _pack_legacy_account(account: dict[str, Any]) -> dict[str, Any]:
    """Encodes earmarked_loan_id inside notes if accounts.earmarked_loan_id column does not exist yet."""
    packed = dict(account)
    earmarked = str(packed.pop("earmarked_loan_id", None) or "").strip()
    raw_notes = str(packed.get("notes") or "")
    if _GV_ACCT_META_PREFIX in raw_notes:
        raw_notes = raw_notes.split(_GV_ACCT_META_PREFIX, 1)[0]
    if earmarked:
        meta = {"earmarked_loan_id": earmarked}
        packed["notes"] = (
            f"{raw_notes}{_GV_ACCT_META_PREFIX}{json.dumps(meta)}{_GV_ACCT_META_SUFFIX}"
        )
    else:
        packed["notes"] = raw_notes or None
    return packed


def _unpack_account(row: AccountRecord) -> AccountRecord:
    raw_notes = row.get("notes")
    if not isinstance(raw_notes, str) or _GV_ACCT_META_PREFIX not in raw_notes:
        return row
    clean_notes, rest = raw_notes.split(_GV_ACCT_META_PREFIX, 1)
    json_part = rest.split(_GV_ACCT_META_SUFFIX, 1)[0]
    out: dict[str, Any] = dict(row)
    out["notes"] = clean_notes or None
    try:
        meta = json.loads(json_part)
        if (
            isinstance(meta, dict)
            and not out.get("earmarked_loan_id")
            and meta.get("earmarked_loan_id")
        ):
            out["earmarked_loan_id"] = str(meta["earmarked_loan_id"])
    except (ValueError, TypeError):
        pass
    return out  # type: ignore[return-value]


_GV_LOAN_META_PREFIX = "\n<!--gv_loan_meta:"
_GV_LOAN_META_SUFFIX = "-->"


def _pack_legacy_loan(loan: dict[str, Any]) -> dict[str, Any]:
    """Encodes disbursement_date/interest_basis inside notes if DB columns do not exist yet."""
    packed = dict(loan)
    disb = packed.pop("disbursement_date", None)
    basis = packed.pop("interest_basis", None)
    meta: dict[str, Any] = {}
    if disb:
        meta["disbursement_date"] = disb
    if basis and basis != "equal_months":
        meta["interest_basis"] = str(basis)
    raw_notes = str(packed.get("notes") or "")
    if _GV_LOAN_META_PREFIX in raw_notes:
        raw_notes = raw_notes.split(_GV_LOAN_META_PREFIX, 1)[0]
    if meta:
        packed["notes"] = (
            f"{raw_notes}{_GV_LOAN_META_PREFIX}{json.dumps(meta)}{_GV_LOAN_META_SUFFIX}"
        )
    else:
        packed["notes"] = raw_notes or None
    return packed


def _unpack_loan(row: LoanRecord) -> LoanRecord:
    raw_notes = row.get("notes")
    if not isinstance(raw_notes, str) or _GV_LOAN_META_PREFIX not in raw_notes:
        return row
    clean_notes, rest = raw_notes.split(_GV_LOAN_META_PREFIX, 1)
    json_part = rest.split(_GV_LOAN_META_SUFFIX, 1)[0]
    out: dict[str, Any] = dict(row)
    out["notes"] = clean_notes or None
    try:
        meta = json.loads(json_part)
        if isinstance(meta, dict):
            if not out.get("disbursement_date") and meta.get("disbursement_date"):
                out["disbursement_date"] = meta["disbursement_date"]
            if not out.get("interest_basis") and meta.get("interest_basis"):
                out["interest_basis"] = meta["interest_basis"]
    except Exception:
        pass
    return out  # type: ignore[return-value]


class StorePersistenceError(RuntimeError):
    """Raised when persistence fails with a known safe status code and public message."""

    def __init__(self, status_code: int, public_message: str) -> None:
        super().__init__(public_message)
        self.status_code = status_code
        self.public_message = public_message


def _is_check_constraint_error(exc: Exception) -> bool:
    text = str(exc)
    return (
        "movements_type_check" in text
        or "movements_status_check" in text
        or '"23514"' in text
        or 'code":"23514' in text
        or "23514" in text
    )


def _pack_legacy_movement(mv: dict[str, Any]) -> dict[str, Any]:
    """
    Zero-downtime codec for databases whose movements CHECK constraints still only allow
    type IN ('expense','saving','income') and status IN ('paid','pending','cancelled').
    Encodes extended type/status inside `installments` JSONB metadata.
    """
    packed = dict(mv)
    inst = packed.get("installments")
    meta: dict[str, Any] = dict(inst) if isinstance(inst, dict) else {}
    modified = False

    mv_type = packed.get("type")
    if isinstance(mv_type, str) and mv_type not in LEGACY_DB_TYPES:
        meta[_GV_META_TYPE] = str(mv_type)
        packed["type"] = MovementType.SAVING.value
        packed["goal_id"] = None
        modified = True

    mv_status = packed.get("status")
    if isinstance(mv_status, str) and mv_status not in LEGACY_DB_STATUSES:
        meta[_GV_META_STATUS] = str(mv_status)
        packed["status"] = MovementStatus.PENDING.value
        modified = True

    if modified:
        packed["installments"] = meta
    return packed


def _unpack_movement(row: MovementRecord) -> MovementRecord:
    """Restores extended type/status encoded inside `installments` JSONB metadata."""
    inst = row.get("installments")
    if not isinstance(inst, dict):
        return row
    if _GV_META_TYPE not in inst and _GV_META_STATUS not in inst:
        return row
    out: dict[str, Any] = dict(row)
    cleaned_inst = dict(inst)
    enc_type = cleaned_inst.pop(_GV_META_TYPE, None)
    enc_status = cleaned_inst.pop(_GV_META_STATUS, None)
    if isinstance(enc_type, str) and enc_type:
        out["type"] = enc_type
    if isinstance(enc_status, str) and enc_status:
        out["status"] = enc_status
    out["installments"] = cleaned_inst if cleaned_inst else None
    return out  # type: ignore[return-value]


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
        payload = {**profile, "updated_at": _now_iso()}
        try:
            rows: list[ProfileRecord] = await self._request(
                "POST",
                "profiles?on_conflict=user_id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else profile
        except RuntimeError as exc:
            if "email_digest_enabled" in str(exc) or "email" in str(exc):
                fallback = {
                    k: v for k, v in payload.items() if k not in {"email", "email_digest_enabled"}
                }
                rows = await self._request(
                    "POST",
                    "profiles?on_conflict=user_id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=fallback,
                )
                return rows[0] if rows else profile
            raise

    async def list_spaces(self, user_id: str) -> list[SpaceRecord]:
        uid = quote(user_id, safe="")
        try:
            rows: list[SpaceRecord] = await self._request(
                "GET",
                f"spaces?user_id=eq.{uid}"
                "&select=id,user_id,name,emoji,categories,accounts,credit_cards,sources,frequents,budgets,rec_skipped,cycle_start_day,updated_at"
                "&order=created_at.asc",
            )
            return rows
        except RuntimeError as exc:
            if "credit_cards" in str(exc) or "cycle_start_day" in str(exc):
                legacy: list[SpaceRecord] = await self._request(
                    "GET",
                    f"spaces?user_id=eq.{uid}"
                    "&select=id,user_id,name,emoji,categories,accounts,sources,frequents,budgets,rec_skipped,updated_at"
                    "&order=created_at.asc",
                )
                return [
                    {**s, "credit_cards": s.get("credit_cards", []), "cycle_start_day": None}
                    for s in legacy
                ]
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
            if "credit_cards" in str(exc) or "cycle_start_day" in str(exc):
                legacy_payload = {
                    k: v for k, v in payload.items() if k not in {"credit_cards", "cycle_start_day"}
                }
                rows = await self._request(
                    "POST",
                    "spaces?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return rows[0] if rows else space
            raise

    async def delete_space(self, user_id: str, space_id: str) -> bool:
        uid_q = quote(user_id, safe="")
        sp_q = quote(space_id, safe="")
        for child_table in (
            "movements",
            "goals",
            "accounts",
            "credit_cards",
            "loans",
            "recurring_items",
        ):
            try:
                await self._request(
                    "DELETE",
                    f"{child_table}?user_id=eq.{uid_q}&space_id=eq.{sp_q}",
                )
            except RuntimeError as exc:
                if "42P01" in str(exc) or "PGRST205" in str(exc):
                    continue
                raise
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"spaces?user_id=eq.{uid_q}&id=eq.{sp_q}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        before_date: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        external_ref: str | None = None,
        updated_since: str | None = None,
        include_deleted: bool = False,
        limit: int | None = 500,
    ) -> list[MovementRecord]:
        def build_qs(extended: bool, offset: int, page_size: int) -> str:
            params: list[tuple[str, str]] = [
                ("user_id", f"eq.{user_id}"),
                ("select", _EXTENDED_MOVEMENT_COLS if extended else _LEGACY_MOVEMENT_COLS),
                ("order", "date.desc,created_at.desc,id.desc"),
            ]
            if space_id:
                params.append(("space_id", f"eq.{space_id}"))
            if from_date:
                params.append(("date", f"gte.{from_date}"))
            if to_date:
                params.append(("date", f"lte.{to_date}"))
            if before_date:
                params.append(("date", f"lt.{before_date}"))
            if ym and not from_date and not to_date and not before_date:
                start_date, end_date = month_date_bounds(ym)
                params.append(("date", f"gte.{start_date}"))
                params.append(("date", f"lte.{end_date}"))
            if movement_type:
                if movement_type in LEGACY_DB_TYPES:
                    params.append(("type", f"eq.{movement_type}"))
                else:
                    params.append(("type", f"in.({movement_type},{MovementType.SAVING.value})"))
            if status:
                if status in LEGACY_DB_STATUSES:
                    params.append(("status", f"eq.{status}"))
                else:
                    params.append(("status", f"in.({status},{MovementStatus.PENDING.value})"))
            if extended and external_ref:
                params.append(("external_ref", f"eq.{external_ref}"))
            if updated_since:
                params.append(("updated_at", f"gte.{updated_since}"))
            if extended and not include_deleted:
                params.append(("deleted_at", "is.null"))
            params.extend([("limit", str(page_size)), ("offset", str(offset))])
            return urlencode(params)

        # Aggregate callers request the complete history. Keep individual
        # PostgREST requests bounded and order ties by the immutable row ID.
        rows: list[MovementRecord] = []
        raw_offset = 0
        extended = True
        need_post_filter = bool(
            (movement_type and movement_type not in LEGACY_DB_TYPES)
            or (status and status not in LEGACY_DB_STATUSES)
            or movement_type == MovementType.SAVING
            or status == MovementStatus.PENDING
        )
        while limit is None or len(rows) < limit:
            size = 500 if (limit is None or need_post_filter) else min(500, limit - len(rows))
            try:
                page: list[MovementRecord] = await self._request(
                    "GET", f"movements?{build_qs(extended, raw_offset, size)}"
                )
            except RuntimeError as exc:
                if not extended or not any(k in str(exc) for k in _NEW_MOVEMENT_KEYS):
                    raise
                extended = False
                raw_offset = 0
                rows.clear()
                continue
            raw_offset += len(page)
            for raw_item in page:
                item = _unpack_movement(raw_item)
                if not extended:
                    item.setdefault("payment_method", "account")
                if movement_type and item.get("type") != movement_type:
                    continue
                if status and item.get("status") != status:
                    continue
                rows.append(item)
                if limit is not None and len(rows) >= limit:
                    break
            if len(page) < size:
                break
        return rows

    async def get_movement(self, user_id: str, movement_id: str) -> MovementRecord | None:
        uid = quote(user_id, safe="")
        mid = quote(movement_id, safe="")
        try:
            rows: list[MovementRecord] = await self._request(
                "GET",
                f"movements?user_id=eq.{uid}&id=eq.{mid}&select={_EXTENDED_MOVEMENT_COLS}&limit=1",
            )
            return _unpack_movement(rows[0]) if rows else None
        except RuntimeError as exc:
            if any(k in str(exc) for k in _NEW_MOVEMENT_KEYS):
                rows = await self._request(
                    "GET",
                    f"movements?user_id=eq.{uid}&id=eq.{mid}&select={_LEGACY_MOVEMENT_COLS}&limit=1",
                )
                return _unpack_movement(rows[0]) if rows else None
            raise

    async def find_movement_by_idempotency(
        self,
        user_id: str,
        *,
        idempotency_key: str | None = None,
        external_ref: str | None = None,
    ) -> MovementRecord | None:
        uid = quote(user_id, safe="")
        try:
            if idempotency_key:
                rows: list[MovementRecord] = await self._request(
                    "GET",
                    f"movements?user_id=eq.{uid}&idempotency_key=eq.{quote(idempotency_key, safe='')}"
                    f"&select={_EXTENDED_MOVEMENT_COLS}&limit=1",
                )
                if rows:
                    return _unpack_movement(rows[0])
            if external_ref:
                rows = await self._request(
                    "GET",
                    f"movements?user_id=eq.{uid}&external_ref=eq.{quote(external_ref, safe='')}"
                    f"&select={_EXTENDED_MOVEMENT_COLS}&limit=1",
                )
                if rows:
                    return _unpack_movement(rows[0])
        except RuntimeError as exc:
            if any(k in str(exc) for k in ("idempotency_key", "external_ref")):
                return None
            raise
        return None

    async def create_movement(self, movement: MovementRecord) -> MovementRecord:
        try:
            rows: list[MovementRecord] = await self._request(
                "POST",
                "movements",
                extra_headers={"Prefer": "return=representation"},
                json_body=movement,
            )
        except RuntimeError as exc:
            if _is_check_constraint_error(exc):
                packed = _pack_legacy_movement(dict(movement))
                rows = await self._request(
                    "POST",
                    "movements",
                    extra_headers={"Prefer": "return=representation"},
                    json_body=packed,
                )
            elif any(k in str(exc) for k in (*_NEW_MOVEMENT_KEYS, "payment_method")):
                legacy_body = {
                    k: v
                    for k, v in movement.items()
                    if k not in _NEW_MOVEMENT_KEYS and k != "payment_method"
                }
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
        return _unpack_movement(rows[0])

    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord:
        payload = {**movement, "updated_at": _now_iso()}
        try:
            rows: list[MovementRecord] = await self._request(
                "POST",
                "movements?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return _unpack_movement(rows[0]) if rows else movement
        except RuntimeError as exc:
            if _is_check_constraint_error(exc):
                packed = _pack_legacy_movement(dict(payload))
                rows = await self._request(
                    "POST",
                    "movements?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=packed,
                )
                return _unpack_movement(rows[0]) if rows else movement
            if any(k in str(exc) for k in (*_NEW_MOVEMENT_KEYS, "payment_method")):
                legacy_payload = {
                    k: v
                    for k, v in payload.items()
                    if k not in _NEW_MOVEMENT_KEYS and k != "payment_method"
                }
                rows = await self._request(
                    "POST",
                    "movements?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return _unpack_movement(rows[0]) if rows else movement
            raise

    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None:
        uid = quote(user_id, safe="")
        mid = quote(movement_id, safe="")
        body = {**patch, "updated_at": _now_iso()}
        try:
            rows: list[MovementRecord] = await self._request(
                "PATCH",
                f"movements?user_id=eq.{uid}&id=eq.{mid}",
                extra_headers={"Prefer": "return=representation"},
                json_body=body,
            )
            return _unpack_movement(rows[0]) if rows else None
        except RuntimeError as exc:
            if _is_check_constraint_error(exc):
                existing = await self.get_movement(user_id, movement_id)
                merged_inst: dict[str, Any] = {}
                if existing and isinstance(existing.get("installments"), dict):
                    merged_inst.update(existing["installments"] or {})
                if isinstance(body.get("installments"), dict):
                    merged_inst.update(body["installments"])
                to_pack = {
                    **body,
                    "installments": merged_inst if merged_inst else body.get("installments"),
                }
                packed = _pack_legacy_movement(to_pack)
                rows = await self._request(
                    "PATCH",
                    f"movements?user_id=eq.{uid}&id=eq.{mid}",
                    extra_headers={"Prefer": "return=representation"},
                    json_body=packed,
                )
                return _unpack_movement(rows[0]) if rows else None
            raise

    async def delete_movement(self, user_id: str, movement_id: str) -> bool:
        now = _now_iso()
        try:
            rows: list[dict[str, str]] = await self._request(
                "PATCH",
                f"movements?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(movement_id, safe='')}&deleted_at=is.null&select=id",
                extra_headers={"Prefer": "return=representation"},
                json_body={"deleted_at": now, "updated_at": now},
            )
            return len(rows) > 0
        except RuntimeError as exc:
            if "deleted_at" in str(exc):
                rows = await self._request(
                    "DELETE",
                    f"movements?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(movement_id, safe='')}&select=id",
                    extra_headers={"Prefer": "return=representation"},
                )
                return len(rows) > 0
            raise

    async def hard_delete_movement(self, user_id: str, movement_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"movements?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(movement_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    async def list_goals(self, user_id: str, space_id: str | None = None) -> list[GoalRecord]:
        params = [
            ("user_id", f"eq.{user_id}"),
            (
                "select",
                "id,user_id,space_id,name,target,saved,linked_account_id,achieved_at,updated_at",
            ),
            ("order", "created_at.asc"),
        ]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        try:
            rows: list[GoalRecord] = await self._request("GET", f"goals?{urlencode(params)}")
            return rows
        except RuntimeError as exc:
            if "saved" in str(exc) or "linked_account_id" in str(exc):
                legacy_params = [
                    ("user_id", f"eq.{user_id}"),
                    ("select", "id,user_id,space_id,name,target,achieved_at,updated_at"),
                    ("order", "created_at.asc"),
                ]
                if space_id:
                    legacy_params.append(("space_id", f"eq.{space_id}"))
                rows = await self._request("GET", f"goals?{urlencode(legacy_params)}")
                return rows
            raise

    async def create_goal(self, goal: GoalRecord) -> GoalRecord:
        try:
            rows: list[GoalRecord] = await self._request(
                "POST",
                "goals",
                extra_headers={"Prefer": "return=representation"},
                json_body=goal,
            )
        except RuntimeError as exc:
            if "saved" in str(exc) or "linked_account_id" in str(exc):
                legacy_goal = {
                    k: v for k, v in goal.items() if k not in {"saved", "linked_account_id"}
                }
                rows = await self._request(
                    "POST",
                    "goals",
                    extra_headers={"Prefer": "return=representation"},
                    json_body=legacy_goal,
                )
            else:
                raise
        if not rows:
            raise RuntimeError("Failed to persist goal record")
        return rows[0]

    async def upsert_goal(self, goal: GoalRecord) -> GoalRecord:
        payload = {**goal, "updated_at": _now_iso()}
        try:
            rows: list[GoalRecord] = await self._request(
                "POST",
                "goals?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else goal
        except RuntimeError as exc:
            if "saved" in str(exc) or "linked_account_id" in str(exc):
                legacy_payload = {
                    k: v for k, v in payload.items() if k not in {"saved", "linked_account_id"}
                }
                rows = await self._request(
                    "POST",
                    "goals?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return rows[0] if rows else goal
            raise

    async def delete_goal(self, user_id: str, goal_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"goals?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(goal_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    # ── P1: Accounts ─────────────────────────────────────────────────────────

    async def list_accounts(self, user_id: str, space_id: str | None = None) -> list[AccountRecord]:
        params = [("user_id", f"eq.{user_id}"), ("order", "created_at.asc")]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        try:
            rows: list[AccountRecord] = await self._request("GET", f"accounts?{urlencode(params)}")
            return [_unpack_account(r) for r in rows]
        except RuntimeError as exc:
            if "404" in str(exc) or "accounts" in str(exc):
                return []
            raise

    async def upsert_account(self, account: AccountRecord) -> AccountRecord:
        payload = {**account, "updated_at": _now_iso()}
        try:
            rows: list[AccountRecord] = await self._request(
                "POST",
                "accounts?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return _unpack_account(rows[0]) if rows else account
        except RuntimeError as exc:
            err_str = str(exc)
            if "annual_rate" in err_str and payload.get("annual_rate") is not None:
                raise StorePersistenceError(
                    422,
                    "Database column accounts.annual_rate is missing. "
                    "Run the latest GoldVault SQL migration.",
                ) from exc
            if (
                "earmarked_loan_id" in err_str
                and "notes" not in err_str
                and "excluded" not in err_str
            ):
                packed_payload = _pack_legacy_account(payload)
                if "annual_rate" in err_str and packed_payload.get("annual_rate") is None:
                    packed_payload.pop("annual_rate", None)
                rows = await self._request(
                    "POST",
                    "accounts?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=packed_payload,
                )
                return _unpack_account(rows[0]) if rows else account
            if any(
                col in err_str for col in ("annual_rate", "excluded", "notes", "earmarked_loan_id")
            ):
                legacy_payload = {
                    k: v
                    for k, v in payload.items()
                    if k not in {"excluded", "notes", "earmarked_loan_id"}
                    and not (k == "annual_rate" and payload.get("annual_rate") is None)
                }
                rows = await self._request(
                    "POST",
                    "accounts?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body=legacy_payload,
                )
                return _unpack_account(rows[0]) if rows else account
            raise

    async def delete_account_record(self, user_id: str, account_id: str) -> bool:
        try:
            rows: list[dict[str, str]] = await self._request(
                "DELETE",
                f"accounts?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(account_id, safe='')}&select=id",
                extra_headers={"Prefer": "return=representation"},
            )
            return len(rows) > 0
        except RuntimeError:
            return False

    # ── P1: Credit Cards ─────────────────────────────────────────────────────

    async def list_credit_cards(
        self, user_id: str, space_id: str | None = None
    ) -> list[CreditCardRecord]:
        params = [("user_id", f"eq.{user_id}"), ("order", "created_at.asc")]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        try:
            rows: list[CreditCardRecord] = await self._request(
                "GET", f"credit_cards?{urlencode(params)}"
            )
            return rows
        except RuntimeError as exc:
            if "404" in str(exc) or "credit_cards" in str(exc):
                return []
            raise

    async def upsert_credit_card(self, card: CreditCardRecord) -> CreditCardRecord:
        payload = {**card, "updated_at": _now_iso()}
        try:
            rows: list[CreditCardRecord] = await self._request(
                "POST",
                "credit_cards?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else card
        except RuntimeError as exc:
            if "annual_rate" in str(exc):
                if payload.get("annual_rate") is None:
                    legacy_payload = {k: v for k, v in payload.items() if k != "annual_rate"}
                    rows = await self._request(
                        "POST",
                        "credit_cards?on_conflict=user_id,id",
                        extra_headers={
                            "Prefer": "resolution=merge-duplicates,return=representation"
                        },
                        json_body=legacy_payload,
                    )
                    return rows[0] if rows else card
                raise StorePersistenceError(
                    422,
                    "Database column credit_cards.annual_rate is missing. "
                    "Run the latest GoldVault SQL migration.",
                ) from exc
            raise

    async def delete_credit_card_record(self, user_id: str, card_id_or_name: str) -> bool:
        try:
            rows: list[dict[str, str]] = await self._request(
                "DELETE",
                f"credit_cards?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(card_id_or_name, safe='')}&select=id",
                extra_headers={"Prefer": "return=representation"},
            )
            return len(rows) > 0
        except RuntimeError:
            return False

    # ── P2: Loans ────────────────────────────────────────────────────────────

    async def list_loans(self, user_id: str, space_id: str | None = None) -> list[LoanRecord]:
        params = [("user_id", f"eq.{user_id}"), ("order", "created_at.asc")]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        rows: list[LoanRecord] = await self._request("GET", f"loans?{urlencode(params)}")
        return [_unpack_loan(r) for r in rows]

    async def get_loan(self, user_id: str, loan_id: str) -> LoanRecord | None:
        rows: list[LoanRecord] = await self._request(
            "GET",
            f"loans?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(loan_id, safe='')}&limit=1",
        )
        return _unpack_loan(rows[0]) if rows else None

    async def upsert_loan(self, loan: LoanRecord) -> LoanRecord:
        try:
            rows: list[LoanRecord] = await self._request(
                "POST",
                "loans?on_conflict=user_id,id",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body={**loan, "updated_at": _now_iso()},
            )
            return _unpack_loan(rows[0]) if rows else loan
        except RuntimeError as exc:
            msg = str(exc)
            if (
                "42703" in msg
                or "PGRST204" in msg
                or "disbursement_date" in msg
                or "interest_basis" in msg
            ):
                packed = _pack_legacy_loan(dict(loan))
                rows = await self._request(
                    "POST",
                    "loans?on_conflict=user_id,id",
                    extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                    json_body={**packed, "updated_at": _now_iso()},
                )
                return _unpack_loan(rows[0]) if rows else loan
            raise

    async def delete_loan(self, user_id: str, loan_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"loans?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(loan_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    # ── P3: Recurring ────────────────────────────────────────────────────────

    async def list_recurring(
        self, user_id: str, space_id: str | None = None
    ) -> list[RecurringRecord]:
        params = [("user_id", f"eq.{user_id}"), ("order", "day.asc")]
        if space_id:
            params.append(("space_id", f"eq.{space_id}"))
        rows: list[RecurringRecord] = await self._request(
            "GET", f"recurring_items?{urlencode(params)}"
        )
        return rows

    async def get_recurring(self, user_id: str, rec_id: str) -> RecurringRecord | None:
        rows: list[RecurringRecord] = await self._request(
            "GET",
            f"recurring_items?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(rec_id, safe='')}&limit=1",
        )
        return rows[0] if rows else None

    async def upsert_recurring(self, item: RecurringRecord) -> RecurringRecord:
        rows: list[RecurringRecord] = await self._request(
            "POST",
            "recurring_items?on_conflict=user_id,id",
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            json_body={**item, "updated_at": _now_iso()},
        )
        return rows[0] if rows else item

    async def delete_recurring(self, user_id: str, rec_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"recurring_items?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(rec_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    # ── P3: FX Rates ─────────────────────────────────────────────────────────

    async def get_fx_rate(
        self, user_id: str, rate_date: str, base: str, quote_ccy: str
    ) -> FxRateRecord | None:
        params = urlencode(
            [
                ("user_id", f"eq.{user_id}"),
                ("rate_date", f"eq.{rate_date}"),
                ("base", f"eq.{base}"),
                ("quote", f"eq.{quote_ccy}"),
                ("limit", "1"),
            ]
        )
        try:
            rows: list[FxRateRecord] = await self._request("GET", f"fx_rates?{params}")
            return rows[0] if rows else None
        except RuntimeError:
            return None

    async def upsert_fx_rate(self, fx: FxRateRecord) -> FxRateRecord:
        rows: list[FxRateRecord] = await self._request(
            "POST",
            "fx_rates?on_conflict=user_id,rate_date,base,quote",
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            json_body={**fx, "updated_at": _now_iso()},
        )
        return rows[0] if rows else fx

    # ── P3: Webhooks ─────────────────────────────────────────────────────────

    async def list_webhooks(self, user_id: str) -> list[WebhookRecord]:
        try:
            rows: list[WebhookRecord] = await self._request(
                "GET", f"webhooks?user_id=eq.{quote(user_id, safe='')}&order=created_at.desc"
            )
            return rows
        except RuntimeError:
            return []

    async def insert_webhook(self, webhook: WebhookRecord) -> WebhookRecord:
        rows: list[WebhookRecord] = await self._request(
            "POST",
            "webhooks",
            extra_headers={"Prefer": "return=representation"},
            json_body=webhook,
        )
        return rows[0] if rows else webhook

    async def delete_webhook(self, user_id: str, webhook_id: str) -> bool:
        rows: list[dict[str, str]] = await self._request(
            "DELETE",
            f"webhooks?user_id=eq.{quote(user_id, safe='')}&id=eq.{quote(webhook_id, safe='')}&select=id",
            extra_headers={"Prefer": "return=representation"},
        )
        return len(rows) > 0

    # ── Growth: Feedback & Retention Emails ──────────────────────────────────

    async def create_feedback(self, feedback: dict[str, Any]) -> dict[str, Any]:
        try:
            rows: list[dict[str, Any]] = await self._request(
                "POST",
                "user_feedback",
                extra_headers={"Prefer": "return=representation"},
                json_body={**feedback, "created_at": _now_iso()},
            )
            return rows[0] if rows else feedback
        except RuntimeError:
            # Graceful fallback if migration has not been applied yet
            return {**feedback, "id": f"fb_mem_{secrets.token_hex(6)}", "persisted": False}

    async def list_retention_candidates(self) -> list[ProfileRecord]:
        try:
            rows: list[ProfileRecord] = await self._request(
                "GET",
                "profiles?select=user_id,display_name,email,email_digest_enabled,updated_at&limit=500",
            )
            return rows
        except RuntimeError:
            return []

    async def was_retention_email_sent(
        self, user_id: str, email_kind: str, period_key: str
    ) -> bool:
        try:
            rows: list[dict[str, Any]] = await self._request(
                "GET",
                f"retention_emails_log?user_id=eq.{quote(user_id, safe='')}"
                f"&email_kind=eq.{quote(email_kind, safe='')}"
                f"&period_key=eq.{quote(period_key, safe='')}&select=id&limit=1",
            )
            return len(rows) > 0
        except RuntimeError:
            return False

    async def log_retention_email(self, user_id: str, email_kind: str, period_key: str) -> None:
        try:
            await self._request(
                "POST",
                "retention_emails_log",
                extra_headers={"Prefer": "resolution=ignore-duplicates"},
                json_body={
                    "user_id": user_id,
                    "email_kind": email_kind,
                    "period_key": period_key,
                    "sent_at": _now_iso(),
                },
            )
        except RuntimeError:
            return None

    async def list_push_subscriptions(self, user_id: str) -> list[dict[str, Any]]:
        try:
            rows: list[dict[str, Any]] = await self._request(
                "GET",
                f"push_subscriptions?user_id=eq.{quote(user_id, safe='')}&order=updated_at.desc",
            )
            return rows
        except RuntimeError:
            return []

    async def upsert_push_subscription(self, sub: dict[str, Any]) -> dict[str, Any]:
        payload = {**sub, "updated_at": _now_iso()}
        try:
            rows: list[dict[str, Any]] = await self._request(
                "POST",
                "push_subscriptions?on_conflict=user_id,endpoint",
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
                json_body=payload,
            )
            return rows[0] if rows else payload
        except RuntimeError:
            return {**payload, "id": f"ps_mem_{secrets.token_hex(6)}", "persisted": False}

    async def delete_push_subscription(self, user_id: str, endpoint: str | None = None) -> int:
        query = f"push_subscriptions?user_id=eq.{quote(user_id, safe='')}"
        if endpoint:
            query += f"&endpoint=eq.{quote(endpoint, safe='')}"
        try:
            rows: list[dict[str, Any]] = await self._request(
                "DELETE",
                f"{query}&select=id",
                extra_headers={"Prefer": "return=representation"},
            )
            return len(rows)
        except RuntimeError:
            return 0
