# Lambda zip functions

Python functions that do not need a container image. Layout is
`apps/lambda/python/<runtime>/<name>/`.

Building and deploying are separate. `.github/workflows/lambda-package.yml` builds zips and
uploads them to `lambda-releases`: `candidate/` on pull requests, `stable/` on main. It never
changes a Lambda. OpenTofu runs the zip that a tfvars file in `config/environments/aws/staging/`
names, and builds nothing.

| Application | Deploy units | Line in the unit's tfvars | Zip name |
| --- | --- | --- | --- |
| `court-booker` | `court-booker-api` | `booker_api_zip_key` | git sha |
| `swim-calendar` | `swim-calendar`, `paul-reynolds-swim-calendar` | `release_zip_key` | SHA-256 of the zip |
| `iracing-calendar`, `squash-calendar`, `zwift-calendar` | Same name | `release_zip_key` | SHA-256 of the zip |

## Ship a change

1. Open a pull request with the code. It is tested and uploaded to `candidate/`.
2. Merge. Main uploads the zip to `stable/`. The run's summary shows the line to set.
   Each changed calendar app has its own job, so one failure does not stop the others.
3. Open a pull request that sets that line. Review the plan, then add `apply`.

- The two swim calendars share one code base. Each gets its own copy of the zip and has its own
  line, so they can move together or one at a time.
- Dependency updates follow the same steps. Merging one does not deploy it.
- If main did not upload (a failed or cancelled job), re-run it, or run `lambda-package` by hand
  on main. A run by hand uploads every application.
- Opening the step 3 pull request automatically is an idea. It is not built.

## Roll back

Set the line back to the earlier zip, then plan and apply as usual. Git history of the tfvars
file lists what ran. `stable/` zips are not expired.

## Plan from a laptop

There is nothing to build:

```bash
./scripts/infra.sh live/aws/staging/workloads/lambda/python/swim-calendar plan -lock=false
```

The plan fails if the named zip is not in `stable/`.

The court booker API is packaged with `./scripts/lambda-package.sh python/3.14/court-booker`.

## Add an app in another language

1. Write a builder, run as `python3 <builder>`. It gets `{"root": "<repository>"}` on stdin and
   prints `{"path": "<zip>", "sha256": "<hex>"}`. It may call any toolchain, but the same sources
   must give the same bytes.
2. Add one entry to `CALENDARS` in `scripts/ci-relevant-changes.py`. A Python calendar in
   `apps/lambda/python/3.14/<name>/` needs nothing else: it gets its own job with pytest and ruff.
3. For another language, add its own paths to `APPLICATIONS` there, and give the `calendar` job in
   `lambda-package.yml` its toolchain and test command.
4. Add a [Terragrunt unit](../../docs/designs/cicd/ARCH/terragrunt.md) that takes the zip's key and sets its own runtime and handler.
   `modules/aws/swimming-calendar` is Python only.
5. Merge the app first. Add the unit's zip line once `stable/` holds it.
