# Physical Gemini storage canary

This is a separate, protected-runner acceptance path for #445. It prepares and verifies fixtures offline. It does not deploy them, read a Kubernetes Secret, invoke a cloud CLI, or request worker wake. Run it only after the synthetic tests, protected apply, and review of the exact canary scope.

## Prerequisites

- Reserve a fresh 32-character lowercase hexadecimal run identifier. Obtain an approved immutable **platform-specific** Studio web image digest containing the project's AWS SDK, Node runtime and pinned Roles Anywhere helper. The verifier requires that exact running image digest on both physical workers. A manifest-list digest alone is insufficient for runtimes reporting platform digests.
- Review the current, individually resolved public IPv4 or IPv6 addresses of the regional Roles Anywhere endpoint and the Studio active-bucket S3 endpoint. Render only those addresses. Verify the CNI enforces the deny-by-default policy and the reviewed CoreDNS selector. An endpoint rotation or missing DNS path fails the probe.
- Reserve the generated namespace through the protected deployment path. Stage the namespace, isolated service account, policies and immutable fixture ConfigMap before admitting either Job. There is no workload RBAC and the Pod token is disabled.
- Arrange a reviewed protected credential-delivery path for that isolated namespace. The canary expects the existing web role contract as `gemini-active-objects` with `bucket`, `config`, `tls.crt` and `tls.key`, plus the approved `gemini-ghcr` pull secret. The existing production delivery workflow targets `homelab-services`. Extend its authorization narrowly for this fixture before use. Do not copy a production workload Secret or export a key. The helper takes a certificate for the approved, scoped web role and issues bounded sessions.
- Collect current API snapshots for both retained Node identities through the protected context. The Job render requires both snapshots keyed by node name. Refuse admission if a node UID, machine UUID, readiness, maintenance cordon or pressure check fails. Job placement adds no toleration, wake request or node override.

## Fixture preparation

Generate review artifacts separately. `--workers` for the Job render points to a JSON object keyed by worker name, with each value the trusted Kubernetes Node snapshot.

```sh
python3 scripts/gemini-physical-storage-canary.py render --phase setup \
  --run "$CANARY_RUN" --image "$CANARY_IMAGE" \
  --endpoint-ip "$ROLES_ANYWHERE_IP" --endpoint-ip "$STUDIO_S3_IP"

python3 scripts/gemini-physical-storage-canary.py render --phase jobs \
  --run "$CANARY_RUN" --image "$CANARY_IMAGE" --workers "$CANARY_WORKERS"
```

Once the protected prerequisites are satisfied, admit each Job once. A Job writes one synthetic payload of less than 128 bytes, with a deterministic run-and-worker key below `v1/active/canary/`. It uses Standard storage, SSE-S3, an explicit SHA-256 checksum and create-only semantics. It obtains a second temporary session through the pinned helper, reads the exact returned version with checksum verification, and confirms a forbidden response for a zero-key list and an out-of-prefix HEAD. A forbidden HEAD for an absent key by itself is ambiguous. The separate policy tests establish the declared prefix scope. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) · [HEAD error behavior](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)

The Jobs do not access Postgres, the historical archive, MEGA, or catalog records. They never delete an object. The policy retains both tiny canary objects if the proof completes. Use a new reviewed run identifier after an ambiguous write. Record the earlier fixture instead of replacing it.

## Evidence

Using the protected context, save one local JSON object keyed by worker name. Each value contains `node`, `job`, `pod`, `probe` and `result`. Use the Node, Job, Pod and immutable fixture ConfigMap API objects, and the single aggregate JSON line from the matching Pod's log as `result`. Keep these source snapshots protected and publish only the verifier's aggregate output.

```sh
python3 scripts/gemini-physical-storage-canary.py verify \
  --run "$CANARY_RUN" --image "$CANARY_IMAGE" --evidence "$CANARY_EVIDENCE"
```

This records fresh signer sessions before and after the write. It does not wait for natural expiry or prove cross-issuer overlap. It also leaves hosted Postgres, recovery and cross-application IAM probes to their separately approved procedures. Clean up the namespace and its separately delivered credentials through the protected path after review. No S3 cleanup is part of this canary.
