from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from html import escape
from typing import Any

import httpx

from app.api.finance_helpers import enrich_loan
from app.services.push_service import dispatch_push_to_user

logger = logging.getLogger("goldvault-api.retention")

_RESEND_ENDPOINT = "https://api.resend.com/emails"
_DEFAULT_FROM = "GoldVault <hola@goldvault.app>"
_DAILY_FREE_CAP = 95  # Safe margin below Resend's 100/day free cap


def format_cop(amount: float | int) -> str:
    sign = "-" if amount < 0 else ""
    rounded = abs(round(amount))
    formatted = f"{rounded:,}".replace(",", ".")
    return f"{sign}${formatted}"


def _wrap_apple_email(
    title: str, preheader: str, body_html: str, cta_label: str, cta_url: str
) -> str:
    safe_title = escape(title)
    safe_preheader = escape(preheader)
    safe_cta = escape(cta_label)
    safe_url = escape(cta_url)
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{safe_title}</title>
</head>
<body style="margin:0;padding:0;background:#0b0b0e;color:#f5f5f7;font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Inter',Segoe UI,Roboto,sans-serif;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;">{safe_preheader}</div>
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#0b0b0e;padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;background:#151519;border:1px solid #26262e;border-radius:20px;padding:32px 28px;">
          <tr>
            <td style="padding-bottom:20px;">
              <span style="font-size:18px;font-weight:700;letter-spacing:-0.4px;color:#f5f5f7;">Gold<span style="color:#d4af37;">Vault</span></span>
            </td>
          </tr>
          <tr>
            <td style="font-size:22px;font-weight:700;letter-spacing:-0.5px;line-height:1.25;color:#f5f5f7;padding-bottom:14px;">
              {safe_title}
            </td>
          </tr>
          <tr>
            <td style="font-size:15px;line-height:1.6;color:#b8b8c4;padding-bottom:24px;">
              {body_html}
            </td>
          </tr>
          <tr>
            <td style="padding-bottom:24px;">
              <a href="{safe_url}" style="display:inline-block;background:#f5f5f7;color:#0b0b0e;text-decoration:none;font-weight:600;font-size:14px;padding:12px 22px;border-radius:999px;">
                {safe_cta}
              </a>
            </td>
          </tr>
          <tr>
            <td style="border-top:1px solid #26262e;padding-top:16px;font-size:12px;color:#787886;line-height:1.5;">
              Puedes desactivar estos resúmenes en cualquier momento desde <strong>Ajustes → Recordatorios por correo</strong> en GoldVault.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def build_welcome_activation_email(display_name: str, app_url: str) -> tuple[str, str]:
    name = escape(display_name or "hola")
    subject = "Tu bóveda está lista — registra tu primer movimiento"
    body = (
        f"Hola {name},<br/><br/>"
        "Creaste tu cuenta en GoldVault pero todavía no has registrado tu primer movimiento.<br/><br/>"
        "Empieza en 15 segundos: configura tu <strong>día de pago</strong> en el ciclo del mes y registra "
        "un solo gasto o saldo actual para ver tu <strong>Libre al cierre</strong> real."
    )
    return subject, _wrap_apple_email(
        "Empieza con un solo movimiento",
        "Configura tu ciclo de pago y registra tu primer movimiento en 15 segundos.",
        body,
        "Abrir GoldVault",
        app_url,
    )


def build_weekly_digest_email(
    display_name: str,
    range_label: str,
    free_cash: float,
    expense: float,
    upcoming_label: str | None,
    app_url: str,
) -> tuple[str, str]:
    name = escape(display_name or "hola")
    subject = f"Resumen semanal · Libre al cierre {format_cop(free_cash)}"
    upcoming_row = (
        f"<div style='margin-top:10px;font-size:13px;color:#d4af37;'>Próximo vencimiento: {escape(upcoming_label)}</div>"
        if upcoming_label
        else ""
    )
    body = (
        f"Hola {name}, así va tu ciclo actual ({escape(range_label)}):<br/><br/>"
        "<div style='background:#1d1d24;border:1px solid #2b2b36;border-radius:14px;padding:16px 18px;'>"
        "<div style='font-size:12px;color:#8e8e9c;text-transform:uppercase;letter-spacing:0.6px;'>Libre al cierre</div>"
        f"<div style='font-size:28px;font-weight:700;color:#f5f5f7;margin-top:4px;'>{format_cop(free_cash)}</div>"
        f"<div style='margin-top:10px;font-size:13px;color:#b8b8c4;'>Gastos pagados del ciclo: <strong style='color:#f5f5f7;'>{format_cop(expense)}</strong></div>"
        f"{upcoming_row}"
        "</div>"
    )
    return subject, _wrap_apple_email(
        f"Así va tu ciclo ({range_label})",
        f"Libre al cierre: {format_cop(free_cash)} · Gastos: {format_cop(expense)}",
        body,
        "Ver detalle en GoldVault",
        app_url,
    )


def build_due_date_alert_email(
    display_name: str,
    item_name: str,
    amount: float,
    due_date_iso: str,
    days_left: int,
    app_url: str,
) -> tuple[str, str]:
    name = escape(display_name or "hola")
    when = (
        "hoy"
        if days_left == 0
        else (f"en {days_left} día" if days_left == 1 else f"en {days_left} días")
    )
    subject = f"Recordatorio: {item_name} vence {when}"
    body = (
        f"Hola {name},<br/><br/>"
        f"Te recordamos que <strong>{escape(item_name)}</strong> vence <strong>{when}</strong> "
        f"({escape(due_date_iso)}) por <strong>{format_cop(amount)}</strong>.<br/><br/>"
        "Revisarlo a tiempo evita intereses de mora y mantiene tu proyección al día."
    )
    return subject, _wrap_apple_email(
        f"Vencimiento próximo: {item_name}",
        f"{item_name} por {format_cop(amount)} vence {when}.",
        body,
        "Revisar en GoldVault",
        app_url,
    )


def build_reactivation_email(
    display_name: str, days_inactive: int, app_url: str
) -> tuple[str, str]:
    name = escape(display_name or "hola")
    subject = "Tu ciclo sigue corriendo — vuelve en 10 segundos"
    body = (
        f"Hola {name},<br/><br/>"
        f"Hace {days_inactive} días que no registras movimientos en GoldVault.<br/><br/>"
        "No pasa nada si te saltaste unos días: abre tu bóveda, revisa tus saldos y sigue desde hoy sin estrés."
    )
    return subject, _wrap_apple_email(
        "Retoma el control sin estrés",
        "Vuelve a tu bóveda en 10 segundos.",
        body,
        "Abrir GoldVault",
        app_url,
    )


async def send_resend_email(to_email: str, subject: str, html: str) -> bool:
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    if not api_key or not to_email:
        return False
    from_addr = (os.environ.get("RESEND_FROM_EMAIL") or _DEFAULT_FROM).strip()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                _RESEND_ENDPOINT,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": from_addr,
                    "to": [to_email],
                    "subject": subject,
                    "html": html,
                },
            )
            if 200 <= resp.status_code < 300:
                return True
            logger.warning("[retention] Resend error %s: %s", resp.status_code, resp.text[:300])
            return False
    except Exception as exc:
        logger.warning("[retention] Resend request failed: %s", exc)
        return False


async def run_retention_sweep(
    store: Any,
    *,
    today: date,
    app_url: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evaluates eligible users and dispatches idempotent retention/alert emails via Resend."""
    candidates: list[dict[str, Any]] = await store.list_retention_candidates()
    sent_count = 0
    skipped_count = 0
    by_kind: dict[str, int] = {"due_alert": 0, "weekly_digest": 0, "welcome": 0, "reactivation": 0}
    previews: list[dict[str, Any]] = []

    for user in candidates:
        if sent_count >= _DAILY_FREE_CAP:
            break
        user_id = str(user.get("user_id") or "")
        email = str(user.get("email") or "").strip()
        if not user_id or "@" not in email:
            skipped_count += 1
            continue
        if user.get("email_digest_enabled") is False:
            skipped_count += 1
            continue

        display_name = str(user.get("display_name") or "").strip() or "amigo"
        movements = await store.list_movements(user_id, limit=500)
        loans = await store.list_loans(user_id)

        # 1. Due-date alerts (loans due in 0..3 days)
        alerted = False
        for ln in loans:
            enriched_ln = enrich_loan(ln)
            due_str = str(enriched_ln.get("next_due_date") or "")[:10]
            if len(due_str) != 10:
                continue
            try:
                due_d = date.fromisoformat(due_str)
            except ValueError:
                continue
            days_left = (due_d - today).days
            if 0 <= days_left <= 3:
                period_key = f"loan:{ln.get('id')}:{due_str}"
                if not await store.was_retention_email_sent(user_id, "due_alert", period_key):
                    subject, html = build_due_date_alert_email(
                        display_name,
                        str(ln.get("name") or "Préstamo"),
                        float(ln.get("cuota") or 0),
                        due_str,
                        days_left,
                        app_url,
                    )
                    email_ok = True if dry_run else await send_resend_email(email, subject, html)
                    push_sent = (
                        0
                        if dry_run
                        else await dispatch_push_to_user(
                            store,
                            user_id,
                            title=subject,
                            body=f"{ln.get('name') or 'Préstamo'} · {format_cop(float(ln.get('cuota') or 0))}",
                            url=app_url,
                            tag=period_key,
                        )
                    )
                    if dry_run or email_ok or push_sent > 0:
                        if not dry_run:
                            await store.log_retention_email(user_id, "due_alert", period_key)
                        sent_count += 1
                        by_kind["due_alert"] += 1
                        previews.append(
                            {"user_id": user_id, "kind": "due_alert", "subject": subject}
                        )
                        alerted = True
                        break
        if alerted:
            continue

        # 2. Welcome activation nudge (0 movements)
        if not movements:
            period_key = "welcome:v1"
            if not await store.was_retention_email_sent(user_id, "welcome", period_key):
                subject, html = build_welcome_activation_email(display_name, app_url)
                email_ok = True if dry_run else await send_resend_email(email, subject, html)
                push_sent = (
                    0
                    if dry_run
                    else await dispatch_push_to_user(
                        store,
                        user_id,
                        title="Tu bóveda está lista",
                        body="Registra tu primer movimiento en 15 segundos.",
                        url=app_url,
                        tag=period_key,
                    )
                )
                if dry_run or email_ok or push_sent > 0:
                    if not dry_run:
                        await store.log_retention_email(user_id, "welcome", period_key)
                    sent_count += 1
                    by_kind["welcome"] += 1
                    previews.append({"user_id": user_id, "kind": "welcome", "subject": subject})
            continue

        # 3. Sunday weekly digest
        if today.weekday() == 6:
            iso_year, iso_week, _ = today.isocalendar()
            period_key = f"week:{iso_year}-W{iso_week:02d}"
            if not await store.was_retention_email_sent(user_id, "weekly_digest", period_key):
                since = (today - timedelta(days=30)).isoformat()
                recent = [m for m in movements if str(m.get("date") or "") >= since]
                income = sum(int(m.get("amount") or 0) for m in recent if m.get("type") == "income")
                expense = sum(
                    int(m.get("amount") or 0) for m in recent if m.get("type") == "expense"
                )
                subject, html = build_weekly_digest_email(
                    display_name,
                    "últimos 30 días",
                    income - expense,
                    expense,
                    None,
                    app_url,
                )
                email_ok = True if dry_run else await send_resend_email(email, subject, html)
                push_sent = (
                    0
                    if dry_run
                    else await dispatch_push_to_user(
                        store,
                        user_id,
                        title=subject,
                        body=f"Gastos recientes: {format_cop(expense)}",
                        url=app_url,
                        tag=period_key,
                    )
                )
                if dry_run or email_ok or push_sent > 0:
                    if not dry_run:
                        await store.log_retention_email(user_id, "weekly_digest", period_key)
                    sent_count += 1
                    by_kind["weekly_digest"] += 1
                    previews.append(
                        {"user_id": user_id, "kind": "weekly_digest", "subject": subject}
                    )
            continue

        # 4. Gentle reactivation (no movement in >= 7 days)
        latest_str = max((str(m.get("date") or "")[:10] for m in movements), default="")
        if len(latest_str) == 10:
            try:
                days_inactive = (today - date.fromisoformat(latest_str)).days
            except ValueError:
                days_inactive = 0
            if days_inactive >= 7:
                period_key = f"reactivate:{today.strftime('%Y-%m')}"
                if not await store.was_retention_email_sent(user_id, "reactivation", period_key):
                    subject, html = build_reactivation_email(display_name, days_inactive, app_url)
                    email_ok = True if dry_run else await send_resend_email(email, subject, html)
                    push_sent = (
                        0
                        if dry_run
                        else await dispatch_push_to_user(
                            store,
                            user_id,
                            title="Tu ciclo sigue corriendo",
                            body="Revisa tus saldos y sigue desde hoy en 10 segundos.",
                            url=app_url,
                            tag=period_key,
                        )
                    )
                    if dry_run or email_ok or push_sent > 0:
                        if not dry_run:
                            await store.log_retention_email(user_id, "reactivation", period_key)
                        sent_count += 1
                        by_kind["reactivation"] += 1
                        previews.append(
                            {"user_id": user_id, "kind": "reactivation", "subject": subject}
                        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "date": today.isoformat(),
        "candidates": len(candidates),
        "sent_count": sent_count,
        "skipped_count": skipped_count,
        "by_kind": by_kind,
        "previews": previews[:20],
    }
