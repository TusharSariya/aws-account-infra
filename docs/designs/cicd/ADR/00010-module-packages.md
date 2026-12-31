# ADR 00010: Versioned modules

Status: Proposed

## Context

A state is planned only when its own folder changes
([ADR 00009](00009-opentofu-layout.md)). Code shared by several states must therefore reach
each one through a change in that state's folder
([PRD](../PRD/cicd.md) requirement 17).

## Decision

**Packages.** A module used by more than one state is published to GitHub Container
Registry as a versioned OCI package. A module with one user stays in that state's folder.

**Why.** A state downloads only the module it uses, a digest cannot be moved, and an open pull
request can publish a candidate.

**Pinning.** A state pins a package by digest and notes its version and update policy:

```hcl
# swimming-calendar 1.3.0, auto-update: minor
source = "oci://ghcr.io/tusharsariya/modules/swimming-calendar?digest=sha256:..."
```

**Versions.** The number lives in the module's `VERSION` file.

| Part | Meaning for a state |
| --- | --- |
| Patch | No input changes |
| Minor | New and optional |
| Major | A setting must change, or a resource is replaced |

**Candidates.** An open pull request publishes its module to a separate candidates package,
and CI plans a real state with it. After the merge, the tested candidate is released
unchanged, with the same digest. A state on `main` never uses a candidate.

**Updates.** A release opens upgrade pull requests for the states whose policy accepts it:
`patch`, `minor` or `none`. One state goes first, then the rest. Major versions are never
proposed automatically. Upgrades are approved like any other change.

**Publishing** runs on GitHub's runners. Packages are public and hold no secrets. A release
is never changed, and never deleted while a state uses it.

**Shared app code** follows the same rule: built once, stored by hash, pinned by each state.

## Alternatives

| Option | Why not |
| --- | --- |
| Git tags | Clones the whole repository, and a tag can be moved |
| A folder per version | Copies code, and an old version can still be edited |
| A separate modules repository | A second repository to maintain |
| A module registry with version ranges | A service to run, and states change without a pull request |
| A moving tag | States change without a pull request |

## Consequences

- A module change takes two pull requests: release it, then use it.
- States can run different versions of the same module.
- We maintain the publishing and upgrade workflows.
- A candidate is planned, not applied, because staging is the only environment.
