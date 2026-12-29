#!/usr/bin/env bash
set -euo pipefail

# Encrypted backup for Budget App (PostgreSQL 18 custom dump + optional ML model volume).
#
# Required env vars:
#   COMPOSE_PROJECT    Docker Compose project name for the target Coolify stack
#   RESTIC_REPOSITORY  restic repository URL (off-host encrypted target)
#   RESTIC_PASSWORD    restic repository passphrase (or RESTIC_PASSWORD_FILE)
#
# Optional env vars:
#   POSTGRES_ADMIN_USER   Admin DB role used for pg_dump (defaults to reading from db container)
#   POSTGRES_DATABASE     Database name (defaults to reading from db container)
#   HEALTHCHECKS_URL      Healthchecks.io ping URL (start/success/fail)
#   SKIP_ML_VOLUME        Set to "true" to skip backing up ml_models volume
#   BACKUP_TMP_DIR        Temporary working directory (cleaned up automatically on exit)

ping_healthcheck() {
  local suffix="${1:-}"
  if [[ -n "${HEALTHCHECKS_URL:-}" ]]; then
    local url="${HEALTHCHECKS_URL%/}${suffix}"
    curl -fsS -m 10 --retry 3 "${url}" >/dev/null || true
  fi
}

cleanup() {
  if [[ -n "${WORK_DIR:-}" && -d "${WORK_DIR}" ]]; then
    rm -rf "${WORK_DIR}"
  fi
}

on_error() {
  local exit_code=$?
  echo "Backup failed (exit=${exit_code})." >&2
  ping_healthcheck "/fail"
  cleanup
  exit "${exit_code}"
}

trap on_error ERR
trap cleanup EXIT

: "${COMPOSE_PROJECT:?Set COMPOSE_PROJECT to the target Compose project name}"
: "${RESTIC_REPOSITORY:?Set RESTIC_REPOSITORY to your encrypted restic repository}"

if [[ -z "${RESTIC_PASSWORD:-}" && -z "${RESTIC_PASSWORD_FILE:-}" ]]; then
  echo "Error: Set RESTIC_PASSWORD or RESTIC_PASSWORD_FILE." >&2
  exit 1
fi

for cmd in docker restic curl; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

WORK_DIR="$(mktemp -d "${BACKUP_TMP_DIR:-/tmp}/budget-backup.XXXXXX")"
chmod 700 "${WORK_DIR}"
DUMP_FILE="${WORK_DIR}/budget_app.pgdump"
ML_ARCHIVE="${WORK_DIR}/ml_models.tar.gz"

ping_healthcheck "/start"

# Resolve db container ID belonging strictly to the target Compose project
DB_CONTAINER="$(docker ps \
  --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" \
  --filter "label=com.docker.compose.service=db" \
  --format "{{.ID}}" | head -n 1)"

if [[ -z "${DB_CONTAINER}" ]]; then
  echo "Error: Could not find running 'db' container for project '${COMPOSE_PROJECT}'." >&2
  exit 1
fi

DB_USER="${POSTGRES_ADMIN_USER:-$(docker exec "${DB_CONTAINER}" sh -c 'printf "%s" "$POSTGRES_USER"')}"
DB_NAME="${POSTGRES_DATABASE:-$(docker exec "${DB_CONTAINER}" sh -c 'printf "%s" "$POSTGRES_DB"')}"

echo "Creating PostgreSQL custom-format dump for project '${COMPOSE_PROJECT}'..."
docker exec "${DB_CONTAINER}" pg_dump \
  -U "${DB_USER}" \
  -d "${DB_NAME}" \
  -Fc \
  --no-owner \
  --no-acl \
  > "${DUMP_FILE}"

echo "Verifying dump archive readability with pg_restore --list..."
docker exec -i "${DB_CONTAINER}" pg_restore --list < "${DUMP_FILE}" >/dev/null

BACKUP_PATHS=("${DUMP_FILE}")

if [[ "${SKIP_ML_VOLUME:-false}" != "true" ]]; then
  ML_VOLUME="${COMPOSE_PROJECT}_ml_models"
  if docker volume inspect "${ML_VOLUME}" >/dev/null 2>&1; then
    echo "Archiving ML model volume '${ML_VOLUME}'..."
    docker run --rm \
      -v "${ML_VOLUME}:/source:ro" \
      -v "${WORK_DIR}:/backup" \
      alpine:3.21 \
      tar -czf /backup/ml_models.tar.gz -C /source .
    BACKUP_PATHS+=("${ML_ARCHIVE}")
  else
    echo "Note: Volume '${ML_VOLUME}' not found; skipping ML model archive."
  fi
fi

echo "Uploading encrypted snapshot to restic..."
restic backup \
  --tag "budget-app" \
  --tag "${COMPOSE_PROJECT}" \
  "${BACKUP_PATHS[@]}"

echo "Backup completed successfully for project '${COMPOSE_PROJECT}'."
ping_healthcheck ""
