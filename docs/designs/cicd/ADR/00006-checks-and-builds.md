# ADR 00006: Checks and builds

Status: Infrastructure checks accepted 2026-12-28. Pipeline rules and builds are still
proposed. Application code is not covered. Related: #597, #605.

## Context

Checks decide whether an infrastructure change is safe to merge. Most of the tools are
already here, but they grew without a design:

- Checkov and Trivy both scan OpenTofu.
- kubeconform checks one test suite. It does not check the nine Helm charts.
- hadolint, zizmor and CodeQL report problems but never block a merge.
- There are no checks for Ansible, because there is no Ansible code yet.

## Decision: infrastructure checks (accepted)

One tool for each job, covering everything it should.

| Area | Tool | On a problem | Today |
| --- | --- | --- | --- |
| OpenTofu format and validity | `tofu fmt`, `tofu validate`, TFLint | Blocks | In place |
| OpenTofu security | **Checkov** | Blocks | In place |
| Kubernetes and Helm security | **Trivy** | High and critical block | In place |
| Kubernetes and Helm validity | Render, then **kubeconform** | Blocks | Extend to every chart |
| Dockerfile security | **Trivy** | High and critical block | In place |
| Dockerfile style | hadolint | Reports | In place |
| Talos config | `talosctl validate` | Blocks | To add |
| Ansible | `ansible-lint`, syntax check | Blocks | Add with the first playbook |
| Proxmox | OpenTofu checks, then the plan | Blocks | In place |
| Leaked secrets | Gitleaks | Blocks | In place |
| New vulnerable packages | Dependency review | Blocks | In place |
| Existing vulnerable packages | Trivy | Reports | In place |

**Rules**

- Trivy's OpenTofu scan is turned off, because Checkov covers it.
- Checkov rules that we always decline, such as customer-managed encryption keys, are
  turned off once in `.checkov.yaml` with a reason. Rules about IAM and public access
  are never turned off there. Each exception stays next to the code it covers.
- Giving an app `cluster-admin` blocks. Trivy only warns about it by default.
- kubeconform checks against the Kubernetes version the cluster runs. Schemas for custom
  resources are kept at a fixed version, so a change elsewhere cannot break our checks.
- For Proxmox the plan is the real check. Checkov and TFLint mainly know AWS.
- Before running a change on a host: `--check --diff` for Ansible, a dry run for Talos.

## Why these tools

We ran the tools on deliberately bad examples on 2026-12-28.

**OpenTofu, 14 mistakes.** Checkov 3.3.8 caught all 14. Trivy 0.70.0 would have blocked
6, and 0.77.0 gave the same result. Trivy missed policies that allow everything, an AWS
role any GitHub repository could use, a role anyone could use, a public bucket policy and
a Lambda URL with no login. The pipeline signs in through GitHub roles, so these matter.

**Kubernetes, 12 mistakes.**

| Mistake | Trivy | Checkov | kubeconform |
| --- | --- | --- | --- |
| Privileged container, host network, wildcard permissions | Blocks | Caught | |
| Host disk mounted, role that reads every secret | Blocks | Missed | |
| `cluster-admin` given to an app | Warns | Missed | |
| Runs as root, `latest` tag | Warns | Caught | |
| Password written in the manifest | Missed | Missed | |
| Misspelled field, wrong type, removed API version | Missed | Missed | Caught |

**Our charts.** Eight of nine rendered, and all 140 resources passed kubeconform. The
Backstage chart needs its namespace set before it renders.

## Candidates

| Tool | Verdict |
| --- | --- |
| Trivy for OpenTofu | No. Missed 8 of 14 mistakes |
| Checkov for Kubernetes and Dockerfiles | No. Missed problems that Trivy blocks |
| tfsec | Now part of Trivy |
| Terrascan | Archived |
| KICS | Every exception would have to be redone, with no proven gain |
| TFLint with OPA rules | Use this if we ever need our own rules. We already run TFLint |
| Conftest | Same job as above, with one more tool |
| `kubectl-validate` | Fallback if kubeconform is not accurate enough |
| kube-linter, Kubescape, Popeye | Overlap with Trivy. Popeye mainly checks a live cluster |
| Pluto | Warns before an API is removed. Consider it for Kubernetes upgrades |
| Kyverno | One more service in the cluster |
| Molecule | Heavy for one laptop |
| LocalStack | Useful for trying things out. Never a required check |

## Consequences

- Each kind of file has one security scanner and one place for its exceptions.
- Checkov has no severity levels in the free version, so any finding blocks.
- Checkov may move further towards a paid product. If the free version stops being
  maintained, this decision is reopened.
- None of these tools directly flagged a Dockerfile that downloads a script and runs it.
  Review has to catch that.

## Proposed, not yet accepted

**Pipeline rules**

- Pin every third-party action to a full commit hash, then turn on GitHub's setting that
  rejects tags. About 184 uses need changing. In March 2026 attackers moved the tags of
  `trivy-action`, which we use, to steal CI secrets.
- Make zizmor block once its current findings are cleared.
- Use Renovate instead of Dependabot. Renovate can update chart versions in Argo CD
  files, which Dependabot does not list as supported.
- Four checks are required today: `plan-gate`, `apply-gate`, `gitleaks` and
  `dependency-review`. Whether they become one is decided with ADR 00007.
- Keep the long runner expression in one place.

**Builds**

- Build the CI runner image on hosted runners, so it can be rebuilt when the cluster is
  gone (#605).
- Keep Docker Buildx. Google archived Kaniko.
- Store images outside the homelab, so a rebuild can pull them. Nexus is only a cache.
- Deploy images by digest, and record which commit built each one.

## Not covered

- Languages: Python, TypeScript, Go and shell.
- Application builds and releases, including Lambda packages and SDKs.
- Whether other repositories follow these rules. This is still open in the PRD.

## Not verified

- Trivy and Checkov were compared on small examples, not on modules from a registry.
- Gitleaks was not tested on the password example.
- Eight charts were rendered, but only some with their real values.
- `talosctl validate` has not been tried on our config.

## Sources

- [Checkov](https://github.com/bridgecrewio/checkov), [Trivy](https://github.com/aquasecurity/trivy)
- [kubeconform](https://github.com/yannh/kubeconform)
- [Trivy advisory](https://github.com/aquasecurity/trivy/security/advisories/GHSA-69fq-xp46-6x23)
- [GitHub setting that requires commit hashes](https://github.blog/changelog/2025-08-15-github-actions-policy-now-supports-blocking-and-sha-pinning-actions/)
- [Dependabot supported ecosystems](https://docs.github.com/en/code-security/reference/supply-chain-security/supported-ecosystems-and-repositories)
- [Renovate Argo CD support](https://docs.renovatebot.com/modules/manager/argocd/)
- [Artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations)
