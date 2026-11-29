#!/usr/bin/env bash
# Generate a local self-signed TLS certificate for testing HTTPS locally with
# `docker compose -f docker-compose.yml up --build -d`. Do NOT use in production.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERT_DIR="${SCRIPT_DIR}/certs"
mkdir -p "${CERT_DIR}"

openssl req -x509 -nodes -newkey rsa:2048 -days 30 \
  -keyout "${CERT_DIR}/privkey.pem" \
  -out "${CERT_DIR}/fullchain.pem" \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"

chmod 644 "${CERT_DIR}/fullchain.pem"
chmod 600 "${CERT_DIR}/privkey.pem"
echo "Generated local dev certificate in ${CERT_DIR}/"
