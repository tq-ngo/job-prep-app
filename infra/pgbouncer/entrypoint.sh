#!/bin/sh
set -eu

: "${POSTGRES_DB:?POSTGRES_DB must be set}"
: "${POSTGRES_USER:?POSTGRES_USER must be set}"
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD must be set}"

POSTGRES_HOST="${POSTGRES_HOST:-postgres}"
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
PGBOUNCER_POOL_MODE="${PGBOUNCER_POOL_MODE:-transaction}"
PGBOUNCER_MAX_CLIENT_CONN="${PGBOUNCER_MAX_CLIENT_CONN:-200}"
PGBOUNCER_DEFAULT_POOL_SIZE="${PGBOUNCER_DEFAULT_POOL_SIZE:-25}"
PGBOUNCER_RESERVE_POOL_SIZE="${PGBOUNCER_RESERVE_POOL_SIZE:-5}"

fail() {
    printf 'pgbouncer-entrypoint: %s\n' "$1" >&2
    exit 1
}

require_safe_ini_value() {
    case "$2" in
        ''|*[[:space:]]*|*'='*)
            fail "$1 must be non-empty and must not contain whitespace or '=' characters"
            ;;
    esac
}

require_non_neg_int() {
    case "$2" in
        ''|*[!0-9]*) fail "$1 must be a non-negative integer (got '$2')" ;;
    esac
}

require_pos_int() {
    case "$2" in
        ''|*[!0-9]*) fail "$1 must be a positive integer (got '$2')" ;;
    esac
    if [ "$2" -lt 1 ]; then
        fail "$1 must be a positive integer (got '$2')"
    fi
}

require_safe_ini_value "POSTGRES_DB" "${POSTGRES_DB}"
require_safe_ini_value "POSTGRES_USER" "${POSTGRES_USER}"
require_safe_ini_value "POSTGRES_HOST" "${POSTGRES_HOST}"

case "${PGBOUNCER_POOL_MODE}" in
    session|transaction|statement) ;;
    *) fail "PGBOUNCER_POOL_MODE must be one of session, transaction, statement (got '${PGBOUNCER_POOL_MODE}')" ;;
esac

require_pos_int "POSTGRES_PORT" "${POSTGRES_PORT}"
if [ "${POSTGRES_PORT}" -gt 65535 ]; then
    fail "POSTGRES_PORT must be between 1 and 65535 (got '${POSTGRES_PORT}')"
fi
require_pos_int "PGBOUNCER_MAX_CLIENT_CONN" "${PGBOUNCER_MAX_CLIENT_CONN}"
require_pos_int "PGBOUNCER_DEFAULT_POOL_SIZE" "${PGBOUNCER_DEFAULT_POOL_SIZE}"
require_non_neg_int "PGBOUNCER_RESERVE_POOL_SIZE" "${PGBOUNCER_RESERVE_POOL_SIZE}"

CONF_DIR="${PGBOUNCER_CONF_DIR:-/tmp/pgbouncer}"
PGBOUNCER_BIN="${PGBOUNCER_BIN:-pgbouncer}"
INI_FILE="${CONF_DIR}/pgbouncer.ini"
USERLIST_FILE="${CONF_DIR}/userlist.txt"

mkdir -p "${CONF_DIR}"
chmod 700 "${CONF_DIR}"

escape_pg_auth() {
    printf '%s' "$1" | sed 's/"/""/g'
}

ESC_USER=$(escape_pg_auth "${POSTGRES_USER}")
ESC_PASS=$(escape_pg_auth "${POSTGRES_PASSWORD}")

umask 077
printf '"%s" "%s"\n' "${ESC_USER}" "${ESC_PASS}" > "${USERLIST_FILE}"
chmod 600 "${USERLIST_FILE}"

cat > "${INI_FILE}" <<EOF
[databases]
${POSTGRES_DB} = host=${POSTGRES_HOST} port=${POSTGRES_PORT} dbname=${POSTGRES_DB}

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
unix_socket_dir = ${CONF_DIR}
auth_type = scram-sha-256
auth_file = ${USERLIST_FILE}
pool_mode = ${PGBOUNCER_POOL_MODE}
max_client_conn = ${PGBOUNCER_MAX_CLIENT_CONN}
default_pool_size = ${PGBOUNCER_DEFAULT_POOL_SIZE}
reserve_pool_size = ${PGBOUNCER_RESERVE_POOL_SIZE}
reserve_pool_timeout = 3
server_reset_query = DISCARD ALL
server_reset_query_always = 0
ignore_startup_parameters = extra_float_digits,options,statement_timeout,idle_in_transaction_session_timeout
admin_users = ${POSTGRES_USER}
log_connections = 0
log_disconnections = 0
log_pooler_errors = 1
EOF

if [ "${1:-}" = "--render-only" ]; then
    exit 0
fi

exec "${PGBOUNCER_BIN}" "${INI_FILE}" "$@"
