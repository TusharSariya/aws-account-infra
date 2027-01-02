# Main-cluster IaC ownership

Which part of this repository owns what. Checked against the code on 2026-12-24.

| Layer | Owner | Applied by |
| --- | --- | --- |
| Laptop VM, firmware, routed Wi-Fi, systemd | `platform/main-control-plane/` | By hand |
| Worker 01 VM (`primary`) | `live/proxmox/homelab` | CI |
| Worker 02 VM (`secondary`) | `live/proxmox/homelab-secondary`, private local state | By hand |
| Talos machine configuration, Cilium, local storage | `live/talos/homelab`, with patches in `config/environments/proxmox/homelab/talos` | CI |
| Always-on services, Kueue, ARC, Argo Workflows, Tailscale operator | `live/kubernetes/homelab-management` | Its own protected workflow, after merge |
| PostgreSQL and capacity collectors | `live/kubernetes/homelab` | CI |
| Nexus | `live/kubernetes/homelab-ci` | Its own protected workflow |
| AI Chat and Gemini Studio | Argo CD, from `charts/` at a reviewed revision | The release workflow |
| Monitoring and Argo CD | `kubernetes/platform/main` | Its installer, by hand |
| Which workers are on | The power coordinator's journal | Automatic. See [server power](automatic-server-power.md) |

[`deploy-units.json`](../../deploy-units.json) is the full list of OpenTofu roots and
shows which ones CI applies.

## Rules

- **Never recreate state.** Every root already has state. Don't start with an empty state,
  import existing resources again, or accept a plan that replaces a VM or its disks.
- **Worker 02's state is a private local file,** `live/proxmox/homelab-secondary/terraform.tfstate`
  in the primary checkout. Git ignores it, so `git clean -x` would delete it.
- **OpenTofu ignores whether a worker VM is running.** Both Proxmox roots ignore `started`,
  so an apply doesn't undo sleep or wake.
- **Placement is applied at render time.** Helm releases go through the shared placement
  renderer, `kubernetes/platform/main/placement/helm-post-renderer.py`, so upgrades
  don't move services to another machine.
- **A successful render or merge changes nothing live.** Check the apply and the workloads.
- **VM 100 on worker 01's server is the old control plane.** Keep it stopped, with autostart
  off. Never boot or re-import it: its disk holds an outdated copy of the cluster.

The September 2026 reconciliation record is in
[Git history](https://github.com/TusharSariya/aws-account-infra/blob/d890853/docs/runbooks/main-cluster-iac.md)
and PR 117.
