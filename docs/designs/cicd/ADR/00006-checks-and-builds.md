# ADR 00006: Checks and builds

Status: Infrastructure checks are accepted. Pipeline rules and builds are proposed.

## Context

Checks decide whether an infrastructure change is safe to merge
([PRD](../PRD/cicd.md) requirement 1). Each job needs one tool that covers everything it
should.

This decision does not cover:

- Python, TypeScript, Go and shell code.
- Application builds and releases, including Lambda packages and SDKs.
- Whether other repositories follow these rules. This is still open in the PRD.

## Decision

### Infrastructure checks

| Area | Tool | On a problem |
| --- | --- | --- |
| OpenTofu format and validity | `tofu fmt`, `tofu validate`, TFLint | Blocks |
| OpenTofu security | **Checkov** | Blocks |
| Kubernetes and Helm security | **Trivy** | High and critical block |
| Kubernetes and Helm validity | Render every chart, then **kubeconform** | Blocks |
| Dockerfile security | **Trivy** | High and critical block |
| Dockerfile style | hadolint | Reports |
| Talos config | `talosctl validate` | Blocks |
| Ansible | `ansible-lint`, syntax check | Blocks |
| Proxmox | OpenTofu checks, then the plan | Blocks |
| Leaked secrets | Gitleaks | Blocks |
| New vulnerable packages | Dependency review | Blocks |
| Existing vulnerable packages | Trivy | Reports |

**Why these.** We tried the scanners on deliberate mistakes. Checkov caught all 14 in OpenTofu,
where Trivy would have blocked 6. In Kubernetes, Trivy blocked a mounted host disk and a role
that reads every secret, which Checkov missed. Only kubeconform caught misspelled fields,
wrong types and removed API versions.

- **One OpenTofu scanner.** Trivy's OpenTofu scan is off, because Checkov covers it.
- **Exceptions.** Checkov rules that we always decline, such as customer-managed
  encryption keys, are turned off once in `.checkov.yaml` with a reason. Rules about IAM
  and public access are never turned off there. Each other exception stays next to the
  code it covers.
- **`cluster-admin`.** Giving it to an app blocks. Trivy only warns about it by default.
- **Schemas.** kubeconform checks against the Kubernetes version the cluster runs.
  Schemas for custom resources are kept at a fixed version, so a change elsewhere cannot
  break our checks.
- **Proxmox.** The plan is the real check. Checkov and TFLint mainly know AWS.
- **Before a change runs on a host:** `--check --diff` for Ansible, a dry run for Talos.

### Pipeline rules (proposed)

- Every third-party action is pinned to a full commit hash, and GitHub's setting that
  rejects tags is on. A tag can be moved by an attacker to steal CI secrets.
- zizmor blocks.
- Renovate replaces Dependabot. Renovate can update chart versions in Argo CD files,
  which Dependabot does not list as supported.
- Whether the required checks become one is decided with
  [ADR 00007](00007-pipeline-flow.md).
- The long runner expression is kept in one place.

### Builds (proposed)

- The CI runner image is built on hosted runners, so it can be rebuilt when the cluster
  is gone.
- Images are built with Docker Buildx.
- Images are stored outside the homelab, so a rebuild can pull them. Nexus is only a
  cache.
- Images are deployed by digest, and the commit that built each one is recorded.

## Alternatives

| Option | Why not |
| --- | --- |
| Trivy for OpenTofu | Misses serious IAM and public access mistakes, such as a role any GitHub repository can use. The pipeline signs in through GitHub roles |
| Checkov for Kubernetes and Dockerfiles | Misses problems that Trivy blocks |
| tfsec | Now part of Trivy |
| Terrascan | Archived |
| KICS | Every exception would have to be redone, with no proven gain |
| TFLint with OPA rules | Only if we ever need our own rules; we already run TFLint |
| Conftest | Same job as TFLint with OPA, with one more tool |
| `kubectl-validate` | Only a fallback, if kubeconform is not accurate enough |
| kube-linter, Kubescape, Popeye | Overlap with Trivy; Popeye mainly checks a live cluster |
| Pluto | Not one of the checks; consider it for Kubernetes upgrades, as it warns before an API is removed |
| Kyverno | One more service in the cluster |
| Molecule | Heavy for one laptop |
| LocalStack as a required check | Useful for trying things out, but never required |
| Kaniko for builds (proposed) | Archived by Google |

## Consequences

- Each kind of file has one security scanner and one place for its global exceptions.
- Free Checkov has no severity levels, so any finding blocks.
- Checkov may move further towards a paid product. If the free version stops being
  maintained, this decision is reopened.
- No chosen tool directly flags a Dockerfile that downloads a script and runs it. Review
  has to catch that.
- The Kubernetes checks do not catch a password written in a manifest.
