# Homelab worker services

This root owns two things: the local PostgreSQL service (CloudNativePG operator and the
`apps-db` database) and the capacity collectors. See
[Application PostgreSQL](../../../docs/apps-postgres.md) and
[shared storage](../../../docs/homelab-capacity.md).

It used to own more. The `removed` blocks hand those releases to other owners without
deleting them, so keep them. AI Chat and Gemini Studio now belong to Argo CD, and the
always-on services to `live/kubernetes/homelab-management`.
[IaC ownership](../../../docs/runbooks/main-cluster-iac.md) has the full list.

State is at `s3://tofu-state-992382747916-us-east-1/kubernetes/homelab/terraform.tfstate`,
separate from Talos.

## Changes

Open a PR, review its plan, then add the `apply` label. CI applies the exact saved plan. No
local apply is needed. CI rejects deletes and replacements. Never run `tofu destroy` here.

## Tailscale operator credential

The operator itself lives in `live/kubernetes/homelab-management`. Its dedicated OAuth
client is stored as `TS_OPERATOR_CLIENT_ID` and `TS_OPERATOR_CLIENT_SECRET` in this
repository's `prod` environment. Never paste either into chat or Git.

- The client needs write access for General/Services, Devices/Core and Keys/Auth Keys,
  scoped to `tag:k8s-operator`. Don't reuse the GitHub runner credential.
- The tailnet policy needs these tag owners alongside its existing entries:

  ```json
  {
    "tag:k8s-operator": ["autogroup:admin"],
    "tag:k8s": ["tag:k8s-operator"]
  }
  ```

- Preserve the proxy Secrets in the `tailscale` namespace. Recreating them gives each app a
  new identity and can change its address.

## Pi-hole

Pi-hole no longer runs. Its two data volumes (`pihole` and `pihole-laptop` in
`homelab-services`) are still kept. The old deployment and DNS instructions are in
[Git history](https://github.com/TusharSariya/aws-account-infra/blob/d890853/live/kubernetes/homelab/README.md).
