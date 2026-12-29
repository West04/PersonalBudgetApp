#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
WORK_DIR=

ping_healthcheck() {
  [[ -n "${HEALTHCHECKS_URL:-}" ]] || return 0
  # Keep the ping key off the command line and reject curl config metacharacters.
  [[ "$HEALTHCHECKS_URL" =~ ^https://[a-zA-Z0-9._:/-]+$ ]] || return 1
  printf 'url = "%s"\n' "${HEALTHCHECKS_URL%/}${1:-}" |
    curl -q --config - --fail --silent --max-time 10 --retry 3 >/dev/null 2>&1
}

finish_backup() {
  local code=$?
  trap - EXIT
  if [[ -n "$WORK_DIR" ]]; then
    rm -rf -- "$WORK_DIR" || code=1
  fi
  if (( code != 0 )); then
    echo "Backup failed (exit=$code)." >&2
    ping_healthcheck /fail || echo "Failure notification failed." >&2
  else
    ping_healthcheck || echo "Success notification failed." >&2
  fi
  exit "$code"
}

trap finish_backup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

: "${COMPOSE_PROJECT:?Set COMPOSE_PROJECT}"
: "${RESTIC_REPOSITORY:?Set RESTIC_REPOSITORY}"
[[ "$COMPOSE_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || exit 1
if [[ -z "${RESTIC_PASSWORD:-}" && ! -r "${RESTIC_PASSWORD_FILE:-}" ]]; then
  echo "Set RESTIC_PASSWORD or a readable RESTIC_PASSWORD_FILE." >&2
  exit 1
fi
for cmd in docker restic flock; do
  command -v "$cmd" >/dev/null || { echo "Missing $cmd." >&2; exit 1; }
done
if [[ -n "${HEALTHCHECKS_URL:-}" ]]; then
  command -v curl >/dev/null || exit 1
fi

# Keep the lock inode between runs. The kernel releases the lock even on SIGKILL.
exec 9>>"${BACKUP_TMP_DIR:-/tmp}/.budget-$COMPOSE_PROJECT.lock"
flock -n 9 || { echo "Cannot acquire backup lock." >&2; exit 1; }
WORK_DIR="$(mktemp -d "${BACKUP_TMP_DIR:-/tmp}/budget-backup.XXXXXX")"
DUMP_FILE="$WORK_DIR/budget_app.pgdump"
ML_ARCHIVE="$WORK_DIR/ml_models.tar.gz"

ping_healthcheck /start || echo "Start notification failed." >&2

container_id() {
  local id
  id=$(docker ps --filter "label=com.docker.compose.project=$COMPOSE_PROJECT" \
    --filter "label=com.docker.compose.service=$1" --format '{{.ID}}') || return 1
  [[ "$id" =~ ^[a-f0-9]{12,64}$ ]] || { echo "Expected one running $1 container." >&2; return 1; }
  printf '%s' "$id"
}

model_version() {
  docker exec "$APP_CONTAINER" sh -ec '
    cd /app/data/models
    test ! -L active_model.joblib
    if test -f active_model.joblib; then
      stat -c "%d:%i:%s:%y:%z" active_model.joblib
    else
      echo missing
    fi'
}

DB_CONTAINER=$(container_id db)
DB_USER="${POSTGRES_ADMIN_USER:-$(docker exec "$DB_CONTAINER" sh -c 'printf "%s" "$POSTGRES_USER"')}"
DB_NAME="${POSTGRES_DATABASE:-$(docker exec "$DB_CONTAINER" sh -c 'printf "%s" "$POSTGRES_DB"')}"
[[ "$DB_USER" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ && "$DB_NAME" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || exit 1

if [[ "${SKIP_ML_VOLUME:-false}" != true ]]; then
  APP_CONTAINER=$(container_id app)
  ML_VOLUME=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/data/models"}}{{.Name}}{{end}}{{end}}' "$APP_CONTAINER")
  [[ "$ML_VOLUME" == "${COMPOSE_PROJECT}_ml_models" ]] || exit 1
  labels=$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}:{{index .Labels "com.docker.compose.volume"}}' "$ML_VOLUME")
  [[ "$labels" == "$COMPOSE_PROJECT:ml_models" ]] || { echo "Model volume mismatch." >&2; exit 1; }
  before=$(model_version)
fi

echo "Creating and checking PostgreSQL dump..."
docker exec "$DB_CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc --no-owner --no-acl > "$DUMP_FILE" 2>/dev/null
docker exec -i "$DB_CONTAINER" pg_restore --list < "$DUMP_FILE" >/dev/null 2>&1
BACKUP_PATHS=("$DUMP_FILE")

if [[ "${SKIP_ML_VOLUME:-false}" != true ]]; then
  # Read the verified live mount as the app user. Never create a missing volume
  # or include a partial training candidate.
  docker exec "$APP_CONTAINER" sh -ec '
    cd /app/data/models
    if test -f active_model.joblib; then
      tar -czf - active_model.joblib
    else
      tar -czf - --files-from /dev/null
    fi' > "$ML_ARCHIVE"
  after=$(model_version)
  [[ -n "$before" && "$before" == "$after" ]] || { echo "Model changed during dump." >&2; exit 1; }
  BACKUP_PATHS+=("$ML_ARCHIVE")
fi

# Restic can echo repository URLs in diagnostics.
echo "Uploading encrypted snapshot..."
restic backup --tag budget-app --tag "$COMPOSE_PROJECT" "${BACKUP_PATHS[@]}" >/dev/null 2>&1
echo "Backup completed for $COMPOSE_PROJECT."
