# Chat portability gate

The default chart renders the existing primary-worker release. Setting
`portable=true` is for offline validation until the protected cutover is
reviewed. The ordinary adoption guard still refuses to change placement.

Both Deployments require the single coordinator owner label. The original
PVC stays declared and protected without a pod mount. Keep its binding
through acceptance. The existing llm-chat-secrets remains the source of the
unchanged signing key, proxy master key and provider credentials.

Only Open WebUI consumes llm-chat-storage. It requires the dedicated
chat_runtime URL-safe password as password, the verified database CA from
platform/databases/prod-ca-2021.crt as ca.crt and the Roles Anywhere client
leaf pair as tls.crt and tls.key. Never project the signing CA key. A
non-root init container with no credentials verifies the helper digest.
Test the actual worker egress, certificate refresh and the verified TLS
session before switching traffic. Render both modes and run the Argo tests
on each release. Rehearse against the pinned application version again
after any schema, vector usage, upload layout or image change.
