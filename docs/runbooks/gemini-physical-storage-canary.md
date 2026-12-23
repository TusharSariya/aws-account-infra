# Physical Gemini storage canary

This is a separate, protected-runner acceptance path for #445. The standalone renderer supports offline verification. The protected workflow stages and executes the disposable fixture after the synthetic tests and exact plan review.

## Prerequisites

- Reserve a fresh 32-character lowercase hexadecimal run identifier. The workflow pins the Linux amd64 web manifest `sha256:3f56148eb8d3e8856322d177c1e537d00a407aa59403498e14bb0e19e8578d90` from Studio `bf3c3c6` and requires that running digest on both workers. The pinned source includes Node, the S3 SDK in `/app/node_modules` and Roles Anywhere helper 1.8.5 at `/usr/local/bin/aws_signing_helper`. The Pod verifies the helper version before contacting AWS. [Verified Studio publication](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/actions/runs/51256636514)
- The runner resolves the exact regional Roles Anywhere, regional S3 and active-bucket S3 hostnames. It binds each public IPv4 answer in the plan, adds matching Pod host aliases and allows only TCP 443 to their individual addresses. TLS still verifies the original hostnames. The Pods require a NetworkPolicy-capable CNI. They have no DNS or wildcard egress.
- Verify the existing `homelab-services/gemini-ghcr` Secret is available to kubelet. Jobs reference it only as an image pull Secret. The workflow never reads, copies or mounts it. The fixture uses unique names, a dedicated service account with no workload RBAC or Pod token, and a unique run label with no application label. Only the canary Pods match the run-owned network policies. The runner refuses an existing Pod with that run label, any potentially matching Service or NetworkPolicy, and any Cilium policy it cannot exclude.
- Provision the separate protected `GEMINI_CANARY_WEB_CREDENTIAL_BUNDLE` environment secret with a fresh leaf named `gemini-active-web-canary-<first 12 hex characters of run id>`, issued specifically for this fixture. Review and allow that exact subject on the existing scoped web role before application. The protected workflow validates the same account, bucket, profile, trust anchor, leaf and signer configuration as normal delivery. It creates one immutable Secret named `gemini-storage-canary-<first 16 hex characters of run id>-web` in `homelab-services`. Grant this repository's Actions access to the package in advance or configure the approved protected `GHCR_READ_USER` and `GHCR_READ_TOKEN` pair for the runner's manifest check. [GitHub package access](https://docs.github.com/en/packages/learn-github-packages/about-permissions-for-github-packages)
- Collect current API snapshots for both retained Node identities through the protected context. The Job render requires both snapshots keyed by node name. Refuse admission if a node UID, machine UUID, readiness, maintenance cordon or pressure check fails. Job placement adds no toleration, wake request or node override.

## Protected plan and apply

Dispatch **Protected Gemini physical storage canary** from `main` against the `prod` environment. Run `plan` first with the fresh run identifier. The runner verifies both current Node identities, the unused fixture names, the label isolation and the exact private image manifest. It prints the SHA-256 digest, approved image and worker names, counts, verification flags and the public `approvedAwsEndpoints` mapping. The digest binds the infrastructure revision, image, fixture bytes, DNS answers, egress rules and certificate and signer configuration fingerprints.

Review that output, then dispatch `apply` on the same main revision with the same run identifier, reviewed digest and exact `approvedAwsEndpoints` JSON object. Apply verifies the digest before connecting to those addresses. It opens a TLS connection to each pinned address and verifies the certificate for its original hostname. Apply does not resolve DNS again. The host aliases pin the reviewed snapshot while the Jobs run. If an address is no longer healthy, create a new plan. The protected runner stages both run-specific policies, the service account, immutable probe configuration and separate web credential. It rechecks selector isolation before each Job submission.

Run the protected `registry` operation before enrolling the canary leaf or accessing the cluster. This job only uses registry credentials. The runner checks the exact manifest bytes by digest using the protected job's `packages: read` token first and the approved read pair on denial. The operation reports only fixed statuses for the two identities. It keeps both credentials and the exchanged token on the runner. Apply stops before creating resources if the registry proof fails. The proof confirms runner access to the manifest. The Jobs exercise the kubelet's existing pull credential separately. [Registry token contract](https://distribution.github.io/distribution/spec/auth/token/)

The standalone renderer requires the pinned image, a JSON map of the protected DNS snapshot by exact hostname, and both worker snapshots for the Job phase.

Once the protected prerequisites are satisfied, admit each Job once. A Job writes one synthetic payload of less than 128 bytes, with a deterministic run-and-worker key below `v1/active/canary/`. It uses Standard storage, SSE-S3, an explicit SHA-256 checksum and create-only semantics. It obtains a second temporary session through the pinned helper, reads the exact returned version with checksum verification, and confirms a forbidden response for a zero-key list and an out-of-prefix HEAD. A forbidden HEAD for an absent key by itself is ambiguous. The separate policy tests establish the declared prefix scope. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) · [HEAD error behavior](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)

The Jobs do not access Postgres, the historical archive, MEGA, or catalog records. They never delete an object. The policy retains both tiny canary objects if the proof completes. Use a new reviewed run identifier after an ambiguous write. Record the earlier fixture instead of replacing it.

## Evidence

Using the protected context, save one local JSON object keyed by worker name. Each value contains `node`, `job`, `pod`, `probe` and `result`. Use the Node, Job, Pod and immutable fixture ConfigMap API objects, and the single aggregate JSON line from the matching Pod's log as `result`. Keep these source snapshots protected and publish only the verifier's aggregate output.

```sh
python3 scripts/gemini-physical-storage-canary.py verify \
  --run "$CANARY_RUN" --image "$CANARY_IMAGE" --endpoints "$CANARY_DNS_SNAPSHOT" \
  --evidence "$CANARY_EVIDENCE"
```

This records fresh signer sessions before and after the write. It does not wait for natural expiry or prove cross-issuer overlap. It also leaves hosted Postgres, recovery and cross-application IAM probes to their separately approved procedures. The workflow removes only the run-specific web Secret it successfully created, using the recorded UID and resourceVersion. If creation or cleanup was uncertain, reconcile only the run-specific resources through the protected operator path. The workflow retains the scoped policies, service account, immutable ConfigMap and Job evidence for review. No S3 cleanup is part of this canary.
