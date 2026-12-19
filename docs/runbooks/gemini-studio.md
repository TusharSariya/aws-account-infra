# Gemini Studio on the primary worker

The deployment switches in `config/environments/kubernetes/homelab/gemini-values.yaml` default to off. The public repository contains only a private Git pointer. Authorized developers can run `git submodule update --init apps/platform/gemini-studio`. Change Studio on its private `homelab/kubernetes` branch, wait for the Homelab Studio workflow and copy all three digests from that same run. Check package visibility and anonymous denial. Update the gitlink and sourceRevision together. Public CI reads the index without cloning Studio.

## Conditions for rollout

* Repair the secondary host and resolve its Proxmox observation failure. Require the network acceptance and apply gates from #355. Keep its timezone exception. Publish the updated homelab-coordinator image using the existing private image workflow and pin the verified digest in coordinator-values.yaml before registering Studio. Follow [automatic server power](automatic-server-power.md) for the deployment hold, management reconciliation and recovery. Keep the primary held during migration.
* Read current available XFS bytes, project limits, thin pool data and metadata from the capacity collectors while the primary is awake. Require room for a retained 64 GiB claim after the existing reserve, the namespace budget, and current CPU and memory requests plus 4750m and 5632Mi. Recheck under a representative 4K batch. The Kubernetes quota alone cannot establish physical capacity.
* Back up the active tailnet policy. Give tag:k8s-operator ownership of tag:gemini. Grant only the owner's exact login to tag:gemini on tcp:443. Remove overlapping wildcard, group, network-range and legacy ACL access after reviewing the other services that depend on it. Check the effective policy with Tailscale's policy tests, including a denied non-owner and a denied tagged device. A narrow grant alone cannot override a broad grant. Keep Funnel unavailable. Verify identity headers from the operator and test a spoofed login from a denied device. Compare the gateway Lease before and after denial. The app must stay asleep. See [operator tags](https://tailscale.com/docs/kubernetes-operator/reference/tags).
* Keep Secrets out of chart values, manifests on disk, workflow output and state. Use the existing private main-cluster kubeconfig for all commands. Create resources in homelab-services. Provision gemini-ghcr as a dockerconfigjson pull Secret with read-only access. Set gemini-access key login to the exact owner login. Create independent random bearer tokens of at least 32 bytes for gemini-codec and gemini-transfer, both under key token. Rotate on a held host with admission closed.

## Identities

Use the actual project from the Mac Studio configuration. Store the Google root's local state in a protected working directory and back it up. Supply project and jwks_path to live/google/gemini-studio. Obtain the public JWKS using `kubectl get --raw /openid/v1/jwks` and compare the discovery issuer to the pinned issuer. Check the Vertex AI, STS, IAM and IAM Credentials APIs. Review the six-resource plan and apply separately. Convert the output to the projected ConfigMap.

```sh
tofu -chdir=live/google/gemini-studio output -json federation_config |
  jq '{apiVersion:"v1",kind:"ConfigMap",metadata:{name:"gemini-federation",namespace:"homelab-services"},data:.}' |
  kubectl apply --server-side -f -
```

Before rotating the cluster signer, upload the union of current and replacement public keys through the same root. Verify both key IDs, switch signing, test a newly projected token, wait until old tokens have expired and remove retired keys. Check the subject and audience and verify another service account cannot impersonate Studio. Validate regional Gemini streaming, attachments, Nano Banana edits and Imagen with the new identity and confirm actual billing eligibility before cutover. See [Kubernetes federation](https://cloud.google.com/iam/docs/workload-identity-federation-with-kubernetes).

The homelab-recovery root accepts gemini_archive with the existing bucket, public CA PEM and enabled flag. Use a separate issuer and a leaf with CN gemini-sync. Inspect the resolved trust anchor and policy before enabling. The gemini-remote Secret holds bucket, session.json (a dedicated replayable MEGAJS session), cert.pem, key.pem and config. Use the returned ARNs in the AWS SDK config mounted in the sync worker.

```ini
[default]
region = us-east-1
credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /remote/cert.pem --private-key /remote/key.pem --trust-anchor-arn TRUST_ANCHOR --profile-arn PROFILE --role-arn ROLE
```

Test credential refresh and an upload of a unique disposable original. Confirm DEEP_ARCHIVE and content hash using the independent recovery identity. Exercise a bulk restore with that identity and compare the recovered SHA-256 before accepting backup. Do not grant read, restore or delete to the worker. See the [AWS credential helper](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/credential-helper.html).

## Two-pass migration

1. Set enabled and migration true. Keep expose, gatewayEnabled and syncEnabled false. Apply the application root. Only a network-isolated copy Pod and retained claim should consume primary storage. Verify the claim's node and disk.
2. Prepare the stage and run the transfer below. Keep the source path private. The stage contains personal data, including the review report. The transfer requires Python 3.11 or newer. It rechecks the destination, copies changes, quarantines removed files outside the live trees and verifies all SHA-256 hashes.

```sh
set -eu
umask 077
stage="$HOME/.local/share/gemini-homelab/stage"
python3 apps/platform/gemini-studio/cluster/migrate.py ../googleCloudAgentPlatformStudio "$stage"
python3 scripts/gemini-transfer.py "$stage" --kubeconfig "$KUBECONFIG"
```

3. Inspect review.json and failed jobs privately. Preserve unexplained extras. Stop the Mac app and all independent sync or backfill processes, check outstanding operations and repeat both commands. If the source count changed, review the difference before specifying --expected. Never use the old full database reset on this snapshot. Verify the keyword count, SQLite integrity, jobs, stars and chats.
4. With the updated coordinator pinned, enable the gateway through homelab-management. Keep the hold while telemetry is unavailable. Set migration false and compressionReplicas to zero for the first web start. Keep ingress closed until access checks pass. Verify retained data before raising compressionReplicas to two. Enable sync only after confirming exclusive ownership of both remote destinations. Enable expose last. Confirm https://gemini.tail2f646b.ts.net on the owner's device.
5. Exercise MEGA upload, favorite/unfavorite conflicts and explicit import twice with a standalone starred fixture. Confirm handle deduplication and preservation of the standalone file. Stop an encoder mid-job and confirm a new token replaces the expired lease. Check dimensions, S2, sidecars and one publication per image.
6. Release the hold. Confirm no shutdown during active work. Leave both tabs open through 30 minutes of genuine inactivity, check fresh independent drain acknowledgements and worker shutdown before web. Confirm the additional verified-off hour before mains retirement. Cold open, submit a draft while asleep and verify manual resubmission is required. Recheck retained hashes after recovery.

## Rollback

Hold the primary, disable ingress and drain active work. Stop all cluster writers and snapshot the retained claim before restarting any Mac process. Reconcile post-cutover changes and queued paths in a separate restore copy, including new stars and saved chats. Keep the original Mac copy intact. Verify no web or sync Pod can restart by keeping the release in migration mode with sync and ingress disabled. Restore from the verified copy and enable one Mac writer. Keep the claim and manifests until rollback acceptance.
