#!/usr/bin/env bash
# Automated PostgreSQL logical backup (custom format, compressed, verified).
# Usage:
#   ./infra/postgres/backup.sh
# Cron example (daily 03:15 UTC):
#   15 3 * * * cd /srv/job-prep-app && ./infra/postgres/backup.sh >> /var/log/jobprep-backup.log 2>&1
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ -f "${ROOT_DIR}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
  set +a
fi

COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
BACKUP_DIR="${BACKUP_DIR:-${SCRIPT_DIR}/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
POSTGRES_USER="${POSTGRES_USER:?POSTGRES_USER must be set}"
POSTGRES_DB="${POSTGRES_DB:?POSTGRES_DB must be set}"

mkdir -p "${BACKUP_DIR}"
umask 077

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/${POSTGRES_DB}_${TIMESTAMP}.dump"
TMP_FILE="${OUT_FILE}.tmp"
cleanup() {
  rm -f "${TMP_FILE}"
}
trap cleanup EXIT

echo "[backup] Dumping database '${POSTGRES_DB}'..."
docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  --format=custom --compress=6 --no-owner --no-privileges \
  > "${TMP_FILE}"

# Verify archive readability before promoting over atomic boundary.
docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  pg_restore --list < "${TMP_FILE}" > /dev/null

mv "${TMP_FILE}" "${OUT_FILE}"

if command -v sha256sum >/dev/null 2>&1; then
  sha256sum "${OUT_FILE}" > "${OUT_FILE}.sha256"
elif command -v shasum >/dev/null 2>&1; then
  shasum -a 256 "${OUT_FILE}" > "${OUT_FILE}.sha256"
fi

find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime "+${RETENTION_DAYS}" -delete
echo "[backup] Completed: ${OUT_FILE}"
