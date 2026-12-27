from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.analytics_service import capture_event
from app.services.retention_service import run_retention_sweep
from tests.test_api_mcp_security import KEY_USER_A, create_seeded_store


def test_feedback_endpoint_validates_and_persists() -> None:
    store = create_seeded_store()
    app = create_app(store_override=store)
    client = TestClient(app)

    headers = {"Authorization": f"Bearer {KEY_USER_A}"}
    ok = client.post(
        "/api/v1/feedback",
        headers=headers,
        json={
            "category": "bug",
            "message": "El tap en ingresos no respondía en Safari iOS",
            "app_version": "2.4.5",
            "platform": "web",
            "screen": "settings",
        },
    )
    assert ok.status_code == 201
    body = ok.json()
    assert body["ok"] is True
    assert body["feedback"]["category"] == "bug"
    assert body["feedback"]["user_id"] == "user_a"

    bad = client.post(
        "/api/v1/feedback",
        headers=headers,
        json={"category": "invalid", "message": "hi"},
    )
    assert bad.status_code == 400


def test_profile_accepts_email_digest_preference() -> None:
    store = create_seeded_store()
    app = create_app(store_override=store)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {KEY_USER_A}"}

    res = client.put(
        "/api/v1/profile",
        headers=headers,
        json={
            "display_name": "Santiago",
            "email": "santiago@example.com",
            "email_digest_enabled": False,
        },
    )
    assert res.status_code == 200
    assert res.json()["profile"]["email_digest_enabled"] is False


def test_retention_cron_endpoint_guards_secret_and_runs_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = create_seeded_store()
    store.profiles.append(
        {
            "user_id": "user_a",
            "display_name": "Santiago",
            "email": "santiago@example.com",
            "email_digest_enabled": True,
        }
    )
    app = create_app(store_override=store)
    client = TestClient(app)

    monkeypatch.delenv("CRON_SECRET", raising=False)
    unconfigured = client.post("/api/v1/internal/retention/run?dry_run=true")
    assert unconfigured.status_code == 503

    monkeypatch.setenv("CRON_SECRET", "super-secret-cron")
    unauthorized = client.post(
        "/api/v1/internal/retention/run?dry_run=true",
        headers={"Authorization": "Bearer wrong"},
    )
    assert unauthorized.status_code == 401

    ok = client.post(
        "/api/v1/internal/retention/run?dry_run=true",
        headers={"Authorization": "Bearer super-secret-cron"},
    )
    assert ok.status_code == 200
    payload = ok.json()
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["candidates"] >= 1


@pytest.mark.anyio
async def test_retention_sweep_respects_opt_out_and_due_date_priority() -> None:
    store = create_seeded_store()
    store.profiles = [
        {
            "user_id": "u_due",
            "display_name": "Ana",
            "email": "ana@example.com",
            "email_digest_enabled": True,
        },
        {
            "user_id": "u_optout",
            "display_name": "Luis",
            "email": "luis@example.com",
            "email_digest_enabled": False,
        },
        {
            "user_id": "u_new",
            "display_name": "Camila",
            "email": "camila@example.com",
            "email_digest_enabled": True,
        },
    ]
    store.loans.append(
        {
            "id": "loan_soon",
            "user_id": "u_due",
            "space_id": "space_main",
            "name": "Libre Inversión Nu",
            "principal": 1000000,
            "balance": 1000000,
            "cuota": 120000,
            "first_due_date": "2026-12-22",
        }
    )

    res = await run_retention_sweep(
        store,
        today=date(2026, 12, 20),
        app_url="https://goldvault-app.vercel.app",
        dry_run=True,
    )
    assert res["by_kind"]["due_alert"] == 1
    assert res["by_kind"]["welcome"] == 1
    assert res["skipped_count"] == 1


@pytest.mark.anyio
async def test_analytics_capture_is_noop_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
    await capture_event("user_a", "movement_created", {"type": "expense"})


def test_push_config_register_delete_and_test_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    store = create_seeded_store()
    app = create_app(store_override=store)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {KEY_USER_A}"}

    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-pub-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-priv-key")

    cfg = client.get("/api/v1/push/config")
    assert cfg.status_code == 200
    assert cfg.json()["enabled"] is True
    assert cfg.json()["vapid_public_key"] == "test-pub-key"

    bad = client.post(
        "/api/v1/push/subscriptions",
        headers=headers,
        json={"kind": "web_push", "endpoint": "https://push.example/sub/1"},
    )
    assert bad.status_code == 400

    created = client.post(
        "/api/v1/push/subscriptions",
        headers=headers,
        json={
            "kind": "web_push",
            "endpoint": "https://push.example/sub/1",
            "p256dh": "abc123key",
            "auth": "xyz789auth",
            "platform": "web",
        },
    )
    assert created.status_code == 201
    assert created.json()["subscription"]["endpoint"] == "https://push.example/sub/1"

    removed = client.delete(
        "/api/v1/push/subscriptions?endpoint=https://push.example/sub/1",
        headers=headers,
    )
    assert removed.status_code == 200
    assert removed.json()["deleted"] == 1
