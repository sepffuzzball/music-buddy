# MusicBuddy operations guide

This guide is for the person running MusicBuddy: deploying it, watching it,
backing it up, upgrading it and understanding the release process. For use of
the web app, see [user-guide.md](user-guide.md). For the full environment
variable list, see [configuration.md](configuration.md). For Kubernetes
manifests and Pangolin routing, see [deploy/README.md](../deploy/README.md).

## Contents

- [Deployment overview](#deployment-overview)
- [Storage](#storage)
- [Secrets and configuration](#secrets-and-configuration)
- [Monitoring](#monitoring)
- [Logs](#logs)
- [Backups and restore](#backups-and-restore)
- [Upgrades and rollback](#upgrades-and-rollback)
- [Container registry access (CI-06)](#container-registry-access-ci-06)
- [Release process](#release-process)
- [Unverified live checks](#unverified-live-checks)
- [Related documents](#related-documents)

## Deployment overview

The deployable base lives in `deploy/`. Follow
[deploy/README.md](../deploy/README.md) for the complete setup: Kustomize
overlays, Secret examples, Pangolin paths, internal LAN exposure, Flux image
automation and security context.

The base contains:

- `musicbuddy-config` ConfigMap for `PUBLIC_BASE_URL`, `PLEX_ADMIN_IDS`,
  `PLEX_MEMBER_IDS`, `DEMO_MODE`, `LIBRARY_PATH`, `STAGING_PATH` and
  `TRUSTED_PROXY_IPS`.
- Reference to the `musicbuddy-secrets` Secret, which must provide
  `DATABASE_URL`, `APP_KEY`, `BOOTSTRAP_USERNAME` and `BOOTSTRAP_PASSWORD`.
  The base itself contains no Secret or credentials.
- One image, `ghcr.io/sepffuzzball/musicbuddy`, with entrypoint `musicbuddy`:
  init container `migrate` runs `migrate`, the web container runs `web`, and
  the worker container runs `worker`.
- Web Deployment with `RollingUpdate` (1 to 2 replicas), probes on `/healthz`
  and `/readyz`, and worker Deployment with one replica and `Recreate` so one
  scheduler leader holds the PostgreSQL advisory lock.
- A ClusterIP Service exposing port 80 to named port `http` (8080), plus an
  Ingress and optional Gateway API HTTPRoute examples.
- ReadWriteMany PVCs `musicbuddy-library` and `musicbuddy-staging`. Replace the
  placeholder storage class and sizes in an overlay.
- Non-root pods with read-only root filesystems, all capabilities dropped, a
  writable `/tmp` emptyDir, and UID/GID/fsGroup `1000` by default. Replace
  those with the shared library owner UID/GID so Plex and MusicBuddy can read
  and write each other's files.

The base only sets a subset of available settings. Add provider credentials
and other options from [configuration.md](configuration.md) to your overlay,
for example `TIDAL_CLIENT_ID`, `TIDAL_CLIENT_SECRET`, `PLEX_URL`,
`PLEX_TOKEN`, `LASTFM_API_KEY`, `LASTFM_API_SECRET`,
`LISTENBRAINZ_APP_TOKEN` and `METRICS_TOKEN`. Keep secret values in the
Secret or your secret delivery system, not in a committed ConfigMap.

`DEMO_MODE=true` uses in-memory fakes and sample data and makes no live
external calls. Keep it `false` for a real deployment.

Set `PUBLIC_BASE_URL` to the public Pangolin hostname. It is used for OAuth
and TIDAL redirects, same-origin checks, cookies and calendar links. Set
`TRUSTED_PROXY_IPS` to the Pangolin connector addresses so forwarded headers
are accepted only from them. See `deploy/README.md` for the Pangolin path and
bypass rules.

Typical first apply, after creating the namespace and configuring your secret:

```sh
kubectl create namespace musicbuddy
kubectl apply -n musicbuddy -k deploy
kubectl apply -f deploy/examples/external-secret.yaml
```

## Storage

MusicBuddy has three persistent or shared paths:

- **Library** (`LIBRARY_PATH`, `/library`): ReadWriteMany, shared read-write
  with Plex. This is the music library itself plus the `.recycle` folder. It
  must be on storage that supports working POSIX locks: the recycle folder
  serializes mutations with `fcntl.lockf`, which NFSv4 honors across clients.
  NFSv3 mounts without `lockd` are unsupported.
- **Staging** (`STAGING_PATH`, `/staging`): ReadWriteMany, mounted read-write
  by both web and worker. Web writes history import uploads there and the
  worker processes them; downloads in progress are assembled there. A
  ReadWriteOnce or pod-local volume is not enough.
- **Database**: the PostgreSQL 16 database and owning role supplied through
  `DATABASE_URL`. This is the only other persistent application state.

`/staging` is working space, not a backup target. Orphaned import uploads are
swept during import and relay jobs and on terminal job transitions; there is
no separate staging cleanup timer.

Use matching UID/GID and `fsGroup` on the pods and the library owner, and make
sure Plex can read files MusicBuddy writes and vice versa. `fsGroupChangePolicy:
OnRootMismatch` avoids a recursive chown on a large library. The worker needs
more memory than the web pod because ffmpeg, flac and rsgain run there.

### Network filesystems (SMB/NFS)

Run `musicbuddy fscheck` inside the worker pod to verify the mounts:

```sh
kubectl exec -n musicbuddy deploy/musicbuddy-worker -- musicbuddy fscheck
```

`fscheck` tests a temporary `.mb-fscheck-*` directory under the library and
staging paths and reports OK, FAIL or UNSUPPORTED for each operation. Pass a
path to check only that path. It exits non-zero when an operation publishing
requires will fail.

NFSv4.1 or newer is recommended. Export the library so files are owned by the
worker UID/GID, either with matching UID/GID or with
`all_squash,anonuid=<worker uid>,anongid=<worker gid>`.

SMB works with mount options `uid=<worker uid>,gid=<worker gid>,forceuid,forcegid,file_mode=0664,dir_mode=0775`
(for example in `csi-driver-smb` `mountOptions`). MusicBuddy copies file data
without preserving metadata and falls back to plain rename where `renameat2`
is unsupported. On network filesystems, album replacement is not a single
atomic swap: for a moment the old album folder is renamed aside to a hidden
`.mb-replace-*` folder, and it is recovered automatically after a crash. Hard
links fall back to copies.

## Secrets and configuration

The base Secret name is `musicbuddy-secrets`. Never commit real values.

- **`APP_KEY`**: Fernet key (32 url-safe base64-encoded bytes) used to
  encrypt provider tokens and settings at rest, including Plex, TIDAL,
  Last.fm and ListenBrainz tokens and Apprise URLs. It also signs CSRF tokens.
  There is no built-in key rotation command. **Do not change `APP_KEY`
  without re-encrypting stored values or planning to re-link accounts and
  re-enter Apprise URLs.** With a different key, stored tokens and settings
  cannot be decrypted and the app logs `APP_KEY cannot decrypt stored
  settings`. Generate a key with:

  ```sh
  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
  ```

- **`DATABASE_URL`**: PostgreSQL 16 connection URL for the provided database
  and owning role.
- **`BOOTSTRAP_USERNAME`** and **`BOOTSTRAP_PASSWORD`**: local bootstrap admin
  created on first startup only. The bootstrap login is disabled permanently
  once a Plex admin signs in successfully; Plex account sync alone does not
  disable it. Changing these values later does not change an existing database.
- **`METRICS_TOKEN`**: optional bearer token for `GET /metrics`. When set,
  Prometheus must send `Authorization: Bearer <token>` (otherwise `/metrics`
  returns 401). Leave it empty only if the endpoint is protected by other
  means. Configure the matching credential in your Prometheus setup.
- **Provider credentials**: TIDAL client ID/secret, Plex server URL/token and
  Last.fm/ListenBrainz credentials are read from the environment or appended
  to your overlay ConfigMap/Secret. Never log or commit them.

Back up the Secret values (especially `APP_KEY`) with the database; see
[Backups and restore](#backups-and-restore). Changing `APP_KEY` without the
old key makes the encrypted database values unrecoverable.

Settings validation errors redact input values, and secret values are
redacted in logs. See [configuration.md](configuration.md) for the complete
variable table and defaults.

## Monitoring

### Health endpoints

- **`GET /healthz`** (liveness): returns `{"status":"ok"}` from the event
  loop when the process is serving. It does not check the database or touch
  the worker thread pool, so a busy request pool does not fail liveness. The
  web Deployment probes it on the `http` port. Recommended liveness settings:
  `periodSeconds: 10` or more (the base uses 30), `timeoutSeconds: 5` and
  `failureThreshold: 3`.
- **`GET /readyz`** (readiness): checks the database and Alembic revision on
  a dedicated readiness connection pool (separate from request traffic),
  running in its own small executor with a 3-second timeout. It returns HTTP
  200 with `{"status":"ready","database":true,"migrations":true}` when the
  database is reachable and the Alembic revision matches this image's head.
  Otherwise it returns HTTP 503 with `status: "not ready"` and separate
  `database` and `migrations` booleans; a failed or timed-out check reports
  both false. In `DEMO_MODE` it reports ready without checking a database.
  Readiness works through PgBouncer and other connection poolers (no startup
  options are sent), and a failed check logs a warning explaining why it is
  not ready. Keep the readiness probe's `timeoutSeconds` above 3 seconds (for
  example 5) so the probe does not time out before the endpoint answers.
- **`GET /metrics`**: Prometheus text format. If `METRICS_TOKEN` is set,
  require `Authorization: Bearer <token>`; a missing or wrong token returns
  401 with `WWW-Authenticate: Bearer`. A database failure does not fail the
  HTTP scrape: it returns zero/empty database families and sets
  `musicbuddy_metrics_scrape_error` to `1`.

Database-backed metrics are computed with cheap aggregate queries and cached
for 15 seconds per process. Build and process metrics are always included.

### Web TIDAL requests

Web requests that need TIDAL (catalog search, artist TIDAL extras, adding an
artist and the re-sync preview) bound their waits instead of holding the
connection open. Provider and shared rate-limiter work gives up after about 5
seconds total, including retries; concurrent fetches of the same artist's
TIDAL extras wait up to 10 seconds for the per-artist lock. When the budget
expires or TIDAL is paused, the API returns HTTP 503 with `Retry-After` (for
example `TIDAL is busy, try again shortly` with `Retry-After: 5`, or `TIDAL
is paused until <time>` with the seconds remaining). The re-sync dialog shows
`TIDAL is busy right now` with `Try again`. The web layer releases its pooled
database connection before waiting on TIDAL.

### Probe failures

If liveness probes fail under load, the web event loop is not answering
requests. Slow or stuck TIDAL calls and a busy/slow database are the usual
causes. Check TIDAL and PostgreSQL latency and pod logs, and upgrade to this
version if the pod is on an older image whose web TIDAL calls and readiness
checks were not bounded. Keep liveness probes at a period of at least 10
seconds, timeout 5 seconds and failureThreshold 3; a failed liveness probe
restarts the pod, while readiness failures only remove it from the Service
during a rollout or database outage. In-process caches are bounded: Plex
avatars keep a 24-hour TTL in at most 512 entries and 32 MiB (oldest evicted
first), and per-artist TIDAL extras keep a 1-hour TTL in at most 256 entries.

### Metrics families

Build and process metrics:

- `musicbuddy_build_info{version}` - build version (the `VERSION` build arg
  and environment value).
- `process_start_time_seconds`, `process_uptime_seconds`,
  `process_cpu_seconds_total`, `process_resident_memory_bytes` - process-level
  metrics.

Database-backed metrics:

- `musicbuddy_jobs{kind,status}` - queue depth by job kind and status
  (`queued`, `running`, `pending_approval`, `paused`).
- `musicbuddy_job_duration_seconds` - histogram of finished job runs in the
  last 24 hours by `kind` (`_bucket`, `_sum`, `_count`).
- `musicbuddy_job_failures_24h{kind}` - failed job runs in the last 24 hours
  by kind.
- `musicbuddy_downloads_completed_24h` - completed download jobs in the last
  24 hours. The scheduler prunes the oldest `done` and `cancelled` jobs by
  finish time to the latest 1000 globally in batches at most every 10 minutes,
  always keeping cancelled downloads (they may be needed to recover partially
  replaced albums) and keeping failed, rejected, active, waiting-approval and
  recovery jobs; run-based metrics and download history reflect the retained
  jobs.
- `musicbuddy_tracks_downloaded_today{provider}` and
  `musicbuddy_bytes_downloaded_today{provider}` - today's usage in the
  configured time zone.
- `musicbuddy_provider_consecutive_429{provider}` - consecutive HTTP 429
  responses per provider.
- `musicbuddy_provider_blocked{provider}` - 1 when a provider is backed off
  or paused, else 0.
- `musicbuddy_provider_blocked_until_seconds{provider}` - seconds until the
  current block ends, or 0.
- `musicbuddy_link_up{link}` - core link state: `tidal_download` is 1 when a
  shared TIDAL download link is stored, and `plex` is 1 when a Plex webhook
  URL is stored. Per-user links are also counted by `link` and `status`:
  `tidal_personal`, `lastfm` and `listenbrainz`, each with `linked` and
  `unlinked`.
- `musicbuddy_relay_outbox{target,state}` - relay outbox rows by target and
  state.
- `musicbuddy_notifications_pending` - pending notification outbox rows.
- `musicbuddy_review_items_open{kind}` - open review items by kind when the
  review table exists.
- `musicbuddy_metrics_scrape_error` - 1 when the last database scrape failed,
  else 0. A database error never fails the scrape.

`deploy/examples/servicemonitor.yaml` scrapes the web Service on port `http`
at `/metrics` every 30 seconds with a 10 second timeout. If Prometheus needs
the optional bearer token, wire the `musicbuddy-secrets` key `METRICS_TOKEN`
into the ServiceMonitor's authorization settings. `deploy/examples/prometheus-rules.yaml`
contains the example alerts below; adjust the `job="musicbuddy"` selector if
your ServiceMonitor release relabels jobs.

### Example alerts and what to do

| Alert | Rule | Meaning and first response |
| --- | --- | --- |
| `MusicBuddyDown` (critical, 5m) | `absent(up{job="musicbuddy"}) or up{job="musicbuddy"} == 0` | The scrape target is absent or down. Check `kubectl get pods -n musicbuddy`, pod events and `kubectl logs` for web; check `/healthz` directly and verify the ServiceMonitor/service labels. |
| `TidalBlocked` (warning, 30m) | `musicbuddy_provider_blocked{provider="tidal"} == 1` | TIDAL has been backed off or paused for over 30 minutes. Check the `Jobs` page Providers row and `musicbuddy_provider_blocked_until_seconds`; look for HTTP 429/rate-limit errors in worker logs. Wait for the backoff to end, or reduce request rate, burst and daily caps. |
| `Tidal429Streak` (warning, 5m) | `musicbuddy_provider_consecutive_429{provider="tidal"} >= 2` | TIDAL is returning repeated HTTP 429 responses and may pause soon. Reduce `TIDAL` requests per second, `TIDAL burst` or daily caps, or increase pauses between tracks/albums. After 3 consecutive 429s the limiter pauses TIDAL for 6 hours and sends admins `TIDAL paused after repeated 429s`. |
| `JobsFailing` (warning, 15m) | `musicbuddy_job_failures_24h > 5` | More than 5 failed runs in 24 hours for a job kind. Check `Jobs` and `Downloads` > `Failed` for errors and retry; inspect worker logs, provider links, disk space and staging/library mounts. |
| `QueueStuck` (warning, 6h) | queued jobs > 0 and `musicbuddy_downloads_completed_24h == 0`, unless TIDAL is blocked | Queued work has not completed for 6 hours while TIDAL is not blocked. Check `Jobs` guards: quiet hours, free disk below the pause threshold, daily track/data caps, queue depth, and whether the shared TIDAL download account is linked. Check the worker is running and inspect its logs. |
| `LinkDown` (warning, 30m) | `musicbuddy_link_up{link=~"tidal_download|plex"} == 0` | The shared TIDAL download link or Plex webhook URL is missing for 30 minutes. Re-link the shared TIDAL account in `Settings` > `TIDAL`, or create the Plex webhook URL in `Settings` > `Plex` and update Plex Webhooks. The hourly `Link health` job also pings TIDAL, Plex and MusicBrainz and sends admins `<label> link failed` (for example `TIDAL link failed` or `Plex link failed`); check logs for connectivity errors if links are stored but checks fail. |
| `MetricsScrapeError` (warning, 5m) | `musicbuddy_metrics_scrape_error == 1` | The metrics database query failed. Check `/readyz`, PostgreSQL availability and credentials, and web logs. The endpoint is still returning metrics with `musicbuddy_metrics_scrape_error` set to 1. |

The alert rules use these exact `for` durations and severities in
`deploy/examples/prometheus-rules.yaml`. Adjust thresholds only after
accounting for your household's size and download volume.

## Logs

`LOG_FORMAT` applies to `web`, `worker` and `migrate`:

- **`LOG_FORMAT=json`** (default): one JSON object per line with `ts`
  (RFC3339 UTC), `level`, `logger`, `msg`, extra fields, and `exc` for
  tracebacks. Uvicorn access lines are JSON with `method`, `path` (query
  string stripped and Plex webhook secrets redacted), `status`, `duration_ms`
  and `client`.
- **`LOG_FORMAT=text`**: human-readable formatters with secret redaction.

Secrets are redacted in both formats. The deployed containers write to
stdout/stderr, so collect logs through your cluster's normal logging stack.
Useful commands:

```sh
kubectl logs -n musicbuddy deployment/musicbuddy-web
kubectl logs -n musicbuddy deployment/musicbuddy-worker
kubectl logs -n musicbuddy pod/<web-pod> -c migrate
```

The web pod also logs migration output from its init container. The worker
logs scheduler ticks, job dispatch and job failures.

## Backups and restore

No backup tool is shipped in the repository; schedule backups externally or
with a Kubernetes CronJob. Back up these items together:

1. **PostgreSQL**: all application state, including users, sessions, library
   metadata, jobs, listens, settings, and encrypted provider tokens.
2. **`APP_KEY` and other Secret/ConfigMap values**: keep `APP_KEY` with the
   database backup. A database dump without its matching `APP_KEY` cannot
   decrypt stored tokens or Apprise URLs. Also retain `musicbuddy-config` and
   the secret delivery configuration for the public URL, allowlists and
   provider credentials.
3. **The music library** (`/library`): the music files are the library, plus
   the `.recycle` folder. Back it up with a filesystem snapshot or file-level
   copy that preserves the shared-ownership layout. Restore the files to the
   same expected path or adjust `LIBRARY_PATH`/mounts accordingly.
4. **Optional**: `/staging` is working space and is not needed for recovery.
   Any in-flight uploads or downloads in it are lost.

Recommended Postgres schedule: a daily `pg_dump` in custom format during a
low-activity period (for example off-hours in the configured time zone), with
at least 7 daily and 4 weekly copies retained, and an extra dump before every
upgrade or key change. Keep the dump and the matching `APP_KEY` backup
together, and test a restore periodically. Take the database dump and library
snapshot close together so they describe the same point in time.

Example custom-format dump:

```sh
pg_dump "$DATABASE_URL" --format=custom --file="musicbuddy-$(date +%Y%m%d).dump"
```

### Restore steps

1. Stop writes: scale the web and worker Deployments to zero (or stop the
   processes), for example:

   ```sh
   kubectl scale deployment/musicbuddy-web deployment/musicbuddy-worker \
     -n musicbuddy --replicas=0
   ```

2. Restore PostgreSQL 16 to a database/role owned by MusicBuddy. If restoring
   into a fresh database, create the database and role first. Then load the
   custom dump:

   ```sh
   pg_restore --clean --if-exists --no-owner \
     --dbname="$DATABASE_URL" musicbuddy-YYYYMMDD.dump
   ```

3. Restore the same `APP_KEY` (and other Secret/ConfigMap values) used by
   that database. Do not generate a new key unless you intend to re-link
   accounts and re-enter provider credentials and Apprise URLs.
4. Restore the library files to the library volume and ensure the pod UID/GID
   and Plex can read and write them. Include `.recycle` if you want recycled
   files back.
5. Start the web and worker Deployments with the intended image. The init
   container runs `migrate`, and web/worker startup also applies migrations
   under the PostgreSQL advisory lock, so a dump from an older version is
   migrated forward to the current image. If the dump is from a newer schema
   than the image, see [Upgrades and rollback](#upgrades-and-rollback).
6. Verify `GET /readyz` reports `database: true` and `migrations: true`, then
   sign in with Plex, check the library, and confirm a `/metrics` scrape. Check
   logs for decryption or migration errors.

## Upgrades and rollback

Every merge to `main` runs CI, computes the next version, pushes a Git tag and
GitHub Release, and publishes a multi-arch image to GHCR. Flux image
automation in the fleet repo detects the new full `X.Y.Z` tag and rewrites the
marked image lines; the cluster then rolls out the new image. The web pod
uses `RollingUpdate` (up to 2 replicas), while the worker uses `Recreate`
with one replica.

### Migrations

- Both Deployments have a `migrate` init container that runs `musicbuddy
  migrate` before the app container starts.
- Web startup (`create_app`) and worker startup also run migrations before
  serving or dispatching jobs.
- Migrations run under a PostgreSQL session-level advisory lock with key
  `727274` (`MIGRATION_LOCK_KEY`), so concurrent init containers and startup
  calls serialize. A process waits up to `MIGRATION_LOCK_TIMEOUT_S` seconds
  (default 600) for the lock before failing with a retry message. The queue
  schema is applied by revision `0002_queue`; other revisions run in order
  through `0018_user_avatar` (the current migration head).
- Revision `0014_m5_perf` builds its indexes concurrently with
  `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, so it does not block writers. It
  can take longer on large `listens` tables, and it is safe to re-run: a valid
  index already present is kept, while an invalid index left by an interrupted
  concurrent build is dropped and rebuilt. Its downgrade also drops the
  indexes concurrently.
- Revision `0015_m5_stats` also builds its indexes concurrently with
  `CREATE INDEX CONCURRENTLY IF NOT EXISTS` and is safe to re-run in the same
  way. It adds expression and GIN indexes on `tracks.extra` for the Plex
  rating key and alias lookups, plus narrower covering indexes on `listens`
  for listening statistics. Its downgrade drops those indexes concurrently.
- Revision `0016_m5_verify` adds `albums.verify_attempted_at` so the nightly
  metadata verification check retries unreadable albums at the back of the
  queue instead of repeatedly selecting them first. Its downgrade drops the
  column.
- Revision `0017_plex_login` adds `users.plex_login_granted` so admin login
  grants stay separate from Plex profile and role state. Its downgrade drops
  the column, so explicit member login grants are lost.
- Revision `0018_user_avatar` adds nullable `users.plex_thumb` to store each
  user's plex.tv avatar URL. Its downgrade drops the column, so stored avatar
  URLs are lost and avatars fall back to initials until people sign in or Plex
  account sync runs again.
- `GET /readyz` returns 200 only when the database is reachable and the
  current Alembic revision equals the image's head. During a rollout, watch
  readiness and the init container logs:

  ```sh
  kubectl rollout status -n musicbuddy deployment/musicbuddy-web
  kubectl rollout status -n musicbuddy deployment/musicbuddy-worker
  kubectl logs -n musicbuddy deployment/musicbuddy-web -c migrate
  ```

Take a database dump and confirm the `APP_KEY` backup before an upgrade.
Rolling back by restoring that backup is the safest option because Alembic
downgrades can drop data.

### Rollback steps and caveats

A code rollback means running the previous image against a schema it expects:

1. Take a fresh database dump before changing anything.
2. Point the Deployments (or the Flux image policy/overlay) back to the
   previous image tag. Avoid `latest`; use the full `X.Y.Z` tag or an
   immutable `sha-<short>` tag.
3. Check whether the new image applied migrations beyond the previous image's
   schema. If so, downgrade the database to the revision matching the older
   image using the current (newer) image's Alembic scripts. There is no
   `musicbuddy` CLI downgrade subcommand; run Alembic directly with
   `DATABASE_URL` set. From the repository:

   ```sh
   cd backend
   DATABASE_URL="$DATABASE_URL" uv run alembic -c alembic.ini downgrade <revision>
   ```

   Or with the image, overriding its entrypoint (the image venv has Alembic):

   ```sh
   docker run --rm \
     -e DATABASE_URL="$DATABASE_URL" \
     --entrypoint /app/.venv/bin/alembic \
     ghcr.io/sepffuzzball/musicbuddy:<current-version> \
     -c /app/alembic.ini downgrade <revision>
   ```

   Use `alembic history` and the previous release's migration head to choose
   `<revision>`; if more than one revision was applied, downgrade step by
   step or pass the older revision.

4. Start the previous image and check `GET /readyz` reports migrations true.

Downgrade caveats:

- Every revision from `0001_initial` through `0018_user_avatar` has a `downgrade()`,
  but downgrades are destructive for the data added by that revision. Read
  the target revision's `downgrade()` before running it.
- `0018_user_avatar` drops `users.plex_thumb`, so stored Plex avatar URLs are
  lost until `Plex accounts sync` or a person's next Plex sign-in restores
  them.
- `0017_plex_login` drops `users.plex_login_granted`, so member Plex login
  grants made on `Users` must be granted again after re-upgrading.
- `0013_m5` drops `review_items` and `albums.verified_at`, maps the newer
  themes back to old values (`tokyo-night-day` and `catppuccin-latte` become
  `light`; the other added themes become `dark`) and restores the old theme
  check constraint. Users lose their chosen new theme.
- `0011_m4` drops recommendations, discovery preferences, feedback, auto-add
  records and the similar-artist cache. `0012_m4_aliases` drops recommendation
  aliases.
- `0010_m3_fixes` drops `listen_observations`, its index, and
  `plex_accounts.mapping`; observation and mapping data is lost. It does not
  remove the listens themselves.
- `0009_m3` drops listens, Plex accounts, playback sessions, now-playing and
  relay outbox data. `0008_outbox_dest` drops notification delivery state and
  `0007_m2_r2` drops usage-ledger dedupe keys and notification retry fields.
- `0002_queue` drops the Procrastinate queue tables, functions and types, so
  queued jobs are lost. `0001_initial` drops users, sessions and app state.
- Older images may not understand newer additive columns, but do not rely on
  that: roll back the schema to the matching revision first, or restore the
  pre-upgrade database dump instead of downgrading.

## Container registry access (CI-06)

The GHCR package is `ghcr.io/sepffuzzball/musicbuddy`. Either make the package
public or provide an image pull secret to the cluster. With a public package,
no cluster secret is needed.

If the package is private, create a `docker-registry` Secret in the
MusicBuddy namespace. Use a GitHub username and a token allowed to read
packages (for a classic personal access token, scope `read:packages`):

```sh
kubectl create secret docker-registry ghcr-pull \
  --namespace musicbuddy \
  --docker-server=ghcr.io \
  --docker-username='<github-username>' \
  --docker-password='<github-token>' \
  --dry-run=client -o yaml > ghcr-pull-secret.yaml
kubectl apply -f ghcr-pull-secret.yaml
```

Then add `imagePullSecrets` to both Deployment pod specs (`web` and `worker`;
init containers use the pod's pull secrets too). In a GitOps overlay, add to
both manifests:

```yaml
spec:
  template:
    spec:
      imagePullSecrets:
        - name: ghcr-pull
```

For a direct patch of the base Deployments:

```sh
kubectl patch deployment/musicbuddy-web -n musicbuddy --type=merge \
  -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"ghcr-pull"}]}}}}'
kubectl patch deployment/musicbuddy-worker -n musicbuddy --type=merge \
  -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"ghcr-pull"}]}}}}'
```

If Flux is watching a private package, its `ImageRepository` in the fleet
repo also needs registry credentials; the `examples/flux.yaml` example shows
a public-image configuration.

## Release process

Releases follow Conventional Commits and use the version script in
`.github/scripts/version.py` and the workflow in
`.github/workflows/release.yml`.

- Commit messages and PR descriptions must include requirement IDs in the
  body, per `AGENTS.md`. The release version is derived from commits since
  the last `vX.Y.Z` tag.
- No previous canonical tag starts at `0.1.0`.
- A commit with `!` after the type/scope (for example `feat!:`) or a
  `BREAKING CHANGE:` / `BREAKING-CHANGE:` footer bumps the major version.
- A `feat` commit bumps the minor version.
- Everything else (`fix`, `docs`, `chore`, merges and so on) bumps the patch
  version.
- Re-running the workflow at the same commit reuses an existing tag at HEAD.
  If a computed tag already exists at a different commit, the release job
  fails instead of moving it.
- Pushing to `main` runs the release workflow in concurrency group
  `release-main`: CI, then version calculation, then an annotated `vX.Y.Z` tag
  and GitHub Release with generated notes, then the Buildx image build.
- The image builds for `linux/amd64` and `linux/arm64`, adds OCI source,
  revision and version labels, and attaches provenance and an SBOM. It
  publishes the full `X.Y.Z` tag and `sha-<short>`; a current latest release
  also gets `X.Y` and `latest`. A rerun of an older release publishes only its
  immutable tags.
- Flux image automation requires Flux 2.7 or later for the
  `image.toolkit.fluxcd.io/v1` API. See `deploy/README.md` and
  `deploy/examples/flux.yaml`.

The version lives only in git tags; the pipeline does not commit back to
`main`. As recorded in [milestones.md](milestones.md), a live merge-to-main
tag, GitHub Release, GHCR image and Flux tag bump have not yet been claimed at
the time of writing.

### Version 1.0.0

The M5 roadmap gate is 30 days running without a TIDAL rate-limit lockout,
then tag `v1.0.0` with a `feat!:` commit. After 30 days without a lockout,
merge a commit whose subject uses `feat!:` (for example `feat!: release 1.0`)
with the requirement IDs in its body. The version script treats `!` as a
major bump, so from a 0.x tag it computes `v1.0.0`; the workflow creates the
tag, GitHub Release and image. If the commit has a `BREAKING CHANGE:` footer
instead of `!`, it also counts as a major bump.

## Unverified live checks

Treat these as needing confirmation against live services, not as settled
facts:

- The 30-day TIDAL lockout run, and therefore the `v1.0.0` gate, has not
  happened yet.
- Live Plex sign-in, a real cluster apply, a merge-to-main tag/GitHub
  Release/GHCR image push, and Flux tag automation are pending (see
  [milestones.md](milestones.md)).
- ListenBrainz Labs similar-artists algorithm name and response shape are
  unverified. `LISTENBRAINZ_SIMILAR_ALGORITHM` is configurable and the parsing
  is defensive, but confirm the live response during testing.
- The TIDAL CDN host allowlist (`audio.tidal.com`, `resources.tidal.com`) was
  derived from tidalapi source, not observed traffic; confirm it during live
  testing.
- Plex webhook `media.stop` may omit a playback position; partial plays may
  then rely on `media.scrobble` and Plex history polling.
- TIDAL similar-artist responses have no similarity score; the server derives
  one from list position.
- Last.fm similar-artist/tag calls and ListenBrainz Labs token auth with a
  real key are unverified until tested live.
- The demo art in `frontend/public/art/` is original generated placeholder art
  (see `frontend/public/art/CREDITS.md`).

## Related documents

- [deploy/README.md](../deploy/README.md): Kubernetes base, Secret examples,
  storage, security context, Pangolin, Flux and offline verification.
- [configuration.md](configuration.md): environment variables, defaults,
  Plex sign-in flow, sessions/CSRF, CLI commands, endpoints, logging and
  metrics.
- [user-guide.md](user-guide.md): household member and admin guide to the web
  app.
- [milestones.md](milestones.md): milestone gates, local verification records
  and pending live checks.
- [REQUIREMENTS.md](REQUIREMENTS.md): full requirements, CI/CD, deployment,
  risks and open questions.
- `deploy/examples/servicemonitor.yaml`,
  `deploy/examples/prometheus-rules.yaml` and `deploy/examples/flux.yaml`:
  monitoring and image automation examples.
