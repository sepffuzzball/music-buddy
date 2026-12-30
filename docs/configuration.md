# Configuration

MusicBuddy is configured through environment variables. All settings are read at startup; see `.env.example` for example values. For household use see [user-guide.md](user-guide.md); for deploying and running the server, backups and upgrades see [operations.md](operations.md) and [deploy/README.md](../deploy/README.md).

## Environment variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DATABASE_URL` | Yes (unless `DEMO_MODE=true`) | - | PostgreSQL 16 connection URL, for example `postgresql://user:password@host:5432/musicbuddy`. Must start with `postgresql://`, `postgres://` or `postgresql+psycopg://`. |
| `MIGRATION_LOCK_TIMEOUT_S` | No | `600` | Seconds to wait for the PostgreSQL migration advisory lock before failing. Raise it if concurrent index builds on large tables take longer. |
| `APP_KEY` | Yes (unless `DEMO_MODE=true`) | - | Fernet key (32 url-safe base64-encoded bytes) used to encrypt Plex OAuth tokens, TIDAL token mappings, Last.fm and ListenBrainz relay secrets and Apprise URLs at rest, and to sign CSRF tokens. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. In `DEMO_MODE=true`, an empty value uses a built-in demo key. |
| `PUBLIC_BASE_URL` | No | `http://localhost:8080` | Public URL of MusicBuddy. Used for the Plex callback URL and for same-origin checks on mutating requests. The scheme/host must match the browser `Origin`. Non-loopback hosts must use `https://`; plain `http://` is allowed only for loopback hosts such as `localhost`, `127.0.0.1` and `[::1]`. |
| `BOOTSTRAP_USERNAME` | No | - | Username of the local bootstrap admin. Created on first startup together with `BOOTSTRAP_PASSWORD`, hashed with Argon2. |
| `BOOTSTRAP_PASSWORD` | No | - | Password of the local bootstrap admin. Read only on first startup; later changes require a fresh database. |
| `PLEX_ADMIN_IDS` | No | empty | Comma-separated numeric plex.tv account IDs that sign in as `admin` and may sign in without a Users grant. Configuration-managed, not editable on `Users`; only this variable grants admin. |
| `PLEX_MEMBER_IDS` | No | empty | Comma-separated numeric plex.tv account IDs that sign in as `member` and may sign in without a Users grant. Configuration-managed, not editable on `Users`. |
| `VERSION` | No | `0.0.0` | Version string returned by `GET /api/version` and included in `/metrics`. |
| `LOG_FORMAT` | No | `json` | Log output format for `web`, `worker` and `migrate`: `json` emits one JSON object per line, `text` uses the human-readable format. Secrets are redacted in both formats. |
| `METRICS_TOKEN` | No | empty | Optional bearer token for `GET /metrics`. When set, scrapes must send `Authorization: Bearer <token>`; empty allows unauthenticated scrapes. |
| `STATIC_DIR` | No | `../frontend/dist` | Directory with the built frontend. Relative paths are resolved from the backend working directory. The container sets this to `/app/static`. |
| `TRUSTED_PROXY_IPS` | No | empty | Comma-separated list of valid IP addresses or CIDR networks of trusted reverse proxies. When empty, uvicorn proxy header handling is disabled and `X-Forwarded-*` headers are ignored. |
| `DEMO_MODE` | No | `false` | Run with in-memory fakes and sample data. Explicitly enabled; no production database or external services are touched. |
| `LIBRARY_PATH` | No | `/library` | Filesystem path to the shared music library. |
| `STAGING_PATH` | No | `/staging` | Filesystem path for downloads in progress before placement and for history import uploads. Must be a ReadWriteMany volume shared by the web and worker pods: the web pod writes uploads here and the worker processes them. |
| `TIDAL_CLIENT_ID` | No | empty | TIDAL developer app client ID. |
| `TIDAL_CLIENT_SECRET` | No | empty | TIDAL developer app client secret. Never logged; keep out of version control. |
| `TIDAL_COUNTRY` | No | `US` | TIDAL market/country code. |
| `PLEX_URL` | No | empty | Plex server base URL. |
| `PLEX_TOKEN` | No | empty | Plex server token. Never logged; keep out of version control. |
| `PLEX_SECTION` | No | empty | Plex library section name or key to manage. |
| `PLEX_LIBRARY_PATH` | No | empty | Path of the music library as Plex sees it. Used for partial scans and confirmation when Plex mounts the shared library at a different path than `LIBRARY_PATH` (for example `/media/music` on Plex vs `/library` in the worker). Leave empty when both paths are the same. |
| `MUSICBRAINZ_URL` | No | `https://musicbrainz.org` | MusicBrainz API base URL. |
| `LASTFM_API_KEY` | No | empty | Last.fm API key used for per-user scrobble relays and Last.fm metadata calls. |
| `LASTFM_API_SECRET` | No | empty | Last.fm API secret used to sign relay requests. Never logged; keep out of version control. |
| `LISTENBRAINZ_URL` | No | `https://api.listenbrainz.org` | ListenBrainz API base URL used for fresh releases and listen relays. |
| `LISTENBRAINZ_LABS_URL` | No | `https://labs.api.listenbrainz.org` | ListenBrainz Labs base URL used for similar-artist discovery lookups. |
| `LISTENBRAINZ_SIMILAR_ALGORITHM` | No | `session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30` | ListenBrainz Labs similar-artists algorithm/dataset name. The default dataset name must be confirmed during live testing and may need updating. |
| `LISTENBRAINZ_APP_TOKEN` | No | empty | Optional ListenBrainz token sent as `Authorization: Token <token>` on Labs similar-artist requests. Never logged; keep out of version control. |
| `DOWNLOADS_ENABLED` | No | `false` | Allow actual downloads. Leave false in tests and `DEMO_MODE`. |
| `VITE_API_PROXY` | No | empty | Frontend Vite dev server only, not read by the backend. Run `npm run dev` from `frontend/` with this set to the backend URL (for example `http://localhost:8080`) to proxy `/api` and `/auth/plex/callback`. Leave empty for the in-browser fake demo. Set `PUBLIC_BASE_URL` to the frontend dev origin (for example `http://localhost:5173`) while using the proxy. Commented example in root `.env.example`. |

Settings validation errors redact input values so credentials and keys are not repeated in error output.

## Application settings

Environment variables configure the process at startup. All other settings are stored in the database and edited in the app under `Settings`: admins see the server settings cards, and every member can edit their own Discovery preferences. Admin server settings cards save on their own through `GET /api/settings` and `PATCH /api/settings`. `PATCH` replaces each nested group (`discovery`, `metadata`, `library`, `schedules`) whole, and `apprise_urls` is write-only: `GET` returns masked `scheme://***` entries and a save replaces the whole list. Per-member Discovery preferences are stored on the user and use `GET`/`PATCH /api/me/discovery-prefs` (admins use `/api/admin/users/{user_id}/discovery-prefs`).

| Area | Stored keys | Defaults | Where edited |
| --- | --- | --- | --- |
| Downloads & quality | `auto_download`, `standard_only`, `allow_lossy`, `download_concurrency`, `bandwidth_mb_s`, `daily_tracks`, `daily_gb`, `disk_min_free_pct`, `recycle_days`, `review_threshold` | Auto-download on; standard editions only off; lossy fallback off; 1 parallel download; 20 MB/s; 500 tracks and 25 GB per day; pause below 10% free disk; recycle 14 days; review threshold 0.9 | `Settings` > `Downloads & quality` (admin) |
| Rate limits | `musicbrainz_rps`, `lastfm_rps`, `tidal_rps`, `tidal_burst`, `track_pause_s`, `album_pause_s` | MusicBrainz 1.0 req/s; Last.fm 1.0 req/s; TIDAL 2.0 req/s with burst 5; 2-8 s between tracks; 30-90 s between albums. MusicBrainz throttles each HTTP attempt, including retries; metadata verify skips remaining MusicBrainz release lookups for the run after 5 consecutive MusicBrainz request failures (outages such as repeated 5xx or timeouts) and records a job warning; a not-found answer is a normal response and resets the count. | `Settings` > `Rate limits` (admin) |
| Quiet hours and time zone | `quiet_hours_start`, `quiet_hours_end`, `timezone` | Quiet hours off (`null`); `UTC` | `Settings` > `Quiet hours & time zone` (admin) |
| Schedules | `schedules` | See default schedules below | `Settings` > `Schedules` (admin) |
| Notifications | `apprise_urls` | Empty | `Settings` > `Notifications` (admin); the `Send test` button calls `POST /api/settings/notifications/test` |
| Singles policy | `singles_policy` | `replace` (or `keep_both`) | `Settings` > `Singles policy` (admin) |
| Metadata | `metadata` (`authority`, `autofix`, `nights`) | MusicBrainz for IDs and structure; TIDAL for availability, quality and explicit flags; artwork from TIDAL then Cover Art Archive; autofix IDs, explicit flag and artwork; verify the library over 7 nights | `Settings` > `Advanced` > `Metadata` (admin) |
| Library maintenance | `library` (`duplicates_policy`, `upgrades_enabled`) | Duplicates wait in Review (`review`); quality upgrades on | `Settings` > `Advanced` > `Library maintenance` (admin) |
| Discovery tuning | `discovery` | Source weights ListenBrainz 1.0, Last.fm 0.8, TIDAL 0.6; play half-life 30 days; listening window 90 days; 25 seeds; favorite weight 0.5; agreement boost 0.25; popularity damping 0.3 at a 100000-listener pivot; snooze 30 days; promote auto-adds after 5 plays; similar-artist cache 7 days; feed size 50 | `Settings` > `Advanced` > `Discovery tuning` (admin) |
| Per-member Discovery preferences | User rows, not server settings: `auto_add`, `min_score`, `weekly_cap`, plus read-only `needs_approval` | Auto-add off; minimum score 70; weekly cap 2 (0-20) | `Settings` > `Discovery` for your own; admins on `Users` for a member, or `GET`/`PATCH /api/me/discovery-prefs` and `/api/admin/users/{user_id}/discovery-prefs` |

Default schedules are five-field cron expressions evaluated in the configured time zone: `plex_poll` `*/10 * * * *`, `plex_accounts_sync` `15 3 * * *`, `plex_library_map` `45 3 * * *`, `listen_match` `*/30 * * * *`, `release_check` `0 */6 * * *`, `discovery` `0 3 * * *`, `discography_sync` `0 2 * * *`, `metadata_verify` `0 4 * * *`, `quality_scan` `0 5 * * 0`, `recycle_purge` `30 4 * * *` and `link_health` `0 * * * *`. A schedule tick for `quality_scan` enqueues both the quality scan and the duplicate scan.

## Deployment storage

- `/library` (`LIBRARY_PATH`) is a ReadWriteMany volume shared by the web and worker pods and by Plex.
- `/staging` (`STAGING_PATH`) must be a ReadWriteMany volume mounted read-write by both the web and worker pods. History import uploads are written by the web pod and processed by the worker pod, so a ReadWriteOnce or web-local path is not sufficient. The Kubernetes base uses the `musicbuddy-staging` ReadWriteMany PVC; use a storage class that supports RWX, such as NFS.
- Both pods run with a read-only root filesystem and matching non-root UID/GID (`1000` by default) and `fsGroup`, so both can write and delete files on the shared staging volume.

## Frontend dev server and proxy

- `npm run dev` must be started from `frontend/`. Vite loads its environment
  relative to that working directory, so export `VITE_API_PROXY` in that shell
  or put it in `frontend/.env`; the root `.env` is read by the backend, not
  automatically by Vite.
- With `VITE_API_PROXY` unset, Vite serves the standalone demo backed by
  in-browser fake data (`frontend/src/demo.ts`); it makes no backend or remote
  requests and is not the production app.
- With `VITE_API_PROXY` set to the backend URL, Vite proxies both `/api` and
  `/auth/plex/callback` to that backend so the browser stays on the frontend
  origin through login. Set the backend's `PUBLIC_BASE_URL` to that frontend
  origin so cookies and the `Origin` check match. The proxied Plex callback
  redirects back to `/` on the frontend.
- Production builds ignore `VITE_API_PROXY` and call the same-origin backend.
  A fresh production database shows empty states until real data exists; demo
  sample data appears only in the dev demo or `DEMO_MODE`.

## Bootstrap admin and Plex sign-in

- On first startup the environment-provided bootstrap admin is created with a salted Argon2 password hash. Seeding takes a PostgreSQL advisory transaction lock before reading the state row, so concurrent first starts still create exactly one admin even when the singleton row does not exist yet. The bootstrap row is locked while logging in so issuance cannot race with Plex admin cutover.
- Bootstrap login requires the CSRF token and matching origin like every mutation.
- The first successful Plex sign-in by an account in `PLEX_ADMIN_IDS` disables the bootstrap admin permanently, revokes all of its sessions and removes bootstrap login. Plex account sync alone does not disable it. Roles are never granted to the first Plex user automatically: only `PLEX_ADMIN_IDS` grants admin.
- Plex login is default-deny. An account can sign in when it is listed in `PLEX_ADMIN_IDS` or `PLEX_MEMBER_IDS` (configuration-managed and not editable on `Users`) or when an admin grants its profile on `Users` (`plex_login_granted`). Plex account sync provisions listening-only profiles for home and server-shared identities plus the verified owner, so profiles can exist before first sign-in.
- The Users page grants or revokes member login for Plex profiles. Env-eligible accounts report `login_access: configured` and cannot be toggled on Users; only `PLEX_ADMIN_IDS` grants admin. Revoking login clears the stored Plex token and revokes the member's sessions without deleting the profile, listens or recommendations. Grants persist independently of Plex shares.
- Existing Plex sessions re-check access and role on every request; a removed or unlinked account's sessions are revoked and a changed allowlist role or revoked grant takes effect immediately.

## Plex sign-in flow

- `POST /api/auth/plex` creates a strong PIN through `https://plex.tv/api/v2/pins?strong=true` and returns the Plex app authorization URL. A stable per-flow `X-Plex-Client-Identifier` and `X-Plex-Product: MusicBuddy` header are sent.
- The authorization state is a short-lived (10 minutes) one-use random token stored hashed in the database and bound to the browser with an HTTP-only cookie. `/auth/plex/callback` consumes it atomically, verifies the PIN with `GET /api/v2/pins/{id}` and the account with `GET /api/v2/user`, then redirects to `/`.
- The Plex token is encrypted with Fernet using `APP_KEY` before storage and is never returned by the API or logged.
- Storage uses the numeric plex.tv account ID, not the server-local account ID from webhooks and history. Plex account sync maps server-local accounts from Plex Home and server-shared identities plus the verified owner by unique name or username, provisions listening-only profiles for them, attributes earlier plays for existing unambiguous mappings, and preserves manual links and unlinks. Manual mappings win and are kept. Ambiguous names stay unmapped with a job warning; a unique but wrong name match attributes plays to that profile until an admin corrects it in Settings > Plex accounts. Guest account 0 is never auto-mapped, but an admin may map it manually and that mapping is preserved.
- In `DEMO_MODE=true`, `POST /api/auth/plex` returns the local URL `/` instead of sending the browser to `app.plex.tv`, and the callback redirects locally to `/`.

## Plex avatars

- Plex sign-in (`GET /api/v2/user`) and Plex account sync store the account's `thumb` URL in `users.plex_thumb`; migration `0018_user_avatar` adds the nullable column. A missing thumbnail does not clear an existing URL.
- `GET /api/users/{id}/avatar` serves the image itself so browsers never contact plex.tv. Only `https` URLs on `plex.tv` or its subdomains are fetched, and only public IPs are used; the response must be an image (`image/png`, `image/jpeg`, `image/gif` or `image/webp`) of at most 1 MB. Redirects must stay on allowed hosts (at most 3).
- Any signed-in household member can view avatars of enabled users, the same visibility as names; disabled users' avatars are not served. Successful fetches are cached 24 hours in the web process, capped at 512 entries and 32 MiB (oldest evicted first), and sent with `Cache-Control: private, max-age=3600`, `ETag` and `X-Content-Type-Options: nosniff`.
- An avatar that fails validation or redirects off plex.tv (for example some Gravatar-backed pictures) returns 404 and the UI falls back to initials. In `DEMO_MODE`, avatars return 404 and the demo uses inline pictures.

## Sessions, CSRF and proxies

- Sessions are opaque random tokens stored hashed in PostgreSQL. Cookies are `HttpOnly`, `SameSite=Lax`, `Secure` when `PUBLIC_BASE_URL` is HTTPS, and expire after 30 days idle. The session is rotated on every login.
- `GET /api/session` returns the CSRF token. Mutations (`POST`/`PATCH`/`DELETE`) must send it in `X-CSRF-Token` and include an `Origin` matching `PUBLIC_BASE_URL`; this applies to login endpoints as well.
- Login and PIN attempts are rate limited per action and client host (10 attempts per 5 minutes).
- `X-Forwarded-*` headers are ignored by default: uvicorn proxy header handling is disabled unless `TRUSTED_PROXY_IPS` is explicitly set to a valid IP/CIDR list, in which case only headers from those trusted sources are accepted. Client host and public URL otherwise come from the connection and `PUBLIC_BASE_URL`. Non-canonical paths (double slashes, dot segments, encoded slashes/dots) are rejected.
- Uvicorn access logs omit query strings, so the Plex callback `state` parameter does not leak into logs. In `LOG_FORMAT=json` mode access lines are JSON with `method`, `path`, `status`, `duration_ms` and `client` fields.

## Commands

- `musicbuddy migrate` - apply Alembic migrations under a PostgreSQL advisory lock (including the Procrastinate queue schema in revision `0002_queue`), encrypt legacy plaintext settings and seed the bootstrap admin. Migration URLs are passed through Alembic config attributes so percent-encoded credentials are not interpolated.
- `musicbuddy web` - run migrations before serving, then start the API and SPA on `0.0.0.0:8080`. Log format follows `LOG_FORMAT`.
- `musicbuddy worker` - configure logging and return immediately in `DEMO_MODE`; otherwise run migrations, encrypt legacy plaintext settings, seed the bootstrap admin, then start the Procrastinate worker. One elected leader holds a PostgreSQL advisory lock to enqueue due schedules, while every worker processes queued jobs and delivers pending notifications. Known job kinds are `import`, `download` and `artist_resync`; `release_check`, `discography_sync`, `availability_check`, `recycle_purge` and `link_health`; `plex_poll`, `plex_accounts_sync`, `plex_library_map` and `listen_match`; `relay_listens` and `listen_import`; `discovery_refresh`; `metadata_verify` and `artist_match`; and `quality_scan` and `duplicate_scan`.

  `artist_match` (`Match artists on TIDAL`) is a system metadata job: when a shared download account is linked, it links unlinked library artists under the LIB-02 unique-match rule at the initial scheduler check, about once a minute for newly created artists, and on weekly retry passes. It works in resumable 20-artist batches, honors TIDAL rate limits, never replaces existing or manual links, and changes only metadata (no settings, activation, downloads, files, quota or re-sync). Because the worker exits in `DEMO_MODE`, the job does not run there.

## Endpoints

Auth, session and users:

- `GET /api/session` - `{user, csrf, demo, bootstrap}`; `user` is `{id, name, role, theme, avatar}` or `null`, where `avatar` is a same-origin `/api/users/{id}/avatar?v=<hash>` URL or `null`.
- `GET /api/version` - `{version}`.
- `POST /api/auth/bootstrap` - local bootstrap admin login with `{username, password}`.
- `POST /api/auth/plex` - start Plex sign-in; returns `{url}` for the Plex app.
- `GET /auth/plex/callback` - browser-bound one-use state callback, redirects to `/`.
- `POST /api/auth/logout` - revoke the current session and clear cookies.
- `PATCH /api/me/theme` - `{theme}` with `dark`, `light`, `system`, `tokyo-night`, `tokyo-night-storm`, `tokyo-night-day`, `catppuccin-latte`, `catppuccin-frappe`, `catppuccin-macchiato` or `catppuccin-mocha`.
- `GET /api/users` - active users (admin). Each row is `{id, name, role, theme, avatar, needs_approval, quota_artists_week, quota_gb_week, plex_account_id, login_access}`; `avatar` is a same-origin avatar URL or `null`; `login_access` is `profile`, `granted`, `configured` or `bootstrap`.
- `PATCH /api/users/{user_id}` - set `needs_approval`, weekly `quota_artists_week` / `quota_gb_week`, or grant/revoke member Plex login with `plex_login_granted` (admin). Granting requires a Plex profile with a positive `plex_account_id` not in `PLEX_ADMIN_IDS`/`PLEX_MEMBER_IDS` and not disabled; revoking clears the stored Plex token and sessions.
- `GET /api/users/{user_id}/avatar` - Plex avatar image proxied by MusicBuddy for any signed-in household member; 404 when the user is disabled, has no stored avatar, or the image cannot be fetched or validates outside allowed https plex.tv hosts (including an off-plex.tv redirect). Successful images are cached 24 hours server-side in a cache capped at 512 entries and 32 MiB.

Plex, webhooks and listen ingest:

- `POST /hooks/plex/{secret}` - Plex webhook receiver, authenticated by the webhook secret in the path.
- `GET /api/admin/plex-webhook` - whether a webhook exists, plus the zero-account warning flag (admin).
- `POST /api/admin/plex-webhook/rotate` - create or rotate the webhook URL and return it (admin).
- `GET /api/admin/plex-accounts` - linked Plex server accounts and unattributed listen counts (admin).
- `PATCH /api/admin/plex-accounts/{account_id}` - map or reset a Plex account's MusicBuddy user (admin); manual mappings win and are preserved by later syncs, including a manual mapping of guest server account 0.
- `GET /api/me/listen-token` - whether a listen-ingest token exists and the submit URL.
- `POST /api/me/listen-token` - create or replace the user's listen-ingest token and return `{token, submit_url}`.
- `GET /1/validate-token` - ListenBrainz-compatible token check.
- `POST /1/submit-listens` - ListenBrainz-compatible listen submission.

Library, downloads, review and jobs:

- `GET /api/library` - artists, albums and import review items.
- `GET /api/library/artists` - library artists sorted by name (`q`, optional `offset` and `limit` 1-100); without `limit` it returns every matching artist in one response. Returns `{items, total}` with each artist's `id`, `name`, `tidal_id`, `mbid`, `monitored`, `policy`, `release_types`, owned `albums` count and `cover`.
- `GET /api/library/summary` - whole-library counts for the Library tab overviews (`Cache-Control: private, max-age=30`): `{artists: {total, monitored, in_library}, albums: {owned, tracks, artists, by_kind}, wanted: {total, wanted, queued, downloading, failed, artists}, upcoming: {total}, review: {open}}`. `wanted.total` matches the Wanted list; the status buckets count monitored artists' releases independently and may exceed it.
- `POST /api/library/artists` - add or activate an artist (`{tidal_id, name}`, optional `policy` and `release_types`); may return `pending_approval`. MusicBuddy looks up the artist name from TIDAL itself for linking rather than trusting the browser's name. Links to the single unlinked library artist with the same name instead of duplicating; returns 409 when several unlinked same-name library artists exist. For a member whose adds need approval, the link and chosen policy/release types apply only on approval. Oversized tag identifiers are rejected for matching and stored raw values remain in metadata.
- `POST /api/library/import` - start a library import job (admin).
- `PATCH /api/library/review/{track_id}` - resolve an import review track's MusicBrainz ID (admin); the match persists for the same track across re-import.
- `POST /api/library/review/{track_id}/ignore` - ignore a review track (admin); persists across re-import and leaves the file in place.
- `GET /api/library/review/{track_id}/file` - current `{path, version}` for the review track's file (admin).
- `POST /api/library/review/{track_id}/recycle` - move that one file to the configured recycle folder, sending the shown `{path, version}` (admin); if the file is swapped mid-move, restores it or leaves a recycle entry marked `conflict` for manual review without removing the track. Listeners keep their plays. Restore manually before purge.
- `POST /api/downloads` - request an album download (`{tidal_id}`).
- `GET /api/jobs` - job page and whether downloads are enabled. Optional query `kind`, `limit` (1-100) and `offset` (0 or more); returns `{jobs, downloads_enabled, total, kinds}` with `total` and `kinds` scoped to the caller's visible jobs.
- `GET /api/jobs/{job_id}/runs` - run history for a job.
- `POST /api/jobs/{job_id}/{action}` - pause, resume, retry or cancel a job; retry clears that job's previous warnings while keeping its other state. A failed or cancelled `artist_resync` cannot be retried or resumed: returns 409 `Start a new re-sync from the artist page` (a paused re-sync can be resumed).
- `PATCH /api/artists/{artist_id}` - set `monitored`, `policy` (`all`, `albums`, `albums_eps`, `future`) or `release_types`.
- `GET /api/artists/{artist_id}` - artist page: artist summary plus `owned` albums, `missing` releases (wanted, queued, downloading or failed) and `upcoming` releases (counted from today in the configured time zone).
- `GET /api/artists/{artist_id}/tidal` - TIDAL extras only: TIDAL photo (`image`), bio, up to 10 `top_tracks` and `tidal_url`; returns `linked: false` without a TIDAL ID, requires the linked download account (400 when unlinked), and caches successful results 1 hour in the web process; linking or unlinking the download account clears the cache.
- `POST /api/artists/{artist_id}/tidal` - admin match an unlinked library artist to a TIDAL artist with `{tidal_id}` (numeric string), CSRF-protected; returns `200 {id, tidal_id}` and is idempotent for an identical existing link. Returns 400 when no shared download account is linked, 404 when the local or TIDAL artist is missing, 409 when either artist is already linked elsewhere (no replacing or merging), 422 for invalid input, and 502/503 for upstream failures. Keeps the local artist's identity, files, albums, monitoring settings, owner and listening history; does not activate the artist, create one, use quota or queue immediate jobs. This endpoint sets the link; regular scheduling for monitored artists remains, and re-sync is available only when linked and not required to match.
- `GET /api/artists/{artist_id}/resync` - admin preview of what re-syncing the artist from TIDAL will do: `{albums, tracks, bytes, paths, will_download, not_returning, blockers, policy, release_types, version}`. `albums`/`tracks` count owned (and superseded) albums and tracks; `bytes` is `null` when any track size is unknown; `paths` lists up to 50 album folders; `will_download` lists TIDAL releases matching the policy (`{tidal_id, title, kind, release_date}`); `not_returning` lists owned albums absent from that set; `blockers` explains why it cannot run, including non-exclusive album folders and offending file names. An album folder may contain only that album's tracks, `cover`/`folder`/`front`/`album` artwork images (`.jpg`, `.jpeg`, `.png`, `.webp`) and `.cue`, `.log`, `.m3u`, `.m3u8` files; other files (for example other images, `.txt` or `.nfo`), symlinks and other albums' tracks block it. The version hashes the manifest used on confirm.
- `POST /api/artists/{artist_id}/resync` - admin confirm with `{version}`; returns `202 {id}` (the `artist_resync` job id) and starts monitoring the artist if it was not monitored. Only one confirm per artist goes through at a time. Returns 409 when the version is stale (`changed since you opened this`), when another re-sync for the artist is queued, running or paused (`already in progress`), or when `blockers` is non-empty (first blocker as `detail`); 404 for an unknown artist; only one re-sync per artist runs at a time. Before the first move the job re-checks the manifest (`version`, TIDAL link, every album, track path and file), verifies TIDAL still lists every release (waits 5 minutes and retries if TIDAL is unreachable, fails if a release disappeared) and reserves the releases for the artist (fails if another artist has one); nothing moves if any check fails. Once any album has moved, a later album whose tracks or files changed is skipped with a warning and left in place, and the job still queues the confirmed downloads. Cleanup runs before queued downloads for the artist; only running or mid-publish downloads delay it (by 5 minutes); the recycle purge keeps recycled copies with the job's operation IDs until the job ends. A re-sync download fetches exactly the confirmed TIDAL release (no edition substitution; fails with `TIDAL no longer offers this exact release`), stays on the same artist (warning if TIDAL now lists it under another), and fails (`Destination folder already has files; not replacing`) instead of overwriting a destination folder that already has files.
- `GET /api/wanted` - wanted albums and releases.
- `GET /api/review` - metadata drift and duplicate review items, filterable by kind and status (admin).
- `GET /api/review/counts` - open review counts (admin).
- `POST /api/review/{item_id}/apply` - apply a review item's proposed value or chosen duplicate copy (admin).
- `POST /api/review/{item_id}/dismiss` - dismiss a review item (admin).
- `GET /api/approvals` - pending artist and download approvals (admin).
- `POST /api/approvals/{approval_id}/{action}` - `approve` or `reject` a pending approval (admin); approving applies any pending library artist link plus the chosen policy and release types, and rejecting changes nothing.

Calendar and notifications:

- `GET /api/calendar` - monitored releases in a `start` to `end` date range.
- `GET /api/calendar/feed` - whether the user's calendar feed link exists.
- `POST /api/calendar/feed` - create the user's calendar feed link.
- `POST /api/calendar/feed/rotate` - rotate the user's calendar feed link.
- `GET /calendar.ics?token=...` - public iCalendar feed for a feed token.
- `GET /api/notifications` - notifications and unread count.
- `POST /api/notifications/read` - mark selected notification `ids` (or all when omitted) read.

TIDAL, catalog and relays:

- Web requests that call TIDAL wait at most about 5 seconds for provider and shared rate-limiter work (up to 10 seconds for a concurrent per-artist TIDAL extras lock), then return 503 with `Retry-After` when TIDAL is busy or paused; pooled database connections are released before waiting on TIDAL.
- `GET /api/tidal` - personal and shared download account link status.
- `POST /api/tidal/connect` - `{kind}` of `personal` or `download`; returns the TIDAL login URL (`download` is admin only).
- `POST /api/tidal/complete` - complete the shared download account login from the redirect URL (admin).
- `GET /auth/tidal/callback` - personal TIDAL link callback, redirects to `/settings`.
- `DELETE /api/tidal/{kind}` - unlink a `personal` or `download` TIDAL account.
- `GET /api/catalog` - TIDAL catalog search for artists and albums (`q`).
- `GET /api/catalog/artists/{artist_id}/albums` - albums for a catalog artist.
- `GET /api/relay` - Last.fm and ListenBrainz relay link status.
- `POST /api/relay/lastfm/connect` - start a Last.fm relay login; returns `{url}`.
- `GET /auth/lastfm/callback` - Last.fm relay callback.
- `POST /api/relay/listenbrainz` - link and validate a ListenBrainz token.
- `DELETE /api/relay/{target}` - unlink `lastfm` or `listenbrainz`.

Listening stats and history:

- `GET /api/stats` - listening statistics for `scope` (`me`, `household` or `user`) and `range` (`week`, `month`, `year` or `all`).
- `GET /api/listens/recent` - recent plays for `scope` (`me`, `household` or `user`).
- `GET /api/now-playing` - household now-playing list.
- `POST /api/listens/import` - upload a ListenBrainz zip or Last.fm CSV export; returns `202` with the import job.

Discovery:

- `GET /api/discover` - recommendation feed for `scope` (`me`, `household` or `user`).
- `POST /api/discover/refresh` - request a discovery refresh.
- `POST /api/discover/{rec_id}/add` - add a recommended artist.
- `POST /api/discover/{rec_id}/grab` - grab a recommended album.
- `POST /api/discover/{rec_id}/dismiss` - dismiss a recommendation.
- `POST /api/discover/{rec_id}/snooze` - snooze a recommendation for a number of days.
- `GET /api/discover/feedback` - dismissed and snoozed artists.
- `DELETE /api/discover/feedback/{artist_key}` - remove feedback for an artist.
- `GET /api/me/discovery-prefs` / `PATCH /api/me/discovery-prefs` - read or update your own auto-add preferences.
- `GET /api/admin/users/{user_id}/discovery-prefs` / `PATCH /api/admin/users/{user_id}/discovery-prefs` - read or update a member's auto-add preferences (admin).

Admin settings, limits, schedules and docs:

- `GET /api/settings` - stored application settings with masked Apprise URLs (admin).
- `PATCH /api/settings` - validate and update application settings (admin).
- `POST /api/settings/notifications/test` - send a test notification (admin).
- `GET /api/limits` - today's usage, daily caps, provider rate-limit state, quiet hours, disk and queue status (admin).
- `GET /api/schedules` - schedules with last and next run times (admin).
- `GET /api/docs` - OpenAPI docs.
- `GET /api/openapi.json` - OpenAPI schema.
- `GET /healthz` - event-loop liveness (`{"status":"ok"}`); does not check the database or touch the worker thread pool.
- `GET /readyz` - readiness: database reachability and migration current check on a dedicated connection pool with a 3-second timeout; 503 with `database`/`migrations` booleans when not ready.
- `GET /metrics` - Prometheus metrics in text format, plus process/build metrics. See Logging and metrics below.
- `GET /{full_path:path}` - serve the built SPA and its static assets from `STATIC_DIR`.

## Logging and metrics

- `LOG_FORMAT=json` (the default) writes one JSON object per line with `ts`
  (RFC3339 UTC), `level`, `logger`, `msg`, any extra fields and an `exc` string
  for tracebacks. Uvicorn access lines include `method`, `path` (query string
  stripped and Plex webhook secrets redacted), `status`, `duration_ms` and
  `client`. Secrets are redacted in every field. `LOG_FORMAT=text` keeps the
  human-readable formatters. The setting applies to `web`, `worker` and
  `migrate`.
- `GET /metrics` exposes build and process metrics plus database-backed
  families computed at scrape time and cached for 15 seconds per process:
  `musicbuddy_jobs{kind,status}` (queue depth), `musicbuddy_job_duration_seconds`
  histogram and `musicbuddy_job_failures_24h` from job runs in the last 24 hours,
  `musicbuddy_downloads_completed_24h`, `musicbuddy_tracks_downloaded_today` and
  `musicbuddy_bytes_downloaded_today` in the configured timezone,
  `musicbuddy_provider_consecutive_429`, `musicbuddy_provider_blocked` and
  `musicbuddy_provider_blocked_until_seconds`, `musicbuddy_link_up` for core and
  per-user links, `musicbuddy_relay_outbox`, `musicbuddy_notifications_pending`
  and `musicbuddy_review_items_open` (when the review table exists). Database
  errors never fail the endpoint; they set `musicbuddy_metrics_scrape_error` to
  `1`.
- Set `METRICS_TOKEN` to require `Authorization: Bearer <token>` on `/metrics`.
  Example Prometheus rules and a ServiceMonitor live in `deploy/examples/`.

## Performance

PERF-01 targets p95 under 500 ms for the UI API endpoints on a library of 100,000 tracks and about 1,000,000 listens. Run the seeded benchmark against a disposable `musicbuddy_test_bench` database (it is excluded from the default test suite):

```sh
cd backend
uv run pytest -m perf tests/perf -s
```

The benchmark creates and seeds the database, warms up and measures each endpoint, prints p50/p95/max timings and drops the benchmark database. Listening statistics use the `0014_m5_perf` indexes and custom plans; keep those indexes when changing stats queries.

## Tests

Tests never call live services. Each run creates and drops its own unique `musicbuddy_test_*` database through an admin connection (`TEST_ADMIN_DATABASE_URL`, or derived from `TEST_DATABASE_URL`, or `postgresql://localhost/postgres`). A supplied `TEST_DATABASE_URL` is name-validated and only used to derive the admin connection; its public schema is never reset. Tests verify `current_database()` before destructive operations and drop only databases they created. No other database is touched.
