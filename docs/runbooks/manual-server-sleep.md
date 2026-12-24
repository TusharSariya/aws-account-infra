# Manual server sleep and wake

**Use [automatic server power](automatic-server-power.md) for normal work.** Its `powerctl`
commands show status, pause a server, shut it down and resume it, with the safety checks
built in. This page is the fallback for when the coordinator itself is not working.

Run these commands from the Ubuntu laptop. Its direct management keys don't depend on
Kubernetes, DNS in the cluster, or either worker.

| Server | Proxmox address | IMM address | Worker VM | Talos address |
| --- | --- | --- | --- | --- |
| Worker 02 (`secondary`), main server | 10.0.0.223 | 10.0.0.67 | 103 | 10.0.0.225 |
| Worker 01 (`primary`), overflow | 10.0.0.224 | 10.0.0.98 | 102 | 10.0.0.222 |

## Rules

- Never use the IMM's forced power-off for routine work.
- Never force-delete pods, remove finalizers or delete claims to get past a check.
- Don't infer that a server is off because SSH doesn't answer. Ask the IMM.
- Keep VM 100 on worker 01's server stopped. It is the outdated control plane.
- Keep worker 01's original data volume fenced. See [operator guidance](../../AGENTS.md).

## Check power

```sh
ssh -o IdentityAgent=none -i ~/.ssh/main-imm USERID@IMM_IP 'power state'
ssh -i ~/.ssh/main-proxmox root@PVE_IP 'qm status VMID'
```

## Sleep

1. If the coordinator responds at all, run `powerctl pause HOST` so it doesn't wake the
   server or change it while you work. If it doesn't respond, find out why before you
   compete with it.
2. Confirm nothing is running there: jobs, workflows, CI runners, database backups and open
   app sessions. Wait for them to finish.
3. Cordon the worker and evict its pods normally, respecting disruption budgets. Worker 02
   also holds PostgreSQL: hibernate it with the annotation `cnpg.io/hibernation=on` and wait
   for its pods to stop. Record what you changed.
4. Shut down Talos on the worker, then confirm `qm status VMID` reports `stopped`:

   ```sh
   ~/.local/share/main-control-plane/private/talosctl \
     --talosconfig ~/.local/share/main-control-plane/private/talosconfig \
     -e TALOS_IP -n TALOS_IP shutdown
   ```

5. Check that no other VM is running on that server, then shut it down:

   ```sh
   ssh -i ~/.ssh/main-proxmox root@PVE_IP 'systemctl poweroff'
   ```

6. Confirm with the IMM that it is off.

## Wake

1. If the smart plug has cut power, restore it first. See [server mains power](server-mains-power.md).
2. Turn the server on. The firmware takes several minutes before Proxmox answers.

   ```sh
   ssh -o IdentityAgent=none -i ~/.ssh/main-imm USERID@IMM_IP 'power on'
   ```

3. If the worker VM didn't start by itself, run `qm start VMID` over Proxmox SSH.
4. Wait for the node to be Ready, and check that its storage is mounted before starting apps.
5. Undo only what you changed: the PostgreSQL hibernation, then the cordon.
6. Run `powerctl resume HOST` once the coordinator is healthy and nothing else needs the pause.

## Older helper scripts

`maintenance.py`, `platform-state.py` and `resume-submissions.py` in
`platform/main-control-plane/` were written when worker 01 ran the main services and Pi-hole
was installed. Don't use them on today's cluster without reviewing them first. The full
September procedure that used them is in
[Git history](https://github.com/TusharSariya/aws-account-infra/blob/d890853/docs/runbooks/manual-server-sleep.md).
