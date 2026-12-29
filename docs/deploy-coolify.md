# Deploying Budget App on Coolify (Raw Docker Compose)

This guide covers deploying **Budget App** on Coolify using Git-based **Docker Compose (raw Compose mode)** with:

- **Ingress:** Tailscale Serve proxying to `127.0.0.1:${HOST_PORT:-8080}` (no public port, no Coolify reverse proxy required)
- **Co-location:** Prod and UAT running side-by-side on the same host as separate Coolify stacks (isolated Compose project names, networks, volumes, and `HOST_PORT`s)
- **Auth:** Optional `Tailscale-User-Login` allowlist (`AUTH_MODE=tailscale_header` + `TAILSCALE_ALLOWED_LOGINS`, returning HTTP `403` otherwise) or `AUTH_MODE=none` behind private Tailscale Serve ingress
- **Database:** Compose-managed PostgreSQL 18 mounted at `/var/lib/postgresql` on an `internal: true` network (`storage`) with split admin vs. least-privilege app credentials
- **ML Artifacts:** Persistent named volume `ml_models` mounted at `/app/data/models` (writable by UID/GID `10001:10001`)
- **Runtime:** Single Python 3.11 container (`backend.hosts.production:create_app --factory`) serving both `/api/*` and the pre-built static Nuxt SPA (`/*`) — no Node server in production

For local development use [manage.sh](../manage.sh) or `docker compose -f docker-compose.yml up --build`. Compose now finds the production file first. The helper explicitly selects [docker-compose.yml](../docker-compose.yml) and still runs `backend/main.py`. Keep production secrets out of the local `.env`, which the development stack also supplies to the frontend.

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
| `PLAID_TOKEN_ENCRYPTION_KEY` | *(required for Plaid credentials or stored items)* | *(required for Plaid credentials or stored items)* | **Off** |

> **Important:** Disable **Build Time** / build-arg access for **all secret variables** in Coolify so secrets are never passed to `docker build` or baked into image layers.

Use a dedicated database per stack. Migration takes an advisory lock, runs the ten migrations in local startup order, seeds missing rows, and sets a SCRAM verifier for the app password. Choose distinct roles and passwords. Role changes roll back on privilege verification failure. Earlier migration and seed commits can survive a later error. Correct the configuration and rerun the job. Verification rejects unexpected memberships, grant options, schema creation, and table DDL privileges. The job revokes the default `PUBLIC` temporary-table privilege on this database and restricts public sequences to `USAGE` and `SELECT`. The app healthcheck repeats the privilege checks using its own login.

Use `Sandbox` or `Production` for Plaid. Leave both credentials empty for a manual-only installation. Preserve the encryption key across upgrades. A new key cannot decrypt existing rows. Keep the model volume private to the app because loading an untrusted joblib file can execute code.

Generate strong values on your workstation with these commands.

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

- Set `PUBLIC_ORIGIN=https://<node>.<tailnet>.ts.net` in production and `PUBLIC_ORIGIN=https://<node>.<tailnet>.ts.net:8443` in UAT. Use the external port, even when the underlying loopback port is different.
- Tailscale terminates TLS and supplies identity for eligible tailnet users.
- **Caveat:** Browsers treat different ports on the same hostname as the **same cookie domain**, so cookies (`nav_collapsed`, theme preference, or cookies from another app on that hostname) can be shared across `:443`, `:8443`, and `:9443`.

### Option B: Separate Tailscale Sidecar Containers (Strongest Isolation)

Run one `tailscale/tailscale` sidecar per app stack (each authenticated with its own Tailscale tag/ACL and `tsnet`/Serve config) so every environment receives its own hostname on `:443`:

- `https://budget.<tailnet>.ts.net` -> prod (`app:8000`)
- `https://budget-uat.<tailnet>.ts.net` -> UAT (`app:8000`)
- `https://other-app.<tailnet>.ts.net` -> other app

- Set each stack’s `PUBLIC_ORIGIN` to its own HTTPS URL without a trailing slash. Separate hostnames isolate the app’s host-only cookies. Avoid parent-domain cookies. Use separate Tailscale grants and volume names for each environment.
- **Note:** If using a sidecar sharing network namespace with `app`, remove the `ports:` mapping in that stack and point the sidecar's Serve config at `http://127.0.0.1:8000`.

### Browser and proxy checks

Both modes require a single Host matching the public authority. POST, PUT, PATCH and DELETE endpoints require a single matching Origin including any non-default port. CLI clients must supply Origin too. The host ignores forwarded headers. The loopback health probe may use the internal authority. Confirm Serve preserves the original Host and port, especially on `:8443`. Check that a cross-port write receives 403 before using real data. These checks do not authenticate a direct client.

### Trust Boundary for `AUTH_MODE=tailscale_header`

Only enable `AUTH_MODE=tailscale_header` when `app` is reachable **exclusively** through Tailscale Serve (which strips/overwrites any client-supplied `Tailscale-User-Login` header). Never expose `app`'s port directly to a LAN, public internet, or untrusted reverse proxy.

Treat host processes and other containers on the app networks as trusted. Anyone with direct access could forge the identity header. See [Tailscale Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers). Configure a comma-separated list of complete ASCII email addresses. Blank entries, wildcards and multiline values fail startup.

With header authentication enabled, the following rules apply.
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
curl -fsS -H 'Host: 127.0.0.1:8000' "http://127.0.0.1:${HOST_PORT:-8080}/api/health"
# From an allowed tailnet client with PUBLIC_ORIGIN set to the external URL
curl -fsS -o /dev/null -w "%{http_code}\n" "$PUBLIC_ORIGIN/accounts"
curl -fsS -o /dev/null -w "%{http_code}\n" "$PUBLIC_ORIGIN/api/accounts/"
curl -sS -o /dev/null -w "%{http_code}\n" "$PUBLIC_ORIGIN/api/does-not-exist"   # expect 404

# 7. Confirm non-root UID 10001 and writable ML model volume
docker exec "${APP_CID}" id
docker exec "${APP_CID}" sh -c 'test -w /app/data/models && echo "OK: models volume writable"'
```

---

## 5. Encrypted Backups (`scripts/backup.sh`)

Run [scripts/backup.sh](../scripts/backup.sh) on the Linux host with Docker, Bash, flock, restic and optional curl. Set `COMPOSE_PROJECT` to the exact project key and `RESTIC_REPOSITORY` to the initialized encrypted off-server repository. Supply `RESTIC_PASSWORD_FILE` or `RESTIC_PASSWORD` from a protected environment file. Keep the repository and optional `HEALTHCHECKS_URL` out of crontab arguments. Restrict that file to the backup user (mode 0600).

The script locks per project, requires a single running db and app, verifies the mounted volume name and Compose labels, checks a custom dump with `pg_restore --list`, and archives only the active model. It fails on a changed model during the dump. Schedule a quiet period without training or migrations. Database commits and file replacement are separate operations. If needed, explicitly set `SKIP_ML_VOLUME=true` and plan to retrain after restore. Use the same private `BACKUP_TMP_DIR` across invocations. Monitor exit status and Healthchecks start, success, and failure pings.

Example cron entry using a root-owned shell environment file

```cron
15 3 * * * (set -a && . /root/.config/budget-backup.env && exec /opt/budget-app/scripts/backup.sh) >> /var/log/budget-backup.log 2>&1
```

> [!CAUTION]
> **Store both recovery secrets off-server (password manager / separate encrypted vault):**
> 1. **`RESTIC_PASSWORD`** — without it, encrypted backups in your `restic` repository cannot be decrypted or restored.
> 2. **`PLAID_TOKEN_ENCRYPTION_KEY`** — without it, encrypted `plaid_items` access tokens inside a restored PostgreSQL dump are permanently unrecoverable.
>
> Never store either key solely on the Coolify host or inside the same backup bucket/repository.

---

## 6. Clean-Room Restore Drill

Run the drill in an isolated environment. Verify that the selected snapshot is from a successful job. Restic can create a partial snapshot on read errors. Use both tags together to avoid selecting a different environment. Keep the temporary files private and remove them on failure as well as success.

```bash
# 1. Start a disposable PostgreSQL 18 container (no shared volume or network)
docker run -d --network none --name budget-restore-test \
  -e POSTGRES_DB=budget_restore \
  -e POSTGRES_USER=restore_admin \
  -e POSTGRES_PASSWORD=temp_restore_pw \
  postgres:18

until docker exec budget-restore-test pg_isready -U restore_admin -d budget_restore; do sleep 1; done

# 2. Select a successful snapshot and restore it to a temp directory
TMP_RESTORE="$(mktemp -d)"
chmod 700 "${TMP_RESTORE}"
restic snapshots --tag "budget-app,<prod-project>"
restic restore "<verified-snapshot-id>" --target "${TMP_RESTORE}"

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

# 6. For a model-inclusive backup, check the archive for the active artifact
ML_ARCHIVE="$(find "${TMP_RESTORE}" -name ml_models.tar.gz)"
tar -tzf "${ML_ARCHIVE}"

# 7. Clean up disposable container and decrypted temp files
docker rm -f budget-restore-test
rm -rf "${TMP_RESTORE}"
```

---

In a disposable recovery stack, also verify application role provisioning and token decryption using the separately escrowed original key. Check restored totals against known values. Restore only a trusted model to a volume owned by UID/GID 10001 or retrain it. Keep Plaid network access disabled during the drill.

## 7. Local Dev DB (Without Full Dev Stack)

For running Python tests or local Uvicorn against a loopback-only PostgreSQL 18 instance:

```bash
POSTGRES_PASSWORD=budget_secret docker compose -f compose.dev.yaml up -d
# Connects on 127.0.0.1:5432 (override via DEV_DB_PORT)
```
