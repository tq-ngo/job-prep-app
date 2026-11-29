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

CONF_DIR="/tmp/pgbouncer"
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

exec pgbouncer "${INI_FILE}"
