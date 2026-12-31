# ADR 00003: The persistent filesystem on worker 02

Status: Accepted 2026-12-30. Copyparty still has to pass a trial. Nothing here is applied
yet.

## Context

Worker 02 has a persistent disk for on-device services
([ADR 00002](00002-workers.md)). It must not be a free-for-all: a service should reach
only its own data, and the owner needs a safe way to see and manage files, including from
a phone. The owner is the only person who uses it. Agents and services may use it too.

These are two different problems:

| | Services | The owner |
| --- | --- | --- |
| How they get in | A folder mounted into their container | A web page |
| What decides access | Kubernetes, then Unix user IDs | The file app's logins |

Today only Kubernetes' choice of what to mount keeps services apart:

- New folders are created so that any user ID can read and write them.
- Some namespaces do not enforce pod security rules, so nothing at that level stops a
  container from mounting the whole disk.

Talos has no user accounts or shell, so nobody logs in to the machine to manage files.

## Decision

**Each service gets its own private volume. The owner gets one separate file area, reached
only through a file app, Copyparty. The two never mix.**

```mermaid
flowchart LR
    S1[Service A] --> V1[(Volume A)]
    S2[Service B] --> V2[(Volume B)]
    P[Owner, laptop or phone] --> G[Wake gateway] --> F[Copyparty] --> V3[(File area)]
    S2 -- own login --> F
```

### Services

Three locks, each covering for the others:

1. **One volume per service.** A service mounts its own volume and nothing else.
2. **The disk cannot be mounted directly.** Pod security rules block it in every
   namespace. A platform component that needs it is a named exception, read-only where
   possible, and approved by the owner.
3. **One Unix user and group per service.** Its folder is closed to everyone else. This
   still protects the data if a folder is mounted by mistake.

**Disk space is not limited.** Services ask for what they expect to need, and share the
whole 1.2 TB. Nothing stops one from using more than it asked for. If space runs short, we
deal with it then. One alert at 80% full gives time to do that.

Services do not share a volume. If one needs another's data, it asks that service, or
goes through the file app with its own login.

### The file area

The file area is one volume that only Copyparty mounts:

```text
files/
├── ...                the owner's files, in any layout
└── agents/<name>/     only for an agent or service that needs one
```

| Login | Can see | Can do |
| --- | --- | --- |
| Owner | Everything in the file area | Everything |
| Agent or service | Only the folders it was given | Read, unless it was given more |
| Not signed in | Nothing | Nothing |

- **Service volumes are never in the web view.** Opening a live database's files can
  damage them, and would show everything inside.
- **Access is closed by default.** Copyparty lets anyone read and write until it is
  configured, so it never starts without its access rules.
- It is reached over Tailscale only, from the laptop or the phone.
- Every login has its own password, at least one per agent or service. Passwords are
  stored hashed and follow the
  [secrets decision](../../cicd/ADR/00005-secrets.md). Access rules live in Git without them.
- Share links are off.
- Copyparty's log goes to the cluster's normal logs.
- Opening the page wakes worker 02, through a gateway on the control plane node.

### On a phone

The web page works for browsing, uploading, and viewing photos and video. Copyparty also
has an Android app and iPhone shortcuts for uploading. Apps that support WebDAV or SFTP
can connect too, but those do not go through the web gateway, so worker 02 must already
be awake.

There is no automatic backup or two-way sync from the phone. If that is wanted later,
OpenCloud is looked at again.

### Backup

The file area is copied off the machine, encrypted, because worker 02 may never hold the
only copy of important data. Each service decides on its own backup.

## Candidates

### Access for services

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| **Volume per service, with Unix IDs** | Built in; enforced by Kubernetes and the kernel | Needs the direct-mount block to mean anything | **Use** |
| Unix groups on one shared folder | Familiar | One wrong permission exposes everything | Exclude |
| Network drive (NFS) | Easy to share | Basic NFS trusts the user ID it is given | Exclude |
| S3-style storage in the cluster | Keys and rules per service | One more service to run | Later, if services must share many files |
| OpenFGA | Very detailed rules, such as "Anna can edit this file" | Only answers the question; the app has to ask every time. It cannot protect a mounted folder | Exclude for now. Fits an app of our own with detailed sharing |

### The file app

The choice depends on who uses it. **Copyparty is chosen, because the owner is the only
person using it.** Most of what SFTPGo adds is for managing several people.

| If this changes | Look at |
| --- | --- |
| Several people need their own private folders | SFTPGo |
| Automatic phone backup or two-way sync is wanted | OpenCloud |

| Option | For | Against | Verdict |
| --- | --- | --- | --- |
| SFTPGo | Permissions per folder, down to delete or rename; groups and quotas; sharing can be turned off per user; SFTP and WebDAV for services; no separate database | Plain interface; no file browsing in the admin pages; no Office editing in the free version; mostly one developer | Choose if several people use it |
| OpenCloud | Closest to Google Drive: shared spaces, desktop and phone apps, no separate database | Bigger system to run; its docs list the Kubernetes chart as paid | Choose if sync is wanted |
| **Copyparty** | Very light; excellent uploads and media player; works on phones; SFTP and WebDAV; access rules are a file that can live in Git | Open to everyone until configured; no two-factor sign-in found; busy interface; no two-way sync; mostly one developer | **Use, after a trial** |
| FileBrowser Quantum | Nicest for browsing: fast search, thumbnails, previews; activity log; quotas | Repeated flaws that let users get past folder rules; access is open unless a setting is changed; no SFTP | Exclude |
| Nextcloud | Many apps; team folders | Heaviest; needs a proper database; more to patch | Exclude |
| Filestash | Attractive page over storage that already exists | Single sign-on and roles are listed under the paid plan | Exclude |
| FileBrowser | Well known | Archived in 2026 | Exclude |

Security advisories published on each project's GitHub page, on 2026-12-30:

| Project | Total | High or critical |
| --- | --- | --- |
| SFTPGo | 20 | 2 |
| Copyparty | 23 | 2 |
| OpenCloud | 7 | 4 |
| FileBrowser Quantum | 62 | 24 |

A higher count can also mean that more people are looking. FileBrowser Quantum is
excluded for the kind of flaw, not only the number: keeping users inside their own
folders is the main thing the file app has to do. None were listed there for Nextcloud
or Filestash, which does not mean they have none.

## Consequences

- iPhone photos and videos in Apple's own formats (HEIC and HEVC) get no previews,
  because Copyparty's official image leaves those out. The files are still stored and
  can be downloaded.
- One more service to run and back up on worker 02. Its security updates are applied
  promptly.
- The first visit after a sleep takes several minutes.
- Blocking direct mounts may stop existing workloads. Each namespace is checked in
  warning mode before the rule is enforced.
- Existing folders were created open. Closing them is done one service at a time, with a
  backup first, because a wrong owner stops the service from starting.

## How we know it works

1. A test container cannot mount the disk directly.
2. A container with the wrong user ID cannot read another service's folder.
3. The alert arrives when the disk is 80% full.
4. An agent's login cannot open anything outside its folder over the web, WebDAV or
   SFTP, including through a link inside its folder.
5. Without signing in, nothing can be listed, read or written.
6. No login can find a service volume.
7. On the owner's phone: browse, upload photos, and play a video.

## Open questions

1. Should sign-in use the Tailscale identity later? Copyparty can accept one from a
   gateway in front of it.

## Not verified

- None of these tools has been run here. The comparison comes from their documentation,
  source code and published advisories.
- That Copyparty has no two-factor sign-in. None was found in its documentation.
  Tailscale is the second barrier.
- How well the page works on the owner's phone.
- How the current storage provisioner would set an owner per volume.

## Sources

- Live node, 2026-12-30: folder permissions, pod security labels and running pods
- [OpenFGA: how a check works](https://openfga.dev/docs/getting-started/perform-check.md)
- [OpenFGA security assessment](https://tag-security.cncf.io/community/assessments/projects/openfga/self-assessment/)
- SFTPGo: [editions](https://github.com/drakkan/sftpgo), [sign-in](https://docs.sftpgo.com/latest/oidc/), [logs](https://docs.sftpgo.com/latest/logs/), [advisories](https://github.com/drakkan/sftpgo/security/advisories)
- OpenCloud: [features](https://docs.opencloud.eu/docs/admin/features), [datasheet](https://docs.opencloud.eu/docs/admin/datasheet), [advisories](https://github.com/opencloud-eu/opencloud/security/advisories)
- Copyparty: [documentation](https://github.com/9001/copyparty), [advisories](https://github.com/9001/copyparty/security/advisories)
- FileBrowser Quantum: [access rules](https://filebrowserquantum.com/en/docs/access-control/rules/), [advisories](https://github.com/gtsteffaniak/filebrowser/security/advisories)
- [Nextcloud requirements](https://docs.nextcloud.com/server/latest/admin_manual/installation/system_requirements.html)
- [Filestash pricing](https://www.filestash.app/pricing/)
- [FileBrowser, archived](https://github.com/filebrowser/filebrowser)
- [Tailscale's sign-in service](https://tailscale.com/docs/features/tsidp)
