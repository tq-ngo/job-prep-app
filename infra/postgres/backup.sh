#!/usr/bin/env bash
# Automated PostgreSQL logical backup (custom format, compressed, verified).
# Usage:
#   ./infra/postgres/backup.sh
# Cron example (daily 03:15 UTC):
#   15 3 * * * cd /srv/job-prep-app && ./infra/postgres/backup.sh >> /var/log/jobprep-backup.log 2>&1
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=infra/postgres/common.sh
source "${SCRIPT_DIR}/common.sh"

BACKUP_DIR="${BACKUP_DIR:-${SCRIPT_DIR}/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"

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
pg_exec pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  --format=custom --compress=6 --no-owner --no-privileges \
  > "${TMP_FILE}"

# Verify archive readability before promoting over atomic boundary.
pg_exec pg_restore --list < "${TMP_FILE}" > /dev/null

mv "${TMP_FILE}" "${OUT_FILE}"

sha256_write "${OUT_FILE}"

find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime "+${RETENTION_DAYS}" -delete
echo "[backup] Completed: ${OUT_FILE}"
