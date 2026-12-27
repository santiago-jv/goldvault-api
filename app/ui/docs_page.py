from __future__ import annotations

import html


def render_docs_html(*, origin: str, app_url: str, version: str) -> str:
    api_base = html.escape(f"{origin}/api/v1")
    mcp_url = html.escape(f"{origin}/mcp")
    swagger_url = html.escape(f"{origin}/swagger")
    openapi_url = html.escape(f"{origin}/openapi.json")
    skill_url = html.escape(f"{origin}/skill.md")
    safe_app_url = html.escape(app_url)
    safe_version = html.escape(version)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="dark light" />
  <title>GoldVault API &amp; MCP — Documentation</title>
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
    .wrap {{ max-width: 56rem; margin: 0 auto; padding: 2rem 1.25rem 4rem; }}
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
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(15.5rem, 1fr)); gap: 0.75rem; margin-top: 1rem; }}
    .endpoint {{ background: var(--card2); border-radius: 0.75rem; padding: 0.85rem 1rem; border: 1px solid var(--line); }}
    .method {{ display: inline-block; font-size: 0.72rem; font-weight: 700; padding: 0.15rem 0.45rem; border-radius: 0.35rem; background: var(--acc); color: var(--ink); margin-right: 0.4rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    pre {{ background: var(--code-bg); color: var(--code-fg); border-radius: 0.85rem; padding: 1rem 1.1rem; overflow-x: auto; font-size: 0.82rem; line-height: 1.55; border: 1px solid rgba(255, 255, 255, 0.08); margin: 0.65rem 0 1rem; }}
    .inline-code {{ background: var(--card2); padding: 0.15rem 0.4rem; border-radius: 0.35rem; font-size: 0.85em; color: var(--txt); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; margin-top: 0.5rem; }}
    th, td {{ text-align: left; padding: 0.65rem 0.5rem; border-bottom: 1px solid var(--line); vertical-align: top; }}
    th {{ color: var(--mut); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }}
    .status-dot {{ width: 0.55rem; height: 0.55rem; border-radius: 999px; background: var(--green); display: inline-block; }}
    ul {{ margin: 0.4rem 0 0; padding-left: 1.2rem; color: var(--mut); }}
    li {{ margin-bottom: 0.35rem; }}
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
        <a class="pill" href="{skill_url}">Agent Skill (SKILL.md)</a>
        <a class="pill" href="{swagger_url}">Swagger UI</a>
        <a class="pill" href="{openapi_url}">OpenAPI JSON</a>
        <a class="pill primary" href="{safe_app_url}" target="_blank" rel="noopener">Open GoldVault →</a>
      </div>
    </header>

    <h1>Connect your AI agent to GoldVault</h1>
    <p>
      Multi-tenant personal finance ledger built with <strong>Python + FastAPI</strong> on Vercel Fluid Compute.
      Track expenses with mandatory origins, income, savings pockets (with <code>annual_rate</code> % E.A. yield estimates),
      credit card debt and installments, loans, atomic internal transfers, custom billing cycles, budgets, and historical FX rates
      from Claude, Antigravity, Cursor, or any HTTP client using your per-user API key.
    </p>

    <section class="card">
      <h2>1. Authentication (Per-User API Keys)</h2>
      <p>
        Every endpoint under <code class="inline-code">/api/v1/*</code> and <code class="inline-code">/mcp</code> is private and strictly isolated by <code class="inline-code">user_id</code>.
        Create a personal key inside the app: <strong>Ajustes → Agentes IA (API y MCP) → API Keys</strong>.
      </p>
      <pre>Authorization: Bearer gv_live_YOUR_API_KEY
# or alternatively:
X-API-Key: gv_live_YOUR_API_KEY</pre>
      <p style="margin-bottom:0;">
        Building a proactive AI agent? Give it <a href="{skill_url}" style="color:var(--txt);font-weight:600;">{skill_url}</a>
        for full onboarding instructions, secure token storage options, and the complete tool decision matrix.
      </p>
    </section>

    <section class="card">
      <h2>2. Connect via MCP (Streamable HTTP)</h2>
      <p>MCP Endpoint: <code class="inline-code">{mcp_url}</code></p>
      <pre>{{
  "mcpServers": {{
    "goldvault": {{
      "url": "{mcp_url}",
      "headers": {{
        "Authorization": "Bearer gv_live_YOUR_API_KEY"
      }}
    }}
  }}
}}</pre>
      <h3>Available MCP Tools (37)</h3>
      <table>
        <thead><tr><th>Tool</th><th>Purpose</th></tr></thead>
        <tbody>
          <tr><td><code>get_spaces</code> / <code>update_space</code> / <code>delete_space</code></td><td>Read, partially update, or delete financial spaces, categories, accounts, credit cards, budgets, and <code>cycle_start_day</code>.</td></tr>
          <tr><td><code>get_monthly_summary</code></td><td>Cycle or calendar summary with opening/closing balance, projected free cash, <code>savings_balance</code>, <code>pockets_balance</code>, and debt.</td></tr>
          <tr><td><code>list_movements</code></td><td>Filter by <code>ym</code>, <code>cycle</code>, <code>from</code>/<code>to</code>, <code>type</code>, <code>status</code>, <code>account</code>, <code>external_ref</code>, or <code>updated_since</code>.</td></tr>
          <tr><td><code>create_movement</code></td><td>Idempotent movement creation (expenses require <code>account</code> or <code>credit_card</code>; supports USD FX, installments, <code>transfer</code>, and <code>card_payment</code>).</td></tr>
          <tr><td><code>update_movement</code> / <code>delete_movement</code></td><td>Update fields (including <code>due_date</code> and <code>planned</code>/<code>paid</code>) or soft-delete a movement.</td></tr>
          <tr><td><code>get_accounts</code> / <code>create_account</code> / <code>update_account_balance</code> / <code>delete_account</code></td><td>Manage bank, savings, <strong>pocket</strong> (with <code>annual_rate</code> % E.A.), wallet, and cash accounts.</td></tr>
          <tr><td><code>adjust_account</code></td><td>Balance reconciliation recorded as <code>type: "adjustment"</code> (never inflates expenses).</td></tr>
          <tr><td><code>list_credit_cards</code> / <code>create_credit_card</code> / <code>update_credit_card</code> / <code>pay_credit_card</code></td><td>Credit card limits, APR, cutoff/due dates, balances, and debt-reducing payments.</td></tr>
          <tr><td><code>list_loans</code> / <code>create_loan</code> / <code>update_loan</code> / <code>pay_loan</code> / <code>delete_loan</code></td><td>Loan balances, amortization schedules, installments, and extra principal payments.</td></tr>
          <tr><td><code>list_transfers</code> / <code>create_transfer</code></td><td>List or execute atomic transfers between two own accounts/pockets (neither income nor expense).</td></tr>
          <tr><td><code>get_budgets</code> / <code>upsert_budget</code></td><td>Inspect and manage category caps by month or cycle.</td></tr>
          <tr><td><code>list_recurring</code> / <code>create_recurring</code> / <code>skip_recurring</code> / <code>pay_recurring</code> / <code>delete_recurring</code></td><td>Manage recurring fixed expenses, monthly skips, and payment generation.</td></tr>
          <tr><td><code>list_goals</code> / <code>create_goal</code> / <code>update_goal</code> / <code>delete_goal</code></td><td>Track savings goals with manual <code>saved</code> override, linked account sync, or movement-based progress.</td></tr>
          <tr><td><code>get_fx_rate</code> / <code>set_fx_rate</code></td><td>Query historical/live TRM rates or pin manual daily rates (e.g. USD/COP).</td></tr>
        </tbody>
      </table>
    </section>

    <section class="card">
      <h2>3. REST API v1 Reference</h2>
      <p>Base URL: <code class="inline-code">{api_base}</code> · Full OpenAPI 3.1 contract: <a href="{openapi_url}" style="color:var(--txt);font-weight:600;">{openapi_url}</a></p>
      <div class="grid">
        <div class="endpoint"><span class="method">GET</span><code>/health</code> · <code>/status</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Service version, operational status &amp; MCP tool list</p></div>
        <div class="endpoint"><span class="method">GET</span><code>/bootstrap</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Full client snapshot (spaces, movements, accounts, cards, loans, FX)</p></div>
        <div class="endpoint"><span class="method">PUT</span><code>/profile</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Update display name &amp; avatar</p></div>
        <div class="endpoint"><span class="method">GET/POST/DEL</span><code>/api-keys</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">JWT-only key management: <code>/api-keys/:id/rotate</code>, <code>/api-keys/:id/revoke</code>, <code>DELETE /api-keys/:id</code></p></div>
        <div class="endpoint"><span class="method">GET/PUT/PATCH/DEL</span><code>/spaces</code> · <code>/spaces/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Spaces, categories, accounts, cards, <code>cycle_start_day</code> &amp; deletion (<code>?force=true</code>)</p></div>
        <div class="endpoint"><span class="method">GET/POST/PATCH/DEL</span><code>/accounts</code> · <code>/accounts/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;"><code>bank</code>, <code>savings</code>, <code>pocket</code> (+ <code>annual_rate</code>), <code>excluded</code>, <code>notes</code> &amp; auto-adjustment trail</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/accounts/:id/adjustments</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Atomic balance reconciliation (<code>adjustment</code>)</p></div>
        <div class="endpoint"><span class="method">GET/POST/PATCH/DEL</span><code>/credit-cards</code> · <code>/credit-cards/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Limits, APR, cut/due days, debt &amp; payments</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/credit-cards/:id/payments</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Atomic card payment (reduces debt, not expense; exact delete reversal)</p></div>
        <div class="endpoint"><span class="method">GET/POST/PATCH/DEL</span><code>/loans</code> · <code>/loans/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;"><code>GET /loans/:id/schedule</code> (supports <code>equal_months</code> &amp; <code>calendar_days</code> + <code>disbursement_date</code>) &amp; <code>POST /loans/:id/payments</code></p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/transfers</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">List or execute atomic own-account transfers with idempotency</p></div>
        <div class="endpoint"><span class="method">GET/POST/PUT</span><code>/budgets</code><p style="margin:0.35rem 0 0;font-size:0.82rem;"><code>PATCH /budgets/:budget_id</code> &amp; <code>DELETE /budgets/:budget_id</code></p></div>
        <div class="endpoint"><span class="method">GET</span><code>/summary?cycle=2026-12</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Supports <code>ym</code>, <code>cycle</code>, <code>from</code>/<code>to</code>; <code>real_available</code>, carryover, debt, <code>excluded_balance</code>, <code>savings_balance</code> &amp; <code>pockets_balance</code></p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/movements</code> · <code>/movements/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;"><code>GET/PUT/PATCH/DELETE /movements/:id</code>, <code>?dry_run=true</code>, <code>from</code>/<code>to</code>, <code>updated_since</code>, <code>card_payment</code></p></div>
        <div class="endpoint"><span class="method">POST</span><code>/movements/batch</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Pre-validated atomic batch import (max 100)</p></div>
        <div class="endpoint"><span class="method">GET/POST/DEL</span><code>/recurring</code> · <code>/recurring/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;"><code>POST /recurring/:id/skip</code> &amp; <code>POST /recurring/:id/pay</code></p></div>
        <div class="endpoint"><span class="method">GET/POST</span><code>/fx</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Historical/live TRM &amp; manual rate pinning</p></div>
        <div class="endpoint"><span class="method">GET/POST/DEL</span><code>/webhooks</code> · <code>/webhooks/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Event notifications (<code>movement.*</code>)</p></div>
        <div class="endpoint"><span class="method">GET/POST/PUT/PATCH/DEL</span><code>/goals</code> · <code>/goals/:id</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">Savings goals: manual <code>saved</code> override, linked account sync, or movement tracking</p></div>
        <div class="endpoint"><span class="method">POST</span><code>/feedback</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">In-app user feedback &amp; bug reports</p></div>
        <div class="endpoint"><span class="method">GET/POST/DEL</span><code>/push/*</code><p style="margin:0.35rem 0 0;font-size:0.82rem;">VAPID Web Push config, subscriptions &amp; test dispatch</p></div>
      </div>

      <h3>cURL Example — Expense with Credit Card Origin (increases card debt)</h3>
      <pre>curl -X POST "{api_base}/movements" \\
  -H "Authorization: Bearer gv_live_YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Idempotency-Key: grocery-2026-12-19-01" \\
  -d '{{
    "type": "expense",
    "amount": 180000,
    "desc": "Monthly groceries",
    "category": "Mercado",
    "credit_card": "Nu Crédito"
  }}'</pre>
      <p style="font-size:0.84rem;">
        Registering a paid <code>expense</code> with <code>credit_card</code> automatically increases the card's <code>current_balance</code> (and reverts on <code>DELETE</code>).
        To pay down card debt without double-counting expenses, use <code>POST /credit-cards/:id/payments</code> or <code>POST /movements</code> with <code>"type": "card_payment"</code>:
      </p>
      <pre>curl -X POST "{api_base}/movements" \\
  -H "Authorization: Bearer gv_live_YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Idempotency-Key: cardpay-2026-12-19-01" \\
  -d '{{
    "type": "card_payment",
    "amount": 180000,
    "account": "Nu Bank",
    "credit_card": "Nu Crédito",
    "date": "2026-12-19"
  }}'</pre>

      <h3>cURL Example — Create a Savings Pocket with Yield (% E.A.)</h3>
      <pre>curl -X POST "{api_base}/accounts" \\
  -H "Authorization: Bearer gv_live_YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "name": "Emergency Pocket",
    "type": "pocket",
    "currency": "COP",
    "balance": 1500000,
    "annual_rate": 11.5
  }}'</pre>

      <h3>cURL Example — Atomic Transfer to Pocket</h3>
      <pre>curl -X POST "{api_base}/transfers" \\
  -H "Authorization: Bearer gv_live_YOUR_API_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Idempotency-Key: xfer-2026-12-19-01" \\
  -d '{{
    "from_account": "Nu Bank",
    "to_account": "Emergency Pocket",
    "amount": 250000,
    "date": "2026-12-19",
    "note": "Monthly reserve"
  }}'</pre>
    </section>

    <section class="card">
      <h2>4. Accounting Rules &amp; Security</h2>
      <ul>
        <li><strong>Mandatory expense origin:</strong> Every <code>expense</code> movement must specify an <code>account</code> (bank, savings, pocket, wallet, cash) or <code>credit_card</code>.</li>
        <li><strong>Atomic balance mutations:</strong> Transfers, card payments, loan payments, and adjustments persist the movement record first and compensate on failure so balances are never partially debited.</li>
        <li><strong>Strict ledger separation:</strong> Card payments (<code>card_payment</code>), loan payments (<code>loan_payment</code>), internal transfers (<code>transfer</code>), and adjustments (<code>adjustment</code>) never inflate monthly expenses or income.</li>
        <li><strong>Multi-tenant security:</strong> API keys are stored solely as <strong>SHA-256</strong> hashes with constant-time comparison. Every query is strictly scoped by verified <code>user_id</code>, validated with Pydantic v2 (<code>extra="forbid"</code>), capped at 32 KB per payload, and rate-limited.</li>
      </ul>
    </section>
  </main>
</body>
</html>"""
