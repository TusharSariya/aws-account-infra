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
- States use files that other states or tools also use, such as app code, charts and scripts.
- A saved plan is out of date once an output it used has changed.

## Decision

### Folders and shared files

**Each state has one folder under `live/` and declares every file it reads outside it.**
Terragrunt selects the state when its folder or a declared file changes.

Why: selection is exact, and shared files stay where other tools expect them.

- The folder holds the configuration, settings, dependencies and any code only it uses.
- Paths to shared files start from the repository root, because Terragrunt may run a state
  from a copy of its folder.
- Shared values live in small files by topic, so a change selects only the states that use
  that topic.
- Shared modules are versioned ([ADR 00010](00010-module-packages.md)).
- State keys are written out, never derived from the folder.

**CI proves the list.** It plans each selected state in a copy of the repository that holds
only its folder and declared files. A forgotten file is then missing, and the plan fails.

### Workflows

**Each group of states has one workflow, started by GitHub's path filter.** The filter is
broad: it covers the group's folders and every file its states declare, and a check fails if
it misses one. Terragrunt then selects the exact states and runs them in dependency order.
Only states whose plan has changes are applied.

Why: path filters start nothing for untouched groups, and Terragrunt gives the order that
GitHub cannot.

**One group per pull request.** A change that spans groups is a stack, merged in the layer
order of [ADR 00007](00007-pipeline-flow.md).

**One required check.** A single status covers every group. It passes when no group was
touched, or when the touched group succeeded. It blocks the merge in every other case,
including when a workflow never starts.

### Dependencies between states

**A state that changes often may depend on one that rarely changes, never on another that
changes often.** Two such states that need each other's values become one state, or use
fixed names.

Why: every changed output means planning again, so the states others depend on must be stable.

- A changed state also selects the states in its group that depend on it.
- If an apply changes an output, the states that read it are planned again and reviewed
  again before they are applied.

### Runners

The group sets the runner.

| Group | Runner | Can be moved with the `hosted-runners` label |
| --- | --- | --- |
| AWS, Supabase, GitHub settings | Ours | Yes, to GitHub's |
| Proxmox, Talos, cluster base, CI runner image | GitHub's | No |

A state that needs a different runner gets its own workflow. The owner applies changes to the
pipeline's AWS roles, their trust policy and the state bucket by hand
([ADR 00001](00001-cloud.md)).

## Alternatives

The chosen option is in bold.

### Finding the changed states

| Option | Pros | Cons |
| --- | --- | --- |
| **Declare outside files** | Exact. Files stay where they are. Built into Terragrunt | A list to maintain, so it needs a check |
| Keep everything inside the folder | No list. The folder says it all | Shared files must be moved, copied or packaged |
| Compare each state's final inputs | Ignores a shared value that the state does not use | Our own script. Does not see changes in code |
| Plan every state | Cannot miss one | Slow, and every pull request touches everything |

### Starting the work

| Option | Pros | Cons |
| --- | --- | --- |
| **A workflow per group** | Untouched groups start nothing. Order is kept inside a group | A filter per group, and no order between groups |
| A workflow per state | Simplest filters. A runner per state | Nothing orders one state before another |
| One workflow with a detection job and a matrix | One place to look. A runner per state | Starts on every pull request, and a matrix has no order |
| Terragrunt without path filters | No filters to maintain | Starts a runner to find out there is nothing to do |

### When an output changes

| Option | Pros | Cons |
| --- | --- | --- |
| **Apply, plan the dependent states again, review again** | Every applied plan was reviewed | A second review while the apply lock is held |
| Let Terragrunt apply everything in one run | One step, always uses the new output | Nobody sees the dependent plan before it is applied |
| Apply all the saved plans | One review | The dependent plan is out of date and fails |
| Leave dependent states for the drift check | Fewer plans | They stay wrong until the check runs |

### Sharing values

| Option | Pros | Cons |
| --- | --- | --- |
| **Small files by topic** | A change selects only the states that use the topic | More files |
| One global file | One place for everything | Every change selects every state |
| Outputs of another state | Always the real value | Ties the two states together |
| Fixed names | No link between states | A rename must be made in several places |

## Consequences

- Only a small status job runs on every pull request.
- A broad filter sometimes starts a workflow that finds nothing to do.
- A change to a base state plans every state in its group that depends on it, and most will
  show no changes.
- States in other groups are not planned when a base changes. The drift check in ADR 00007
  finds those.
- A change to the shared root configuration plans every state in the groups it covers.
- Deleting a state takes two pull requests: destroy, then remove the folder.

## Open questions

- Does the missing-file check catch enough? Code that only lists a folder sees a forgotten
  one as empty, and the plan does not fail.
