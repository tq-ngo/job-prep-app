#!/usr/bin/env bash
# Generate an Ed25519 keypair formatted for .env (JWT_PRIVATE_KEY for backend,
# JWT_PUBLIC_KEY for backend and Next.js proxy.ts).
set -euo pipefail

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

openssl genpkey -algorithm Ed25519 -out "${TMP_DIR}/priv.pem"
openssl pkey -in "${TMP_DIR}/priv.pem" -pubout -out "${TMP_DIR}/pub.pem"

PRIV_ESC="$(awk '{printf "%s\\n", $0}' "${TMP_DIR}/priv.pem")"
PUB_ESC="$(awk '{printf "%s\\n", $0}' "${TMP_DIR}/pub.pem")"

printf 'JWT_PRIVATE_KEY="%s"\n' "${PRIV_ESC%\\n}"
printf 'JWT_PUBLIC_KEY="%s"\n' "${PUB_ESC%\\n}"
