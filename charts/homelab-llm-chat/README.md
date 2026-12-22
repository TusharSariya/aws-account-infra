# Chat portability gate

The chart default retains the primary-worker layout. The homelab values
select portable mode. The first release from the primary layout requires
the protected transfer in [the operator runbook](../../apps/platform/llm-chat/README.md).
Subsequent releases verify the single registered owner and original binding.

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
