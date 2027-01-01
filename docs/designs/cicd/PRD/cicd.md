# PRD: CI/CD

Status: Draft

## Problem

The current CI/CD was built quickly with AI assistance ("vibecoded") and was not
designed as a whole. It may use the wrong tool for some jobs. Deployment happens
through OpenTofu, Argo CD, scripts and `kubectl apply`.

## Users

The owner and the owner's agents. There are no external users.

## Goals

- Each job is done by the right tool.
- The pipeline never depends on the thing it is changing.
- Nodes, accounts, clouds and services can be added easily.
- Everything can be recovered after a complete failure.

## Scope

- **Checks on pull requests:** tests, lint, validation and security scans.
- **Builds:** container images, Lambda packages and SDKs that this repository builds.
- **Infrastructure delivery:** AWS, GitHub, Supabase, Proxmox and Talos.
- **Cluster delivery:** platform components and applications in Kubernetes.
- **Runners:** where jobs run, and what they can reach.

AWS is the main cloud today. GCP and Azure are planned.

## Requirements

1. **Checks.** A change is tested and scanned before it is deployed, and only the
   relevant checks run.
2. **Review.** Every deployment change can be previewed on the pull request.
3. **Fidelity.** A deployment makes the reviewed change, or stops.
4. **Truth.** A merged pull request matches what is deployed, and later drift is
   noticed.
5. **Approval.** Agents may approve routine and non-destructive infrastructure
   changes. The owner approves destructive changes and changes to IAM, secrets,
   repository rules, runners and the pipeline itself. Nobody else can approve. This
   is guidance to agents in `AGENTS.md`, not something the pipeline enforces.
6. **No circular dependencies.** Whatever deploys or repairs a system must keep
   working when that system is broken. Where something has to come first, the way out
   is a written manual step by the owner that does not need the broken system.
7. **Right tool.** Each kind of resource has one owner: one tool that creates,
   changes and removes it.
8. **Expandability.** Adding a node, account, cloud or service follows a known
   pattern and does not mean redesigning the pipeline.
9. **Recovery from complete failure.** The whole setup can be rebuilt from this
   repository, backups and stored secrets, in a documented order, starting with
   nothing running in the homelab. It may take as long as it needs. Restoring
   application data is each application's responsibility.
10. **Traceability.** It is possible to tell which commit produced what is running.
11. **Safety.** Deployments that conflict do not run together, dependencies are
    respected and protected data is never destroyed.
12. **Retry and undo.** A partly finished deployment can be run again, and a bad one
    can be undone.
13. **Secrets.** No secrets in the public repository, logs, comments or plan files
    that others can read.
14. **Cost.** Close to zero.
15. **Only what was touched.** A pull request plans and applies only the states whose
    files it changes, including shared files they use, and the states that depend on them.
    GitHub's own filters decide what starts, not a job that runs every time.
16. **Choice of runner.** Each state can run on our runners or on GitHub's. Work that our
    runners depend on always uses GitHub's. The rest prefers ours and can be moved to
    GitHub's for one pull request.
17. **Versioned modules.** Modules shared by several states have versions. A new version
    reaches a state only through a pull request for that state, and can be tried from an
    open pull request before it is released.

## Known gaps today

- Requirement 3: AWS, GitHub and Proxmox units plan again during apply.
- Requirement 6: jobs that change the cluster's runners and network run on runners
  inside that cluster, and the remote route into the homelab runs in it too. The full
  list is in [ADR 00004](../ADR/00004-cluster.md).
- Requirement 15: detection jobs run on every pull request, and unchanged states are
  applied.
- Requirement 16: one setting picks the runner for nearly every job.
- Requirement 17: the one shared module has no versions.

Other requirements have not been checked yet.

## Non-goals

- Backing up and restoring application data
- The manual bootstrap root, apart from its place in the recovery order
- LocalStack experiments
- Application source code, which belongs in its workload repository apart from the
  exceptions listed in `CLAUDE.md`

## Open questions

1. Are one-off operational workflows, such as migrations and maintenance, in scope?
2. Do pipelines in other repositories have to follow this design?

## Related

- [Current architecture](../ARCH/cicd.md)
- [ADR 00001: cloud resources](../ADR/00001-cloud.md)
- [ADR 00002: on-prem control plane](../ADR/00002-on-prem-control-plane.md)
- [ADR 00003: on-prem workers](../ADR/00003-on-prem-workers.md)
- [ADR 00004: cluster and its resources](../ADR/00004-cluster.md)
- [ADR 00005: secrets](../ADR/00005-secrets.md)
- [ADR 00006: checks and builds](../ADR/00006-checks-and-builds.md)
- [ADR 00007: pipeline flow](../ADR/00007-pipeline-flow.md)
- [ADR 00008: recovery](../ADR/00008-recovery.md)
- [ADR 00009: OpenTofu folders, workflows and runners](../ADR/00009-opentofu-layout.md)
- [ADR 00010: versioned modules](../ADR/00010-module-packages.md)
