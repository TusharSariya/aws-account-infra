#!/usr/bin/env bash
# Validate only the public leaf. This check never needs a key, AWS token or worker.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
leaf=$(mktemp)
trap 'rm -f "$leaf"' EXIT
cat >"$leaf"
[[ $(grep -c 'BEGIN CERTIFICATE' "$leaf") == 1 ]]
if grep -q 'PRIVATE KEY' "$leaf"; then exit 1; fi
openssl verify -purpose sslclient -CAfile ca.pem "$leaf" >/dev/null
subject=$(openssl x509 -in "$leaf" -subject -noout -nameopt RFC2253)
[[ ${subject#subject=} == CN=homelab-llm-chat-webui ]]
for cert in ca.pem "$leaf"; do
  openssl x509 -in "$cert" -noout -enddate
  if ! openssl x509 -in "$cert" -checkend 1209600 -noout; then
    echo "::error::Renew the Chat workload certificate chain within 14 days."
    exit 1
  fi
done
