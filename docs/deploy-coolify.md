# Deploying Budget App on Coolify (Raw Docker Compose)

This guide covers deploying **Budget App** on Coolify using Git-based **Docker Compose (raw Compose mode)** with:

- **Ingress:** Tailscale Serve proxying to `127.0.0.1:${HOST_PORT:-8080}` (no public port, no Coolify reverse proxy required)
- **Co-location:** Prod and UAT running side-by-side on the same host as separate Coolify stacks (isolated Compose project names, networks, volumes, and `HOST_PORT`s)
- **Auth:** Optional `Tailscale-User-Login` allowlist (`AUTH_MODE=tailscale_header` + `TAILSCALE_ALLOWED_LOGINS`, returning HTTP `403` otherwise) or `AUTH_MODE=none` behind private Tailscale Serve ingress
- **Database:** Compose-managed PostgreSQL 18 mounted at `/var/lib/postgresql` on an `internal: true` network (`storage`) with split admin vs. least-privilege app credentials
- **ML Artifacts:** Persistent named volume `ml_models` mounted at `/app/data/models` (writable by UID/GID `10001:10001`)
- **Runtime:** Single Python 3.11 container (`backend.hosts.production:create_app --factory`) serving both `/api/*` and the pre-built static Nuxt SPA (`/*`) — no Node server in production

Local development ([docker-compose.yml](../docker-compose.yml), [manage.sh](../manage.sh), and `backend/main.py`) remains unchanged.

---

## 1. Architecture Summary

```text
Tailscale Serve (HTTPS on tailnet only)
  └── http://127.0.0.1:${HOST_PORT}
        └── app (listener + storage, UID 10001:10001, read-only rootfs, /tmp tmpfs)
              ├── /api/health        (liveness probe)
              ├── /api/*             (FastAPI routers)
              ├── /*                 (static Nuxt 4 SPA built with NUXT_SSR=false)
              ├── /app/data/models   (ml_models volume)
              └── db:5432            (least-privilege app role: SELECT/INSERT/UPDATE/DELETE only)

migrate (storage only, restart: "no", runs before app starts)
  └── db:5432 (admin role: create_all + 10 idempotent migrations + init_db
               + creates/updates least-privilege app role & verifies grants)

db (postgres:18, storage only, NO published port, terse error logging)
  └── /var/lib/postgresql (postgres_data volume)
```

---

## 2. Coolify Stack Setup (Prod & UAT on the Same Host)

Create **one Coolify resource per environment** (e.g., `budget-app-prod` and `budget-app-uat`):

1. **New Resource -> Git Repository (Public/Private)** pointing to this repository.
2. **Build Pack:** `Docker Compose`.
3. **Docker Compose Location:** `/compose.yaml`.
4. Enable **Raw Compose Deployment** (uses `compose.yaml` directly without Coolify rewriting ports/networks).
5. **Do not assign a public domain** in Coolify if using Tailscale Serve exclusively.

### Environment Variables

Set these per stack in Coolify -> **Environment Variables**:

| Variable | Prod example | UAT example | Build-time access |
|---|---|---|---|
| `HOST_PORT` | `8080` | `8081` | **Off** |
| `POSTGRES_DATABASE` | `budget_app` | `budget_app_uat` | **Off** |
| `POSTGRES_ADMIN_USER` | `budget_admin` | `budget_uat_admin` | **Off** |
| `POSTGRES_ADMIN_PASSWORD` | `<strong random>` | `<strong random>` | **Off** |
| `POSTGRES_APP_USER` | `budget_app_user` | `budget_uat_user` | **Off** |
| `POSTGRES_APP_PASSWORD` | `<strong random>` | `<strong random>` | **Off** |
| `PUBLIC_ORIGIN` | `https://budget.your-tailnet.ts.net` (no trailing `/`) | `https://budget-uat.your-tailnet.ts.net` (no trailing `/`) | **Off** |
| `ENABLE_API_DOCS` | `false` | `false` | **Off** |
| `AUTH_MODE` | `tailscale_header` *(required; no default in `compose.yaml`)* or `none` | `tailscale_header` or `none` | **Off** |
| `TAILSCALE_ALLOWED_LOGINS` | `you@example.com` *(required if `tailscale_header`; empty if `none`)* | `you@example.com` | **Off** |
| `PLAID_ENVIRONMENT` | `Production` or `Sandbox` | `Sandbox` | **Off** |
| `PLAID_CLIENT_ID` | *(optional, pair with secret)* | *(optional)* | **Off** |
| `PLAID_SECRET` | *(optional, pair with client ID)* | *(optional)* | **Off** |
| `PLAID_TOKEN_ENCRYPTION_KEY` | *(required if any Plaid items exist)* | *(required if any Plaid items exist)* | **Off** |

> **Important:** Disable **Build Time** / build-arg access for **all secret variables** in Coolify so secrets are never passed to `docker build` or baked into image layers.

Generate strong values on your workstation:

```bash
# Random DB passwords (hex is safe everywhere)
openssl rand -hex 24

# Fernet encryption key for PLAID_TOKEN_ENCRYPTION_KEY
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## 3. Tailscale Serve Configuration (Multiple Apps on One Host)

Tailscale Serve attaches **HTTPS ports** to a host's single MagicDNS node name (`<node>.<tailnet>.ts.net`). Because `compose.yaml` binds each stack strictly to `127.0.0.1:${HOST_PORT}`, you have two routing options when prod, UAT, and another app share the same host:

### Option A: Single Host Node, Distinct HTTPS Ports (Simplest)

```bash
# Production (127.0.0.1:8080)
tailscale serve --bg --https=443 http://127.0.0.1:8080

# UAT (127.0.0.1:8081)
tailscale serve --bg --https=8443 http://127.0.0.1:8081

# Another app on the same host (e.g. 127.0.0.1:8082)
tailscale serve --bg --https=9443 http://127.0.0.1:8082

# Inspect active mappings
tailscale serve status
```

- **Pros:** No extra containers; Tailscale terminates TLS and injects `Tailscale-User-Login` on every port.
- **Caveat:** Browsers treat different ports on the same hostname as the **same cookie domain**, so cookies (`nav_collapsed`, theme preference, or cookies from another app on that hostname) can be shared across `:443`, `:8443`, and `:9443`.

### Option B: Separate Tailscale Sidecar Containers (Strongest Isolation)

Run one `tailscale/tailscale` sidecar per app stack (each authenticated with its own Tailscale tag/ACL and `tsnet`/Serve config) so every environment receives its own hostname on `:443`:

- `https://budget.<tailnet>.ts.net` -> prod (`app:8000`)
- `https://budget-uat.<tailnet>.ts.net` -> UAT (`app:8000`)
- `https://other-app.<tailnet>.ts.net` -> other app

- **Pros:** Full browser origin/cookie isolation, distinct Tailscale ACL rules per app/environment, clean `:443` URLs with no port numbers.
- **Note:** If using a sidecar sharing network namespace with `app`, remove the `ports:` mapping in that stack and point the sidecar's Serve config at `http://127.0.0.1:8000`.

### Trust Boundary for `AUTH_MODE=tailscale_header`

Only enable `AUTH_MODE=tailscale_header` when `app` is reachable **exclusively** through Tailscale Serve (which strips/overwrites any client-supplied `Tailscale-User-Login` header). Never expose `app`'s port directly to a LAN, public internet, or untrusted reverse proxy.

When enabled:
- `GET`/`HEAD` `/api/health` stays exempt so `backend.hosts.healthcheck` works without identity headers.
- Every other API route, unknown `/api/*` path, and SPA page/asset returns HTTP `403 {"detail": "Forbidden"}` unless exactly one `Tailscale-User-Login` header is present and matches an entry in `TAILSCALE_ALLOWED_LOGINS` (case-insensitive; duplicate/ambiguous headers are rejected with `403`).
- `python -m backend.hosts.healthcheck` also probes `/api/accounts/` without a header and fails if it does not return `403`.

Confirm Tailscale Funnel is **not** enabled for this app.

---

## 4. Deploy & Verify

After triggering Deploy in Coolify, run these checks on the host (replace `<project>` with the Coolify Compose project name shown by `docker ps --format '{{.Label "com.docker.compose.project"}}'`):

```bash
# 1. Confirm db and app are healthy, and migrate exited 0
docker ps -a --filter "label=com.docker.compose.project=<project>" \
  --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

# 2. Inspect migrate output (confirm revision + no secrets printed)
docker logs "$(docker ps -aq \
  --filter "label=com.docker.compose.project=<project>" \
  --filter "label=com.docker.compose.service=migrate" | head -n 1)"

# 3. Verify loopback binding ONLY (must show 127.0.0.1:8080->8000/tcp, never 0.0.0.0)
#    and NO published port on db.
docker compose -p "<project>" ps

# 4. Run in-container healthcheck explicitly (HTTP probe + DB connectivity + schema check)
APP_CID="$(docker ps -q \
  --filter "label=com.docker.compose.project=<project>" \
  --filter "label=com.docker.compose.service=app" | head -n 1)"
docker exec "${APP_CID}" python -m backend.hosts.healthcheck

# 5. Confirm app container does NOT have admin password
docker exec "${APP_CID}" sh -c 'test -z "${POSTGRES_ADMIN_PASSWORD:-}" && echo "OK: no admin secret in app"'

# 6. Confirm HTTP API and SPA routes do not collide
curl -fsS http://127.0.0.1:8080/api/health
curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/accounts
curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/api/accounts/
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/api/does-not-exist   # expect 404

# 7. Confirm non-root UID 10001 and writable ML model volume
docker exec "${APP_CID}" id
docker exec "${APP_CID}" sh -c 'test -w /app/data/models && echo "OK: models volume writable"'
```

---

## 5. Encrypted Backups (`scripts/backup.sh`)

[scripts/backup.sh](../scripts/backup.sh) performs:

1. Custom-format dump via `pg_dump -Fc --no-owner --no-acl`
2. Archive readability verification via `pg_restore --list`
3. Optional tarball of `<project>_ml_models` volume
4. Encrypted off-host snapshot via `restic backup`
5. Optional Healthchecks.io ping (`/start`, success, `/fail`)

Example host cron entry (daily at 03:15 UTC):

```cron
15 3 * * * COMPOSE_PROJECT=<prod-project> RESTIC_REPOSITORY=s3:https://... RESTIC_PASSWORD_FILE=/root/.config/restic/budget.pass HEALTHCHECKS_URL=https://hc-ping.com/<uuid> /opt/budget-app/scripts/backup.sh >> /var/log/budget-backup.log 2>&1
```

> [!CAUTION]
> **Store both recovery secrets off-server (password manager / separate encrypted vault):**
> 1. **`RESTIC_PASSWORD`** — without it, encrypted backups in your `restic` repository cannot be decrypted or restored.
> 2. **`PLAID_TOKEN_ENCRYPTION_KEY`** — without it, encrypted `plaid_items` access tokens inside a restored PostgreSQL dump are permanently unrecoverable.
>
> Never store either key solely on the Coolify host or inside the same backup bucket/repository.

---

## 6. Clean-Room Restore Drill

Verify backups actually restore before relying on them:

```bash
# 1. Start a disposable PostgreSQL 18 container (no shared volume or network)
docker run -d --name budget-restore-test \
  -e POSTGRES_DB=budget_restore \
  -e POSTGRES_USER=restore_admin \
  -e POSTGRES_PASSWORD=temp_restore_pw \
  postgres:18

until docker exec budget-restore-test pg_isready -U restore_admin -d budget_restore; do sleep 1; done

# 2. Fetch latest snapshot from restic into a temp dir
TMP_RESTORE="$(mktemp -d)"
chmod 700 "${TMP_RESTORE}"
restic restore latest --tag budget-app --tag "<prod-project>" --target "${TMP_RESTORE}"

# 3. Locate the restored dump and verify its TOC
DUMP_PATH="$(find "${TMP_RESTORE}" -name 'budget_app.pgdump' | head -n 1)"
docker exec -i budget-restore-test pg_restore --list < "${DUMP_PATH}" | head -n 20

# 4. Restore into the disposable database
docker exec -i budget-restore-test pg_restore \
  -U restore_admin \
  -d budget_restore \
  --no-owner \
  --no-acl \
  --exit-on-error \
  < "${DUMP_PATH}"

# 5. Sanity-check table row counts
docker exec budget-restore-test psql -U restore_admin -d budget_restore -c \
  "SELECT table_name, (xpath('/row/cnt/text()', query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text::int AS row_count FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name;"

# 6. Clean up disposable container and decrypted temp files
docker rm -f budget-restore-test
rm -rf "${TMP_RESTORE}"
```

---

## 7. Local Dev DB (Without Full Dev Stack)

For running Python tests or local Uvicorn against a loopback-only PostgreSQL 18 instance:

```bash
POSTGRES_PASSWORD=budget_secret docker compose -f compose.dev.yaml up -d
# Connects on 127.0.0.1:5432 (override via DEV_DB_PORT)
```
