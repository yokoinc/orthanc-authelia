# ORTHANC-AUTHELIA

A complete PACS for small and medium healthcare structures: Orthanc for the
DICOM store, Authelia for single sign-on, OHIF for viewing, and a purpose-built
auth-service that adds an **administration panel** and **time-limited sharing
links** for people outside the organisation.

**Platform**: x86-64 Linux only.

## The idea

Everything is administered **from the browser**. You are never expected to open
Authelia's YAML, hand-edit a user database, or restart a container to make an
account exist.

Concretely, once the stack is up:

| You want to | You do |
|---|---|
| Create, rename, disable or delete a user | Admin panel, *Users* tab |
| Change someone's password | Admin panel, *Users* tab |
| Change an Orthanc setting | Admin panel, *Orthanc configuration* tab |
| Declare a DICOM modality | Admin panel, *Devices* tab |
| Change the public address | Admin panel, *Session* tab |
| Take or restore a configuration backup | Admin panel, *Backups* tab |
| See who did what | Admin panel, *Audit log* tab |
| Check that everything is alive | Admin panel, *Health* tab |

Authelia reloads its user database from disk within a second (`watch: true`),
so a user created in the panel can log in immediately. **No restart.**

Shell scripts still exist, but only as rescue paths for when the panel itself
is unreachable — see [Rescue paths](#rescue-paths).

## Stack

| Component | Image | Version |
|-----------|-------|---------|
| Orthanc PACS | `orthancteam/orthanc` | `26.11.1` |
| Authelia | `authelia/authelia` | `4.39.20` |
| Redis | `redis` | `8.0-alpine` |
| Docker socket proxy | `tecnativa/docker-socket-proxy` | `0.1.2` |
| OHIF Viewer | `ghcr.io/yokoinc/orthanc-ohif` | `3.13.4-2` |
| Nginx | `ghcr.io/yokoinc/orthanc-nginx` | `1.1.4` |
| Auth-Service | `ghcr.io/yokoinc/orthanc-auth-service` | `1.2.11` |

These are the versions pinned in `docker-compose.yml.example`. Keep this table
and that file in sync when bumping an image.

> **PostgreSQL is embedded** (`postgres:16-alpine`), and the DICOM images
> themselves are stored in it: the `orthanc_postgres_data` volume *is* the
> PACS. An installation that already runs its own PostgreSQL can use it instead
> — see the [Database Setup Guide](docs/DATABASE_SETUP.md).

> **No second factor.** Every `access_control` rule is `one_factor`, and no TOTP
> or WebAuthn credential is registered. The password is the only barrier, which
> is why the zxcvbn policy and the tightened brute-force regulation matter. See
> [docs/EXPLOITATION.md](docs/EXPLOITATION.md).

## Architecture

```
                  ORTHANC-AUTHELIA - Dual Access Flow
                  ===================================

                             [ BROWSER ]
         Auth Access              │                Shares
        ┌─────────────────────────┴──────────────────────┐
        ▼                                                ▼
 https://pacs/...                          https://pacs/share/?token=xxxxx
        │                                                │
  ┌─────┴──────┐                                   ┌─────┴──────┐
  │ NGINX      │                                   │ NGINX      │
  └─────┬──────┘                                   └─────┬──────┘
        │ auth_request                                   │ direct
        ▼                                                ▼
┌───────────────────┐                          ┌────────────────────┐
│ Authelia          │ ----────> REDIS <─────── │ Auth-Service       │
│ (SSO, 1 factor)   │                          │ (token validation) │
└───────────────────┘                          └────────────────────┘
        │                                                │
        ▼                                                ▼
 ┌──────────────┐                              ┌────────────────────┐
 │ Orthanc      │ <─── Authorization Plugin ───┤ • OHIF Viewer      │
 │ + OHIF       │                              │ • Limited access   │
 └──────────────┘                              │ • Token expiry     │
                                               └────────────────────┘
```

Two ways in, and only two:

1. **A session.** Browser → Authelia → session cookie → access decided by the
   user's group.
2. **A share link.** `?token=…` → auth-service validates it → access limited to
   one study, with an expiry date and a usage quota. No account needed.

## Quick start

### Prerequisites

- Docker Engine 20.10+ and Docker Compose 2.0+
- `bash` and `openssl` — on **Windows**, Docker Desktop plus Git for Windows,
  and run everything from **Git Bash**
- 4 GB RAM minimum, 8 GB recommended

Nothing else: the database, the secrets and the certificate are all created
for you.

### Two steps

```bash
git clone https://github.com/yokoinc/orthanc-authelia.git
cd orthanc-authelia
./bootstrap.sh
```

`bootstrap.sh` asks three questions, four for a PACS on the Internet without
Cloudflare:

1. **the domain name** this PACS answers on — press Enter for `pacs.localhost`,
   local and, unlike plain `localhost`, carrying the dot Authelia requires of a
   session cookie domain;
2. **Cloudflare**, optional — paste an API token and the tunnel, its routing and
   the DNS record are created for you, so the PACS is reachable on the Internet
   with a real certificate and no port open on the router (see
   [Cloudflare Tunnel](docs/CLOUDFLARE_TUNNEL.md)); press Enter to skip;
3. **the HTTPS port** of this machine, asked only without a tunnel — Enter for
   `30443`;
4. **a reverse proxy** in front of this machine (Synology, Nginx Proxy Manager,
   Traefik…), asked only for a name of your own on another port than 443 — `y`
   leaves the port out of the address, as people type it.

It then generates every secret
(PostgreSQL included), writes `.env`, `docker-compose.yml` and the Authelia and
Orthanc configurations, creates the directories the panel writes to, and sets
the file permissions on everything holding a secret. It refuses to overwrite an
existing installation unless given `--force`.

It then starts the stack itself and waits for every service to be ready — the
first run pulls the images and PostgreSQL initialises its volume, so it takes a
few minutes. Nothing else to type: it ends on the address of the setup wizard,
which creates the first administrator:

```
https://pacs.localhost:30443/auth/setup
```

Use the address `bootstrap.sh` printed — by default `pacs.localhost`, not
`localhost`: the login session is bound to that name. The certificate is
self-signed at this point, so accept the browser warning.
The wizard closes itself permanently once an administrator exists — it cannot
be used to create a second one.

That is the whole installation. The time zone is `TZ` in `.env`. The domain is
changed in the admin panel, *Session* tab, never in `.env` alone: Authelia's
configuration holds it too. For the language, see
[Interface language](#interface-language).

### Starting over

This deletes the volumes, **the PostgreSQL one included — every stored image
goes with it**, along with the accounts and the secrets. Only for a test
installation.

```bash
./scripts/reset-install.sh
./bootstrap.sh
```

Deleting these files by hand does not work, and fails in a way that is easy to
miss: at startup Authelia takes over its own configuration directory
(`root`, `drwx------`), so `rm` refuses in the middle of an otherwise
successful command. The installation then looks erased while the previous
administrator account is still there — the setup wizard stays closed (404)
with no account left to sign in with. The script deletes what it cannot reach
through a throwaway container, and checks the result.

## Interface language

Each person gets the interface in their own browser's language, when a
translation exists: setup wizard, administration panel, share pages, the menu
entries added to Orthanc Explorer 2, and the messages the server sends back.

- The **administration panel** has a language selector in its header. It
  applies to that browser only, and OHIF follows the same choice.
- A browser whose language has no translation gets the **installation
  default**: the language the setup wizard was completed in, otherwise
  `LANGUAGE` in `.env` (set by `bootstrap.sh` from the system locale),
  otherwise English.

English and French ship with the project. Orthanc Explorer 2 and OHIF keep
their own language settings.

### Adding a language

A language is a single file, and nothing in the code lists languages: the
service discovers what is present.

1. Copy `services/auth-service/sources/translations/en.json` to
   `<code>.json` — `de.json`, `es.json`, `pt-br.json`.
2. Set `meta.name` to the language's own name (`Deutsch`, `Español`). That is
   what the selectors display.
3. Translate the values. Keep every key, and keep the `{variables}` exactly
   as they are: `{name}` must stay `{name}`.

The language then appears in the wizard and the panel. A key not yet
translated falls back to English, so a partial file is usable while you work
on it; the CI, however, requires a complete one.

To use it, either rebuild the auth-service image (the file is copied in), or
mount a directory holding **all** the language files and point the service at
it:

```yaml
  auth-service:
    volumes:
      - ./translations:/app/translations-local:ro
    environment:
      - I18N_DIR=/app/translations-local
```

Check it before opening a pull request:

```bash
docker run --rm --entrypoint sh -v "$PWD:/repo" -w /repo/services/auth-service/sources \
  ghcr.io/yokoinc/orthanc-auth-service:1.2.11 \
  -c 'pip install -q -r requirements-dev.txt && python -m pytest tests/test_i18n.py -q'
```

## Roles

Assigned per user in the panel. One group per account.

| Group | Can view and download | Can upload | Can share | Admin panel |
|---|---|---|---|---|
| `admin` | yes | yes | yes | yes |
| `doctor` | yes | yes | yes | no |
| `external` | yes | no | no | no |

`external` sees every study, like the other groups. To show someone a single
study, send them a share link rather than create an account.

`admin` additionally reaches the token manager and the setup surfaces; those
routes are denied to everyone else by Authelia itself, not merely hidden.
The Prometheus metrics endpoint (`/tools/metrics-prometheus`) is reserved to
`admin` as well, by Authelia and again by nginx: a signed-in `doctor` or
`external` is refused, an anonymous visitor is sent to the sign-in page.

## Access points

Default ports `30080` (HTTP) and `30443` (HTTPS): to change them, see
*Ports* in [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

| Address | What |
|---|---|
| `/` | Orthanc Explorer 2 — the main interface |
| `/ohif/` | OHIF viewer, the primary one |
| `/stone-webviewer/` | Stone Web Viewer |
| `/volview/` | VolView, 3D volumetric |
| `/auth/admin` | Administration panel (admin only) |
| `/auth/tokens/manage` | Share manager (admin only) |
| `/tools/metrics-prometheus` | Orthanc metrics for Prometheus (admin only) |
| `/share/?token=…` | A share link — no account needed |
| `/api-upload/instances` | Programmatic upload (see below) |

## Programmatic upload

A route for scripts and batch imports, such as the Windows import tool. It
bypasses Authelia — a script cannot complete an interactive login — and is
protected instead by **Cloudflare Access**: the client presents a service
token at Cloudflare's edge, and the signed assertion Cloudflare forwards is
verified again at the origin (issuer, audience, signature, expiry). Until the
team domain and audience are set in the admin panel, *Cloudflare Access* tab,
every programmatic upload is refused. Orthanc's anonymous profile on this route
only allows storing.

**Post to `/api-upload/instances`, never to `/instances`.** The latter is the
interface route: it sits behind Authelia, answers a programmatic POST with a
302 to the login page, and any client that follows redirects will read the
resulting 200 as a successful upload. A client that then deletes its local file
on success destroys data that never arrived. This is not hypothetical — it
happened here, and cost 186 files. Send `-MaximumRedirection 0` or the
equivalent, and treat any 3xx as a failure.

See [docs/EXPLOITATION.md](docs/EXPLOITATION.md) for the threat model, and
`tools/windows-dicom-import/` for a working client.

## Backups

The DICOM images live in PostgreSQL, so backing up the PACS means backing up the
database. `scripts/backup-postgres.sh`, scheduled every night, writes a
`pg_dump` of it to `data/postgres-backups/`, reads it back before accepting
it, and keeps the last three. It finds the database the way Orthanc does, from
`orthanc.json`; `--check` shows what it would dump without dumping.

Copy those dumps **off the machine** (HyperBackup, rsync, anything), and never
the live PostgreSQL files: copied while the database writes, they may not start
once restored. Scheduling, off-site copy and restore:
[docs/EXPLOITATION.md](docs/EXPLOITATION.md).

## Images

The three custom images are built and published by GitHub
(`.github/workflows/images.yml`) to `ghcr.io/yokoinc/`, at the versions
`docker-compose.yml.example` pins: bumping a tag there releases it, and a
version already published is never rebuilt. To build them yourself:

```bash
docker build -t your-registry/orthanc-auth-service:VERSION services/auth-service/sources
docker build -t your-registry/orthanc-nginx:VERSION services/nginx
docker build -t your-registry/orthanc-ohif:VERSION services/ohif/docker   # ~15 minutes
```

then point `docker-compose.yml` at your registry.

## Updating

### Automatically

`scripts/auto-update.sh` brings an installation to the last version that passed
every test on GitHub: files, image versions, restart, checks. If something no
longer answers, it goes back to the version that was running.

Update once by hand first (below), then run it once a night, as the user who
owns the directory. On a Synology, with the Task Scheduler:
[docs/EXPLOITATION.md](docs/EXPLOITATION.md). With cron, which mails what is
printed, so only when something needs you:

```
0 1 * * * out=$(/path/to/orthanc-authelia/scripts/auto-update.sh 2>&1) || echo "$out"
```

It leaves the rest to you, and says why: a new version of Orthanc, Authelia or
the database, VolView, a change in your configuration files. Every run leaves a
line in `data/auto-update/history`, and `scripts/auto-update.sh --check` says
what the next one would do.

Whoever can push to this repository can then run code on your machine: do not
schedule it if you would rather read each version first.

### By hand

`docker-compose.yml` is your own copy, which git never touches: the image
versions in it are changed by hand.

```bash
git pull --ff-only
# In docker-compose.yml, or docker-compose.override.yml if it sets them (it
# wins), take the auth-service image tag and IMAGE_VERSION from
# docker-compose.yml.example, then:
docker compose pull auth-service
sh scripts/apply.sh auth-service
```

Name the services whose tag changed, as here: `docker compose pull` alone also
fetches newer PostgreSQL and Redis builds, and restarts the database on them.
VolView's image is built on your machine: when `services/volview` changed,
`docker compose build volview`, then `sh scripts/apply.sh volview`.

1.2.10 needs both halves: the nginx files, which come with git, and the
auth-service image. It also compares group names whole. If your administrators
are in a group that is not called exactly `admin`, first set `ADMIN_GROUP` to
its name on auth-service; the two other groups must be called exactly `doctor`
and `external`.

1.2.11 needs both halves as well. Two things are yours to add, once, because
they live in files git never touches:

- **Rules for doctors and external accounts.** If they cannot open VolView,
  download a study or, for doctors, share one, Authelia refuses what Explorer 2
  asks for. In `services/authelia/config/configuration.yml` (root owns it: use
  `sudo`), copy the two rules on `-instant-link` from
  `authelia-configuration.yml.example`, with your domain instead of
  `${AUTHELIA_DOMAIN}`. Put them above the first `deny` or `bypass` rule on
  `/auth/`: Authelia stops at the first rule that matches. Then
  `sh scripts/apply.sh`.
- **The VolView service**, for an installation older than 16 December 2026:
  copy `volview` from `docker-compose.yml.example` to your `docker-compose.yml`,
  then `docker compose build volview` and `sh scripts/apply.sh volview`. Until
  then the PACS runs without VolView.

## Tests

```bash
docker build -t auth-service-test services/auth-service/sources
docker run --rm --entrypoint sh \
  -e AUTH_USERNAME=ci -e AUTH_PASSWORD=ci-password-1234 \
  -e ORTHANC_ADMIN_USER=ci -e ORTHANC_ADMIN_PASS=ci \
  -v "$PWD:/repo" -w /repo/services/auth-service/sources \
  auth-service-test \
  -c 'pip install -q -r requirements-dev.txt && python -m pytest tests/ -q'
```

The same suite, the image builds and the repository consistency checks run on
every push, together with an **end-to-end test of a fresh installation**:
`bootstrap.sh`, `docker compose up`, then a real browser runs the setup wizard,
signs in, goes through every panel tab, uploads a DICOM image and opens it in
OHIF, before the backup script, `apply.sh` and the automatic update run. See
`.github/workflows/tests.yml`.

To run it yourself, on a throwaway clone (it generates the configuration in
place and uses ports 30080/30443):

```bash
git clone https://github.com/yokoinc/orthanc-authelia.git e2e && cd e2e
bash tests/e2e/run.sh
```

## Documentation

- **[Operations](docs/EXPLOITATION.md)** — running it: backups, monitoring,
  route audit, cache traps, incidents and what they taught
- **[Configuration](docs/CONFIGURATION.md)** — complete variable reference
- **[SSL Setup](docs/SSL_SETUP.md)** — self-signed or your own certificate
- **[Database Setup](docs/DATABASE_SETUP.md)** — PostgreSQL configuration
- **[Troubleshooting](docs/TROUBLESHOOTING.md)** — common issues and solutions
- **[User Management](docs/AUTHELIA_USER_MANAGEMENT.md)** — groups and permissions
- **[Token Sharing](docs/TOKEN_SHARING.md)** — external sharing workflow
- **[Auth-Service](docs/AUTH_SERVICE.md)** — the service's internals
- **[Nginx](docs/NGINX_CONFIGURATION.md)** — which file does what, which address goes where
- **[Cloudflare Tunnel](docs/CLOUDFLARE_TUNNEL.md)** — exposure without opening a port

## Troubleshooting

```bash
docker compose ps                                  # is everything up
docker compose logs -f                             # follow the logs
docker exec orthanc-nginx ls -la /etc/nginx/ssl/   # certificates
```

| Symptom | Cause, usually |
|---|---|
| A user cannot log in | Check the account in the panel's *Users* tab — disabled, or wrong group. Authelia reloads on its own; restarting it changes nothing. |
| Everyone gets 401 at once | Authelia only reads `configuration.yml` at **startup**. If it was edited, check the container's start time before looking anywhere else. |
| Orthanc cannot reach PostgreSQL | `POSTGRES_PASSWORD` in `.env` no longer matches the one the volume was created with — it is only read when the volume is first initialised |
| Port conflict | Set another port in `.env`: see *Ports* in [docs/CONFIGURATION.md](docs/CONFIGURATION.md#ports) |
| SSL warning | Expected with a self-signed certificate |

See the [Troubleshooting Guide](docs/TROUBLESHOOTING.md), and
[Operations](docs/EXPLOITATION.md) for the incidents worth knowing about before
they happen to you.

## Rescue paths

For when the panel itself cannot be reached. Normal administration does not go
through these.

```bash
./manage-authelia-users.sh          # edit the user database directly
./scripts/reset-admin-password.sh   # reset an administrator's password
./scripts/apply.sh                  # redeploy and verify every route
./scripts/backup-postgres.sh        # dump PostgreSQL, then verify the dump
```

## Enabled Orthanc plugins

PostgreSQL (storage and index), DICOMweb, Authorization, Explorer 2, Stone Web
Viewer, VolView, Housekeeper, GDCM.

## Sources and acknowledgments

Built upon excellent open-source projects:

- **Orthanc PACS** — Sébastien Jodogne, UCLouvain — [orthanc-server.com](https://orthanc-server.com)
- **Authelia** — modern authentication server
- **OHIF Viewer** — Open Health Imaging Foundation
- **PostgreSQL** — high-performance database
- **Redis** — in-memory data store

Forked and enhanced by **yokoinc** for the open-source medical imaging community.
