# Old ECR pull login (homelab CA)

**Unused, but still switched on in AWS.** Checked on 2026-12-24.

The retired Ubuntu cluster used a private certificate authority, `CN=homelab-ecr-pull-ca`,
to get short-lived AWS credentials for pulling images from ECR. No current workload uses
it. AWS last saw a certificate from it on 2026-07-24. Current apps each have their own
certificate and trust anchor, defined in
[`homelab-recovery`](../../live/aws/staging/workloads/homelab-recovery/IDENTITY.md) and
[`llm-chat`](../../live/aws/staging/workloads/llm-chat/README.md).

| Part | Where |
| --- | --- |
| Trust anchor, profile and role, all named `homelab-ecr-pull` | [`ecr_pull_iam.tf`](../../modules/aws/account_identity/ecr_pull_iam.tf) |
| Public CA certificate, valid until 2036-07-09 | `homelab_ca_certificate_pem` in [`account.tfvars`](../../config/environments/aws/staging/account.tfvars) |
| CA private key | On the operator's Mac: `~/.config/aws-account-infra/homelab-ca.key`. Never commit it |

Anyone with the private key can mint a certificate and read the ECR repositories the role
allows. The role grants read access only.

## Things to know

- **An empty certificate variable deletes the login.** Setting
  `homelab_ca_certificate_pem` to an empty string, or applying the account root without its
  var file, plans the trust anchor, profile and role for deletion.
- **To retire it,** confirm nothing has used it recently (`aws rolesanywhere list-subjects`),
  then empty that variable through a reviewed plan. Delete the private key afterwards.
- **Certificates for IAM Roles Anywhere need three extensions:** `CA:FALSE`,
  `digitalSignature` and `clientAuth`. Without them AWS reports `Untrusted certificate.
  Insufficient certificate`, which looks like a CA problem but isn't.

The full original design is in
[Git history](https://github.com/TusharSariya/aws-account-infra/blob/d890853/docs/plans/homelab-ca.md).
