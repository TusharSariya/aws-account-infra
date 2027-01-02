# ADR 00009: OpenTofu folders, workflows and runners

Status: Accepted

## Context

A pull request must plan and apply only the states it touches, in dependency order, and
each state must be able to run on our runners or GitHub's
([PRD](../PRD/cicd.md) requirements 6, 11, 15 and 16).

- GitHub's path filters work on whole workflows, not on single jobs.
- Separate workflows cannot wait for each other.
- A required check must report on every pull request. A workflow that a path filter skips
  reports nothing, and blocks the merge.
- GitHub counts a skipped job as a success.
- GitHub cannot add jobs to a graph while it runs, but a job can output the list of jobs for
  a later matrix, with a runner for each.
- Terragrunt knows the order of states, but runs them all on one runner.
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
Some code hides a missing file, such as a search that finds nothing. CI refuses those patterns,
or compares the plan with one from the full checkout. They are listed in
[the Terragrunt notes](../ARCH/terragrunt.md#declared-files).

### Workflow

**One workflow delivers every state, and it starts on every pull request.** Terragrunt alone
decides what changed. If nothing did, no plan or apply job starts.

Why: the required check has to report on every pull request. A path filter would only add a
second workflow to report when the first is skipped, and a second list of files to keep right.

**A planner job builds the list of jobs.** Terragrunt gives it the changed states and their
dependencies. It also adds the states that the pull request has already applied, which are
listed in the apply lock. It runs on GitHub's runners, so it works when the cluster is down.
The final check runs there too, because every pull request waits for it and it is tiny.

**A unit never builds a file while planning.** Apply runs on a new runner, which does not have
files made on the runner that planned.

**Building a package and deploying it are two processes.** A build workflow uploads each Lambda
zip to S3 and never runs OpenTofu. A unit's settings name the zip to run, so a deployment is a
pull request that changes that name ([how](../../../../apps/lambda/README.md)).

Why: plan and apply only read a name, on any runner or laptop. Rolling back is the old name, and
a code change does not plan or lock any state.

- **Plans** all start at once. A state that needs an output that does not exist yet is
  planned after its dependency is applied.
- **Applies** run in stages. A state's stage comes after the stages of all the selected states
  it depends on, and every state in a stage is applied at the same time. Only states whose
  plan has changes are applied.

Why: independent states run side by side on both kinds of runner, order is kept, and a change
that touches nothing here starts nothing.

- The workflow has five stages, and unused ones are skipped. The planner stops with an error
  if a change needs more.
- If a state fails, the rest of its stage finishes and later stages do not start.
- Only real dependencies give order. A whole layer never waits for another
  ([ADR 00007](00007-pipeline-flow.md)).
- New module versions are released last, once every state has succeeded
  ([ADR 00010](00010-module-packages.md)).
- All applies share one lock.

**Hosts are kept awake by their own jobs.** When a change needs the homelab hosts awake, one
job wakes and holds them before the stages, and another releases them at the end, even after a
failure. The record of the hold is kept in private S3, because each job has a new runner. Both
run on GitHub's runners.

**Some changes stop for the owner.** These are states that only the owner applies, and any plan
that changes what CI needs to sign in and keep state ([ADR 00001](00001-cloud.md)). The run
stops before that state, and the owner applies it by hand. The next run finds no changes there
and continues.

**One required check.** It passes when no state or module was touched, or when every selected
state has nothing left to apply and every changed module was released. Every other case blocks
the merge, including when the workflow never starts. The check is the workflow's last job. It
always runs, so that it is never skipped and counted as a success.

### Dependencies between states

**A state that changes often may depend on one that rarely changes, never on another that
changes often.** Two such states that need each other's values become one state, or use
fixed names.

Why: every changed output means planning again, so the states others depend on must be stable.

- A changed state also selects the states that depend on it.
- If an apply changes an output, the states that read it are planned again. If the new plan
  differs from the reviewed one, the run ends and the `apply` label is removed. Adding the
  label again approves the new plans and starts a run that applies what is left.

### Runners

**Every plan and every apply gets its own new runner, for one state.** A runner is never
shared or used again.

Why: nothing is left behind for the next state, one state cannot use up another's memory, a
job can be given only the credentials its state needs, and each log covers one state.

- **Size.** The runner is sized for one state, from measured use. A state that needs more
  names a larger size.
- **Start-up.** Tools are in the runner image and providers come from a cache, because every
  job pays for its own setup.
- **Kind.** Each state names whose runner it uses.

| States | Runner | Can be moved with the `hosted-runners` label |
| --- | --- | --- |
| AWS, Supabase, GitHub settings | Ours | Yes, to GitHub's |
| Proxmox, Talos, cluster base | GitHub's | No |

The CI runner image is always built on GitHub's.

## How it works

### From pull request to plans

```mermaid
flowchart TD
    PR["Pull request"] --> TG

    subgraph planner["Planner job on a GitHub runner"]
        TG["Terragrunt selects the changed states<br/>and those that depend on them"]
        TG --> F{"Any selected?"}
        F -- yes --> L["Script lists the jobs:<br/>state, stage, runner kind and size"]
    end

    F -- no --> OK["Required check passes"]

    L --> P1["Plan state A<br/>new runner of ours"]
    L --> P2["Plan state B<br/>new runner of ours"]
    L --> P3["Plan state C<br/>new GitHub runner"]

    P1 --> O["Plan files saved to private S3<br/>Plans shown on the pull request"]
    P2 --> O
    P3 --> O
    O --> R["Ready for review"]
```

### From approval to merge

```mermaid
flowchart TD
    R["Plans reviewed, apply label added"] --> K["Take the apply lock"]
    K --> A["Apply the next stage from the saved plans<br/>a new runner for each state, all at once"]
    A --> Q{"Did every<br/>state succeed?"}
    Q -- no --> X["Stop, and keep the lock<br/>Fix with a new commit, or undo"]
    Q -- yes --> N{"Any stages<br/>left?"}
    N -- no --> E["Release new module versions"]
    E --> G["Required check passes"]
    G --> M["Merge, which frees the lock"]
    N -- yes --> D{"Did new outputs<br/>change a later plan?"}
    D -- no --> A
    D -- yes --> V["Plan those states again,<br/>remove the label and end the run"]
    V --> R
```

### Example of stages

A pull request changes a base state and Proxmox. Two services depend on the base state, and
Talos depends on Proxmox, so those are selected too. All five are planned at once, then
applied in two stages:

```mermaid
flowchart LR
    subgraph s1["Stage 1, at the same time"]
        A["Base state<br/>our runner 1"]
        X["Proxmox<br/>GitHub runner 1"]
    end
    subgraph s2["Stage 2, at the same time"]
        B["Service 1<br/>our runner 2"]
        D["Service 2<br/>our runner 3"]
        T["Talos<br/>GitHub runner 2"]
    end
    A --> B
    A --> D
    X --> T
```

Arrows are dependencies. Stage 2 starts when all of stage 1 has finished. Every box is a new
runner that applies one state and is then thrown away.

## Alternatives

The chosen option is in bold.

### Finding the changed states

| Option | Pros | Cons |
| --- | --- | --- |
| **Declare outside files** | Exact. Files stay where they are. Built into Terragrunt | A list to maintain, so it needs a check |
| Keep everything inside the folder | No list. The folder says it all | Shared files must be moved, copied or packaged |
| Compare each state's final inputs | Ignores a shared value that the state does not use | Our own script. Does not see changes in code |
| Plan every state | Cannot miss one | Slow, and every pull request touches everything |

### Building and deploying a package

| Option | Pros | Cons |
| --- | --- | --- |
| **Two processes: build, then a pull request that names the zip** | Plans build nothing. What runs is written in Git. Rollback is one line | Shipping code takes two pull requests |
| Build, plan and apply in one pull request | One pull request ships code | Apply needs the zip built again and checked, and a code change locks the states |
| Build while planning | No workflow or release name | A saved plan cannot be applied on a new runner |

### Running the work

| Option | Pros | Cons |
| --- | --- | --- |
| **One workflow, with a planner and stages** | Order across every state and both kinds of runner. One lock | A script to maintain, a fixed number of stages, and a stage waits for the whole one before it |
| A workflow per group of states | No script. Untouched groups start nothing | No order between groups, so a change that spans them must be split |
| A workflow per state | Simplest filters | Nothing orders one state before another |
| One matrix without stages | Simple, and as parallel as possible | No order |
| A workflow engine in the cluster | Builds any graph while it runs | Cannot change what it runs on |

### Starting the workflow

| Option | Pros | Cons |
| --- | --- | --- |
| **On every pull request** | One workflow and one check. Terragrunt is the only judge of what changed | Two short jobs when nothing changed |
| GitHub's path filter | Nothing of this workflow runs when it does not match | A second workflow must report the check. A second list of files. GitHub reads only the first 3,000 changed files |

### Sharing runners

| Option | Pros | Cons |
| --- | --- | --- |
| **A new runner for each state** | Clean, separate and easy to size. The most parallel | Every job waits for a runner and repeats the setup |
| Several states on one runner | One wait and one setup | States compete for memory, share credentials and mix their logs |
| Runners that stay on | No wait, and tools are ready | Leftovers reach the next job, and idle runners use memory |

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

- The planner and the check run on every pull request, and often find nothing to do.
- A wide change needs many runners at once. If the cluster has no room, jobs wait, so small
  runners and enough quota matter more than runner speed.
- Every stage adds a wait for new runners, so dependencies are declared only where one state
  really needs another.
- A change to a base state plans every state that depends on it, and most will show no changes.
- A change to the shared root configuration plans every state.
- A pull request with an empty plan merges without an apply. If `main` changes between the plan
  and the merge, a difference can slip in, and the drift check finds it.
- Deleting a state takes two pull requests: destroy, then remove the folder.

## Open questions

- Does the missing-file check catch enough? Code that only lists a folder sees a forgotten
  one as empty, and the plan does not fail.
- What runner size does each state need?
