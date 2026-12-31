# ADR 00003: The persistent filesystem on worker 02

Status: Accepted. Copyparty still has to pass a trial.

## Context

Worker 02 has a persistent disk for on-device services
([ADR 00002](00002-workers.md)). It must not be a free-for-all.

- A service reaches only its own data. It gets in through a folder mounted into its
  container, and Kubernetes and Unix user IDs decide access.
- The owner needs a safe way to see and manage files, including from a phone, through a
  web page where the file app's logins decide access.
- The owner is the only person who uses it. Agents and services may use it too.
- Talos has no user accounts or shell, so nobody logs in to the machine to manage files.

## Decision

**Each service gets its own private volume. The owner gets one separate file area, reached
only through a file app, Copyparty. The two never mix.**

- **Why a volume per service, with Unix IDs:** it is built in, and enforced by Kubernetes and
  the kernel.
- **Why Copyparty:** the owner is the only person using it, and most of what SFTPGo adds is for
  managing several people. Copyparty is very light, has excellent uploads and a media player,
  works on phones, offers SFTP and WebDAV, and keeps its access rules in a file that fits in Git.

```mermaid
flowchart LR
    S1[Service A] --> V1[(Volume A)]
    S2[Service B] --> V2[(Volume B)]
    P[Owner, laptop or phone] --> G[Wake gateway] --> F[Copyparty] --> V3[(File area)]
    S2 -- own login --> F
```

**Services** have three locks, each covering for the others:

1. **One volume per service.** A service mounts its own volume and nothing else.
2. **The disk cannot be mounted directly.** Pod security rules block it in every
   namespace. A platform component that needs it is a named exception, read-only where
   possible, and approved by the owner. Without this block, lock 1 means nothing.
3. **One Unix user and group per service.** Its folder is closed to everyone else. This
   still protects the data if a folder is mounted by mistake.

The block is checked in warning mode in each namespace before it is enforced, because it
can stop workloads. An open folder is closed one service at a time, with a backup first,
because a wrong owner stops the service from starting.

Services do not share a volume. If one needs another's data, it asks that service, or
goes through the file app with its own login.

**Disk space is not limited.** Services ask for what they expect to need, and share the
whole 1.2 TB. Nothing stops one from using more than it asked for. One alert at 80% full
gives time to deal with a shortage.

**The file area** is one volume that only Copyparty mounts:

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
  stored hashed and follow the [secrets decision](../../cicd/ADR/00005-secrets.md). Access
  rules live in Git without them.
- Share links are off.
- Copyparty's log goes to the cluster's normal logs.
- Opening the page wakes worker 02, through a gateway on the control plane node.

**Phone.** The web page browses, uploads, and shows photos and video. Copyparty also has
an Android app and iPhone upload shortcuts. WebDAV and SFTP apps can connect, but not
through the web gateway, so worker 02 must already be awake. There is no automatic backup
or two-way sync from the phone. If that is wanted later, OpenCloud is looked at again.

**Backup.** The file area is copied off the machine, encrypted, because worker 02 may
never hold the only copy of important data. Each service decides on its own backup.

**Trial and checks.** Copyparty is used only after a trial. The design works when:

1. A test container cannot mount the disk directly.
2. A container with the wrong user ID cannot read another service's folder.
3. The alert arrives when the disk is 80% full.
4. An agent's login cannot open anything outside its folder over the web, WebDAV or
   SFTP, including through a link inside its folder.
5. Without signing in, nothing can be listed, read or written.
6. No login can find a service volume.
7. On the owner's phone: browse, upload photos, and play a video.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Unix groups on one shared folder | Familiar | One wrong permission exposes everything |
| Network drive (NFS) | Easy to share | Basic NFS trusts the user ID it is given |
| S3-style storage in the cluster | Keys and rules per service | One more service to run. Later, if services must share many files |
| OpenFGA | Very detailed rules | Only answers the question, so the app has to ask every time, and it cannot protect a mounted folder. Fits an app of our own with detailed sharing |
| SFTPGo | Permissions per folder, groups and quotas, SFTP and WebDAV | Mostly for managing several people. Chosen if several people need private folders |
| OpenCloud | Closest to Google Drive: shared spaces, desktop and phone apps | A bigger system, and its Kubernetes chart is listed as paid. Chosen if automatic phone backup or two-way sync is wanted |
| FileBrowser Quantum | Nicest for browsing: fast search, thumbnails, previews | Repeated flaws let users get past folder rules, and keeping them inside is the app's main job. Access is open unless a setting is changed, and there is no SFTP |
| Nextcloud | Many apps, team folders | Heaviest, needs a proper database, and has more to patch |
| Filestash | Attractive page over existing storage | Single sign-on and roles are listed under the paid plan |
| FileBrowser | Well known | Archived |

## Consequences

- One more service to run and back up on worker 02. Its security updates are applied
  promptly.
- The first visit after a sleep takes several minutes.
- iPhone photos and videos in Apple's own formats (HEIC and HEVC) get no previews,
  because Copyparty's official image leaves those out. The files are still stored and can
  be downloaded.
- Copyparty has a busy interface, no two-way sync and mostly one developer.
- No two-factor sign-in was found in Copyparty. Tailscale is the second barrier.

## Open questions

- Should sign-in later use the Tailscale identity? Copyparty can accept one from a gateway
  in front of it.
