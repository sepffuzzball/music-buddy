# MusicBuddy milestones

Requirements are in [REQUIREMENTS.md](REQUIREMENTS.md). Contributor rules and
verification commands are in [AGENTS.md](../AGENTS.md). Configuration is in
[configuration.md](configuration.md) and deployment details are in
[deploy/README.md](../deploy/README.md).

Status: M0-M5 are done for local testing as recorded below; only the final live
acceptance remains. Live release, live Plex sign-in and cluster acceptance are
still pending.

## M0 Foundations

| Gate | Status |
| --- | --- |
| Repository scaffolded per the builder brief, with `AGENTS.md` and `docs/REQUIREMENTS.md` | Present and verified locally: backend, frontend app, configuration, `deploy/`, `Dockerfile`, `.github/workflows/` and docs exist; see verification record below |
| A merge to main produces a `vX.Y.Z` tag, a GitHub Release and a multi-arch image on GHCR | Workflows and version script present; 26 version-script tests pass; live tag, GitHub Release and GHCR image not yet run (unverified) |
| `deploy/` applies cleanly; Flux image automation bumps the tag in the fleet repo | Kustomize base renders and client dry-run of 7 Kubernetes objects passes; actual cluster apply and Flux fleet tag bump pending (unverified) |
| Sign in with Plex, bootstrap admin, Admin and Member roles | 34 backend tests pass with mock Plex only (`respx` and `FakePlexProvider`); live plex.tv sign-in unverified |
| App shell with shadcn/ui and a light, dark and system theme switcher | App shell, pages, theme switcher and server-saved theme preference implemented; 26 Vitest and 103 Playwright tests pass (1 phone-only skip) |

### M0 requirement IDs and paths

| Requirement IDs | Scope | Paths |
| --- | --- | --- |
| `USR-01`, `USR-03` | Plex PIN/OAuth login, bootstrap admin, Admin/Member roles | `backend/src/musicbuddy/api/auth.py`, `backend/src/musicbuddy/core/`, `backend/src/musicbuddy/db/`, `backend/src/musicbuddy/providers/plex/`, `backend/tests/`, `frontend/src/api.ts`, `frontend/src/pages/login.tsx`, `frontend/e2e/smoke.spec.ts` |
| `UI-01`, `UI-02`, `UI-04` | shadcn/ui shell, pages, light/dark/system themes, per-user theme preference | `frontend/src/`, `frontend/src/components/theme-provider.tsx`, `frontend/src/components/theme-picker.tsx`, `frontend/src/components/ui/`, `frontend/src/index.css`, `frontend/e2e/smoke.spec.ts`, `backend/src/musicbuddy/api/auth.py` |
| `ARCH-01` | Web process serves built frontend as static files | `backend/src/musicbuddy/main.py`, `frontend/`, `Dockerfile` |
| `API-01` | REST API with OpenAPI docs at `/api/docs` | `backend/src/musicbuddy/main.py`, `backend/src/musicbuddy/api/`, `backend/tests/` |
| `CI-01`, `CI-02`, `CI-03`, `CI-04` | PR CI, release tag/Release/multi-arch GHCR flow, workflow permissions, version in `/api/version` and UI | `.github/workflows/ci.yml`, `.github/workflows/release.yml`, `.github/scripts/version.py`, `.github/scripts/test_version.py`, `Dockerfile`, `backend/src/musicbuddy/main.py`, `frontend/src/components/app-sidebar.tsx`, `frontend/src/pages/settings.tsx` |
| `IMG-01`, `IMG-02`, `IMG-03` | Multi-stage image with Node and Python plus audio tools, UID 1000, `web`/`worker`/`migrate` commands | `Dockerfile`, `backend/src/musicbuddy/cli.py`, `deploy/` |
| `K8S-01` to `K8S-06` | Kustomize base, web/worker deployments, storage, probes, security context, database secret, Flux image automation example | `deploy/`, `deploy/README.md`, `docs/configuration.md` |
| `PGN-01` to `PGN-06` | Pangolin resource, LAN reachability, bypass-path auth, version, trusted proxy headers, public base URL | `deploy/README.md`, `deploy/ingress.yaml`, `deploy/examples/httproute.yaml`, `backend/src/musicbuddy/core/config.py`, `backend/src/musicbuddy/main.py`, `docs/configuration.md` |

### M0 verification record

- Setup: `uv sync` installs the backend; `npm ci` installs the frontend.
- Backend: `cd backend && uv run pytest` passed 34 tests. `uv run ruff check .`
  passed and `uv run mypy src` reported no issues. Plex is mocked only (`respx`
  and `FakePlexProvider`); no live external calls.
- Release version script: `python3 -m unittest discover -s .github/scripts`
  passed 26 tests.
- Frontend: `cd frontend && npm run test` passed 26 Vitest tests.
  `npm run e2e` passed 103 Playwright tests with 1 phone-only skip (mobile
  navigation drawer skipped on desktop), covering demo and empty production
  states in light and dark themes. `npm run lint`, `npm run build` and
  `npx prettier --check .` passed.
- Deployment: `kubectl kustomize deploy | kubectl apply --dry-run=client -f -`
  succeeded for 7 Kubernetes objects (ConfigMap, Service, two PVCs, two
  Deployments, Ingress). Actual cluster apply and Flux image automation remain
  pending acceptance.
- Configuration: [configuration.md](configuration.md) and `.env.example` are
  present. Export environment variables in each backend terminal before
  running `uv` commands; `.env` is not loaded automatically. Run web and worker
  in separate terminals.
- Frontend dev proxy: `VITE_API_PROXY` is commented in root `.env.example` and
  documented in [configuration.md](configuration.md). It is dev-only, used when
  `npm run dev` runs from `frontend/`, and proxies `/api` and
  `/auth/plex/callback`. With the proxy, backend `PUBLIC_BASE_URL` must match
  the frontend dev origin. Without it, the dev server uses in-browser fake data;
  production builds call the same-origin backend and show empty states on a
  fresh database.
- Distribution note: the demo art in `frontend/public/art/` is original
  generated placeholder art (see `frontend/public/art/CREDITS.md`).
- Pending live checks: no merge-to-main tag, GitHub Release, GHCR multi-arch
  push, Flux tag bump, live plex.tv sign-in or real cluster apply is claimed
  yet.

## Milestones M1-M5

Grouping follows the roadmap in `docs/REQUIREMENTS.md`. All of M0-M5 are done
for local testing; only the final live acceptance remains.

### M1 TIDAL and library

- IDs: `USR-02`, `USR-06`, `USR-07`, `INT-01` to `INT-05`, `INT-10`,
  `INT-13`, `INT-15`, `INT-19`, `LIB-01`, `LIB-06`, `LIB-07`, `CMP-01`,
  `CMP-02`, `ARCH-03`, `REL-01`, `REL-03`, `QA-01` (version picking, path
  templates), `QA-02`.
- Planned paths: `backend/src/musicbuddy/providers/`, `backend/src/musicbuddy/pipeline/`,
  `backend/src/musicbuddy/db/`, `backend/src/musicbuddy/api/`,
  `backend/tests/`, `frontend/src/`, `frontend/e2e/`.

#### M1 gate

| Gate | Status |
| --- | --- |
| Admin links the download account; members link their personal TIDAL | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Library import with match confidence and a review queue | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Search TIDAL and download an album through the full pipeline; the decoded-audio hash check passes and Plex shows the album | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Version rules unit-tested: explicit vs clean, hi-res vs lossless, deluxe vs standard, Atmos skipped | Done for local testing (2026-12-18); user live acceptance deferred to the end |

#### M1 verification record

- Status: Done for local testing (2026-12-18); user live acceptance deferred to
  the end.
- Backend: 183 tests passed at the time.
- Pending live checks: TIDAL download and Plex checks.

### M2 Monitoring and calendar

- IDs: `USR-04`, `USR-05`, `USR-09`, `LIB-02`, `LIB-03`, `CAL-01` to
  `CAL-06`, `JOB-01` to `JOB-04`, `RATE-01` to `RATE-07`, `INT-14`,
  `INT-15`, `ARCH-02`, `REL-02`, `QA-01` (limiter).
- Planned paths: `backend/src/musicbuddy/calendar/`, `backend/src/musicbuddy/jobs/`,
  `backend/src/musicbuddy/core/`, `backend/src/musicbuddy/db/`,
  `backend/tests/`, `frontend/src/`, `frontend/e2e/`.

#### M2 gate

| Gate | Status |
| --- | --- |
| Monitor an artist with a policy; wanted list fills from TIDAL | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Calendar in month, week and list views, plus the per-user iCal feed | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Availability polling triggers automatic downloads | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Rate limiter, caps, backoff, priority order and quiet hours, with a Jobs page | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Notifications through Apprise | Done for local testing (2026-12-18); user live acceptance deferred to the end |

#### M2 verification record

- Status: Done for local testing (2026-12-18); user live acceptance deferred to
  the end.
- Backend: 437 tests passed; `ruff` and `mypy` clean after four review rounds.
- Frontend: 92 unit tests passed; lint and build passed; 212 Playwright e2e tests
  passed (2 skipped).
- Pending live checks: user live acceptance deferred to the end.

### M3 Listening history

- IDs: `USR-08`, `INT-06` to `INT-09`, `INT-11`, `INT-12`, `INT-18`,
  `SCR-01` to `SCR-07`, `QA-01` (dedupe).
- Planned paths: `backend/src/musicbuddy/api/`, `backend/src/musicbuddy/providers/`,
  `backend/src/musicbuddy/jobs/`, `backend/src/musicbuddy/db/`,
  `backend/tests/`, `frontend/src/`, `frontend/e2e/`.

#### M3 gate

| Gate | Status |
| --- | --- |
| Plex webhook endpoint and history poller, deduplicated | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| ListenBrainz-compatible ingest with per-user tokens, tested from Music Assistant | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Stats pages per person and for the household | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Optional relay to Last.fm and ListenBrainz | Done for local testing (2026-12-18); user live acceptance deferred to the end |

#### M3 verification record

- Status: Done for local testing (2026-12-18); user live acceptance deferred to
  the end.
- Backend: 624 tests passed; `ruff` and `mypy` clean after four review rounds.
- Frontend: 107 unit tests passed; lint, build and `prettier` passed; 248
  Playwright e2e tests passed (2 skipped); the listening spec passed 36 tests
  after the note change.
- Pending live checks:
  - Plex webhook from a real server (Account.id mapping, viewOffset on
    media.stop).
  - Plex history polling.
  - Music Assistant ListenBrainz submissions.
  - Last.fm and ListenBrainz relays with real accounts.
  - RWX /staging volume upload across web and worker.

### M4 Discovery

- IDs: `DIS-01` to `DIS-09`, `INT-16`, `INT-17`, `QA-01` (scoring).
- Planned paths: `backend/src/musicbuddy/discovery/`, `backend/src/musicbuddy/providers/`,
  `backend/src/musicbuddy/jobs/`, `backend/tests/`, `frontend/src/`,
  `frontend/e2e/`.

#### M4 gate

| Gate | Status |
| --- | --- |
| Candidates from ListenBrainz, Last.fm and TIDAL; scores with explanations | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Feed with add, grab one album, not interested and later; owned and dismissed artists never appear | Done for local testing (2026-12-18); user live acceptance deferred to the end |
| Auto-add with per-person threshold, weekly cap and optional approval | Done for local testing (2026-12-18); user live acceptance deferred to the end |

#### M4 verification record

- Status: Done for local testing (2026-12-18); user live acceptance deferred to
  the end.
- Backend: 793 tests passed; `ruff` and `mypy` clean after six review rounds.
  Discovery code coverage: `scoring.py` 89% (QA-01 target 80%).
- Frontend: 127 unit tests passed; lint, build and `prettier` passed; 284
  Playwright e2e tests passed (2 skipped).
- Pending live checks:
  - ListenBrainz Labs similar-artists algorithm name and response shape.
  - Last.fm `artist.getSimilar`/tags with a real key.
  - TIDAL similar artists/top album/favorites with real personal links.
  - Nightly refresh and auto-add on real data.

### M5 Hardening

- IDs: `LIB-04`, `LIB-05`, `META-01` to `META-03`, `UI-03`, `UI-05`, `UI-06`,
  `UI-07`, `SEC-01` to `SEC-04`, `OBS-01` to `OBS-03`, `PERF-01`, `PERF-02`,
  `API-02`, `CI-05`, `CI-06`, `QA-03`, `PGN-06`.
- Planned paths: `backend/src/musicbuddy/pipeline/`, `backend/src/musicbuddy/core/`,
  `backend/src/musicbuddy/api/`, `backend/src/musicbuddy/jobs/`,
  `backend/tests/`, `frontend/src/`, `frontend/src/styles/themes/`,
  `frontend/e2e/`, `.github/workflows/`, `deploy/`, `docs/`.

#### M5 gate

| Gate | Status |
| --- | --- |
| Metadata drift check, review list and quality-upgrade scan | Done for local testing (2026-12-19); user live acceptance deferred to the end |
| Tokyo Night and Catppuccin themes, contrast-checked | Done for local testing (2026-12-19); user live acceptance deferred to the end |
| Metrics, example alerts and user docs | Done for local testing (2026-12-19); user live acceptance deferred to the end |
| 30 days running without a TIDAL lockout, then tag v1.0.0 with a `feat!:` commit | Done for local testing (2026-12-19); user live acceptance deferred to the end |

#### M5 verification record

- Status: Done for local testing (2026-12-19); user live acceptance deferred to
  the end.
- Delivered:
  - Metadata drift verify with selective FLAC tag patching; MBID/ISRC/strict
    positional track mapping; artwork source fallback.
  - Library > Review for drift and duplicates, with a typed wire contract checked
    against a real backend capture.
  - Duplicate scan with MBID-safe grouping, ambiguous groups always reviewed,
    and a persisted, crash-safe keeper plan.
  - Quality upgrades: per track, copy-first preservation then atomic replace, a
    conflict decision table, commit before staging cleanup.
  - A shared album-root advisory lock.
  - JSON logs with redaction; `/metrics` with `METRICS_TOKEN`; Prometheus rules
    and ServiceMonitor examples.
  - 7 themes (10 values) with contrast tests.
  - Settings > Advanced (Metadata, Library maintenance, Discovery tuning).
  - Migrations `0013_m5`, `0014_m5_perf`, `0015_m5_stats` (concurrent index
    builds, invalid-index cleanup), `0016_m5_verify`, `0017_plex_login` and
  `0018_user_avatar`.
  - A session-level migration advisory lock with `MIGRATION_LOCK_TIMEOUT_S`.
  - PERF-01 benchmark at 100k tracks / 1M listens: all page endpoints p95 < 500
    ms, all stats p95 <= 310 ms (budget lowered to 350 ms).
- Verification (executor-reported, 2026-12-19):
  - Backend: 986 passed, 2 deselected; `ruff` and `mypy` clean.
  - Perf benchmark passed.
  - Frontend: 369 unit tests, lint, build, `prettier`, and 329 e2e passed with 9
    skipped.
  - 10 reviewer rounds, with the upgrade install redesigned in round 7.
- Pending live acceptance:
  - 30 days without a TIDAL lockout, then tag v1.0.0 with a `feat!:` commit.
  - Live checks of RWX staging, Plex Account.id/viewOffset, TIDAL CDN hosts,
    ListenBrainz Labs, and Last.fm/TIDAL with real accounts.
  - Hard-link support on the real library filesystem (there is a copy fallback).
