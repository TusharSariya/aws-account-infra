# ADR 00010: Versioned modules

Status: Accepted

## Context

A module used by several states reaches all of them at once when it changes. A new version
must reach each state through its own pull request, and must be tried before it is released
([PRD](../PRD/cicd.md) requirement 17).

- OpenTofu accepts version ranges only from a module registry.
- Every state that shares a module is on AWS, and its jobs already sign in to AWS.
- The repository is public, so modules hold nothing private.

## Decision

**A module used by more than one state is published to S3 as a versioned zip file.** It goes
in the release bucket that already holds Lambda packages. A module with one user stays in
that state's folder.

Why S3: OpenTofu reads it directly, the bucket and its candidate and stable folders exist,
and AWS states need no new sign-in.

**Pinning.** A state pins a version and its checksum, and notes its update policy:

```hcl
# auto-update: minor
source = "s3::https://s3.amazonaws.com/<release-bucket>/stable/modules/swimming-calendar/1.3.0.zip?checksum=sha256:..."
```

The version is for people. The checksum makes OpenTofu refuse any other content.

**Versions.** The number lives in the module's `VERSION` file.

| Part | Meaning for a state |
| --- | --- |
| Patch | No input changes |
| Minor | New and optional |
| Major | A setting must change, or a resource is replaced |

A pull request that changes a module must raise its version by one step from the latest
release. A check fails if the version is unchanged, already released or skips a step. If two
pull requests pick the same version, the first to release gets it and the other must pick the
next one.

**Candidates.** An open pull request publishes its module under `candidate/`, named by commit,
and CI plans a real state with it. A state on `main` never uses a candidate.

**Release.** The `apply` label releases a module, as it applies a state. The run uploads the
tested candidate file to `stable/`, with the same checksum, while it holds the apply lock. The
pull request merges only after that.

Why: a merged pull request then means the version exists, as it means a state is applied.

**Updates, added later.** Until then, versions are raised by hand in a pull request. A release
opens upgrade pull requests for the states whose policy accepts it:
`patch`, `minor` or `none`. One state goes first, then the rest. Major versions are never
proposed automatically. Upgrades are approved like any other change.

GitHub's built-in token opens these pull requests, so their checks start only after someone
approves them on the pull request. That is one click, and it avoids another credential.

**Releases are permanent.** The bucket policy for the module folders accepts a file only if its
name is new, and refuses deletion. This holds for every role, so a fix always needs a new
version. The release uploads the file again instead of using S3's copy, which such a policy
refuses. Publishing runs on GitHub's runners.

**Shared app code is not packaged.** States declare it
([ADR 00009](00009-opentofu-layout.md)).

## Alternatives

The chosen option is in bold.

### Where modules live

| Option | Pros | Cons |
| --- | --- | --- |
| **S3** | Read directly by OpenTofu. Bucket and folders exist. No new sign-in for AWS states. Checksums | Every download needs AWS access, including for checks and laptops. No version pages |
| GitHub Container Registry | Made for versions. Read without signing in. Not tied to AWS | Each package is made public by hand. Reading without signing in needs OpenTofu 1.13 |
| AWS CodeArtifact | Made for versions. We already use it for SDKs | OpenTofu cannot read it without a proxy or a download script. Never public |
| A module registry | Version ranges. Made for modules | A service to run, and states change without a pull request |
| Git tags | Nothing to publish | Downloads the whole repository, and a tag can be moved |
| A separate modules repository | Small downloads. Clear history | A second repository to maintain |

### How modules are versioned

| Option | Pros | Cons |
| --- | --- | --- |
| **Published versions, pinned by each state** | States upgrade one at a time. Candidates can be tried first | Publishing and upgrade workflows to maintain, and two pull requests per change |
| Plain folders, declared by each state | Nothing to publish. One pull request per change | Every state that uses the module changes at once |
| A folder per version | Nothing to publish. States upgrade one at a time | Copies code, and an old version can still be edited |
| A tag that moves | No upgrade pull requests | States change without a pull request |

## Consequences

- A module change takes two pull requests: release it, then use it.
- A version released by a pull request that is then abandoned stays used up.
- States can run different versions of the same module.
- Checks that download modules need read access to the bucket.
- We maintain the publishing and upgrade workflows.
- A candidate is planned, not applied, because staging is the only environment.
- If states outside AWS start sharing modules, GitHub's registry becomes the better choice.
  Moving means publishing there and changing each `source` line.

## Open questions

- Does the OpenTofu version we pin read S3 modules with a checksum? Version 1.13 does.
