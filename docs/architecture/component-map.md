# VBD Component Map

This map records the currently justified architectural components. It is descriptive of intended boundaries, not a requirement that every file fit a named component.

## Presentation

FastAPI routers own HTTP parsing, validation, error/status mapping, multipart extraction, and serialization.

Direct Router -> ResourceAccess is allowed for genuinely simple CRUD. Routers must not own multi-step application workflow, database transaction orchestration for such workflows, or external SDK workflow sequencing.

### Hosts / Composition Roots (`backend/hosts/`)

| Host module | Responsibility | Boundary assessment |
|---|---|---|
| `config.py` | Typed Pydantic startup config models (`AppSettings`, `MigrateSettings`, `HealthcheckSettings`) validating hostnames, origins, ports, secrets, Plaid credential pairs, Fernet key format, and mutually exclusive auth modes (`none` vs `tailscale_header` + `TAILSCALE_ALLOWED_LOGINS`) | justified by observed production deployment configuration differences |
| `production.py` | Production ASGI factory (`create_app`) mounting existing routers under `/api` (plus `/api/health`), enforcing exact Host, write Origin, and optional `Tailscale-User-Login` allowlist (`403` on all routes except `GET`/`HEAD` `/api/health`), and serving static Nuxt SPA assets after `/api` with traversal protection and security headers | justified by the single-container Coolify deployment (prevents route collisions with `/accounts`, `/categories`, `/transactions`, `/credit-cards`, `/upload`) |
| `migrate.py` | One-shot CLI (`python -m backend.hosts.migrate`) coordinating migrations, default seed under a migration lock, least-privilege role provisioning/verification (including sequence `USAGE`/`SELECT`), and readiness check with sanitized stderr | justified by least-privilege runtime DB separation |
| `healthcheck.py` | In-container probe (`python -m backend.hosts.healthcheck`) checking loopback HTTP `/api/health` (no proxy/redirects), auth fail-closed `403` check when `AUTH_MODE=tailscale_header`, and restricted-role privileges, DB connectivity and schema readiness | justified by container orchestration health verification |

Local dev composition remains in `backend/main.py` (root-mounted routes, CORS, lifespan migrations/seeding).

## Managers

| Manager | Responsibility | Boundary assessment |
|---|---|---|
| AccountReconciliationManager | reconciliation workspace/completion sequence | justified meaningful workflow; transport coupling removed in Slice 5, raises application exceptions |
| AccountSummaryManager | account listing plus derived depository balance | currently justified; review transport-schema coupling |
| BudgetSummaryManager | category/budget/actual retrieval + budget Engine | strong reference Manager |
| CategorizationRuleManager | retroactive rule preview/apply | lightweight but has batch workflow/transaction semantics |
| CreditCardSummaryManager | credit-account retrieval + financial calculation | justified; review DTO ceremony |
| CSVImportManager | upload inspection & format detection, loader resolution, preview parsing, and dedupe/normalize/categorize/stage/commit import | strongly justified; Slices 4 and 4b implementation |
| DashboardSummaryManager | composite dashboard read workflow | justified only while composition changes independently; review screen-driven boundary and Manager-to-Manager edge |
| ManualTransactionManager | manual transaction create and update workflows (merchant override resolution, split & reconciled invariant guards, rule fallback vs manual ML revision staging, atomic persistence) | narrowly scoped workflow Manager; Slice 2d and 2e implementation |
| MLCategorizationManager | training/evaluation/artifact/metadata/inference workflows | strongly justified |
| PlaidAccountSyncManager | public-token exchange, item creation/resolution, token decode, remote account fetch, upsert, commit | strongly justified |
| PlaidTransactionSyncManager | item resolution, account refresh, paged sync, event persistence, cursor | strongly justified; transaction semantics reviewed separately |
| RecurringTransactionManager | detection/sync plus status/list operations | detection workflow justified; trivial operations need no additional abstraction |
| TransactionSplitManager | split/unsplit invariants and coordinated persistence | strongly justified |
| TransferReconciliationManager | candidate retrieval, matching Engine, enrichment | justified read workflow |

## Engines / domain policies

Strongly justified algorithm/policy boundaries:

- `budgeting.py`
- `account_reconciliation.py`
- `credit_cards.py`
- `merchant_normalization.py`
- `ml_categorization.py`
- `reconciliation.py`
- `recurring_transactions.py`
- `transaction_splits.py`

Small pure utilities are not automatically Engines:

- `accounts.py`
- `dates.py`
- parts of `categorization_rules.py`

Keep them pure; do not add interfaces merely to elevate their architectural status.

## ResourceAccess

Concrete access-mechanism boundaries with demonstrated independent volatility:

- Plaid SDK access
- raw Plaid transaction-sync HTTP access
- local ML model artifact access together with its concrete metadata lifecycle where cohesion remains justified
- deployment infrastructure access (`backend/access/deployment_access.py`: URL-safe DB engine creation, migration/seed execution, least-privilege role/grant DDL & verification, schema readiness checks, and loopback HTTP probe without proxy/redirects)

Database Accessors may remain concrete, but their boundaries must not be justified solely by one-table-per-module symmetry. Cross-Accessor workflow calls are migration targets.

## Transitional/legacy

`backend/crud/plaid.py` (and the legacy `backend/crud/` package) has been retired as part of Slice 1 (Plaid public-token exchange boundary migration). All Plaid persistence operations now route through `backend/access/plaid_item_access.py` and `backend/access/account_access.py`.
