# Physical Gemini storage canary

This is a separate, protected-runner acceptance path for #445. It prepares and verifies fixtures offline. It does not deploy them, read a Kubernetes Secret, invoke a cloud CLI, or request worker wake. Run it only after the synthetic tests, protected apply, and review of the exact canary scope.

## Prerequisites

- Reserve a fresh 32-character lowercase hexadecimal run identifier. The workflow pins the Linux amd64 web manifest `sha256:3f56148eb8d3e8856322d177c1e537d00a407aa59403498e14bb0e19e8578d90` from Studio `bf3c3c6` and requires that running digest on both workers. The pinned source includes Node, the S3 SDK in `/app/node_modules` and Roles Anywhere helper 1.8.5 at `/usr/local/bin/aws_signing_helper`. The Pod verifies the helper version before contacting AWS. [Verified Studio publication](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/actions/runs/51256636514)
- Review the current, individually resolved public IPv4 or IPv6 addresses of the regional Roles Anywhere endpoint and the Studio active-bucket S3 endpoint. Render only those addresses. Verify the CNI enforces the deny-by-default policy and the reviewed CoreDNS selector. An endpoint rotation or missing DNS path fails the probe.
- Reserve the generated namespace through the protected deployment path. Stage the namespace, isolated service account, policies and immutable fixture ConfigMap before admitting either Job. There is no workload RBAC and the Pod token is disabled.
- Provision the separate protected `GEMINI_CANARY_WEB_CREDENTIAL_BUNDLE` environment secret with a fresh leaf named `gemini-active-web-canary-<first 12 hex characters of run id>`, issued specifically for this fixture. Review and allow that exact subject on the existing scoped web role before application. The protected workflow validates the same account, bucket, profile, trust anchor, leaf and signer configuration as normal delivery. It creates a namespace-local `gemini-active-objects` Secret. It uses the masked, job-scoped GitHub token for `gemini-ghcr`. Grant this workflow repository's Actions access to the private package in advance. No production workload Secret is copied.
- Collect current API snapshots for both retained Node identities through the protected context. The Job render requires both snapshots keyed by node name. Refuse admission if a node UID, machine UUID, readiness, maintenance cordon or pressure check fails. Job placement adds no toleration, wake request or node override.

## Protected plan and apply

Dispatch **Protected Gemini physical storage canary** from `main` against the `prod` environment. Run `plan` first with the run identifier and reviewed comma-separated public endpoint IPs. The plan verifies both current Node identities and an unused deterministic namespace, then prints a canonical SHA-256 digest and a secret-free plan. The digest binds the infrastructure revision, exact pinned image, fixture bytes, egress rules, and the canary certificate and signer configuration fingerprints.

Review that output, then dispatch `apply` on the same main revision with the same run identifier and endpoint IPs and the exact reviewed digest. The job recomputes the plan against current worker snapshots and fails before any write if it differs. The protected runner creates a fresh namespace, admission-checks and stages the network, service-account and code resources, and then delivers the two run-local credentials before admitting Jobs. It refuses to reuse a namespace.

The standalone renderer remains available for offline inspection. It requires the same pinned image and checks current-worker snapshots before rendering the Job phase.

Once the protected prerequisites are satisfied, admit each Job once. A Job writes one synthetic payload of less than 128 bytes, with a deterministic run-and-worker key below `v1/active/canary/`. It uses Standard storage, SSE-S3, an explicit SHA-256 checksum and create-only semantics. It obtains a second temporary session through the pinned helper, reads the exact returned version with checksum verification, and confirms a forbidden response for a zero-key list and an out-of-prefix HEAD. A forbidden HEAD for an absent key by itself is ambiguous. The separate policy tests establish the declared prefix scope. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) · [HEAD error behavior](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)

The Jobs do not access Postgres, the historical archive, MEGA, or catalog records. They never delete an object. The policy retains both tiny canary objects if the proof completes. Use a new reviewed run identifier after an ambiguous write. Record the earlier fixture instead of replacing it.

## Evidence

Using the protected context, save one local JSON object keyed by worker name. Each value contains `node`, `job`, `pod`, `probe` and `result`. Use the Node, Job, Pod and immutable fixture ConfigMap API objects, and the single aggregate JSON line from the matching Pod's log as `result`. Keep these source snapshots protected and publish only the verifier's aggregate output.

```sh
python3 scripts/gemini-physical-storage-canary.py verify \
  --run "$CANARY_RUN" --image "$CANARY_IMAGE" --evidence "$CANARY_EVIDENCE"
```

This records fresh signer sessions before and after the write. It does not wait for natural expiry or prove cross-issuer overlap. It also leaves hosted Postgres, recovery and cross-application IAM probes to their separately approved procedures. The workflow removes only Secrets it successfully created, using the recorded UID and resourceVersion for each. If creation or cleanup was uncertain, preserve the scope and reconcile the run namespace through the protected operator path. The workflow retains the namespace and Job evidence for review. No S3 cleanup is part of this canary.
