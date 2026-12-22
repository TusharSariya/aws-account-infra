# Homelab power adapter

Bounded status and idempotent wake for registered IMM2 hosts. **No off/reset/raw-command API.** The default transport is pyghmi1.6.19 over IPMI, live-tested from the always-on Ubuntu laptop against both IMM2 controllers. OpenSSH operator access remains available; the optional Paramiko4.0.0 transport also passed live status/idempotent-wake checks. Paramiko5 removed the legacy RSA signature algorithm these controllers require; it is not a drop-in upgrade for this hardware.

```bash
uv sync
uv run homelab-power status secondary --config /private/path/hosts.json
uv run homelab-power ensure-on secondary --config /private/path/hosts.json
```

The local configuration contains an allowlisted `hosts` map, a private `lock_dir`, and (for SSH) `known_hosts`. Each IPMI host supplies `address`, `username`, `transport: ipmi` and `password_file`. That file contains a JSON `password`, must be inaccessible to group/others, and is provisioned outside Git. Each SSH host instead supplies `key_file` and an explicit `legacy_rsa_signature` switch. Unknown SSH host keys are rejected.

On the laptop, configuration and credentials are under `~/.config/homelab-capacity/`; code/runtime under `~/.local/share/homelab-capacity/`. Dedicated IMM account `capacity` is slot2 on each controller with `custom:pr` (power/restart access). It has a laptop-generated SSH key and a separately stored generated IPMI password. Mac operator keys are not copied. The BMC role necessarily grants more power actions than this adapter exposes; it is the narrow supported IMM role, not a hardware-enforced on-only permission.

Every ensure-on obtains a local per-host lock, observes state, sends only `on` if off, then observes again. Unknown/unreachable/error is never off. Subprocess deadlines bound the complete transport operation and isolate pyghmi sessions; a timed-out write is not blindly retried. A subsequent reconcile observes actual state before considering another write. This lock coordinates processes on this laptop, not independent controllers on other machines; use one authoritative coordinator.

IPMI replies are validated as structured power states. SSH responses are parsed strictly because IMM2 may return an error body with exit status zero. Logs do not expose credential contents. Wake acknowledgement is not Proxmox, Kubernetes or application readiness.

Validation: `python -m pytest` from this directory. Tests cover observed replies, ambiguous/error states, idempotence, per-host locking, uncertain writes, and IPMI result validation. Live proof observed both running hosts and returned `changed:false` for ensure-on. No live off/reset or library-driven off-to-on transition was performed; the previous authorized off-to-on proof used OpenSSH.

Sources: [pyghmi](https://opendev.org/x/pyghmi), [Paramiko changes](https://www.paramiko.org/changelog.html), [IMM2 IPMI](https://pubs.lenovo.com/imm2/dw1lm_t_managingtheimmwithipmi).

## Portable Chat rollout

The default Chat deployments remain primary-local. The coordinator recognizes
portable mode only when both retained, single-replica Recreate deployments
require the stateless-compute and llm-chat-owner labels in the homelab.tfdraw.dev
domain, both set to "true", and neither mounts a claim. The rollback PVC
remains separately managed. Do not add these selectors before data migration
and recovery rehearsal. Freeze both workers and finish any pending journal
before switching between modes.

The coordinator is the sole writer of the owner label. It checks registered
UIDs and system UUIDs before choosing a Ready worker or scheduling a cold
wake on worker 02. It records the target and deployment UIDs in
chat-placement.json before changing labels. A handoff removes the previous
assignment first and waits for another inventory before adding one. Never
force-delete pods or remove the label based only on NotReady. Unknown power,
old bound pods or ambiguous deployment identity block transfer. Confirm
shutdown through the existing power adapter and resolve stale pods through
the reviewed maintenance process. An unresolved operation may delay recovery.

Wake starts LiteLLM before Open WebUI. The selected host alone accounts for
the existing gateway's idle clock and drain handshake. Reconciliation skips
a stale Chat restore entry if a different host owns the pair. Gemini Studio
keeps its own activity policy and primary assignment. For acceptance, test
both worker choices, a short request, a streaming conversation, both workers
asleep and a fenced failover before accepting production traffic.

### Service ownership (#468)

The power keys `primary` and `secondary` permanently address VM 102 and VM 103
respectively. Keep the private config, outlet identities, node UIDs, host keys,
journal paths and Kueue flavor labels with that hardware. The coordinator process
and its powerctl inherit `HOMELAB_SERVICE_HOST`. It defaults to `primary`.

Deploy the new image with `HOMELAB_SERVICE_HOST=secondary` only under a power
freeze on both hosts, after verifying all prior operations completed, the XFS
mount and retained PV bindings on 02, fenced writers on 01 and the new service
placements. This moves registry demand, backup wakeups, Gemini activity, storage
checks and platform drain order together. Verify the coordinator reports 02
as the only registry dependency before releasing maintenance. The portable
Chat pair retains its own owner election. Return the flag to primary only after
the reverse data migration under the same fence.
