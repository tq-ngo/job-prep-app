#!/bin/sh
set -eu

CONF_DIR="${NGINX_CONF_DIR:-/etc/nginx/conf.d}"
CERT_DIR="${NGINX_CERT_DIR:-/etc/nginx/certs}"
TLS_TEMPLATE="${NGINX_TLS_TEMPLATE:-/etc/nginx/tls.conf.template}"
RESOLV_CONF="${NGINX_RESOLV_CONF:-/etc/resolv.conf}"

REALIP_CONF="$CONF_DIR/00-real-ip.conf"
DEFAULT_CONF="$CONF_DIR/default.conf"
CERT_FILE="$CERT_DIR/fullchain.pem"
KEY_FILE="$CERT_DIR/privkey.pem"

REAL_IP_HEADER="${REAL_IP_HEADER:-X-Forwarded-For}"
if ! printf '%s' "$REAL_IP_HEADER" | grep -Eq '^[A-Za-z0-9-]+$'; then
    echo "ERROR: Invalid REAL_IP_HEADER: $REAL_IP_HEADER" >&2
    exit 1
fi

RESOLVER_RAW="${NGINX_RESOLVER:-127.0.0.11}"
if [ "$RESOLVER_RAW" = "auto" ]; then
    AUTO_NS=$(awk '/^nameserver[[:space:]]+[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/{print $2; exit}' "$RESOLV_CONF" 2>/dev/null || true)
    RESOLVER_RAW="${AUTO_NS:-127.0.0.11}"
fi
RESOLVER_SERVERS=""
for ns in $(printf '%s' "$RESOLVER_RAW" | tr ',' ' '); do
    if ! printf '%s' "$ns" | grep -Eq '^[0-9A-Za-z.:-]+$'; then
        echo "ERROR: Invalid entry in NGINX_RESOLVER: $ns" >&2
        exit 1
    fi
    RESOLVER_SERVERS="${RESOLVER_SERVERS:+$RESOLVER_SERVERS }$ns"
done
if [ -z "$RESOLVER_SERVERS" ]; then
    RESOLVER_SERVERS="127.0.0.11"
fi

CIDRS=$(printf '%s' "${TRUSTED_PROXY_CIDRS:-}" | tr ',' ' ')

{
    printf 'resolver %s valid=10s ipv6=off;\n' "$RESOLVER_SERVERS"
    printf 'resolver_timeout 5s;\n\n'

    if [ -n "$(printf '%s' "$CIDRS" | tr -d '[:space:]')" ]; then
        for cidr in $CIDRS; do
            if ! printf '%s' "$cidr" | grep -Eq '^[0-9A-Fa-f.:/]+$'; then
                echo "ERROR: Invalid entry in TRUSTED_PROXY_CIDRS: $cidr" >&2
                exit 1
            fi
            printf 'set_real_ip_from %s;\n' "$cidr"
        done
        printf 'real_ip_header %s;\n' "$REAL_IP_HEADER"
        printf 'real_ip_recursive on;\n\n'

        printf 'geo $realip_remote_addr $trusted_proxy {\n'
        printf '    default 0;\n'
        for cidr in $CIDRS; do
            printf '    %s 1;\n' "$cidr"
        done
        printf '}\n\n'

        printf 'map "$trusted_proxy:$http_x_forwarded_proto" $forwarded_proto {\n'
        printf '    "~*^1:https$" "https";\n'
        printf '    "~*^1:http$"  "http";\n'
        printf '    default       $scheme;\n'
        printf '}\n'
    else
        printf 'map $scheme $forwarded_proto {\n'
        printf '    default $scheme;\n'
        printf '}\n'
    fi
} > "$REALIP_CONF"

TLS_MODE=$(printf '%s' "${NGINX_TLS_ENABLED:-auto}" | tr '[:upper:]' '[:lower:]')
USE_TLS="false"

case "$TLS_MODE" in
    true|1|yes)
        if [ ! -r "$CERT_FILE" ] || [ ! -r "$KEY_FILE" ]; then
            echo "ERROR: NGINX_TLS_ENABLED=true but TLS certificate files are missing ($CERT_FILE, $KEY_FILE)." >&2
            echo "       Mount certificates to ./infra/nginx/certs/ (or run ./infra/nginx/gen-dev-cert.sh for local testing)," >&2
            echo "       or set NGINX_TLS_ENABLED=false when terminating TLS at an upstream load balancer/CDN." >&2
            exit 1
        fi
        USE_TLS="true"
        ;;
    auto)
        if [ -r "$CERT_FILE" ] && [ -r "$KEY_FILE" ]; then
            USE_TLS="true"
        elif [ -e "$CERT_FILE" ] || [ -e "$KEY_FILE" ]; then
            echo "WARNING: Incomplete TLS cert pair in $CERT_DIR; falling back to HTTP :80." >&2
        else
            echo "nginx: TLS certs not found in $CERT_DIR; serving HTTP on :80 (set NGINX_TLS_ENABLED=true to require TLS)." >&2
        fi
        ;;
    false|0|no|"")
        USE_TLS="false"
        ;;
    *)
        echo "ERROR: Invalid NGINX_TLS_ENABLED value '$TLS_MODE' (expected auto, true, or false)" >&2
        exit 1
        ;;
esac

if [ "$USE_TLS" = "true" ]; then
    if [ ! -r "$TLS_TEMPLATE" ]; then
        echo "ERROR: TLS template not found at $TLS_TEMPLATE" >&2
        exit 1
    fi
    SERVER_NAME="${SERVER_NAME:-localhost 127.0.0.1}"
    export SERVER_NAME
    envsubst '${SERVER_NAME}' < "$TLS_TEMPLATE" > "$DEFAULT_CONF"
fi
