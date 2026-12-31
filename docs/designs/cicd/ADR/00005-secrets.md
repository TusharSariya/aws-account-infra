# ADR 00005: Secrets

Status: Accepted 2026-12-28. The cluster's AWS sign-in is tested before any secret
moves. Related: #153, #429.

## Context

Three kinds of consumer need secrets: the pipeline, the cluster, and a person
rebuilding from nothing. Today:

- About 60 secrets are in GitHub Actions. GitHub never shows a stored value again, so
  for any secret kept only there, losing it means issuing a new one.
- Python in the pipeline copies some of them into the cluster as Kubernetes Secrets.
- [ADR 00004](00004-cluster.md) removes most of that pipeline, so something else has
  to deliver them.

The repository is public, and the cost has to stay near zero.

## Decision

| Need | Choice |
| --- | --- |
| The source of truth | AWS Systems Manager Parameter Store, encrypted, standard tier |
| Into the cluster | External Secrets Operator, installed by Argo CD |
| Into the pipeline | Short-lived AWS access through GitHub OIDC, then read at run time |
| Human logins, and rebuilding from nothing | Bitwarden, outside AWS, GitHub and the homelab |

What stays in GitHub: only what a job needs before it can reach AWS, and
non-secret variables.

### Who reads secrets, and how

| Reader | Pattern |
| --- | --- |
| Pipeline to AWS | No secret: short-lived OIDC sign-in, as today |
| Pipeline to everything else, such as Proxmox and Supabase | Sign in to AWS, then read only what the job needs |
| Lambda functions | Read from AWS at run time with their own role, as today |
| Applications in the cluster | The operator copies from the store into Kubernetes Secrets |
| The owner, day to day and in a rebuild | Bitwarden |

This replaces today's push, where the pipeline holds the secrets and copies them into
the cluster. That leaves several copies, and the jobs need cluster access.

### Rules

- Each secret has one home. Any other copy is made from it automatically. The recovery
  set is the one deliberate exception.
- Git holds the **name** of a secret, never its value.
- Values are set by the owner with a script that reads from a prompt. They do not pass
  through agents, pull requests, logs, plans or OpenTofu state.
- OpenTofu creates access policies, not values.
- The cluster can read only `/cluster/*`, and each Lambda function only its own values.

### Names in Parameter Store

Everything the cluster uses is under `/cluster/<namespace>/<name>`, for example
`/cluster/ai-chat/db-password`. External Secrets Operator has one AWS role that covers
`/cluster/*` and nothing else. Pipeline and Lambda secrets stay outside that prefix.

### Secrets created inside the cluster

Some secrets are made in the cluster, such as database passwords from the PostgreSQL
operator. External Secrets Operator copies those to `/cluster/...` in AWS with a
`PushSecret`, so they can be looked up and survive losing the cluster. For these the
cluster is the home and AWS is the copy. A secret never goes in both directions.

The type has to be set to `SecureString`, because the default is plain text, and
`deletionPolicy` stays `None`, so removing the object does not delete the copy.

### How the cluster signs in to AWS

AWS trusts the cluster as an identity provider (OIDC), as it trusts GitHub today. The
operator uses its own Kubernetes service account token to get short-lived AWS access.

The cluster already has the key pair this needs. The API server signs service account
tokens with the private key, which is in the Talos secrets. AWS checks them with the
public key. It accepts a token only if the signature matches, the token was made for
AWS, and it belongs to the operator's service account. Anyone with the private key
could sign such a token, so the Talos secrets need the same care as the AWS login.

| Option | For | Against |
| --- | --- | --- |
| **Cluster as an identity provider** | No key or certificate to store or renew; built into the operator; survives a rebuild, since the signing key is in the Talos secrets | A change to the live API server; two small public files to host |
| IAM Roles Anywhere with a certificate | No change to the API server | A certificate authority, renewals and a private key in the cluster; the operator has no built-in support (request #1585 is open), so it needs a sidecar |

What it needs:

1. A public web address with two files: the discovery document and the cluster's
   **public** signing keys. Neither is secret. AWS cannot reach the current issuer,
   `https://10.0.0.231:6443`, because it is a private address.
2. Two issuers on the API server: the new address first, used for new tokens, then the
   old one, so existing tokens keep working. Talos 1.13, which we run, accepts a list.
   It replaces the default rather than adding to it, so leaving out the old address
   would break running pods. The accepted audiences do not change.
3. An identity provider and a role in AWS that trusts only the operator's service
   account. This is in OpenTofu and applied by the owner by hand, like the other
   sign-in roles.

The API server restarts for step 2, so it follows the control-plane rules in
[ADR 00002](00002-on-prem-control-plane.md): owner approval, from the Mac, after a
fresh etcd backup.

### Recovery set and human logins

**Bitwarden** holds what a person needs: usernames and passwords for websites and
dashboards, and the recovery set. This is the ordinary password manager, not
Bitwarden's separate product for machines.

The recovery set is access to AWS, GitHub and Tailscale, the Talos secrets, and the
key that decrypts the backups. It has to open without any homelab device. The Talos
secrets matter twice: they also hold the key that decrypts Secrets in an etcd backup.

In a rebuild with the same Talos secrets, nothing else is typed in. The operator can
sign in to AWS and fetches the rest. With new Talos secrets, the public keys have to
be published again first.

### Accepted risks

| Risk | Why it is accepted |
| --- | --- |
| The pipeline's plan role can read every parameter. It has AWS's `ReadOnlyAccess`, and any workflow on any branch can use it | The owner's decision: the pipeline has to read them |
| A deleted parameter cannot be restored. Older versions of a value are kept, but not after a delete | It is reissued |
| Nobody is warned before a token expires | It is fixed when it breaks |
| OpenTofu state can hold secrets | It is in a private, encrypted S3 bucket |

## Candidates

They do different jobs. A **store** is where the real value lives. **Delivery** is how
it reaches the cluster. One of each is needed.

### Stores

| Candidate | For | Against | Verdict |
| --- | --- | --- | --- |
| AWS Parameter Store, standard tier | Free; access per path; the Lambda functions use it; works when the homelab is down | 4 KB per value; no built-in rotation | **Use** |
| AWS Secrets Manager | Built-in rotation; larger values | $0.40 per secret a month, about $24 for 60 | Only where rotation is needed |
| GitHub Actions secrets | Free; easy in workflows | Cannot be read back; the cluster cannot use them | Only what a job needs before it reaches AWS |
| HashiCorp Vault | Very capable; temporary logins; detailed audit | We run, unseal and back it up; Business Source License | Exclude |
| OpenBao | Open-source fork of Vault, actively released | The same work as Vault; a loop if it runs in the homelab | Exclude |
| Doppler | Good interface; free for about 3 users | Another company holds everything | Exclude: no need |
| Infisical | Like Doppler; can be self-hosted | Free tier of about 5 identities; another company, or another service to run | Exclude: no need |
| Bitwarden Secrets Manager | Made for machines; has a Kubernetes operator | Free tier of about 3 machine accounts | Exclude: too tight |
| Bitwarden password manager | Made for people; works without the homelab | Not meant for machines | **Use** for human logins and the recovery set |
| 1Password | One tool for people and machines | No free business tier | Exclude |
| LastPass | Works for a person | Vault backups stolen in 2022, with thefts linked to it into 2025; no operator support found | Exclude |

### Encrypted in Git

| Candidate | For | Against | Verdict |
| --- | --- | --- | --- |
| SOPS with age | Free; works offline; versioned with the code | Encrypted values are public for ever; one leaked key exposes all history | Exclude for this repository |
| Sealed Secrets | Simple; only the cluster can decrypt | The same exposure; its key must be backed up | Exclude |
| Helm Secrets | Convenient with Helm charts | Normally uses SOPS, so the same exposure; Argo CD needs the key | Exclude |

Issue #153 suggested SOPS for the bootstrap secrets. The recovery set above replaces
that, because the repository is public.

### Delivery into the cluster

| Candidate | For | Against | Verdict |
| --- | --- | --- | --- |
| External Secrets Operator | Works with many stores; applications do not change; actively released | Needs its own AWS login; one more thing to run | **Use** |
| Secrets Store CSI driver | Can avoid a copy in Kubernetes | Every application mounts a volume; a store outage can block new pods | Exclude |
| Vault Secrets Operator | Good with Vault | Only useful with Vault | Exclude |
| 1Password or Bitwarden operator | Simple with that store | Tied to one vendor | Exclude |
| Argo CD Vault Plugin | Fills in values at deploy time | No release since June 2024; Argo CD handles the values | Exclude |
| Application reads AWS itself | No copy in the cluster | Code changes, and an AWS login for every application | Lambda functions only |
| Pipeline script, as today | Already works | Extra copies; needs cluster credentials in a job | Exclude |

**Kubernetes Secrets** are where the operator's copies end up. This cluster
encrypts them in etcd: checked on 2026-12-28, every read and write used Talos's
`secretbox` encryption. Anyone with enough access to the cluster can still read them.

## Consequences

- If AWS is unreachable, existing Kubernetes Secrets keep working; only updates stop.
- AWS becomes the most valuable account. Its sign-in and recovery matter most.
- Applications often do not notice a changed secret until they restart. Reloader can do
  that automatically. Add it only if restarting by hand becomes a nuisance.
- Bundled secrets over 4 KB must be split, or stored encrypted in S3.
- Secrets move one application at a time. Old copies in GitHub are deleted after the
  new path works.
- Many `GEMINI_*` secrets look like leftovers of one-off migrations. Review and remove.

## Before any secret moves

1. Test the sign-in with one harmless value under `/cluster/`.
2. Confirm that existing pods keep working after the issuer changes.
3. Confirm that another service account is refused.
4. Confirm that the Talos secrets are in Bitwarden and open without the homelab.

If the sign-in cannot be made to work, IAM Roles Anywhere is the fallback.

## Not verified

- The operator signing in from this cluster. Its documentation describes this for EKS
  only, although the code uses the standard web identity call.
- The exact list of actions in `ReadOnlyAccess`. The part covering Parameter Store was
  read from a summary, and simulating the role was not permitted.
- Which existing values are over 4 KB.
- Free tier limits of Doppler, Infisical, Bitwarden and 1Password. They come from
  comparison articles that partly disagree.
- Which secrets exist only in GitHub. Only names were read, never values.

## Sources

- [Parameter Store tiers](https://docs.aws.amazon.com/prescriptive-guidance/latest/aws-startup-security-baseline/wkld-03.html)
- [Secrets Manager pricing](https://aws.amazon.com/secrets-manager/pricing/)
- [Hosted store comparison](https://www.techplained.com/best-secrets-managers-startups)
- [Vault licensing](https://startwithidentity.com/vendors/machine-identity/hashicorp-vault/)
- [helm-secrets with Argo CD](https://docsearch.algolia.com/mcp/docs/repo/jkroepke/helm-secrets)
- [LastPass thefts](https://securityaffairs.com/186191/digital-id/stolen-lastpass-backups-enable-crypto-theft-through-2025.html)
- [Argo CD Vault Plugin releases](https://github.com/argoproj-labs/argocd-vault-plugin/releases)
- [External Secrets, AWS sign-in](https://external-secrets.io/latest/provider/aws-access/)
- [External Secrets, PushSecret](https://external-secrets.io/latest/api/pushsecret/)
- [Roles Anywhere request](https://github.com/external-secrets/external-secrets/issues/1585)
- [Parameter Store decryption](https://docs.aws.amazon.com/systems-manager/latest/userguide/ps-restrict-decryption.html)
- [IAM Roles Anywhere](https://docs.aws.amazon.com/rolesanywhere/latest/APIReference/Welcome.html)
- [External Secrets, Parameter Store](https://external-secrets.io/latest/provider/aws-parameter-store/)
- [Argo CD secret management](https://argo-cd.readthedocs.io/en/stable/operator-manual/secret-management/)
