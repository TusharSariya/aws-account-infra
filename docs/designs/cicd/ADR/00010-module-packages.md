# ADR 00010: Versioned modules and app packages

Status: Proposed 2026-12-31. The owner prefers packages in GitHub's registry. Related:
#607, [ADR 00009](00009-opentofu-layout.md).

## Context

ADR 00009 plans only the states whose folders changed. A shared module breaks that: a
change to it affects states that nobody touched, and Terragrunt does not select them.

One module is shared today. `swimming-calendar` is used by five calendars. The other five
modules have one user each. One app is shared too: Swim and Paul Reynolds run the same code.

## Decision

**A shared module is published as a version, and each state pins the version it uses.**
Changing the module changes nothing that is running. Moving a state to a new version is a
change in that state's folder, so it is planned and approved like any other.

```hcl
module "calendar" {
  # swimming-calendar 1.3.0, auto-update: minor
  source = "oci://ghcr.io/tusharsariya/modules/swimming-calendar?digest=sha256:..."
}
```

- Modules are packages in GitHub Container Registry, which already holds our images.
- A state pins the **digest**, which always means the same content. The comment gives the
  readable version, and CI checks that the two match.
- A module gets a version only when a second state needs it. Until then it stays in its one
  state's folder.
- Packages are public, like this repository. They must never contain secrets.
- A released version is never changed. It is not deleted while a state uses it.

### From pull request to release

1. **A pull request changes the module** and raises the number in its `VERSION` file. CI
   fails if the module changed and the number did not.
2. **CI tests it and publishes a candidate** to a separate package:
   `modules-candidate/swimming-calendar:pr-640-a1b2c3d`.
3. **CI plans `squash-calendar` with the candidate** and posts the plan. It swaps the source
   with an OpenTofu override file that is never committed.
4. **After the merge, CI copies the candidate** to `modules/swimming-calendar:1.3.0`. It is
   not rebuilt, so the digest is the one that was tested. If the module on `main` differs
   from the one in the candidate, CI builds and tests again.
5. **Another pull request moves the states** to the new version.

Rules:

- A state on `main` may only use released versions. A check rejects `modules-candidate/`.
- Candidates are deleted after the pull request closes and the release copy is done.
- Pull requests from forks and Dependabot are tested but do not publish.
- Publishing runs on GitHub's runners, so a fix never waits for our cluster.
- A candidate is planned, not applied. There is only a staging environment, so a release
  goes to `squash-calendar` before the other calendars.

### Version numbers

| Part | Meaning for the states that use it |
| --- | --- |
| Patch | A fix. No input changes |
| Minor | Something new and optional. Existing settings still work |
| Major | A setting must change, or a resource is replaced |

### Updates

OpenTofu cannot use a range such as `~> 1.3` for a package. The release workflow opens
upgrade pull requests instead. Each state says what it accepts:

| `auto-update` | Accepts |
| --- | --- |
| `patch` | 1.3.0 to 1.3.1 |
| `minor` | 1.3.0 to 1.4.0 |
| `none` | Nothing |

`squash-calendar` gets its pull request first. The others follow, together, once it has
merged. A major version opens an issue, never a pull request.

**Phase 1:** the owner or an agent approves each one, following `AGENTS.md`.

**Phase 2, only if the owner turns it on:**

| Plan | What happens |
| --- | --- |
| No changes | Merges by itself |
| Only adds or updates | Applies and merges by itself |
| Deletes, replaces, or touches IAM | Waits for the owner |

The pull requests are opened with a GitHub App limited to this repository. With the default
token, their checks would wait for someone to approve them.

### App code

App code used by one state lives in its folder. App code shared by several is built once,
stored as a zip in the release bucket under its hash, and pinned by each state. The court
booker API already works this way.

## Tested on 2026-12-31

An override file replaced a module's source without editing the state's own files, using
local modules. Publishing and downloading a package have not been tried.

## Candidates

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Packages in GitHub's registry** | Fixed content by digest, downloads only the module | Needs a publishing workflow | **Use** |
| Git tags | Nothing to host | OpenTofu clones the whole repository, and a tag can be moved | Exclude |
| A folder per version | One pull request | Copied code, and nothing stops an old version being edited | Exclude |
| A separate modules repository | Clean split | A second repository for one module | Exclude |
| A module registry | Supports `~> 1.3` | A service to run or pay for, and states would change without a pull request | Exclude |
| A moving tag, such as `1` | No upgrade pull requests | States change without a pull request, and at an unexpected time | Exclude |
| Renovate or Dependabot for upgrades | Nothing to write | Renovate does not list these packages, and Dependabot is unconfirmed | Look again later |

## Consequences

- A module change takes two pull requests instead of one.
- States can fall behind. The upgrade pull requests show which ones.
- Planning needs GitHub's registry to be up. GitHub Actions already depends on GitHub.
- Terragrunt no longer has to know who uses a module. Its job is order, passing values
  between states and shared settings.

## To confirm in the pilot

- CI can download a public package without signing in.
- The first published version, with today's code, gives an empty plan.
- The packaging script works when the module is downloaded and not next to the app.

## Sources

- [OpenTofu module packages](https://opentofu.org/docs/cli/oci_registries/module-package/)
- [OpenTofu module sources](https://opentofu.org/docs/language/modules/sources/)
- [Terragrunt and OCI registries](https://docs.terragrunt.com/features/units/oci/)
- [Renovate Terragrunt support](https://docs.renovatebot.com/modules/manager/terragrunt/)
- [Which events start a workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
