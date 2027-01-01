# Lambda zip functions

Python functions that do not need a container image. Layout is
`apps/lambda/python/<runtime>/<name>/`. GitHub Actions
(`.github/workflows/lambda-package.yml`) builds an arm64 zip, installs private
packages from CodeArtifact `sdk-stable`, and uploads an immutable git-sha object
to `lambda-releases` (`candidate/` on PRs, `stable/` on main). OpenTofu does not
retarget Lambda until `booker_api_zip_key` in
`config/environments/aws/staging/court-booker-api.tfvars` is a `stable/` key.

Packaging uses `uv` and the Lambda runtime is `python3.14`.

```bash
./scripts/lambda-package.sh python/3.14/court-booker
```

## Calendar packages

The five calendars are built before OpenTofu plans, never while it plans. A unit names its
builder as `package` in `deploy-units.json`.

| Step | Where | Writes |
| --- | --- | --- |
| Build and upload | `build` job of `tofu-plan` | `candidate/<name>/<sha256>.zip` |
| Plan | `plan` job, which only gets the checksum | Nothing |
| Check and copy | `apply` job of `tofu-apply`, before it applies | `stable/<name>/<sha256>.zip` |

To plan from a laptop (needs `uv`), nothing changes. `infra.sh` builds first:

```bash
./scripts/infra.sh aws-staging-swim-calendar plan
```

- With `tofu` directly, run `python3 scripts/lambda-build.py local <unit id>` first, and again
  after a code change.
- Every file in the app's package folder goes into the zip, ignored ones such as `.DS_Store`
  too. An unexpected code change in a laptop plan can mean there is one.
- A laptop apply needs the zip in `stable/` first. If CI has not put it there, copy it:
  `aws s3 cp build/lambda/<app>/<sha256>.zip s3://lambda-releases-992382747916-us-east-1/stable/<name>/<sha256>.zip`
