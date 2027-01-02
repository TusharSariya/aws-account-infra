# Gemini Studio pre-migration inventory

Use this procedure before changing [Gemini Studio](gemini-studio.md) storage or placement for #441. Track private evidence and aggregate findings in #442, with dependencies on #428 and #434. The historical rollout examples in the Studio runbook describe worker 01. Compare against the reviewed Git revision and effective deployment for the current baseline.

## Deployment and writer review

Use the existing private kubeconfig and reviewed release commit. Observe the system in its current state. Inspect only known resource types and keep all raw output in the private operator session. These commands read Kubernetes objects and do not send requests through the gateway.

```sh
kubectl -n argocd get application homelab-gemini-studio \
  -o 'custom-columns=DESIRED:.spec.source.targetRevision,SYNCED:.status.sync.revision,SYNC:.status.sync.status'
kubectl -n homelab-services get deployment gemini-studio gemini-compression gemini-sync gemini-gateway \
  --ignore-not-found -o json |
  jq '[.items[] | {name:.metadata.name, replicas:.spec.replicas,
    ready:.status.readyReplicas, selectors:.spec.template.spec.nodeSelector,
    containers:[.spec.template.spec.containers[] | {name,image,volumeMounts}],
    claims:[.spec.template.spec.volumes[] | select(.persistentVolumeClaim) |
      {name,claim:.persistentVolumeClaim.claimName}]}]'
kubectl -n homelab-services get pods -l 'app in (gemini-studio,gemini-compression,gemini-sync,gemini-migration,gemini-gateway)' \
  -o 'custom-columns=APP:.metadata.labels.app,NODE:.spec.nodeName,PHASE:.status.phase,IMAGE_ID:.status.containerStatuses[*].imageID'
kubectl -n homelab-services get pvc gemini-data gemini-catalog --ignore-not-found \
  -o 'custom-columns=CLAIM:.metadata.name,VOLUME:.spec.volumeName,STATE:.status.phase'
kubectl -n homelab-services get ingress gemini --ignore-not-found \
  -o 'custom-columns=CLASS:.spec.ingressClassName,BACKEND:.spec.defaultBackend.service.name'
kubectl -n homelab-services get deployment gemini-gateway --ignore-not-found -o json |
  jq '[(.items // [.])[] | .spec.template | {code:.metadata.annotations["checksum/code"],
    settings:[.spec.containers[].env[] | select(.name | IN("ACTIVITY_POLICY","WAKE_PATHS","UPSTREAM_HOST","UPSTREAM_PORT"))],
    owner_reference:[.spec.containers[].env[] | select(.name == "STUDIO_LOGIN") | .valueFrom.secretKeyRef]}]'
```

- Resolve the chart switches and mounts from `config/environments/kubernetes/homelab/gemini-values.yaml` and the template at the synced revision. Compare PVC bindings and PV node affinity with pod selectors and running pods. Record idle replica overrides separately from Git drift.
- Compare `sourceRevision` to the private gitlink and the OCI `org.opencontainers.image.revision` label for each of the three pinned images via the already authorized private registry or its build evidence. Compare running image IDs to the resolved platform manifests when a pin points at an image index. Record build, pin, and runtime confirmation separately. Keep the private source revision, image digests and build links in private evidence.
- Compare gateway code checksum, activity policy, wake paths, owner Secret reference, ingress and network-policy selectors to the reviewed management release. Review the effective tailnet policy in its current configuration for owner allow, other users and tagged devices denied, and Funnel disabled. Use policy tests that avoid waking Studio. Keep owner identity and policy details private.
- Record each writer and its destinations. Check Studio web and compression orchestration, remote sync, the old Mac application, Telegram integration if configured, any jobs or migrations, and desktop or scheduled backup/backfill clients. Check process names, launch/service state and ownership in the existing private sessions. Avoid broad process-argument or environment dumps and keep unknown writers open as gaps. Never start or restart a sync client for this review.

## Capture an immutable snapshot

Use a verified, already-created backup or filesystem snapshot in a private directory. The expected root contains `saved-chats/` and `generated-images/`. For SQLite use a finalized backup, with no WAL, shared-memory or rollback journal sidecars. Do not copy a live SQLite file or open the application database to force a checkpoint. Capability for pending originals and encoded bytes depends on how the snapshot was made. A catalog-only remote backup cannot establish the presence of pending bytes on the writable claim. Record the snapshot source and scope privately. Keep the original and any independently verified restore read-only for the entire capture.

Run with Python 3.11 or later and an installed `age`. Use an existing operator-controlled age recipient and keep the decryption identity separate. Use a dedicated private evidence directory outside Git and every input root. Optional copy roots should also follow the snapshot layout.

```sh
set -eu
umask 077
python3 scripts/gemini-inventory.py "$STUDIO_SNAPSHOT" \
  --retained "$STUDIO_RETAINED_SNAPSHOT" --independent "$STUDIO_INDEPENDENT_SNAPSHOT" \
  --recipient "$STUDIO_AGE_RECIPIENT" --manifest "$STUDIO_EVIDENCE/baseline-a.age" \
  >"$STUDIO_EVIDENCE/aggregate-a.json"
python3 scripts/gemini-inventory.py "$STUDIO_SNAPSHOT" \
  --retained "$STUDIO_RETAINED_SNAPSHOT" --independent "$STUDIO_INDEPENDENT_SNAPSHOT" \
  --recipient "$STUDIO_AGE_RECIPIENT" --manifest "$STUDIO_EVIDENCE/baseline-b.age" \
  >"$STUDIO_EVIDENCE/aggregate-b.json"
cmp "$STUDIO_EVIDENCE/aggregate-a.json" "$STUDIO_EVIDENCE/aggregate-b.json"
a=$(age -d -i "$STUDIO_AGE_IDENTITY" "$STUDIO_EVIDENCE/baseline-a.age" | jq -er .logical_sha256)
b=$(age -d -i "$STUDIO_AGE_IDENTITY" "$STUDIO_EVIDENCE/baseline-b.age" | jq -er .logical_sha256)
test "$a" = "$b"
unset a b
```

Omit either optional copy switch if its snapshot is unavailable and record that gap. For each repeat use distinct new output filenames. Age ciphertext differs between runs. The versioned logical digest covers canonical table fingerprints, file hashes, path names, coverage and logical counts. Physical SQLite size appears only in the aggregate metrics, and search token postings are fingerprinted separately from the search source rows. The collector uploads nothing and it emits no paths, identities, row values, remote keys or digests in stdout. Treat ciphertext and digests as private evidence.

## Coverage matrix

| Dataset | Class | Evidence and required follow-up |
| --- | --- | --- |
| Saved chats, names, IDs, timestamps, ordered messages, settings, tool events and inline attachments | Durable | File manifest preserves all fields and message order. Summary checks each indexed session and counts messages, tools, attachments and decoded bytes. Review missing, inconsistent and unindexed files privately. |
| Generated images, videos and sidecars | Durable | Count and hash present originals and metadata. Reconcile expected current originals and metadata against catalog rows. Review independent copy and orphan counts without removing files. |
| Favorites and tombstones | Durable | Count active and pending favorites and image tombstones. Compare private snapshots. Review remote favorite reconciliation only when it is configured. |
| Jobs, leases, pending originals and encoded bytes | Pending | Count known queue states and nonzero leases. Classify lease age privately using snapshot time. Check bytes against source or encoded hashes, and flag missing current bytes even when an older copy matches. |
| S3 and MEGA delivery receipts, catalog backups | Durable | Distinguish recorded S3 archive receipts, MEGA handles and outbox status from independent verification. Compare available existing receipt, listing and recovery evidence using approved read-only access. Deep Archive originals require restoration before they can be read. A MEGA handle establishes a reference. Existing verified restore or download evidence establishes the bytes. Avoid opening a new sync session, issuing restores or paying for retrieval for this baseline. |
| Library search and thumbnails | Derived | Fingerprint source rows, embeddings, index postings and thumbnail files. Verify representative content and search behavior in the isolated fixture. |
| Browser-only drafts, unsaved attachments and preferences | Disposable | Review the browser locally for items absent from a saved server session. Record only counts and state classes. Never export browser storage. |
| Cache and scratch | Disposable | Excluded from the retained inventory. Measure peak scratch separately against the isolated fixture and current effective capacity. |
| Old retained claim, Mac copy and archived backup generations | Historical | Keep separate roots and compare their hashes with current references. Preserve unexplained differences and orphaned data for review. |

## Performance evidence and migration gaps

Use an isolated offline deployment with synthetic chat and a representative 4K image. Use the pinned image family and current limits, record the fixture dimensions and size and disable all remote writes. Measure elapsed time to readiness from a stopped app process, stream time to first chunk and completion with a local mock, gallery list and first-thumbnail latency, idle/background activity, and the largest observed scratch, CPU and memory during compression. Record compression backlog before and after. Mark timings that depend on the provider, actual gateway or a sleeping worker as unverified unless already observed in a separate authorized run. Leave live power transitions to their own acceptance.

Use two independently dated, finalized snapshots to measure database and attachment growth. Record time elapsed and bytes for each, as well as file totals and compression backlog. The two repeat captures of one snapshot establish reproducibility.

Before migration, file the aggregate coverage matrix, gap counts and open review items on #442 and link #441. Report unknown writers and remote availability, missing or mismatched bytes, unsupported schema, timing coverage, and pending restores separately. Keep release evidence and filenames private. The rollback reference is the original fenced claim and the independently verified backup. The inventory itself has no deployment or rollback steps.
