#!/usr/bin/env bash
# Restore a PostgreSQL custom-format backup created by infra/postgres/backup.sh.
# Usage:
#   ./infra/postgres/restore.sh infra/postgres/backups/jobprep_20261128T031500Z.dump --yes
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <backup.dump> [--yes]" >&2
  exit 1
fi

DUMP_FILE="$1"
CONFIRM="${2:-}"

if [[ ! -f "${DUMP_FILE}" ]]; then
  echo "Backup file not found: ${DUMP_FILE}" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ -f "${ROOT_DIR}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
  set +a
fi

COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
POSTGRES_USER="${POSTGRES_USER:?POSTGRES_USER must be set}"
POSTGRES_DB="${POSTGRES_DB:?POSTGRES_DB must be set}"

if [[ -f "${DUMP_FILE}.sha256" ]]; then
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$(dirname "${DUMP_FILE}")" && sha256sum -c "$(basename "${DUMP_FILE}.sha256")")
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$(dirname "${DUMP_FILE}")" && shasum -a 256 -c "$(basename "${DUMP_FILE}.sha256")")
  fi
fi

docker compose -f "${COMPOSE_FILE}" exec -T postgres pg_restore --list < "${DUMP_FILE}" > /dev/null

if [[ "${CONFIRM}" != "--yes" ]]; then
  echo "Verified archive '${DUMP_FILE}'. Re-run with '--yes' to restore into '${POSTGRES_DB}'."
  exit 0
fi

echo "[restore] Restoring '${DUMP_FILE}' into '${POSTGRES_DB}'..."
docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  pg_restore -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  --clean --if-exists --no-owner --no-privileges --single-transaction \
  < "${DUMP_FILE}"
echo "[restore] Done."
