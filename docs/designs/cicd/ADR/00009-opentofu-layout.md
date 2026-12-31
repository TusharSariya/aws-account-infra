# ADR 00009: OpenTofu folders, workflows and runners

Status: Proposed

## Context

A pull request must plan and apply only the states it touches, in dependency order, and
each state must be able to run on our runners or GitHub's
([PRD](../PRD/cicd.md) requirements 6, 11, 15 and 16).

- GitHub's path filters work on whole workflows, not on single jobs.
- Separate workflows cannot wait for each other.
- A required workflow that a path filter skips blocks the merge.
- Terragrunt orders states, but only inside one run.

## Decision

**Why.** Path filters start nothing for groups that were not touched. Terragrunt gives the
order between states that GitHub cannot.

**Folders.** Each state has one folder under `live/`, holding its configuration, settings,
dependencies and any code only it uses. Nothing in it refers to a path outside it. Shared
code is a versioned package ([ADR 00010](00010-module-packages.md)). State keys are written
out, never derived from the folder.

**Workflows.** Each group of states has one workflow, started by GitHub's path filter on
that group's folder. Terragrunt selects the changed states inside the group and runs them
in dependency order. Only states whose plan has changes are applied.

**Runners.** The group sets the runner.

| Group | Runner | Can be moved with the `hosted-runners` label |
| --- | --- | --- |
| AWS, Supabase, GitHub settings | Ours | Yes, to GitHub's |
| Proxmox, Talos, cluster base, CI runner image | GitHub's | No |

A state that needs a different runner gets its own workflow. The owner applies changes to the
pipeline's AWS roles, their trust policy and the state bucket by hand
([ADR 00001](00001-cloud.md)).

**One group per pull request.** A change that spans groups is a stack, merged in the layer
order of [ADR 00007](00007-pipeline-flow.md).

**One required check.** A single status covers every group. It passes when no group was
touched, or when the touched group succeeded. It blocks the merge in every other case,
including when a workflow never starts.

## Alternatives

| Option | Why not |
| --- | --- |
| A workflow per state | Nothing orders one state before another |
| One workflow with a detection job and a matrix | Starts on every pull request, and a matrix has no order |
| Terragrunt without path filters | Starts a runner to find out there is nothing to do |

## Consequences

- Only a small status job runs on every pull request.
- A change to `account` does not plan the states that use its outputs. The drift check in
  ADR 00007 finds those.
- A change to the shared root configuration plans every state in the groups it covers.
- Terragrunt does not notice files that a state does not declare, so each state declares
  its whole folder.
- Deleting a state takes two pull requests: destroy, then remove the folder.
