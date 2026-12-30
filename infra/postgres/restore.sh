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
# shellcheck source=infra/postgres/common.sh
source "${SCRIPT_DIR}/common.sh"

sha256_verify "${DUMP_FILE}"

pg_exec pg_restore --list < "${DUMP_FILE}" > /dev/null

if [[ "${CONFIRM}" != "--yes" ]]; then
  echo "Verified archive '${DUMP_FILE}'. Re-run with '--yes' to restore into '${POSTGRES_DB}'."
  exit 0
fi

echo "[restore] Restoring '${DUMP_FILE}' into '${POSTGRES_DB}'..."
pg_exec pg_restore -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
  --clean --if-exists --no-owner --no-privileges --single-transaction \
  < "${DUMP_FILE}"
echo "[restore] Done."
