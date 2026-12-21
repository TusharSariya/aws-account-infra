# Backstage bootstrap boundary

These files are deliberately outside the active Kustomization. The private
portal has its own project and namespace. It has no retained Helm release
and must never enter the Gemini and Chat ownership transfer loop.

Before a protected main release, require the acceptance evidence in
docs/runbooks/portal-capacity.md, OAuth registration and a production image
with the current catalog and status module. Render validate.py and check
the pinned digest. Review the precise namespace, project and access changes
separately. Keep the following work in a single protected release.

1. Create the restricted namespace, project, API egress rule and scoped
   observer roles in bootstrap.yaml, then controller.yaml. Confirm the
   portal service account cannot read Secrets, logs, exec, proxy or mutate
   any objects. Keep the runtime Secret outside Argo and Helm.
2. Extend the one existing Argo cluster Secret namespace list from
   homelab-services to homelab-services,backstage in destination.yaml in
   the activation PR. Retain its in-cluster identity and disable cluster
   resources. Scope release-ci get/sync and dashboard get to the new project
   and Application. Preserve all existing grants.
3. Inject the runtime Secret from prod using the database session pooler,
   verified CA, dedicated runtime role and GitHub OAuth credentials. Reject
   missing values. Do not log or export the rendered Secret.
4. Bootstrap only the five validated objects by creating the reviewed
   render once, with network isolation in force before starting the pod.
   Refuse any existing object or conflicting owner. No Helm installation.
   Argo can subsequently patch those names only. Substitute a retained
   reviewed main SHA in applications/backstage.yaml and synchronize manually
   through Argo without prune, force or replacement. A missing object later
   requires a reviewed recreation.
5. Verify healthy sync, private TLS, anonymous rejection, authorized and
   unauthorized sign-in, search, graph, monitoring and the Chat card with
   both workers powered off. Compare coordinator events and worker states
   before and after browsing. Recheck memory, swap and etcd under ARC load.
   Stop and roll back the portal release if any acceptance check fails.

## Protected first installation

Use the portal-release workflow on the reviewed main commit after recording
the trial in the capacity runbook and completing #378. Both operations
check the issue resolution and live capacity. The workflow uses the existing prod Argo
identity, the dedicated runtime password and the two protected OAuth inputs.
Run plan first and review the exact release SHA, dry runs and chart names.
Dispatch bootstrap with the same revision and successful plan run ID. Both
operations require the current head of main. Bootstrap retains the SHA in
the existing protected tag family. The workflow refuses an existing namespace
and does not enable auto-sync or add the project to the Helm adoption loop.

If any stage fails, keep Chat on its current PVC. Inspect resource names,
UIDs and Argo conditions without exporting Secrets. A partial bootstrap
requires a reviewed repair before retrying. If the new portal consumes
the reserve, stop its deployment by scaling only backstage-portal to zero
in backstage. Keep its database, Secret, namespace and Argo Application.
With manual reconciliation, the expected drift is visible until the next
reviewed release. Never prune other applications or rewind etcd to recover
the portal.
