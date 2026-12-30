MusicBuddy — Project Plan & Requirements
Dec 17, 2026 · @Someone
Overview and goals
MusicBuddy is a self-hosted web app that closes the loop between listening, discovery and library management for one household sharing a Plex server and a TIDAL family plan. It takes over the jobs of Lidarr (wanted list, monitoring, downloads), TIDAL (catalog metadata and source files) and MusicBrainz/Last.fm (IDs, release dates, scrobbles, similar artists). Playback stays in Plexamp and Music Assistant.
The loop it runs:
1.  Household members listen in Plexamp or Music Assistant.
2.  Each play is recorded against the person who played it.
3.  Discovery scores artists that person does not own yet and suggests them, or adds them automatically within limits.
4.  Monitored artists get every release tracked on a calendar.
5.  Releases download from TIDAL as lossless, explicit FLAC, are tagged with MusicBrainz IDs, and land in the Plex library.
6.  Plex rescans, and the new music is ready to play.
Goals
• Per-person history: every member’s plays recorded, whichever player they use.
• Discovery: per-person recommendations of artists not in the library, with one-click or automatic add.
• Complete discographies: new singles and albums for monitored artists appear on a calendar and download once TIDAL has them.
• Best version on disk: lossless (hi-res where offered), explicit, tagged so Plex and Music Assistant match it first time.
• Polite to upstreams: bounded download speed and volume, no rate-limit lockouts.
• Hands-off delivery: every merge to main produces a versioned image on GHCR that Flux rolls out.
Proposed success measures
• After the first full sync, at least 95% of each monitored artist’s TIDAL albums are in the library.
• A release that appears on TIDAL is in Plex within 24 hours.
• No lossy file remains for content TIDAL offers losslessly.
• No TIDAL rate-limit lockout over any 30-day window.
Scope, non-goals and assumptions
Version 1 covers the whole loop for one household on one Plex server; anything that plays audio or serves other households is out.
In scope for v1
• Sign-in, users and roles for the household.
• TIDAL connections: per-user “Login with TIDAL” plus one download account.
• Importing, matching and managing the existing Plex music library.
• Monitored artists, wanted list, release calendar and automatic downloads.
• Download pipeline: version selection, lossless remux to FLAC, tagging, placement, Plex rescan.
• Multi-user listening history from Plex, Plexamp and Music Assistant.
• Per-user discovery with manual and automatic adds.
• Scheduled metadata checks and discography back-fill.
• Rate limiting, quotas and notifications.
• Container build, GitHub Actions release flow, Kubernetes manifests for Flux.
Non-goals
• Playing or streaming audio (Plex, Plexamp and Music Assistant do that). May happen eventually for testing.
• Video, Dolby Atmos and Sony 360 downloads (could be an opt-in later).
• Other sources: Spotify, YouTube, Usenet, torrents. Spotify and YouTube Music one day may have scrobble support.
• Multi-tenant or public hosting.
• Editing MusicBrainz data (read-only consumer).
• Lossy-to-FLAC transcodes, ever.
Assumptions
• The Plex server owner has Plex Pass, so webhooks are available; polling covers the gap if not.
• Each household member plays music as their own Plex Home user, not a shared login. Plays under a shared login cannot be split by person.
• The TIDAL plan includes Max (hi-res lossless) quality.
• The music library lives on shared storage (NFS or similar) that both Plex and MusicBuddy mount, with matching UID/GID.
• The cluster runs Flux and can supply secrets (SOPS or External Secrets). A PostgreSQL database is provided for the app. Public access goes through Pangolin.
Users, identity and multi-user model
People sign in with Plex, so their app account and their listening history share one identity from day one; TIDAL is linked separately, per person and once for downloads.
Sign-in
• USR-01 Sign in with Plex (plex.tv PIN/OAuth flow) is the primary login. It stores the numeric plex.tv account ID, not the server-local account ID that Plex webhooks and play history carry (INT-06). Plex account sync provisions listening-only profiles (USR-10).
• USR-02 Generic OIDC (Authentik, Authelia, Keycloak) stays optional. With Pangolin in front, MusicBuddy can instead trust Pangolin’s forwarded Remote-User and Remote-Email headers, which Pangolin sends only for SSO sessions, and only from the Pangolin connector’s IPs. Either identity is linked to a Plex account on first login.
• USR-03 Bootstrap admin: a local admin created from env vars on first start, disabled permanently with its sessions revoked once an admin Plex account (`PLEX_ADMIN_IDS`) completes a successful Plex sign-in. Plex account sync alone does not disable it.
Roles
Role	Can do
Admin	All settings, the TIDAL download account, quotas, approvals, every user’s data
Member	Own history, stats and discovery; add artists and request downloads within quota
• USR-04 A per-member “needs approval” flag sends that member’s adds to an admin queue instead of downloading. Off by default: members’ adds and auto-adds download without approval.
• USR-05 Per-member quotas: artists auto-added per week and GB downloaded per week.
Linked accounts per person
Link	How	Used for
Plex	Sign-in	Identity, play history, ratings
TIDAL (personal)	“Login with TIDAL”, official API, OAuth 2.1 + PKCE	Favorites and collection as discovery signals; optional write-back to favorites or playlists
ListenBrainz-compatible token	Generated in MusicBuddy	Music Assistant and other clients post listens
Last.fm / ListenBrainz (optional)	OAuth or user token	Relay of that person’s listens to their public profile
The download account
• USR-06 The admin links one TIDAL account as the download account. Only this account fetches audio; members’ personal links never download.
• USR-07 Reason: TIDAL’s official API does not hand out audio (see Integrations), so downloads need a separate session login, and keeping it to one account keeps volume visible and controllable.
Visibility
• USR-08 Members see their own history, stats and recommendations, plus a household view. Admins see everyone’s.
• USR-09 The library, monitored artists and calendar are shared by the whole household.
• USR-10 Admin-granted Plex login. Plex account sync provisions listening-only profiles for household and server-shared Plex identities plus the verified owner, even before a person first signs in. Login is default-deny: an admin grants or revokes member Plex login on the Users page (`PATCH /api/users/{id}` with `plex_login_granted`). Revoking clears the member’s sessions and stored Plex token but keeps their profile, listens and recommendations. Grants persist independently of Plex shares and are removed explicitly when no longer wanted. Profiles of people who stop sharing remain; their discovery weight fades as they stop playing. `PLEX_ADMIN_IDS` and `PLEX_MEMBER_IDS` remain configuration-managed and are not editable on Users; only `PLEX_ADMIN_IDS` grants admin, and configured accounts apply regardless of Users grants. Existing profiles and their manual links are preserved by sync, and first grant login keeps their theme, quotas and manual links while refreshing the Plex name, token and effective role.
• USR-11 Plex avatars. The plex.tv avatar URL is stored per user at sign-in and by Plex account sync (`users.plex_thumb`, migration `0018_user_avatar`). MusicBuddy fetches and serves avatars itself at `GET /api/users/{id}/avatar`: only `https` URLs on plex.tv hosts, resolved to public IPs only, up to 1 MB, images only, cached 24 hours server-side in a bounded cache capped at 512 entries and 32 MiB, so browsers never contact plex.tv. Any signed-in household member can view avatars of enabled users (the same visibility as names); disabled users' avatars are not served. An avatar that redirects off plex.tv (for example some Gravatar-backed ones) falls back to initials.
Architecture and tech stack
One container image runs as two Deployments, a web/API pod and a worker pod, sharing PostgreSQL for state, the job queue and rate limits. Plex and Music Assistant keep playing the music; MusicBuddy listens, fetches and files.
[widget]
Plays reach MusicBuddy as Plex webhooks and as ListenBrainz-format listens from Music Assistant. The worker pulls from TIDAL and the metadata services, writes FLAC to the shared library, then asks Plex to rescan that folder.
Tech stack
Layer	Choice	Why
Backend	Python 3.13, FastAPI, Pydantic v2	The TIDAL, Plex, tagging and MusicBrainz libraries (tidalapi, python-plexapi, mutagen) are Python
Database	PostgreSQL 16+, SQLAlchemy 2, Alembic	One store for state, queue and limiter
Job queue	Procrastinate (Postgres-backed)	No Redis to run or back up
HTTP client	httpx behind the shared rate limiter	Async, easy to record in tests
Audio tools	ffmpeg, flac, chromaprint, rsgain	Lossless remux, verification, fingerprints, ReplayGain
Frontend	React, TypeScript, Vite, TanStack Query and Router	Typed client generated from the OpenAPI spec
UI kit	shadcn/ui on Tailwind CSS, next-themes-style theme switcher	Your preference; theming is plain CSS variables
Tests	pytest, respx, Vitest, Playwright	Fast unit tests plus browser smoke tests
Lint	Ruff, mypy, ESLint, Prettier	Enforced in CI
• ARCH-01 The web pod serves the built frontend as static files, so there is one URL and no separate frontend Deployment.
• ARCH-02 The worker runs jobs and the scheduler; only one worker holds the scheduler lock.
• ARCH-03 Storage: the library share (read-write), a staging volume for downloads in progress, and the database. Nothing else is persistent.
Integrations
MusicBuddy talks to six outside systems. TIDAL is the only one that needs two connections, because its official API covers sign-in and metadata but not audio.
TIDAL
• INT-01 Official API (“Login with TIDAL”). The TIDAL developer platform exposes a JSON:API at openapi.tidal.com/v2 for catalog, collections, playlists and search. User sign-in uses OAuth 2.0 Authorization Code with PKCE. Register an app at developer.tidal.com with redirect https://<host>/auth/tidal/callback. Scopes: user.read, collection.read, optionally collection.write and playlists.write.
• INT-02 Audio is not in the official API. TIDAL restricts playback bytes to its own Player SDKs for Web, iOS and Android, so the official API cannot supply files.
• INT-03 Download session. Downloads use the session API that tidalapi wraps. Its PKCE login is required for HI_RES_LOSSLESS; that tier arrives as an MPEG-DASH stream, while lower tiers come as a direct FLAC or M4A URL (example). The admin completes this login once in the UI.
• INT-04 Provider interface. All TIDAL access sits behind a SourceProvider interface: search, artist discography, album tracks, best stream for a track, download. The session API can break when TIDAL rotates client keys (mopidy-tidal notes), so the rest of the app must not depend on its quirks.
• INT-05 Tokens. Encrypted at rest, refreshed automatically. The UI shows each link’s status with a re-link button, and a failed refresh raises a notification.
Plex
• INT-06 Webhooks. Plex posts media.play, media.pause, media.resume, media.stop and media.scrobble (past 90%) as multipart JSON with the account that played. Webhooks need Plex Pass on the server owner and cover shared users too. Endpoint: POST /hooks/plex/<secret>. The payload’s Account.id is server-local (owner = 1), not the numeric plex.tv account ID. Plex account sync matches server-local accounts to plex.tv identities by unique name or username (owner via the verified server owner), provisions listening-only profiles, attributes earlier plays for existing unambiguous mappings, preserves manual links, and leaves ambiguous names unmapped with a warning; a unique but wrong name match attributes plays to that profile until an admin corrects it in Settings > Plex accounts, where manual mappings win and are kept (USR-01, USR-10).
• INT-07 Known quirk. Users have reported the payload’s account ID coming through as 0 while guest access is on (Plex forum). Detect this and warn in the UI; MusicBuddy never auto-maps or creates a guest user for account 0, but an admin may map it manually in Settings > Plex accounts and that mapping is preserved.
• INT-08 History polling. Poll the server’s play history every 10 minutes and on startup, to back-fill missed webhooks and to work without Plex Pass. Dedupe against webhook plays.
• INT-09 Library link. Map Plex track ratingKey to file path and MusicBuddy track. After an import, request a partial scan of just the album folder, then confirm Plex picked it up.
• INT-10 Use python-plexapi.
Music Assistant
• INT-11 Listen ingest. Music Assistant 2.8.0 added a custom URL for its ListenBrainz scrobbler (release note). MusicBuddy implements the ListenBrainz submit API (POST /1/submit-listens, GET /1/validate-token) with a per-user token, so each person’s MA instance or player profile posts to MusicBuddy.
• INT-12 The same endpoint accepts any other ListenBrainz-compatible client.
MusicBrainz and Cover Art Archive
• INT-13 Canonical IDs. Artist, release-group, release, recording and track MBIDs are written into tags. Lookups go by ISRC and UPC from TIDAL first, then by name and duration.
• INT-14 Release dates. Release-groups with future dates feed the calendar.
• INT-15 Limits. Stay at or under 1 request per second per IP and send a descriptive User-Agent such as MusicBuddy/<version> ( https://github.com/sepffuzzball/musicbuddy ); going over gets HTTP 503s and can block the IP (rate limiting). Each HTTP attempt, including retries, takes a limiter slot. Cache responses by MBID.
ListenBrainz and Last.fm
• INT-16 Similar artists. The ListenBrainz Labs similar-artists dataset by artist MBID is the main source. Some ListenBrainz endpoints now require an auth token (MetaBrainz blog), so store an app-level token.
• INT-17 Last.fm artist.getSimilar and artist tags, with an API key, as a second source. TIDAL’s own similar-artists data is a third.
• INT-18 Relay (optional). Forward each person’s listens to their own Last.fm or ListenBrainz profile.
AcoustID (optional)
• INT-19 Chromaprint fingerprints identify existing files that have no usable tags.
Library, metadata and downloads
Every file in the library should be the best lossless, explicit version TIDAL offers, carry MusicBrainz IDs, and sit where Plex expects it. Audio is remuxed, never re-encoded from a lossy source.
Library management
• LIB-01 Import. Scan the library path, read tags, and group files into artists and albums. Match to MBIDs in this order: existing MBID tags, ISRC via TIDAL, AcoustID fingerprint, then name plus duration. Store a match confidence; anything below the threshold goes to a review queue. Oversize identifiers in tags are rejected for matching rather than truncated; raw tag values are retained in stored metadata, long display names are bounded with a deterministic suffix so distinct values do not collide, with a job warning, and oversized numeric tags (track and disc numbers, year) are ignored. Newly created artists without a TIDAL link are eligible for automatic TIDAL matching by the scheduler, without adding provider work to the import itself.
• LIB-02 Monitored artists. Each artist is monitored or not, with a policy: all releases, albums only, albums and EPs, or future releases only. Release types (album, EP, single, live, compilation, remix) are toggles; default is album, EP and single. The Add dialog (from Search TIDAL or global search) chooses the policy and release types up front, and `POST /api/library/artists` accepts optional `policy` and `release_types`. MusicBuddy looks up the artist’s name from TIDAL itself; the name sent by the browser is not trusted for linking. Adding a TIDAL artist whose name matches exactly one library artist that has no TIDAL ID links to that library artist instead of creating a duplicate; several unlinked same-name matches return 409 asking the admin to resolve the choice. For a member whose adds need approval, linking to an existing library artist and the chosen policy and release types apply only when an admin approves; rejecting changes nothing. Automatic TIDAL matching for unlinked library artists (monitored or not) runs as a system metadata job when a shared TIDAL download account is linked (JOB-02). It links only when exactly one distinct valid TIDAL artist ID matches the local name after case folding, Unicode canonical normalization, trimming and collapsing whitespace; punctuation, suffixes and accents stay significant. Duplicate local names, an incomplete or truncated artist-only TIDAL search (TIDAL exposes up to 300 results and the full cap is uncertain), no or multiple matching profiles, conflicting known MusicBrainz IDs, pending approvals, or a TIDAL ID already taken do not link. There is no fuzzy or first-hit selection. The same rule applies to unlinked artists in ordinary monitored discography sync. Existing and manual links are never replaced; automatic linking makes no settings changes and does not activate the artist, download, change files, use quota or queue a re-sync; normal monitoring still applies. Ambiguous or uncertain cases remain unlinked and rely on admin `Match on TIDAL` (LIB-09). Member Add/approval behavior, explicit links and search are unaffected.
• LIB-03 Wanted list. For each monitored artist, compare the TIDAL discography with the library and list what is missing.
• LIB-04 Quality upgrades. Flag lossy or lower-resolution files where TIDAL has better, and queue replacements. Replaced files go to a recycle folder for 14 days.
• LIB-05 Duplicates. Detect the same recording across editions by ISRC and MBID, and resolve by policy.
• LIB-06 Manual actions. Search TIDAL and use global search (Cmd/Ctrl+K), which also searches library artists on the server and opens their artist page when chosen, and lists TIDAL artists not yet monitored and opens the Add dialog; it requires the linked TIDAL download account and is silently omitted otherwise. Add an artist or album; download, re-tag, re-match or delete (to the recycle folder). Import review offers Match, Ignore and Move to recycle (admin): Match (`PATCH /api/library/review/{id}`) and Ignore (`POST /api/library/review/{id}/ignore`) persist for the same track across re-import, and Ignore leaves the file in place. Move to recycle looks up the current file (`GET /api/library/review/{id}/file`) and confirms `POST /api/library/review/{id}/recycle` with the shown `{path, version}`, moving that one file into the configured recycle retention; restore it manually before purge. If the file is swapped during the move, MusicBuddy restores it or leaves a recycle entry marked `conflict` for manual review and does not remove the track. Listeners keep their plays when a track is recycled or ignored.
• LIB-07 Path template. Configurable; default {albumartist}/{album} ({year})/{disc}-{track:02} - {title}.flac, with the disc prefix only on multi-disc releases.
• LIB-08 Library browsing. `Library` opens on the `Artists` tab (a UI choice). The Artists tab loads every matching artist in one request, lazy-loading row images as they scroll into view, and its filter searches the whole library server-side. `GET /api/library/artists?q&offset&limit` returns `{items, total}` with each artist's owned album count and cover; without `limit` it returns all matching artists, while optional `offset` and `limit` (1-100) page the list. The Albums tab loads 100 at a time as you scroll, with `Show more` and a `Retry` fallback when a page fails. Each tab shows a whole-library overview from `GET /api/library/summary` (`artists{total,monitored,in_library}`, `albums{owned,tracks,artists,by_kind}`, `wanted{total,wanted,queued,downloading,failed,artists}`, `upcoming{total}`, `review{open}`) instead of the old loaded-count header text. `wanted.total` matches the Wanted list; status buckets count independently and may exceed it.
• LIB-09 Artist page. `/library/artists/{id}` shows owned albums, missing releases (wanted, queued, downloading or failed), upcoming releases (in the configured time zone), and, from TIDAL, the artist photo, bio, top 10 popular tracks and a discography loaded lazily. `GET /api/artists/{id}` returns the library sections and `GET /api/artists/{id}/tidal` returns the TIDAL extras; the latter needs the linked download account, caches for 1 hour in the web process, and is cleared on link or unlink. Artists without a TIDAL link show `Find on TIDAL` to members; admins see `Match on TIDAL` instead of `Find on TIDAL` on unlinked artists (monitored or not) on the artist page and `Library` > `Artists`. `Match on TIDAL` opens an editable search prefilled with the artist's name; the admin selects a TIDAL artist, reviews its TIDAL ID and album preview, and chooses `Link artist`. The TIDAL name may differ, and when library names collide the admin chooses one explicit local artist row. `POST /api/artists/{artist_id}/tidal` (admin, CSRF-protected) is the link mutation: it accepts `{tidal_id}` (numeric string), returns `200 {id, tidal_id}`, and is idempotent for the same link. It returns 400 when no shared download account is linked, 404 when the local or TIDAL artist is missing, 409 when either artist is already linked elsewhere (no replacing or merging), 422 for invalid input, and 502/503 for upstream failures. Matching keeps the local identity, files, albums, monitoring settings, owner and listening history; it does not activate the artist, create a new artist, use quota or queue immediate jobs. Regular scheduling for monitored artists remains; `Re-sync from TIDAL` is available only when linked and is not required to match. Only admins explicitly set shared metadata; members keep `Find on TIDAL` and the Add/approval path, and automatic matching during monitored sync remains subject to ambiguity as in LIB-02. Automatic matching runs as the system metadata job `Match artists on TIDAL` (`artist_match`) under the LIB-02 rules (JOB-02). Selecting a library artist in global search (Cmd/Ctrl+K) opens the artist page. (LIB-01, LIB-02, LIB-03, LIB-06, JOB-02)
• LIB-10 Re-sync from TIDAL. Admins can re-sync an artist from the artist page overflow menu (`Re-sync from TIDAL...`). `GET /api/artists/{id}/resync` returns a preview: owned and superseded album and track counts, known bytes, up to 50 album folders, `will_download` releases under the artist's policy and release types, albums that won't return, blockers, and a manifest `version`; `POST /api/artists/{id}/resync` with `{version}` returns `202 {id}` and queues an `artist_resync` job. Only one confirm per artist goes through at a time, and only one re-sync per artist can be queued, running or paused; a stale version, a blocker or an existing re-sync returns 409. Failed or cancelled re-sync jobs cannot be retried or resumed from Jobs (409 `Start a new re-sync from the artist page`); a paused re-sync can be resumed. Album folders may contain only that album's tracks, `cover`/`folder`/`front`/`album` artwork images (`.jpg`, `.jpeg`, `.png`, `.webp`) and `.cue`, `.log`, `.m3u`, `.m3u8` files; other files (for example other images, `.txt` or `.nfo`), symlinks and other albums' tracks block it, and blockers name the offending files. Before the first move the job re-checks the confirmed preview (version, TIDAL link, every album, track path and file), verifies TIDAL still has every release (waiting and retrying if TIDAL is unreachable; stopping if a release disappeared) and reserves those releases for the artist (stopping if another artist has one); nothing moves if any check fails. Once any album has moved, a later album whose tracks or files changed is skipped with a warning on the job and left in place, and the job still queues the confirmed downloads. Cleanup moves each album folder to the recycle folder, removes the album and tracks from MusicBuddy, recalculates affected listens as unmatched for later re-matching, and rescans Plex for removed folders; the recycle purge keeps recycled copies from an unfinished re-sync until the job ends. Downloads then queue per policy (`albums` and `albums_eps` ignore release types), are user-less so they do not count against a member's quota, and still follow daily TIDAL caps and download guards even when Auto-download is off. A re-sync download fetches exactly the confirmed TIDAL release (no edition substitution; it fails with `TIDAL no longer offers this exact release`), stays on the same artist (warning if TIDAL now lists it under another), and fails instead of replacing a destination folder that already has files. Re-sync also starts monitoring an unmonitored artist. Cleanup runs first: queued downloads for the artist wait until it finishes. (LIB-04, LIB-06, JOB-02)
Picking a version
When TIDAL has several versions of a release, pick one per these rules, in order:
1.  Explicit over clean. A clean version is used only when no explicit one exists.
2.  Highest quality. HI_RES_LOSSLESS (FLAC up to 24-bit/192 kHz) over LOSSLESS (16-bit/44.1 kHz FLAC). AAC (HIGH) only if lossy fallback is switched on, and the album is then flagged for upgrade.
3.  Most complete edition. Prefer the deluxe or expanded edition that contains the standard one, unless set to “standard only”. Never download both by default.
4.  No immersive formats. Skip Dolby Atmos and 360 versions.
5.  Tie-break. The version that matches the MusicBrainz release, then the earliest release date.
Resolution is chosen per track, since some albums mix resolutions.
Download pipeline
1.  Resolve. TIDAL album to tracks, ISRCs and UPC; match the MusicBrainz release.
2.  Get stream. Request the best stream allowed by the rules above.
3.  Download to a staging folder: assemble DASH segments, or fetch the direct file. Resume after interruption.
4.  Remux to FLAC with ffmpeg -c:a copy out of the MP4 container. A lossless non-FLAC source (such as ALAC) is converted to FLAC; a lossy source is never converted. Check with flac -t and compare decoded-audio hashes before and after, so the result is bit-perfect.
5.  Tag with Vorbis comments: standard fields, MUSICBRAINZ_* IDs, ISRC, barcode, label, release type, explicit flag, TIDAL IDs in custom fields, ALBUMARTIST plus a multi-value ARTISTS. Embed cover art and write cover.jpg; synced lyrics as .lrc are optional.
6.  ReplayGain at track and album level with rsgain.
7.  Place the files: atomic rename into the library, set owner and permissions (configurable UID/GID, 0644 files, 0755 folders).
8.  Rescan Plex for that folder and confirm the album appears.
9.  Finish or fail. Mark done; on failure retry with backoff, then park it in a failed list with the reason, shown in the UI.
Metadata sync
• META-01 Drift check. On a schedule, compare each album’s tags with TIDAL and MusicBrainz: titles, track numbers, artwork, explicit flags, IDs.
• META-02 Authority. MusicBrainz is the source of truth for IDs and release structure; TIDAL for availability, quality and explicit flags. Artwork comes from TIDAL first, Cover Art Archive second. All three are settings.
• META-03 Fix or review. Fields set to auto-fix are corrected in place; the rest go to a review list. Metadata verify stops MusicBrainz release lookups for the rest of a run after 5 consecutive MusicBrainz request failures (outages such as repeated 5xx or timeouts) and records a job warning; a “not found” answer is a normal response and resets the count. This is not a job failure.
Player compatibility
• CMP-01 Output plays in Plexamp and Music Assistant: FLAC, native sample rate and bit depth kept.
• CMP-02 Compilations get ALBUMARTIST=Various Artists and COMPILATION=1 so Plex groups them as one album.
Scrobbling, discovery and release calendar
Listening history is the input to discovery, and the calendar is the input to downloads; both work per person but act on one shared library.
Scrobbling
• SCR-01 Sources. Plex webhooks, Plex history polling, the ListenBrainz-compatible endpoint (Music Assistant and others), and one-off imports of Last.fm or ListenBrainz export files.
• SCR-02 What a listen stores. User, start time, track (recording MBID, ISRC, TIDAL ID, Plex ratingKey), duration, share played, source and client (Plexamp, Music Assistant, other).
• SCR-03 What counts. A listen counts once half the track or 4 minutes has played, whichever comes first. Plex media.stop with its position covers partial plays that never reach media.scrobble.
• SCR-04 Dedupe. The same user and recording within one track length from two sources is one listen; keep the record with the most IDs.
• SCR-05 Unknown tracks. Plays of tracks not yet in the database are stored raw and matched later in the background.
• SCR-06 Relay. Optional per person, to their own Last.fm or ListenBrainz profile.
• SCR-07 Stats. Per person and household: top artists, albums and tracks by week, month, year and all time; listening by hour and weekday; artists new to you this month.
Discovery
• DIS-01 Seeds. For each person: top artists of the last 90 days, weighted so recent plays count more (30-day half-life), plus their TIDAL favorites.
• DIS-02 Candidates. Similar artists for each seed from ListenBrainz Labs, Last.fm and TIDAL, merged by MBID.
• DIS-03 Score. Sum over seeds of seed weight × similarity × source weight, damped for very popular artists, boosted when several sources agree. Weights are settings.
• DIS-04 Exclusions. Drop artists already in the library, already monitored, dismissed by that person, or snoozed.
• DIS-05 Explanations. Each pick says why, for example “Because you played Artist A (42 plays) and Artist B”.
• DIS-06 Feed. Artist cards with image, genres, a few top tracks and a link to open them in TIDAL. Actions: add and monitor, grab one album, not interested, later.
• DIS-07 Auto-add. Per person: on or off, a minimum score and a weekly cap. An auto-added artist starts with its most popular album only, then follows normal monitoring if that person keeps playing it. No approval by default; an admin can turn it on per member (USR-04).
• DIS-08 Household blend. A combined feed weighted by everyone’s history.
• DIS-09 Refresh nightly, and on demand from the feed.
Release calendar
• CAL-01 Sources. MusicBrainz release-groups with future dates, TIDAL artist releases with their dates, and ListenBrainz fresh releases, for all monitored artists.
• CAL-02 Views. Month, week and list, filtered by person, artist and release type. An iCal feed per person (/calendar.ics?token=…) puts upcoming releases into a phone calendar.
• CAL-03 Availability polling. From the day before release, check TIDAL every 6 hours for 14 days, then daily up to 60 days, then mark it “not on TIDAL” and keep it on the wanted list.
• CAL-04 Auto-download as soon as a release is available, using the version rules.
• CAL-05 Singles that later land on an album. Default: once a downloaded album holds every ISRC of an earlier single, that single moves to the recycle folder. A new single whose tracks are all on an album already in the library is not downloaded. Setting: keep both.
• CAL-06 Notifications. New release found, downloaded, failed; delivered through Apprise URLs (ntfy, Discord, Pushover, email and more) and shown in the UI.
Scheduled jobs and rate limiting
All background work runs through one Postgres-backed job queue with per-host limits, so a large back-fill trickles in under the daily caps instead of tripping TIDAL. The defaults below are proposals; every schedule and limit is a setting.
Scheduled jobs
Job	Default schedule	What it does
Plex history poll	Every 10 min	Back-fills plays that webhooks missed
Release check	Every 6 h	Finds new and announced releases for monitored artists; polls availability
Discovery refresh	Nightly, 03:00	Recomputes every person’s recommendations; runs auto-adds
Discography sync	Weekly, artists spread across 7 nights	Compares each monitored artist with TIDAL and queues missing releases; applies the LIB-02 exact unique-match rule to unlinked artists
Artist match	On scheduler check, about once a minute for new artists, and weekly retry passes	System `artist_match` metadata job `Match artists on TIDAL` links unlinked library artists under the LIB-02 rule
Metadata verify	Weekly, a seventh of the library per night	Drift check against TIDAL and MusicBrainz
Quality upgrade scan	Weekly	Finds files TIDAL has in better quality
Link health	Hourly	Refreshes tokens; checks Plex, TIDAL and MusicBrainz reachability
Recycle purge	Daily	Deletes recycled files older than 14 days
• JOB-01 One scheduler leader at a time, chosen with a Postgres advisory lock.
• JOB-02 Jobs are idempotent and safe to retry; a restart resumes rather than repeats. Re-sync jobs store their preview manifest and completed albums, resume after a restart without moving completed folders again, and fail before the first move if the version, TIDAL link, any album, track path or file changed, or if downloads were disabled, the download account was unlinked, the artist was unmonitored, or the policy or release types changed; if TIDAL is unreachable the job waits 5 minutes and retries, and if a release disappeared it fails before moving anything. Once any album has moved, a later album whose tracks or files changed is skipped with a warning and left in place, and downloads still queue; a failed or cancelled re-sync cannot be retried or resumed from Jobs (409 `Start a new re-sync from the artist page`). Only one confirm per artist goes through at a time and only one re-sync per artist runs at a time; queued downloads for the artist wait while its re-sync cleanup is active, and only a running download for the artist, or one mid-publish, delays re-sync cleanup (by 5 minutes). Recycled copies with a re-sync job's operation IDs are kept by the recycle purge until that job ends. `artist_match` (`Match artists on TIDAL`) checkpoints resumable 20-artist batches and honors TIDAL rate limits.
• JOB-03 Quiet hours: a time window during which downloads pause (metadata jobs keep running).
• JOB-04 Every job’s runs, durations and errors are visible in a Jobs page. The page pages 25 jobs at a time, filters by job type, shows attempts chronologically (with a manual retry restarting the attempt count while clearing that job’s previous warnings and keeping its other state) and expands multiple warnings. `GET /api/jobs` accepts optional `kind`, `limit` (1-100) and `offset` (0 or more) and returns `total` plus `kinds` scoped to the caller’s visible jobs. The scheduler prunes the oldest done/cancelled jobs by finish time to the latest 1000 globally in batches, always keeping cancelled downloads (they may be needed to recover partially replaced albums); failed, rejected, active, waiting-approval and recovery jobs are never pruned, and a pruned job’s runs cascade. Cleanup runs at most every 10 minutes. The download history list and 24-hour job metrics reflect the retained jobs.
Rate limits
• RATE-01 Shared limiter. A token bucket per host, stored in Postgres so web and worker pods share it. Defaults: MusicBrainz 1 request/s; TIDAL API 2 requests/s, burst 5; Last.fm 1 request/s; ListenBrainz follows its X-RateLimit headers.
• RATE-02 Download concurrency. One album at a time, one track at a time (setting allows 2).
• RATE-03 Pacing. A random 2–8 s pause between tracks and 30–90 s between albums.
• RATE-04 Caps. Bandwidth cap (default 20 MB/s) and daily caps (default 500 tracks and 25 GB). When a cap is reached the queue waits for the next day.
• RATE-05 Backoff. Honor Retry-After. On HTTP 429, back off from 60 s, doubling up to 1 h. After 3 consecutive 429s, pause the TIDAL provider for 6 h and notify the admin.
• RATE-06 Priority. Manual requests, then new releases, then discovery auto-adds, then discography back-fill, then quality upgrades.
• RATE-07 Disk guard. Pause downloads when free space on the library volume drops under a set threshold (default 10%).
Non-functional requirements
The app should be safe to leave running unattended: secrets encrypted, every job resumable, every limit observable.
UI and themes
• UI-01 Built with shadcn/ui components on Tailwind CSS. All colors come from CSS variables (shadcn’s token set), never hard-coded.
• UI-02 Required: light and dark modes, plus a “system” option that follows the OS.
• UI-03 Stretch: Tokyo Night (Night, Storm, Day) and Catppuccin (Latte, Frappé, Macchiato, Mocha) as theme presets. Each is one block of CSS variables, so adding a theme needs no component changes.
• UI-04 Theme choice is saved per user on the server, with a local copy to avoid a flash of the wrong theme on load.
• UI-05 Responsive down to phone width; usable one-handed for the discovery feed and calendar.
• UI-06 Keyboard accessible, visible focus, WCAG AA contrast checked for every theme.
• UI-07 Pages: Home (now playing, recent adds, queue), Discover, Calendar, Library (artists, albums, wanted, review), Downloads (queue, history, failed), Stats, Jobs, Settings, Users.
• UI-08 Library overviews, lazy images and favicon. Library tabs show whole-library overview counts from `GET /api/library/summary` instead of the old loaded-count header text, and pictures lazy-load as rows scroll into view. The browser favicon matches the app logo and follows the browser's light or dark setting.
Security
• SEC-01 TIDAL, Plex, ListenBrainz and Last.fm tokens are encrypted at rest with an app key from a Kubernetes Secret; never logged or returned by the API.
• SEC-02 Secure, HTTP-only session cookies; CSRF protection on forms; sessions expire after 30 days idle.
• SEC-03 Webhook and listen-ingest endpoints authenticate with per-endpoint secrets or per-user tokens, and can be rotated from the UI.
• SEC-04 Container runs as non-root with a read-only root filesystem; only the data volumes are writable.
Reliability
• REL-01 Downloads resume, files move atomically, and a crash never leaves a half-written album in the library.
• REL-02 Graceful shutdown finishes the current track and returns the rest to the queue.
• REL-03 Database migrations run automatically before the app starts.
• REL-04 Web requests do not hang on TIDAL. A web request that needs TIDAL waits at most about 5 seconds for provider and rate-limiter work (and up to 10 seconds for a concurrent fetch of the same artist's TIDAL extras), then returns 503 with `Retry-After` while TIDAL is busy or paused; the artist re-sync dialog shows `TIDAL is busy` with `Try again`.
Observability
• OBS-01 Structured JSON logs.
• OBS-02 Prometheus metrics at /metrics: queue depth, downloads, bytes per day, 429 count, job durations, link status.
• OBS-03 `/healthz` is an event-loop liveness check that returns `{"status":"ok"}` without touching the database or worker thread pool. `/readyz` checks the database and migration state on a dedicated connection pool with a 3-second timeout, returning 200 only when the database is reachable and the Alembic revision matches head (503 on failure or timeout, with both booleans false on timeout). Use liveness period >=10 s, timeout 5 s, failureThreshold 3.
API and config
• API-01 Everything the UI does is in a REST API with OpenAPI docs at /api/docs, so Home Assistant or scripts can drive it.
• API-02 Settings: bootstrap values from env vars, everything else edited in the UI and stored in the database.
Performance
• PERF-01 UI pages respond within 500 ms at the 95th percentile on a 100,000-track library.
• PERF-02 Library import is limited by MusicBrainz’s 1 request/s, so it shows progress and can be paused and resumed.
Quality
• QA-01 Unit tests for the core rules (version picking, scoring, dedupe, path templates) with at least 80% coverage of that code.
• QA-02 No real TIDAL, Plex or MusicBrainz calls in CI; HTTP is recorded into fixtures.
• QA-03 A Playwright smoke test that loads each page in light and dark mode.
CI/CD and deployment
Every push to main gets the next semantic version as a git tag, builds a multi-arch image to ghcr.io/sepffuzzball/musicbuddy, and Flux picks up the new tag. The version lives only in tags, so the pipeline never commits back to main and never triggers itself.
GitHub Actions
• CI-01 ci.yml on pull requests: Ruff, mypy, ESLint, Prettier check, pytest, Vitest, Playwright smoke, and an image build without push.
• CI-02 release.yml on push to main, in a concurrency group so releases run one at a time:
    1.  Run the same checks as CI.
    2.  Work out the next version from Conventional Commits since the last tag (feat = minor, fix and everything else = patch, ! or BREAKING CHANGE = major). Start at v0.1.0.
    3.  Push tag vX.Y.Z and create a GitHub Release with generated notes.
    4.  Build with Buildx for linux/amd64 and linux/arm64, using the GitHub Actions cache.
    5.  Push tags X.Y.Z, X.Y, latest and sha-<short>, with OCI labels including org.opencontainers.image.source.
    6.  Attach SBOM and build provenance.
• CI-03 Workflow permissions: contents: write, packages: write, id-token: write; authenticate to GHCR with GITHUB_TOKEN.
• CI-04 The version is passed as a build argument and shown in the UI footer and /api/version.
• CI-05 Renovate or Dependabot for Python, npm, base image and Actions updates.
• CI-06 Make the GHCR package public, or the cluster needs an image pull secret.
Container image
• IMG-01 Multi-stage Dockerfile: Node stage builds the frontend; Python slim stage with uv-installed dependencies plus ffmpeg, flac, chromaprint and rsgain.
• IMG-02 Runs as UID 1000 by default; the real UID/GID comes from the pod’s securityContext to match the library share.
• IMG-03 One image, three commands: musicbuddy web, musicbuddy worker, musicbuddy migrate.
Kubernetes and Flux
• K8S-01 The repo ships a Kustomize base in deploy/: Deployments for web and worker, Service, Ingress (and an HTTPRoute variant), ConfigMap, an ExternalSecret example and a SOPS example, and a migration Job or init container.
• K8S-02 Volumes: the music library as an RWX PVC shared with Plex; a staging PVC (or a sized emptyDir) for downloads in progress.
• K8S-03 Worker: 1 replica, Recreate strategy. Web: 1 to 2 replicas. Suggested requests: web 256 MiB, worker 1 GiB because of ffmpeg.
• K8S-04 Probes on /healthz and /readyz; pod securityContext with non-root, read-only root filesystem and fsGroup.
• K8S-05 Database: the PostgreSQL database you provide, passed as DATABASE_URL from a Secret. MusicBuddy needs one database and an owning role, and runs its own migrations.
• K8S-06 Flux image automation (in your fleet repo): an ImageRepository for the GHCR image, an ImagePolicy with a semver range such as >=0.1.0, and an ImageUpdateAutomation that rewrites the tag on lines marked with the policy, for example:
image: ghcr.io/sepffuzzball/musicbuddy:0.1.0 # {"$imagepolicy": "flux-system:musicbuddy"}
Pangolin
Pangolin publishes MusicBuddy and puts its sign-in in front of every request, so anything that cannot sign in through a browser needs its own route. Pangolin rules can bypass auth for matching paths and are evaluated in priority order.
Path	Caller	Route
/hooks/plex/<secret>	Plex Media Server	Internal Service URL; a Pangolin bypass rule only if Plex is off-site
/1/submit-listens, /1/validate-token	Music Assistant	Internal Service URL
/calendar.ics	Phone calendar apps	Pangolin bypass rule; per-user token in the URL
/auth/tidal/callback, Plex sign-in	The person’s browser	No bypass; the browser is already signed in to Pangolin
Everything else	Browser	Pangolin auth, then MusicBuddy’s own sign-in
• PGN-01 One Pangolin HTTP resource for the web Service; Pangolin terminates TLS.
• PGN-02 The web Service is also reachable on the LAN (internal ingress or LoadBalancer), so Plex and Music Assistant post to it directly.
• PGN-03 Every path that bypasses Pangolin checks its own secret or token.
• PGN-04 Run Pangolin 1.21.0 or later: earlier versions could apply a bypass rule to a protected path reached through URL-encoded slashes and dot segments (advisory). MusicBuddy also rejects non-canonical paths.
• PGN-05 Forwarded headers (X-Forwarded-For, X-Forwarded-Proto, and Pangolin’s identity headers) are trusted only from the Pangolin connector’s IPs, set in config.
• PGN-06 The public base URL is a setting, used for OAuth redirects and iCal links. The hostname is still to be chosen.
Roadmap and acceptance criteria
The riskiest piece, the TIDAL download pipeline, comes right after the foundations, so a dead end shows up before anything is built on it. Scrobbling and discovery follow once the library is reliable.
[widget]
Each milestone ships when every box below is ticked; the gate on the right is the one check that matters most.
M0 Foundations
[ ] Repository scaffolded per the builder brief, with AGENTS.md and docs/REQUIREMENTS.md.
[ ] A merge to main produces a vX.Y.Z tag, a GitHub Release and a multi-arch image on GHCR.
[ ] deploy/ applies cleanly; Flux image automation bumps the tag in the fleet repo.
[ ] Sign in with Plex, bootstrap admin, Admin and Member roles.
[ ] App shell with shadcn/ui and a light, dark and system theme switcher.
M1 TIDAL and library
[ ] Admin links the download account; members link their personal TIDAL.
[ ] Library import with match confidence and a review queue.
[ ] Search TIDAL and download an album through the full pipeline; the decoded-audio hash check passes and Plex shows the album.
[ ] Version rules unit-tested: explicit vs clean, hi-res vs lossless, deluxe vs standard, Atmos skipped.
M2 Monitoring and calendar
[ ] Monitor an artist with a policy; wanted list fills from TIDAL.
[ ] Calendar in month, week and list views, plus the per-user iCal feed.
[ ] Availability polling triggers automatic downloads.
[ ] Rate limiter, caps, backoff, priority order and quiet hours, with a Jobs page.
[ ] Notifications through Apprise.
M3 Listening history
[ ] Plex webhook endpoint and history poller, deduplicated.
[ ] ListenBrainz-compatible ingest with per-user tokens, tested from Music Assistant.
[ ] Stats pages per person and for the household.
[ ] Optional relay to Last.fm and ListenBrainz.
M4 Discovery
[ ] Candidates from ListenBrainz, Last.fm and TIDAL; scores with explanations.
[ ] Feed with add, grab one album, not interested and later; owned and dismissed artists never appear.
[ ] Auto-add with per-person threshold, weekly cap and optional approval.
M5 Hardening
[ ] Metadata drift check, review list and quality-upgrade scan.
[ ] Tokyo Night and Catppuccin themes, contrast-checked.
[ ] Metrics, example alerts and user docs.
[ ] 30 days running without a TIDAL lockout, then tag v1.0.0 with a feat!: commit.
Brief for the AI builder
Build milestone by milestone, keep every requirement ID traceable to code and tests, and stop to ask before changing the stack or anything marked as a decision.
Working rules
1.  Before writing code, save this document as docs/REQUIREMENTS.md and write AGENTS.md (and a CLAUDE.md that points to it) with the rules below and the commands to lint, test and run locally.
2.  Work one milestone at a time. Each milestone is one or more pull requests; do not start the next until its acceptance criteria pass.
3.  Use Conventional Commits; reference requirement IDs in commit bodies and PR descriptions (for example Implements LIB-03, CAL-04).
4.  Write tests first for core rules: version picking, discovery scoring, listen dedupe, path templates, rate limiter.
5.  Never call real TIDAL, Plex or MusicBrainz in tests. Record HTTP into fixtures; scrub tokens.
6.  Put every external service behind an interface in providers/, with a fake implementation used in tests and in a DEMO_MODE that runs the UI with sample data.
7.  Never commit secrets. Example values live in .env.example.
8.  If a requirement is unclear or conflicts with another, add it to Open questions and ask, rather than guessing.
Repository layout
musicbuddy/
├─ backend/
│  ├─ src/musicbuddy/
│  │  ├─ api/          # FastAPI routers, auth, webhooks, ListenBrainz ingest
│  │  ├─ core/         # settings, crypto, rate limiter, logging
│  │  ├─ db/           # SQLAlchemy models, Alembic migrations
│  │  ├─ providers/    # tidal/, plex/, musicbrainz/, listenbrainz/, lastfm/, acoustid/
│  │  ├─ pipeline/     # version picking, download, remux, tag, place
│  │  ├─ discovery/    # seeds, candidates, scoring
│  │  ├─ calendar/     # release tracking, availability polling, iCal
│  │  └─ jobs/         # queue tasks and schedules
│  └─ tests/
├─ frontend/            # React + Vite + shadcn/ui, themes in src/styles/themes/
├─ deploy/              # Kustomize base and examples
├─ docs/
├─ .github/workflows/   # ci.yml, release.yml
├─ Dockerfile
└─ AGENTS.md
Definition of done for each pull request
[ ] Lint, type checks and tests pass in CI.
[ ] New behavior has tests; requirement IDs listed in the PR.
[ ] New settings documented in docs/configuration.md and .env.example.
[ ] Database changes come with an Alembic migration.
[ ] UI changes checked in light and dark mode.
Risks and open questions
The biggest risk is the TIDAL download path: it relies on an unofficial API that TIDAL does not sanction and can break or block at any time.
Risks
Risk	Effect	Mitigation
Downloading through TIDAL’s session API is outside what TIDAL’s terms allow	The download account could be warned or suspended	One account, low daily caps, human-like pacing; provider interface so the source can be swapped; your call to accept
TIDAL rotates client keys or changes the session API	Downloads stop until tidalapi is updated	Link-health job alerts at once; pin and update the library; metadata and history keep working
Plex webhooks need Plex Pass; account ID can arrive as 0	Plays missed or not attributed	History polling as back-fill; UI warning on the account-ID quirk
MusicBrainz 1 request/s limit	First import of a large library takes hours	Progress, pause and resume; MBID cache; optional local MusicBrainz mirror later
Similar-artist data is thin for niche genres (MetaBrainz)	Weak recommendations for some people	Blend three sources; show the explanation so bad picks are easy to dismiss
Editions and versions create duplicates	Wasted space, cluttered Plex	ISRC and MBID dedupe; one edition per release by default
Hi-res files fill the share	Downloads stall	Quotas, daily caps, disk guard
Open questions
[ ] Test whether Music Assistant playing from Plex also shows in Plex history. If it does, SCR-04 must merge those pairs. Test during M3.
[ ] Hostname for the Pangolin resource and the TIDAL redirect URI.
[ ] Which Plex library section or sections MusicBuddy manages.
[ ] (2026-12-18) Quota can overshoot when two downloads for the same member run at once (up to the remaining allowance per extra download); acceptable for one household? (USR-05)
[ ] (2026-12-18) Notifications are delivered at least once: a send that succeeds just before a crash can be resent once. (CAL-06)
[ ] (2026-12-18) Notifications whose only destinations are invalid still get bookkeeping retries (no sends). (CAL-06)
[ ] (2026-12-18) Recycle locking needs NFSv4 or storage with working POSIX locks; NFSv3 without lockd is unsupported. (LIB-04, ARCH-03)
[ ] (2026-12-18) TIDAL CDN host allowlist (audio.tidal.com, resources.tidal.com) was derived from tidalapi source, not observed traffic; confirm during live testing. (INT-03)
[ ] (2026-12-18) Plex webhook media.stop may omit viewOffset; partial plays then rely on media.scrobble and history polling. (INT-06, SCR-03)
[x] (2026-12-18) Plex webhook Account.id is server-local (owner = 1), not the plex.tv account id; M3 maps it via server accounts plus manual admin mapping. Resolved 2026-12-20: identities are numeric plex.tv account IDs; Plex account sync maps server accounts from home and server-shared identities plus the verified owner, preserves manual links/unlinks, and attributes prior plays for existing unambiguous mappings. (USR-01, INT-06, INT-07)
[ ] (2026-12-20) Decided: Plex account sync auto-matches server-local accounts to plex.tv identities by unique name or username; ambiguous names stay unmapped with a warning. Because profiles are auto-created, a unique but wrong name match can attribute plays to that profile; admins correct it in Settings > Plex accounts, where manual mappings win and are kept. MusicBuddy never auto-maps guest account 0, but an admin may map it manually and that manual mapping is preserved. (USR-10, INT-06, INT-07)
[ ] (2026-12-18) Demo album covers in frontend/public/art are copyrighted; decide before making the repo public.
[ ] (2026-12-18) Decision (user, 2026-12-18): Now Playing is shared with the whole household; Settings explains this. (USR-08)
[ ] (2026-12-18) Decision (user, 2026-12-18): import uploads use a shared ReadWriteMany /staging volume mounted in web and worker. (SCR-01, ARCH-03)
[ ] (2026-12-18) Household and personal stats/recent queries should be benchmarked at 1M listens during M5 hardening; add first-seen summaries if new-artists aggregation misses the 500 ms target. Benchmarked 2026-12-18 (backend/tests/perf, `uv run pytest -m perf tests/perf -s`): all page endpoints p95 < 500 ms at 100k tracks / 1M listens after migration 0014 indexes and a single-query stats rewrite; household year/all stats are the slowest at ~380-460 ms p95 (about 10% headroom). If listen history grows well beyond 1M, add first-seen/rollup summary tables. (PERF-01)
[ ] (2026-12-18) Decision (user, 2026-12-18): household recent-plays history, with names, tracks and times, is visible to every household member, like Now Playing; Settings explains this. (USR-08, SCR-07)
[ ] (2026-12-18) Migration 0010 adds listen_observations without backfilling observations for listens stored under 0009; no 0009 database has been deployed, so no backfill is planned. (SCR-04)
[ ] (2026-12-18) Expired Last.fm link-state rows are pruned when a new link starts; no separate cleanup job. (INT-18)
[ ] (2026-12-18) A Last.fm callback from the wrong browser session consumes the link state; the person just starts linking again. (INT-18)
[ ] (2026-12-18) Orphaned import uploads are swept during import and relay jobs (and on terminal job transitions), not on a separate timer; revisit in M5 if staging fills up. (SCR-01)
[ ] (2026-12-18) ListenBrainz Labs similar-artists algorithm name and response shape are unverified; LISTENBRAINZ_SIMILAR_ALGORITHM is configurable and parsing is defensive. Confirm during live testing. (INT-16)
[ ] (2026-12-18) TIDAL similar artists have no score; similarity is derived from list rank. (INT-17, DIS-02)
[ ] (2026-12-18) An auto-add pick that hits an artist identity conflict at write time still used a prefetch slot, so that night's run may add fewer than the weekly cap; the stored cap count stays correct. (DIS-07)
[ ] (2026-12-18) The Discover page recognizes the "TIDAL isn't connected" 409 by its text; a machine-readable error code would be sturdier. Revisit in M5. (DIS-06)
[ ] (2026-12-18) Artist identity conflicts (MBID and TIDAL id on different library rows) need an admin merge tool; until then Add/Grab return 409. (DIS-06, LIB)
[ ] (2026-12-18) Recycle folder has no Restore button; files are restored manually from .recycle (documented in the user guide). (LIB-04, LIB-06)
[ ] (2026-12-19) Decided: one flat theme list of 10 values (system, light, dark, tokyo-night, tokyo-night-storm, tokyo-night-day, catppuccin-latte/frappe/macchiato/mocha). (UI-05)
[ ] (2026-12-19) Decided: duplicates default to Review; keep_best is optional and never auto-resolves ambiguous or compilation groups. (LIB-05)
[ ] (2026-12-19) Decided: metadata autofix defaults to ids, explicit and artwork; titles and track numbers go to Review. (META-02)
[ ] (2026-12-19) Decided: destructive and warning text meets 4.5:1 contrast in every theme; --primary was darkened slightly in light, tokyo-night-day, catppuccin-latte and catppuccin-frappe. (UI-06)
[ ] (2026-12-19) Upgrade manifest conflicts ("manual reconciliation needed" job warning) have no UI; the operator resolves them from the recycle folder and job warnings. (LIB-04)
[ ] (2026-12-19) Leftover staging after a failed cleanup must be removed manually (job warning). (LIB-04)
[ ] (2026-12-19) Stats parity uses Python name ordering for top-artist ties; on a non-C database collation, tie order may differ from SQL ordering. (PERF-01)
[ ] (2026-12-19) Four one-off e2e failures seen during M4/M5 runs did not reproduce; watch for flakiness. (QA-03)
[x] (2026-12-19) frontend/public/art demo covers: confirm they're licensed for distribution or replace them with generated art before release. Resolved 2026-12-19: replaced with original generated placeholder art before the first push. (UI)
[ ] (2026-12-19) Stats in the viewer's time zone (tz param) are slower than UTC: household all-time at 1M listens is ~310 ms p95 over a few years of history and ~470 ms p95 over 2005-2026, under the 500 ms PERF-01 limit but with little headroom. Next step if needed: a per-hour listen rollup table maintained on every listen write path. (PERF-01, LST)
[ ] (2026-12-20) Decided: Plex account sync provisions default-deny listening-only profiles for home/server-shared identities plus the verified owner; admins grant or revoke member login on Users; revoke clears sessions and stored Plex token but keeps profile, listens and recommendations; profiles remain after sharing stops and discovery weight fades with plays; env allowlists stay configuration-managed and only env grants admin; bootstrap is disabled by the first successful admin Plex login, not by sync. (USR-03, USR-10, INT-06)
[ ] (2026-12-20) Decided: import rejects oversize identifiers instead of truncating, keeps raw tags in metadata, bounds long display names with a deterministic suffix, and ignores oversized numeric tags (track and disc numbers, year). (LIB-01)
[ ] (2026-12-20) Decided: MusicBrainz throttles each HTTP attempt including retries; metadata verify stops MusicBrainz release lookups for the rest of a run after 5 consecutive MusicBrainz request failures (outages such as repeated 5xx or timeouts) and warns instead of failing the job; a not-found answer resets the count. (INT-15, META-03)
[ ] (2026-12-20) Decided: Review Match and Ignore persist for the same track across re-import and Ignore keeps the file; Move to recycle checks the current file and confirms path and version, moves one file into the configured recycle retention, restores it or leaves a conflict entry without removing the track if the file is swapped mid-move, and restore remains manual before purge. (LIB-06)
[ ] (2026-12-20) Decided: global Cmd/Ctrl+K search lists TIDAL artists not yet monitored when the download account is linked and opens the Add dialog; the Add dialog chooses policy and release types up front; add fetches the artist name from TIDAL for linking, links a single unlinked same-name library artist and returns 409 for several; for a member who needs approval, the link and chosen policy/release types apply only on approval, and rejecting changes nothing. (LIB-02, LIB-06)
[ ] (2026-12-20) Decided: Jobs pages 25 per page, filters by type, shows chronological attempts and expandable warnings; manual retry clears that job's previous warnings while keeping other state. The scheduler prunes the oldest done/cancelled jobs by finish time to the latest 1000 globally in batches at most every 10 minutes, always keeps cancelled downloads for partial-replacement recovery, keeps failed/rejected/active/approval/recovery jobs, cascades runs, and history/metrics reflect retained jobs. (JOB-04)
[ ] (2026-12-22) Decided: Library opens on the Artists tab; the Artists tab loads every matching artist in one request (GET /api/library/artists without limit returns all, limit 1-100 optional), lazy-loading images on scroll, and its filter searches the whole library server-side. Albums loads more on scroll with Show more and Retry fallback. Each tab has a whole-library overview from GET /api/library/summary instead of old loaded-count header text; wanted.total matches the Wanted list while status buckets count independently and may exceed it. (LIB-08)
[ ] (2026-12-21) Decided: the artist page at /library/artists/{id} shows owned albums, missing releases (wanted, queued, downloading or failed), upcoming releases in the configured time zone, TIDAL photo, bio, top 10 popular tracks and a lazily loaded discography. GET /api/artists/{id} and GET /api/artists/{id}/tidal serve it; TIDAL needs the linked download account, is cached 1 hour in the web process and is cleared on link/unlink. Artists without a TIDAL link offer Find on TIDAL to members; admins see Match on TIDAL instead, and global search opens library artists' pages. (LIB-02, LIB-03, LIB-06, LIB-09)
[ ] (2026-12-21) Decided: Plex avatar URLs are stored per user at sign-in and account sync (users.plex_thumb, migration 0018_user_avatar) and served by MusicBuddy at GET /api/users/{id}/avatar from https plex.tv hosts and public IPs only, images up to 1 MB, cached 24 hours server-side; browsers never contact plex.tv. Any signed-in household member can view enabled users' avatars (same visibility as names) and disabled users' avatars are not served; avatars redirecting off plex.tv fall back to initials. (USR-08, USR-10, USR-11)
[ ] (2026-12-21) Open follow-up: avatars are served for all enabled users, but members currently see other people's avatars only where the UI shows them (admins see them on Users; members see initials for others). Extend member-facing avatar display later. (USR-11)
[ ] (2026-12-22) Decided: Library tabs show whole-library overview counts from GET /api/library/summary instead of the old loaded-count header text, pictures lazy-load as rows scroll into view, and the favicon matches the app logo and follows the browser light/dark setting. (UI-08)
[ ] (2026-12-23) Decided: admins can re-sync an artist from TIDAL from the artist page overflow menu. The preview and confirm use GET/POST /api/artists/{id}/resync with a manifest version (POST returns 202 {id}, or 409 if a re-sync for the artist is queued, running or paused; only one confirm per artist goes through at a time and only one re-sync per artist runs at a time). Failed or cancelled re-syncs cannot be retried or resumed from Jobs (409 Start a new re-sync from the artist page); paused ones can resume. Album folders may contain only that album's tracks, cover/folder/front/album artwork images (jpg, jpeg, png, webp) and .cue/.log/.m3u/.m3u8 files; other files (including other images, .txt and .nfo) or symlinks block it and name the offending files. Before the first move the job re-checks the manifest version, TIDAL link, every album, track path and file; waits 5 minutes and retries if TIDAL is unreachable; stops if a release disappeared; and reserves releases for the artist (stopping if another artist has one). Once any album has moved, a later changed album is skipped with a job warning and left in place, and downloads still queue. Cleanup runs first and queued downloads for the artist wait for it; only running or mid-publish downloads delay cleanup (by 5 minutes). Cleanup recycles folders, removes the albums and tracks, rescans Plex and resets affected listens for re-matching, keeping listening history; the recycle purge keeps those recycled copies until the job ends. Downloads queue per policy as user-less backfill jobs that follow daily caps/guards even with Auto-download off, fetch exactly the confirmed TIDAL release (no edition substitution; fail with TIDAL no longer offers this exact release), stay on the same artist, and fail instead of overwriting a destination folder that has files. Re-sync starts monitoring and resumes after a restart without moving completed folders again. (LIB-10, JOB-02)
[ ] (2026-12-23) Decided: /healthz is event-loop liveness with no DB or threadpool work; /readyz uses a dedicated connection pool and 3-second timeout for DB and migration checks. Web TIDAL waits are bounded (about 5 seconds for provider/limiter work, 10 seconds for a concurrent per-artist TIDAL extras lock) and return 503 with Retry-After when busy or paused, with the UI showing TIDAL is busy and Try again. Recommend liveness period >=10 s, timeout 5 s, failureThreshold 3; liveness failures under load should prompt checking slow TIDAL/DB and upgrading to this version. (REL-04, OBS-03)
[ ] (2026-12-23) Decided: the in-process Plex avatar cache is capped at 512 entries and 32 MiB (oldest evicted first), with 24-hour server TTL and browser Cache-Control private, max-age=3600. (USR-11)
[ ] (2026-12-24) Unresolved and not assumed: member-requested explicit TIDAL matching, and changing an artist that is already linked (including replacing or merging linked rows), are out of scope for now. Admins explicitly match only unlinked artists. (LIB-09, LIB-02)
[ ] (2026-12-30) Decided: live workers with a linked shared TIDAL download account queue the `artist_match` metadata job `Match artists on TIDAL` for unlinked library artists at the initial scheduler check, pick up new artists after imports about once a minute and retry remaining ones weekly in resumable 20-artist batches under TIDAL rate limits. It auto-links only under the LIB-02 exact unique-match rule, never replaces existing or manual links, and changes no settings, files, activation, downloads, quota or re-sync. (LIB-01, LIB-02, LIB-09, JOB-02)
Decisions
Topic	Decision	Requirement
Download account	One shared TIDAL account does every download	USR-06
Singles later on an album	Remove the single once the album is downloaded	CAL-05
Editions	Most complete edition by default	Version rule 3
Member approval	Not required for adds or auto-adds	USR-04, DIS-07
Database	Provided PostgreSQL via DATABASE_URL	K8S-05
Public access	Behind Pangolin	PGN-01 to PGN-06
Sources
• TIDAL API overview (api-evangelist)
• tidalapi on PyPI
• tidalapi PKCE and DASH example
• mopidy-tidal README
• Plex webhooks
• Plex forum: webhook account ID is 0
• multi-scrobbler 0.12.1 release note (Music Assistant 2.8.0 custom ListenBrainz URL)
• MusicBrainz API rate limiting
• MetaBrainz forum: how similar artists work
• MusicBrainz blog: API changes for scrapers
• MetaBrainz blog: similar-artist datasets
• Pangolin rules
• Pangolin forwarded headers
• VulnCheck: Pangolin before 1.21.0 path-rule bypass

User override (2026-12-17)
Work through the basics M1-M5 in order, use local automated tests per phase, defer user live acceptance until the end.
