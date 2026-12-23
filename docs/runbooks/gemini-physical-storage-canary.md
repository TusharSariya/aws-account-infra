# Physical Gemini storage canary

This is a separate, protected-runner acceptance path for #445. The standalone renderer supports offline verification. The protected workflow stages and executes the disposable fixture after the synthetic tests and exact plan review.

## Prerequisites

- Reserve a fresh 32-character lowercase hexadecimal run identifier. The workflow pins the Linux amd64 web manifest `sha256:3f56148eb8d3e8856322d177c1e537d00a407aa59403498e14bb0e19e8578d90` from Studio `bf3c3c6` and requires that running digest on both workers. The pinned source includes Node, the S3 SDK in `/app/node_modules` and Roles Anywhere helper 1.8.5 at `/usr/local/bin/aws_signing_helper`. The Pod verifies the helper version before contacting AWS. [Verified Studio publication](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/actions/runs/51256636514)
- The runner resolves the exact regional Roles Anywhere, regional S3 and active-bucket S3 hostnames. It binds each public IPv4 answer in the plan, adds matching Pod host aliases and allows only TCP 443 to their individual addresses. TLS still verifies the original hostnames. The Pods require a NetworkPolicy-capable CNI. They have no DNS or wildcard egress.
- Reserve the generated namespace through the protected deployment path. Stage the namespace, isolated service account, policies and immutable fixture ConfigMap before admitting either Job. There is no workload RBAC and the Pod token is disabled.
- Provision the separate protected `GEMINI_CANARY_WEB_CREDENTIAL_BUNDLE` environment secret with a fresh leaf named `gemini-active-web-canary-<first 12 hex characters of run id>`, issued specifically for this fixture. Review and allow that exact subject on the existing scoped web role before application. The protected workflow validates the same account, bucket, profile, trust anchor, leaf and signer configuration as normal delivery. It creates a namespace-local `gemini-active-objects` Secret. The workflow creates a separate temporary `gemini-ghcr` pull Secret only after the registry checks below. Grant this repository's Actions access to the package in advance. The approved protected `GHCR_READ_USER` and `GHCR_READ_TOKEN` pair can seed the exchange only if the job token is denied. [GitHub package access](https://docs.github.com/en/packages/learn-github-packages/about-permissions-for-github-packages)
- Collect current API snapshots for both retained Node identities through the protected context. The Job render requires both snapshots keyed by node name. Refuse admission if a node UID, machine UUID, readiness, maintenance cordon or pressure check fails. Job placement adds no toleration, wake request or node override.

## Protected plan and apply

Dispatch **Protected Gemini physical storage canary** from `main` against the `prod` environment. Run `plan` first with the fresh run identifier. The runner verifies both current Node identities, the unused namespace and the exact private image manifest. It prints the SHA-256 digest, approved image and worker names, counts, verification flags and the public `approvedAwsEndpoints` mapping. The digest binds the infrastructure revision, image, fixture bytes, DNS answers, egress rules and certificate and signer configuration fingerprints.

Review that output, then dispatch `apply` on the same main revision with the same run identifier, reviewed digest and exact `approvedAwsEndpoints` JSON object. Apply verifies the digest before connecting to those addresses. It opens a TLS connection to each pinned address and verifies the certificate for its original hostname. Apply does not resolve DNS again. The host aliases pin the reviewed snapshot while the Jobs run. If an address is no longer healthy, create a new plan. The protected runner creates a fresh namespace, stages the network, service account and code resources, and delivers both run-local credentials before admitting Jobs.

Run the protected `registry` operation before enrolling the canary leaf or accessing the cluster. This job only uses registry credentials. The runner checks the exact manifest bytes and prefers a bounded pull token scoped to the Studio package if GHCR accepts it as a Docker config password. If GHCR omits the bounded lifetime or refuses the second exchange, the workflow can use its own job token after it proves the same manifest is accessible. The protected job has `packages: read`, and GitHub expires the token when the job ends. If only the protected read pair can authenticate, the workflow requires the bounded scoped exchange and keeps the original pair on the runner. A failed registry preflight stops apply before staging the namespace. [Registry token contract](https://distribution.github.io/distribution/spec/auth/token/)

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

This records fresh signer sessions before and after the write. It does not wait for natural expiry or prove cross-issuer overlap. It also leaves hosted Postgres, recovery and cross-application IAM probes to their separately approved procedures. The workflow removes only Secrets it successfully created, using the recorded UID and resourceVersion for each. If creation or cleanup was uncertain, preserve the scope and reconcile the run namespace through the protected operator path. The workflow retains the namespace and Job evidence for review. No S3 cleanup is part of this canary.
