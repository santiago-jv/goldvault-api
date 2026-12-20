---
trigger: glob
globs:
  - "app/**/*.py"
  - "tests/**/*.py"
---

# Architecture, SOLID & Typed Enum Rules (`goldvault-api`)

1. **Zero Hardcoded Domain Strings**:
   - Import `MovementType`, `MovementStatus`, `PaymentMethod`, `AccountType`, `CurrencyCode`, `BudgetPeriod`, `WebhookEvent`, `ApiScope`, `AuthMethod`, and constants (`APP_VERSION`, `DEFAULT_USD_COP_RATE`, `SAVINGS_ACCOUNT_TYPES`, `OPEN_PENDING_STATUSES`, `LEGACY_DB_TYPES`, `LEGACY_DB_STATUSES`) from `app.domain.enums`.
   - Never introduce duplicate `Literal[...]` lists for domain enums in `app/types.py`, `app/validation/schemas.py`, or `app/mcp/server.py`.

2. **Single Responsibility & Thin Route Handlers**:
   - Route modules in `app/api/routes/` only handle HTTP auth (`auth_guard`), request parsing (`parse_json_body` / `parse_query_model`), calling services/store, and returning `json_response(...)`.
   - Complex multi-step ledger/FX orchestration belongs in `app/services/`.
   - Never add routes directly to `app/api/router.py`; keep `router.py` as the thin router assembler and compatibility facade.

3. **Interface Segregation & Testability**:
   - Store consumers in `app/services/` and `app/api/finance_helpers.py` should type-hint the narrowest protocol from `app/types.py` (`FxStore`, `WebhookStore`, `AccountStore`, `MovementStore`, etc.) unless multiple store slices are required.
   - Always obtain the current date via `today_iso()` in route handlers so clock monkeypatches (`app.api.router.current_iso_date`) remain deterministic in tests.

4. **Strict Typing & Validation**:
   - All Pydantic request/query models inherit from `StrictModel` (`extra="forbid"`).
   - Register every new Pydantic schema in `app/main.py` (`_OPENAPI_SCHEMA_MODELS` + `_REQUEST_BODY_MODELS` or `_QUERY_MODELS`) and ensure `test_openapi_schema_has_no_dangling_refs_and_matches_domain_enums` passes.
   - Maintain 100% clean `mypy app tests` (strict mode) and `ruff check .`.
