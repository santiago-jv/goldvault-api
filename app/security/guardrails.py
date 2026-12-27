from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from app.domain.enums import APP_VERSION

MAX_REQUEST_BODY_BYTES = 32 * 1024  # 32 KB strict ceiling
DEFAULT_RATE_LIMIT_PER_MINUTE = 60
API_KEY_PATTERN = re.compile(r"^gv_live_[A-Za-z0-9_-]{32,128}$")
JWT_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
BEARER_PATTERN = re.compile(r"^Bearer\s+(\S+)$", re.IGNORECASE)

CORS_HEADERS: dict[str, str] = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": (
        "Content-Type, Accept, Authorization, X-API-Key, mcp-session-id, MCP-Protocol-Version"
    ),
    "Access-Control-Expose-Headers": (
        "mcp-session-id, MCP-Protocol-Version, X-RateLimit-Limit, X-RateLimit-Remaining"
    ),
    "Access-Control-Max-Age": "86400",
}

SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; font-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
}


@dataclass(frozen=True)
class ResolvedConfig:
    server_name: str
    version: str
    supabase_url: str
    supabase_service_role_key: str
    app_url: str
    rate_limit_max: int
    origin: str


def resolve_config(
    request: Request | None = None, env_override: dict[str, str] | None = None
) -> ResolvedConfig:
    env = env_override if env_override is not None else os.environ
    raw_limit = env.get("RATE_LIMIT_PER_MINUTE", "")
    try:
        parsed_limit = int(raw_limit)
        rate_limit_max = parsed_limit if parsed_limit > 0 else DEFAULT_RATE_LIMIT_PER_MINUTE
    except ValueError:
        rate_limit_max = DEFAULT_RATE_LIMIT_PER_MINUTE

    if request is not None:
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
        host = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
        )
        origin = f"{scheme}://{host}".rstrip("/")
    else:
        origin = "https://goldvault-api.vercel.app"

    return ResolvedConfig(
        server_name=env.get("SERVER_NAME") or "goldvault-api",
        version=env.get("SERVER_VERSION") or APP_VERSION,
        supabase_url=(env.get("SUPABASE_URL") or "https://spjvxvmhosptezmteypm.supabase.co").rstrip(
            "/"
        ),
        supabase_service_role_key=env.get("SUPABASE_SERVICE_ROLE_KEY", ""),
        app_url=(env.get("APP_URL") or "https://goldvault-app.vercel.app").rstrip("/"),
        rate_limit_max=rate_limit_max,
        origin=origin,
    )


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


_BLOCKED_OUTBOUND_HOSTS = frozenset({"localhost", "metadata.google.internal"})


def validate_public_https_url(raw_url: str) -> str:
    """Rejects non-HTTPS, credentialed, non-443, localhost, or private/link-local targets."""
    cleaned = raw_url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Outbound URL must use https:// with a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Outbound URL must not contain embedded credentials.")
    if parsed.port not in (None, 443):
        raise ValueError("Outbound URL must use the default HTTPS port (443).")

    host = parsed.hostname.lower().rstrip(".")
    if (
        host in _BLOCKED_OUTBOUND_HOSTS
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError("Outbound URL must target a public HTTPS host.")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("Outbound URL must target a public HTTPS hostname.") from None
        return cleaned

    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError("Outbound URL must target a public HTTPS host.")
    return cleaned


def generate_secure_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def generate_raw_api_key() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    token = "".join(secrets.choice(alphabet) for _ in range(40))
    return f"gv_live_{token}"


def extract_api_key(request: Request) -> str | None:
    """Extracts API key strictly from Authorization: Bearer or X-API-Key headers."""
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header:
        match = BEARER_PATTERN.match(auth_header)
        if match:
            return match.group(1).strip()
    x_api_key = (request.headers.get("x-api-key") or "").strip()
    if x_api_key:
        return x_api_key
    return None


def extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    first_fwd = forwarded.split(",")[0].strip() if forwarded else ""
    return (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-real-ip")
        or first_fwd
        or (request.client.host if request.client else "local-client")
    )


@dataclass
class _RateBucket:
    count: int
    reset_at: float


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int


_BUCKETS: dict[str, _RateBucket] = {}
_WINDOW_SECONDS = 60.0
_MAX_TRACKED_KEYS = 5_000


def check_rate_limit(
    bucket_key: str,
    limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE,
    now: float | None = None,
) -> RateLimitDecision:
    current = now if now is not None else time.time()
    if len(_BUCKETS) > _MAX_TRACKED_KEYS:
        expired = [k for k, b in _BUCKETS.items() if b.reset_at <= current]
        for k in expired:
            _BUCKETS.pop(k, None)
        while len(_BUCKETS) > _MAX_TRACKED_KEYS:
            _BUCKETS.pop(next(iter(_BUCKETS)))

    bucket = _BUCKETS.get(bucket_key)
    if bucket is None or bucket.reset_at <= current:
        bucket = _RateBucket(count=0, reset_at=current + _WINDOW_SECONDS)
        _BUCKETS[bucket_key] = bucket

    bucket.count += 1
    remaining = max(0, limit_per_minute - bucket.count)
    reset_seconds = max(1, math.ceil(bucket.reset_at - current))
    return RateLimitDecision(
        allowed=bucket.count <= limit_per_minute,
        limit=limit_per_minute,
        remaining=remaining,
        reset_seconds=reset_seconds,
    )


def reset_rate_limiter_for_tests() -> None:
    _BUCKETS.clear()


def apply_standard_headers(
    response: Response,
    rate: RateLimitDecision | None = None,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    for k, v in CORS_HEADERS.items():
        response.headers[k] = v
    for k, v in SECURITY_HEADERS.items():
        response.headers[k] = v
    if rate is not None:
        response.headers["X-RateLimit-Limit"] = str(rate.limit)
        response.headers["X-RateLimit-Remaining"] = str(rate.remaining)
    if extra_headers:
        for k, v in extra_headers.items():
            response.headers[k] = v
    return response


def json_response(
    payload: Any,
    status_code: int = 200,
    rate: RateLimitDecision | None = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    res = JSONResponse(content=payload, status_code=status_code)
    apply_standard_headers(res, rate, extra_headers)
    return res


def build_cors_preflight_response() -> Response:
    res = Response(status_code=204)
    apply_standard_headers(res)
    return res


async def read_bounded_json_body(
    request: Request,
) -> tuple[bool, Any, int, str]:
    """Reads and parses JSON body while enforcing the strict 32 KB ceiling."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BODY_BYTES:
                return False, None, 413, "Payload too large (max 32 KB)."
        except ValueError:
            pass

    raw = await request.body()
    if len(raw) > MAX_REQUEST_BODY_BYTES:
        return False, None, 413, "Payload too large (max 32 KB)."

    if not raw.strip():
        return False, None, 400, "Request body must be a valid JSON object."

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, None, 400, "Invalid JSON payload."

    return True, parsed, 200, ""
