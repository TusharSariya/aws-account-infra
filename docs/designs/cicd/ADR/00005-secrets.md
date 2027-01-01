# ADR 00005: Secrets

Status: Accepted, on condition that the cluster's AWS sign-in is tested before any secret
moves.

## Context

The pipeline, the cluster and a person rebuilding from nothing all need secrets
([PRD](../PRD/cicd.md) requirements 9, 13 and 14).

- The repository is public, and the cost has to stay near zero.
- GitHub never shows a stored secret again, so losing one kept only there means issuing a
  new one.
- The pipeline is not what delivers secrets to the cluster
  ([ADR 00004](00004-cluster.md)).

## Decision

**The source of truth** is AWS Systems Manager Parameter Store, encrypted, standard tier.
It is free, grants access per path and works when the homelab is down. AWS Secrets Manager
is used only where rotation is needed. GitHub holds only what a job needs before it can
reach AWS, and non-secret variables.

| Reader | How it gets secrets |
| --- | --- |
| Pipeline, to AWS | No secret: short-lived sign-in through GitHub OIDC |
| Pipeline, to everything else, such as Proxmox and Supabase | Signs in to AWS, then reads at run time only what the job needs |
| Lambda functions | Read from AWS at run time with their own role |
| Applications in the cluster | External Secrets Operator, installed by Argo CD, copies into Kubernetes Secrets. Applications do not change |
| The owner, day to day and in a rebuild | Bitwarden, outside AWS, GitHub and the homelab |

External Secrets Operator is chosen because it works with many stores, needs no change to
applications and is actively released.

### Rules

- **One home.** Each secret has one. Any other copy is made from it automatically. The
  recovery set is the one deliberate exception.
- **Names only in Git,** never values.
- **The owner sets values** with a script that reads from a prompt. Values do not pass
  through agents, pull requests, logs, plans or OpenTofu state.
- **OpenTofu creates access policies,** not values.
- **Least access.** The cluster can read only `/cluster/*`, and each Lambda function only
  its own values.

### Names in Parameter Store

Everything the cluster uses is under `/cluster/<namespace>/<name>`, for example
`/cluster/ai-chat/db-password`. The operator has one AWS role that covers `/cluster/*`
and nothing else. Pipeline and Lambda secrets stay outside that prefix.

### Secrets created inside the cluster

For secrets made in the cluster, such as database passwords from the PostgreSQL operator,
the cluster is the home and AWS is the copy. External Secrets Operator copies them to
`/cluster/...` with a `PushSecret`, so they can be looked up and survive losing the
cluster. The type is set to `SecureString`, because the default is plain text.
`deletionPolicy` stays `None`, so removing the object does not delete the copy. A secret
never goes in both directions.

### How the cluster signs in to AWS

AWS trusts the cluster as an OIDC identity provider. The operator exchanges its own
Kubernetes service account token for short-lived AWS access. AWS accepts a token only if
the signature matches, the token was made for AWS, and it belongs to the operator's
service account.

The API server signs tokens with a private key held in the Talos secrets. Anyone with that
key could sign such a token, so **the Talos secrets need the same care as the AWS login**.

The sign-in needs:

- **A public web address** with the discovery document and the cluster's public signing
  keys. Neither is secret.
- **Two issuers on the API server.** The public address comes first and is used for new
  tokens. The old address stays second, so existing tokens keep working: the list replaces
  the default, and leaving the old one out breaks running pods. Accepted audiences do not
  change.
- **An identity provider and a role in AWS** that trusts only the operator's service
  account. Both are in OpenTofu and applied by CI, after the owner approves them.

Changing the issuers restarts the API server, so it follows the control-plane rules in
[ADR 00002](00002-on-prem-control-plane.md): owner approval, from the Mac, after a fresh
etcd backup.

**Before any secret moves:**

1. The sign-in works with one harmless value under `/cluster/`.
2. Existing pods keep working after the issuer changes.
3. Another service account is refused.
4. The Talos secrets are in Bitwarden and open without the homelab.

If the sign-in cannot be made to work, IAM Roles Anywhere is the fallback.

### Recovery set and human logins

**Bitwarden**, the ordinary password manager, holds usernames and passwords for websites
and dashboards, and the recovery set: access to AWS, GitHub and Tailscale, the Talos
secrets, and the key that decrypts the backups. It opens without any homelab device. The
Talos secrets also hold the key that decrypts Secrets in an etcd backup.

In a rebuild with the same Talos secrets, nothing else is typed in: the operator signs in
to AWS and fetches the rest. With new Talos secrets, the public keys are published again
first.

### Accepted risks

| Risk | Why it is accepted |
| --- | --- |
| The pipeline's plan role can read every parameter. It has AWS's `ReadOnlyAccess`, and any workflow on any branch can use it | The owner's decision: the pipeline has to read them |
| A deleted parameter cannot be restored. Older versions are lost with it | It is reissued |
| Nobody is warned before a token expires | It is fixed when it breaks |
| OpenTofu state can hold secrets | It is in a private, encrypted S3 bucket |

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| AWS Secrets Manager for everything | Built-in rotation, larger values | $0.40 per secret a month, about $24 for 60 |
| GitHub Actions secrets as the store | Free, and easy in workflows | Cannot be read back or used by the cluster |
| HashiCorp Vault or OpenBao | Very capable: temporary logins, detailed audit | We would run, unseal and back it up. Vault has the Business Source License; OpenBao in the homelab makes a loop |
| Doppler or Infisical | Good interface. Infisical can be self-hosted | No need for another company to hold secrets, or another service to run |
| Bitwarden Secrets Manager | Made for machines, with a Kubernetes operator | Free tier is too tight |
| 1Password | One tool for people and machines | No free business tier |
| LastPass | Works for a person | Vault backups were stolen, with thefts linked to it; no operator support found |
| SOPS with age, Sealed Secrets or Helm Secrets, also for bootstrap secrets | Free, simple and versioned with the code. SOPS works offline | Encrypted values are public for ever, and one leaked key exposes all history. A Sealed Secrets key must also be backed up |
| Secrets Store CSI driver | Can avoid a copy in Kubernetes | Every application mounts a volume; a store outage can block new pods |
| Vault, 1Password or Bitwarden operator | Simple with their own store | Tied to one store or vendor |
| Argo CD Vault Plugin | Fills in values at deploy time | No recent releases, and Argo CD would handle the values |
| Applications read AWS themselves | No copy in the cluster | Code changes and an AWS login each, so only Lambda functions do this |
| The pipeline copies secrets into the cluster | | Several copies, and jobs need cluster access |
| IAM Roles Anywhere | No change to the API server | A certificate authority, renewals, a private key in the cluster and a sidecar, as the operator has no built-in support. It stays the fallback |

## Consequences

- The sign-in is built into the operator and needs no key or certificate of its own to
  store or renew. It survives a rebuild with the same Talos secrets.
- It costs a change to the live API server and two public files to host.
- If AWS is unreachable, existing Kubernetes Secrets keep working; only updates stop.
- AWS becomes the most valuable account. Its sign-in and recovery matter most.
- Kubernetes Secrets are encrypted in etcd. Anyone with enough access to the cluster can
  still read them.
- Applications often do not notice a changed secret until they restart. Reloader is added
  only if restarting by hand becomes a nuisance.
- A value over 4 KB is split, or stored encrypted in S3. The standard tier has no built-in
  rotation.
- Secrets move one application at a time. A copy in GitHub is deleted only after the new
  path works.
