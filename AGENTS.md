# Repository rules for agents

## Issues, epics and milestones

Everything is tracked on the [Homelab and Apps](https://github.com/users/TusharSariya/projects/2)
project. Each part answers one question:

| Part | Question | Rule |
| --- | --- | --- |
| Epic | Which piece of work is this part of? | Tickets are linked as sub-issues |
| Milestone | Which result does it help reach? | Can span epics. A ticket uses its epic's milestone |
| Labels | What kind of work, and where? | One `type:`, plus at least one `app:` or `area:` |
| Status and priority | Where is it, and what comes first? | Set on the project, never as labels |

- **Types:** `epic`, `bug`, `feature`, `chore`, `decision`, `lab`.
- **Apps:** `gemini-studio`, `ai-chat`, `backstage`, `calendars`, `court-booker`, `tech-digest`.
- **Areas:** `cluster`, `power`, `queue`, `storage-backup`, `monitoring`, `security`, `ci`,
  `hardware`, `aws`.
- **`needs-owner`:** only the owner can move it forward, such as a purchase, an approval or
  a hands-on step.
- **Status:** `Backlog`, `Ready`, `In progress`, `Blocked`, `Done`. When blocked, say by what.
- **Priority:** `Now`, `Next`, `Later`. Only the owner moves work into `Now`.

### Opening a ticket

1. Search open and closed issues first. Extend a matching ticket instead of adding another.
2. Follow the templates in `.github/ISSUE_TEMPLATE/`. "Done when" lists results someone else
   can check.
3. Link the epic if one fits. A small fix can stand alone. Start an epic only for three or
   more related tickets with one finish line.
4. Leave the milestone empty for ideas and unscheduled work. Ask the owner before adding a
   milestone or a label.
5. Lab tickets need only `type:lab` and the parent #211.
6. This repository is public. Keep secrets, personal data and private Studio source out of
   issues. Gemini Studio tickets still belong here.

```bash
gh issue create --title "..." --body-file body.md \
  --label type:feature --label area:ci --milestone "5. Faster CI"
gh api graphql -f query='mutation($e:ID!,$t:ID!){addSubIssue(input:{issueId:$e,subIssueId:$t}){subIssue{number}}}' \
  -f e="$(gh issue view EPIC --json id --jq .id)" -f t="$(gh issue view TICKET --json id --jq .id)"
scripts/issue-board.sh TICKET Ready Next
```

### Working on and closing a ticket

- Set `In progress` when you start, and `Blocked` as soon as you are stuck.
- Close as completed only when every "Done when" result is met, and link the evidence.
  If a check was skipped, say so and keep the ticket open or move it to a named ticket.
- Close as not planned when it is superseded or no longer needed, and link what replaced it.
- Close an epic only when its own results are met, not just because its tickets are closed.

## Approving deployments

Adding the `apply` label approves a deployment. Read the plan first, then decide by
the riskiest change in it.

| Change | Examples | Who approves |
| --- | --- | --- |
| Routine | App releases, chart and config changes, Lambda code | Agent |
| Infrastructure, nothing destroyed | New or changed resources | Agent, if checks pass |
| Destructive | Anything deleted or replaced, disks, databases | Owner |
| Control | IAM, secrets, repository rules, runners, workflows, the control plane, these rules | Owner |

If unsure which applies, ask the owner.

## Homelab hardware context

Use these incident records when diagnosing a failed boot, RAID alert, ECC warning
or unexplained worker reset. Check current hardware before acting. On 2026-12-22
the operator reseated the drive in worker 01 bay 1 and reinstalled the memory
module in worker 02 DIMM 9. Both components had previously shown faults.

### Worker pool policy (operator decision, 2026-12-22)

Worker 02 is the preferred service and queue host. Worker 01 is eligible for
disposable overflow. The coordinator keys remain `secondary` for 02 and
`primary` for 01. Keep the original worker 01 data volume fenced for rollback.

**Do not pause, cordon, drain, remove, or zero worker 01's quota solely because
of the known degraded RAID 5 in #419.** Keep monitoring and reporting it.
Normal idle sleep is allowed. Investigate new failures separately, including
another member dropping, new I/O errors, filesystem or node pressure, and
controller resets. Keep normal safety gates and explicit maintenance pauses.
Pool eligibility does not certify RAID recovery or authorize disk work.

### Worker 01 (overflow, Proxmox VM 102)

- IBM x3550 M4, ServeRAID M5110, eight-disk RAID 5. Enclosure 252 slot 1 is
  the bottom-left tray under bay 0 when facing this eight-bay server. Confirm
  the enclosure, slot, serial and locator before physical service. Device IDs,
  port numbers and the missing RAID row are different identifiers.
- [Incident #419](https://github.com/TusharSariya/aws-account-infra/issues/419)
  and [controller evidence](https://github.com/TusharSariya/aws-account-infra/issues/419#issuecomment-7960337127)
  show recurring SAS link faults at this bay across three drive identities.
  Check the backplane, connector, cable, PHY 6 and drive interface even if SMART
  reports OK. The December dropout preceded the recorded host crash.
- [After the reseat](https://github.com/TusharSariya/aws-account-infra/issues/419#issuecomment-7962180164)
  the controller still marked slot 1 UBad. SAS errors continued climbing
  within one boot. Seven members were online with no rebuild in progress.
- Check physical membership, virtual drive state, rebuild progress, new resets
  and SAS error counter changes. A reappearing disk, a booted host or a cleared
  alert alone cannot verify recovery. To close #419 require all eight members online, a
  completed rebuild if needed and an optimal volume. Preserve backups and
  controller evidence. Never force a stale member online, initialize the array
  or clear foreign configuration to silence an alert.

### Worker 02 (service host, Proxmox VM 103)

- IBM x3650 M4. DIMM 9 on CPU 1, channel 3 previously crossed corrected ECC
  thresholds before CPU bus faults and power cycles. See
  [incident #416](https://github.com/TusharSariya/aws-account-infra/issues/416)
  and [guest resize #418](https://github.com/TusharSariya/aws-account-infra/pull/418).
  Removal on 2026-12-21 left 112 GiB installed. After [reinstallation](https://github.com/TusharSariya/aws-account-infra/issues/416#issuecomment-7962355083), SMBIOS
  showed DIMM 9 at 16 GiB and eight populated slots totaling 128 GiB. All
  four EDAC controllers initially reported zero corrected and uncorrected
  errors. VM 103 remains at 96 GiB to preserve host headroom. Keep guest
  sizing separate from module detection.
- Verify slot 9 in host SMBIOS, configured capacity, kernel EDAC counters and
  new IMM events since boot. Keep any failing worker isolated. A single clean
  boot does not rule out an intermittent module, socket or channel fault.

For either host, compare controller clocks against UTC, preserve event sequence
numbers and keep raw logs, credentials and hardware identifiers out of Git.
Verify node identity, admission and power holds separately from host power.
