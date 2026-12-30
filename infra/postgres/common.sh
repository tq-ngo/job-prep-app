#!/usr/bin/env bash
# Shared environment, checksum, and Postgres command helpers for backup.sh and restore.sh.

_PG_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="${ROOT_DIR:-$(cd "${_PG_COMMON_DIR}/../.." && pwd)}"

if [[ -f "${ROOT_DIR}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
  set +a
fi

COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
POSTGRES_USER="${POSTGRES_USER:?POSTGRES_USER must be set}"
POSTGRES_DB="${POSTGRES_DB:?POSTGRES_DB must be set}"

pg_exec() {
  if [[ -n "${PG_EXEC:-}" ]]; then
    if [[ -x "${PG_EXEC}" ]]; then
      "${PG_EXEC}" "$@"
    else
      local -a _pg_exec_cmd
      read -r -a _pg_exec_cmd <<< "${PG_EXEC}"
      "${_pg_exec_cmd[@]}" "$@"
    fi
  else
    docker compose -f "${COMPOSE_FILE}" exec -T postgres "$@"
  fi
}

sha256_write() {
  local target="$1"
  local dir base
  dir="$(dirname "${target}")"
  base="$(basename "${target}")"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "${dir}" && sha256sum "${base}") > "${target}.sha256"
  elif command -v shasum >/dev/null 2>&1; then
    (cd "${dir}" && shasum -a 256 "${base}") > "${target}.sha256"
  fi
}

sha256_verify() {
  local target="$1"
  local checksum_file="${target}.sha256"
  if [[ ! -f "${checksum_file}" ]]; then
    return 0
  fi
  local dir base
  dir="$(dirname "${checksum_file}")"
  base="$(basename "${checksum_file}")"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "${dir}" && sha256sum -c "${base}")
  elif command -v shasum >/dev/null 2>&1; then
    (cd "${dir}" && shasum -a 256 -c "${base}")
  fi
}
