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

## Interactive admission

`groupedAdmission` is enabled in the release values and off by default in the chart. A grouped release
requires the shared interactive queue, non-preempting PriorityClass, the
`open-webui` ServiceAccount, the retained host admission check, and versions
of the private gateway and coordinator that acknowledge the parked fence.

With the current release values, one Pod requests 200m CPU, 1,408 MiB memory,
768 MiB ephemeral storage, and one Pod slot. The coordinator pins its hostname
at submission to match the selected owner and Kueue flavor. Recreate and the
owner label fence placement. The standalone LiteLLM Deployment stays at zero.
Both container probes must pass for the Pod to appear as a ready Service
endpoint. Open WebUI uses loopback to avoid waiting for its own endpoint
during startup. The containers share a Pod network policy. Provider keys,
database credentials, the storage certificate, and temporary mounts remain
container-scoped.

The private gateway acknowledges a startup fence before the coordinator
creates the Pod. It stops forwarding new requests and returns 503 while the
fence is closed. The coordinator releases the fence after it sees the ready
Pod and the same worker assigned by Kueue. At five minutes without readiness,
it scales the Deployment to zero and waits for the Pod to disappear and
Kueue to release its quota before reopening. An existing healthy Pod has no
startup deadline.

Use the [protected parked release procedure](../../apps/platform/llm-chat/README.md#protected-interactive-release)
for activation and rollback. Verify partial-startup 503, expiry, both worker
assignments, foreground streaming, and protected rollback before closing #491.
