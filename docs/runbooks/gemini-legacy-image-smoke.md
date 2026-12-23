# Gemini legacy image smoke

Use the [protected legacy image smoke workflow](../../.github/workflows/gemini-legacy-image-smoke.yml)
on `main` before rolling Studio to private source `bf3c3c6`. The exact Linux
amd64 role manifests come from [Studio publication 51256636514](https://github.com/TusharSariya/googleCloudAgentPlatformStudio/actions/runs/51256636514).
The web manifest for the monitor also matches the two-worker storage canary.

1. Reserve a fresh 32-character lowercase hexadecimal run ID. Confirm both
   workers are normally available and held through execution. The workflow
   neither wakes nor stops the hosts.
2. Dispatch `plan` on `main`. Review the five placements, exact manifests,
   infrastructure commit, and private publication. Review the production
   namespace and existing `gemini-ghcr` reference in the checked-in fixture.
   The plan digest binds the rendered fixture and all three node identities.
3. Dispatch `apply` with the same run ID and reviewed digest at the same
   infrastructure revision. The workflow uses an unused ServiceAccount, an
   ingress and egress deny policy, and existing kubelet pull credentials by
   name. The Pods have no application credentials, storage mounts, or service
   account tokens. Admission or selector collisions stop the run.
4. Require sync and compression on each worker and monitor on the control
   plane in the result. Sync must exercise only local health and status.
   Compression makes an authenticated loopback claim against a stub with no
   jobs. Monitor must load the AWS SDK and executable and fail closed when
   started without its dedicated identity. Each Pod must complete with an
   exact runtime image ID and zero restarts.

Cold pulls and application startup have separate budgets. The Pods can run
for up to five minutes, including image pulls. Sync and monitor have a
30-second local startup window and a 500m CPU limit. The workflow waits for
all five outcomes before reporting a failure, so a slow pull on the control
plane can finish even if another probe fails. Failure output identifies the
Pod and a fixed diagnostic category.

The workflow cleans up its own Pods before removing the run's deny policy.
If cleanup fails, reconcile only resources with the reviewed run label and
creation UID. Keep the deny policy until all associated Pods are gone. A
successful run proves kubelet authorization and basic process behavior.
Verify backup credentials, the first complete capture, and the independent
restore separately before relying on full-backup protection.
