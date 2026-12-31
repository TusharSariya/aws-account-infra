# ADR 00009: OpenTofu folders, workflows and runners

Status: Proposed 2026-12-31. The owner has set the goals: Terragrunt handles
dependencies, only touched folders are planned and applied, and each state can use
either kind of runner. Related: #607, #137.

## Context

[ADR 00001](00001-cloud.md) chose OpenTofu with Terragrunt, and
[ADR 00007](00007-pipeline-flow.md) decided how a change is planned, approved and
applied. Neither says how the folders look, what starts a workflow or how a runner is
chosen.

Problems today:

- `tofu-plan` and `tofu-apply` start on every pull request. A `detect` job then runs a
  script to find out whether there is anything to do.
- What affects a state is listed by hand in `deploy-units.json`, because its code,
  settings and packaging script are in different folders.
- States that did not change are still planned and applied. #627 applied six states and
  only three had changes.
- One setting, `CI_EXECUTOR`, picks the runner for nearly every job. One Proxmox or Talos
  state in a pull request moves the whole apply to its runner.

## Decision

### One folder per state

Everything that belongs to one state is in its folder.

```text
live/
  root.hcl                    state bucket and provider settings, written once
  aws/staging/
    account/
    squash-calendar/
      terragrunt.hcl          settings, dependencies, files to watch
      main.tf                 which module version to use
      app/                    code used only by this state, with its tests
  supabase/  github/  proxmox/  talos/  kubernetes/
modules/
  swimming-calendar/          shared, published as versions (ADR 00010)
```

- `live/` keeps its name. Moving a state never changes its state key, and the move must
  show an empty plan.
- A module with one user moves into that state's folder. A shared module or shared app is
  published and pinned, as [ADR 00010](00010-module-packages.md) describes.
- Nothing in a state's folder points outside it with a relative path. Terragrunt runs from
  a copy of the folder, so those paths break.

### GitHub decides what starts

There is one workflow per group of states. GitHub's own `paths` filter starts it, so
nothing runs for a group that was not touched.

| Group | Starts for | Runner |
| --- | --- | --- |
| AWS | `live/aws/**` | Ours |
| Supabase | `live/supabase/**` | Ours |
| GitHub settings | `live/github/**` | Ours |
| Proxmox | `live/proxmox/**` | GitHub |
| Talos | `live/talos/**` | GitHub |
| Cluster base: Cilium, Argo CD, runners | `live/kubernetes/**` | GitHub |

Each is a short file that names its folders and its runner, then calls one shared workflow
for the plan and apply steps.

### Terragrunt decides which states, and in what order

Inside a group, Terragrunt compares the pull request with `main` and selects the states
whose folders changed. It runs dependencies first and the rest at the same time, up to a
set limit.

| Change | What is planned |
| --- | --- |
| A state's settings or code | That state |
| A shared module | Nothing, until a state moves to the new version |
| `account` | Only `account`. The daily drift check finds states affected by its outputs |
| `live/root.hcl` | Every state, because it is part of all of them |
| The shared workflow, or the Terragrunt version | One small state, as a test |
| Docs or application code elsewhere | Nothing |

A state is applied only if its plan has changes. Steps after an apply, such as refreshing a
calendar, run only for the states that were applied, and a failure is shown as a failure.

### Choosing a runner

1. The group's workflow sets the default, from the table above.
2. The `hosted-runners` label moves a pull request in the first three groups to GitHub's
   runners. There is no automatic fallback (ADR 00001).
3. A state that always needs a different runner gets its own workflow file, and its group
   leaves that folder out.

The last three groups, and the CI runner image, cannot be moved to our runners, because
they change what those runners stand on. The operator Mac stays as their fallback.

### One group per pull request

Separate workflows cannot wait for each other, so a pull request may change only one group.
A change that spans groups becomes a stack, merged in the layer order of ADR 00007. This
replaces that ADR's "prefer one layer per pull request" for OpenTofu.

### One required check

GitHub blocks a merge forever when a required workflow is skipped by a path filter. So the
group workflows are not required themselves. One required status, `opentofu`, replaces
`plan-gate` and `apply-gate`:

- **No group was touched:** a small job on GitHub's runners marks it as passed.
- **One group was touched:** that group's workflow marks it as passed after a successful
  apply, or a plan with no changes.
- **More than one group was touched:** it fails and says to split the pull request.
- **A group's workflow never started or broke:** the status never arrives, so the merge
  stays blocked.

This job runs on every pull request. It only compares folder names, and takes seconds.

## Tested on 2026-12-31

Terragrunt 1.2.4 with OpenTofu 1.11.5, in a throwaway repository, using
`--filter-affected`:

| Change | Selected |
| --- | --- |
| `terragrunt.hcl` or a `.tf` file | That state |
| App code in a subfolder | **Nothing**, until the state declares it with `mark_glob_as_read`. Then edits, new files and deleted files all select it |
| `root.hcl` | Every state that includes it |
| A local module outside the folder | **Nothing** |
| A deleted state | The deleted state |

A dependency was applied before the state that used its output.

The two "nothing" results are silent, so a test must prove that changing any file in a
state's folder selects it.

## Candidates

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **A workflow per group** | GitHub's filter, and Terragrunt keeps the order inside a group | One required check has to cover all groups | **Use** |
| A workflow per state | GitHub's filter does everything, and each state has its own runner | About 19 files, and nothing orders `account` before the states that need it | Exclude, except for a state with special needs |
| Keep `detect` and a matrix | Works today | Starts on every pull request, and a matrix has no order | Exclude |
| Terragrunt without path filters | Fewer files | A runner starts for every pull request just to find nothing to do | Exclude |

## Consequences

- `deploy-units.json` and most of the detection script go away for these states.
- Checks such as Checkov and TFLint get their own path filters. Which tools run is still
  decided by [ADR 00006](00006-checks-and-builds.md).
- Deleting a state takes two pull requests, as in #626 and #625: one destroys the
  resources and one removes the folder. Terragrunt does not destroy a removed state
  unless told to.
- Tests, scripts and Dependabot settings that contain today's paths have to move too.

## To confirm in the pilot

- Our real states behave like the test repository, with an empty plan after the move.
- Several states at once fit in a runner's memory and disk.
- The saved plans of ADR 00007 work with Terragrunt.
- The path filter still covers a change that touches more than 3,000 files. GitHub only
  looks at the first 3,000, so the required check must not rely on the same list.

## Sources

- [Terragrunt Git filters](https://docs.terragrunt.com/features/filter/git/)
- [Required checks and skipped workflows](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks)
- [Path filters](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)
