from __future__ import annotations

import html


def render_docs_html(*, origin: str, app_url: str, version: str) -> str:
    api_base = html.escape(f"{origin}/api/v1")
    mcp_url = html.escape(f"{origin}/mcp")
    swagger_url = html.escape(f"{origin}/swagger")
    safe_app_url = html.escape(app_url)
    safe_version = html.escape(version)

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="dark light" />
  <title>GoldVault API &amp; MCP — Documentación</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f7f8fa; --card: #ffffff; --card2: #f1f2f6;
      --txt: #111113; --mut: #525866; --line: rgba(0, 0, 0, 0.09);
      --acc: #111113; --ink: #ffffff; --green: #16a34a;
      --code-bg: #111115; --code-fg: #f5f5f7;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b0b0e; --card: #151519; --card2: #1e1e24;
        --txt: #f5f5f7; --mut: #a8a8b3; --line: rgba(255, 255, 255, 0.12);
        --acc: #f5f5f7; --ink: #0b0b0e; --green: #30d158;
        --code-bg: #0f0f13; --code-fg: #f5f5f7;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; background: var(--bg); color: var(--txt);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", system-ui, sans-serif;
      line-height: 1.6; -webkit-font-smoothing: antialiased;
    }}
    .wrap {{ max-width: 54rem; margin: 0 auto; padding: 2rem 1.25rem 4rem; }}
    header {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 1rem; margin-bottom: 2rem; }}
    .brand {{ display: flex; align-items: center; gap: 0.75rem; font-size: 1.25rem; font-weight: 700; letter-spacing: -0.02em; }}
    .badge {{ width: 2.25rem; height: 2.25rem; border-radius: 0.625rem; background: #0b0b0e; border: 1px solid var(--line); display: inline-flex; align-items: center; justify-content: center; }}
    .pill {{ display: inline-flex; align-items: center; gap: 0.4rem; padding: 0.45rem 0.9rem; border-radius: 999px; border: 1px solid var(--line); background: var(--card); color: var(--txt); text-decoration: none; font-size: 0.85rem; font-weight: 600; }}
    .pill.primary {{ background: var(--acc); color: var(--ink); border-color: transparent; }}
    h1 {{ font-size: clamp(1.75rem, 3vw, 2.5rem); letter-spacing: -0.03em; line-height: 1.15; margin: 0 0 0.75rem; }}
    h2 {{ font-size: 1.25rem; letter-spacing: -0.02em; margin: 0 0 0.75rem; }}
    h3 {{ font-size: 0.95rem; margin: 1.25rem 0 0.4rem; color: var(--txt); }}
    p {{ margin: 0 0 0.9rem; color: var(--mut); }}
    .card {{ background: var(--card); border: 1px solid var(--line); border-radius: 1.125rem; padding: 1.5rem; margin-bottom: 1.25rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr)); gap: 0.75rem; margin-top: 1rem; }}
    .endpoint {{ background: var(--card2); border-radius: 0.75rem; padding: 0.85rem 1rem; border: 1px solid var(--line); }}
    .method {{ display: inline-block; font-size: 0.72rem; font-weight: 700; padding: 0.15rem 0.45rem; border-radius: 0.35rem; background: var(--acc); color: var(--ink); margin-right: 0.4rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    pre {{ background: var(--code-bg); color: var(--code-fg); border-radius: 0.85rem; padding: 1rem 1.1rem; overflow-x: auto; font-size: 0.82rem; line-height: 1.55; border: 1px solid rgba(255, 255, 255, 0.08); margin: 0.65rem 0 1rem; }}
    .inline-code {{ background: var(--card2); padding: 0.15rem 0.4rem; border-radius: 0.35rem; font-size: 0.85em; color: var(--txt); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; margin-top: 0.5rem; }}
    th, td {{ text-align: left; padding: 0.65rem 0.5rem; border-bottom: 1px solid var(--line); vertical-align: top; }}
    th {{ color: var(--mut); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .status-dot {{ width: 0.55rem; height: 0.55rem; border-radius: 999px; background: var(--green); display: inline-block; }}
  </style>
</head>
<body>
  <main class="wrap">
    <header>
      <div class="brand">
        <span class="badge" aria-hidden="true">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
            <path d="M5.8 4.2L3 8.8L10.8 20.4L13.5 15.8Z" fill="#F5F5F7"/>
            <path d="M14.5 4.2L10.9 10.4L13.4 14.4L18 6.6L16.7 4.2Z" fill="#F5F5F7" fill-opacity="0.72"/>
            <path d="M16.7 4.2H19.6L22 8.4L14.8 20.6H11.4L18.4 8.6Z" fill="#F5F5F7"/>
          </svg>
        </span>
        <span>GoldVault API &amp; MCP</span>
      </div>
      <div style="display:flex;gap:0.5rem;flex-wrap:wrap;">
        <span class="pill"><span class="status-dot"></span> FastAPI v{safe_version}</span>
        <a class="pill" href="{swagger_url}">Swagger UI</a>
        <a class="pill primary" href="{safe_app_url}" target="_blank" rel="noopener">Abrir GoldVault →</a>
      </div>
    </header>

    <h1>Conecta tu agente de IA a GoldVault</h1>
    <p>
      Backend en <strong>Python + FastAPI</strong> sobre Vercel Fluid Compute. Registra gastos, ingresos,
      ahorros, tarjetas de crédito, consulta balances mensuales y gestiona tus metas desde Claude,
      Antigravity, Cursor o cualquier cliente HTTP usando tu <strong>API Key personal</strong>.
    </p>

    <section class="card">
      <h2>1. Autenticación (API Keys por usuario)</h2>
      <p>
        Todos los endpoints de <code class="inline-code">/api/v1/*</code> y <code class="inline-code">/mcp</code>
        son privados. Crea una API Key en <strong>GoldVault → Ajustes → Agentes IA (API y MCP)</strong>.
      </p>
      <pre>Authorization: Bearer gv_live_TU_API_KEY
# o alternativamente:
X-API-Key: gv_live_TU_API_KEY</pre>
    </section>

    <section class="card">
      <h2>2. Conectar por MCP (Streamable HTTP)</h2>
      <p>Endpoint MCP: <code class="inline-code">{mcp_url}</code>.</p>
      <pre>{{
  "mcpServers": {{
    "goldvault": {{
      "url": "{mcp_url}",
      "headers": {{
        "Authorization": "Bearer gv_live_TU_API_KEY"
      }}
    }}
  }}
}}</pre>
      <h3>Herramientas MCP disponibles</h3>
      <table>
        <thead><tr><th>Herramienta</th><th>Descripción</th></tr></thead>
        <tbody>
          <tr><td><code>get_spaces</code></td><td>Lista tus espacios, categorías, cuentas bancarias, tarjetas de crédito y presupuestos.</td></tr>
          <tr><td><code>get_monthly_summary</code></td><td>Resumen del mes con desglose por categoría, cuenta bancaria y tarjeta de crédito.</td></tr>
          <tr><td><code>list_movements</code></td><td>Filtra movimientos por mes (<code>ym</code>), tipo, categoría, cuenta o texto.</td></tr>
          <tr><td><code>create_movement</code></td><td>Registra un gasto, ingreso o ahorro en <code>COP</code> o <code>USD</code>, en cuenta o <code>credit_card</code>.</td></tr>
          <tr><td><code>update_movement</code></td><td>Actualiza monto, descripción, categoría, cuenta, método de pago o estado.</td></tr>
          <tr><td><code>delete_movement</code></td><td>Elimina un movimiento propio por ID.</td></tr>
          <tr><td><code>create_credit_card</code></td><td>Crea una nueva tarjeta de crédito por nombre en tu espacio.</td></tr>
          <tr><td><code>list_goals</code></td><td>Lista tus metas de ahorro con progreso acumulado y porcentaje.</td></tr>
          <tr><td><code>create_goal</code></td><td>Crea una nueva meta de ahorro.</td></tr>
          <tr><td><code>delete_goal</code></td><td>Elimina una meta propia por ID.</td></tr>
          <tr><td><code>get_accounts</code> / <code>update_account_balance</code> / <code>adjust_account</code></td><td>Consulta saldos reales de cuentas, actualiza balanza o registra ajustes sin inflar gastos.</td></tr>
          <tr><td><code>list_credit_cards</code> / <code>pay_credit_card</code></td><td>Consulta cupo, corte, vencimiento y saldo de tarjetas, o registra abonos que bajan deuda.</td></tr>
          <tr><td><code>list_loans</code> / <code>pay_loan</code></td><td>Consulta préstamos, próximas cuotas y registra pagos o abonos extra a capital.</td></tr>
          <tr><td><code>create_transfer</code></td><td>Mueve saldo entre cuentas propias sin contar como ingreso ni gasto.</td></tr>
          <tr><td><code>get_budgets</code> / <code>upsert_budget</code></td><td>Consulta y edita topes de presupuesto por categoría.</td></tr>
          <tr><td><code>list_recurring</code> / <code>pay_recurring</code></td><td>Gestiona pagos fijos mensuales y genera el movimiento del ciclo.</td></tr>
          <tr><td><code>get_fx_rate</code></td><td>Consulta la TRM fijada para la fecha o la tasa en vivo.</td></tr>
        </tbody>
      </table>
    </section>

    <section class="card">
      <h2>3. Referencia REST API v1</h2>
      <p>Base URL: <code class="inline-code">{api_base}</code></p>
      <div class="grid">
        <div class="endpoint"><span class="method">GET</span><code>/spaces</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Espacios, cuentas, categorías y <code>cycle_start_day</code></p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/accounts</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Cuentas bancarias, ahorro (<code>savings</code>), efectivo (<code>cash</code>)</p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/credit-cards</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Tarjetas, cupo, corte, deuda y pagos</p></div>
        <div class="endpoint"><span class="method">GET/POST/DELETE</span><code>/budgets</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Presupuestos por mes o ciclo (<code>from</code>/<code>to</code>)</p></div>
        <div class="endpoint"><span class="method">GET</span><code>/summary?cycle=2026-11</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Ciclo 10–9, <code>opening_balance</code>, deuda y flujo libre</p></div>
        <div class="endpoint"><span class="method">GET</span><code>/movements?from=…&amp;to=…</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Listar, <code>GET /movements/:id</code>, <code>updated_since</code></p></div>
        <div class="endpoint"><span class="method">POST</span><code>/movements?dry_run=true</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Registrar gasto/ingreso/cuotas o validar en <code>dry_run</code></p></div>
        <div class="endpoint"><span class="method">PATCH</span><code>/movements/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Editar movimiento</p></div>
        <div class="endpoint"><span class="method">DELETE</span><code>/movements/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Eliminar movimiento</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/credit-cards</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Crear tarjeta de crédito</p></div>
        <div class="endpoint"><span class="method">DELETE</span><code>/credit-cards/:name</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Eliminar tarjeta de crédito</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/movements/batch</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Carga masiva con idempotencia</p></div>
        <div class="endpoint"><span class="method">PATCH</span><code>/accounts/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Actualizar saldo real de cuenta</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/accounts/:id/adjustments</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Ajuste de saldo (no gasto)</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/credit-cards/:id/payments</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Pagar tarjeta (baja deuda)</p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/loans</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Préstamos, tabla y abonos</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/transfers</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Transferencia entre cuentas propias</p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/recurring</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Gastos fijos y cobro mensual</p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/fx</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">TRM diaria y webhooks</p></div>
        <div class="endpoint"><span class="method">GET</span><code>/goals</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Metas con progreso</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/goals</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Crear meta de ahorro</p></div>
      </div>

      <h3>Ejemplo cURL — Gasto con Tarjeta de Crédito</h3>
      <pre>curl -X POST "{api_base}/movements" \\
  -H "Authorization: Bearer gv_live_TU_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "type": "expense",
    "amount": 180000,
    "desc": "Mercado mensual",
    "category": "Mercado",
    "credit_card": "Nu Crédito"
  }}'</pre>

      <h3>Ejemplo cURL — Gasto en USD (conversión automática a COP)</h3>
      <pre>curl -X POST "{api_base}/movements" \\
  -H "Authorization: Bearer gv_live_TU_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "type": "expense",
    "amount": 19.99,
    "currency": "USD",
    "desc": "Suscripción Claude Pro",
    "category": "Suscripciones",
    "account": "Morse"
  }}'</pre>
    </section>

    <section class="card">
      <h2>4. Seguridad</h2>
      <p>
        • API Keys almacenadas únicamente como hash <strong>SHA-256</strong> con comparación en tiempo constante.<br/>
        • Aislamiento estricto por usuario (<code class="inline-code">user_id</code>) en todas las consultas parametrizadas.<br/>
        • Validación estricta con Pydantic v2 (<code class="inline-code">extra="forbid"</code>), límite de 32 KB por payload y rate limiting.
      </p>
    </section>
  </main>
</body>
</html>"""
