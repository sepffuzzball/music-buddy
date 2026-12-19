# MusicBuddy

MusicBuddy is a self-hosted web app that closes the loop between listening,
discovery and library management for one household sharing a Plex server and a
TIDAL family plan. See [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) for the
requirements and [docs/milestones.md](docs/milestones.md) for milestone gates
and requirement-to-path mapping.

New here? Start with the [user guide](docs/user-guide.md) for signing in, the
library, downloads, calendar, stats, Discover and settings. For deploying,
monitoring, backups and upgrades, see the [operations guide](docs/operations.md).

Status: M0 to M4 are implemented and pass local checks as recorded in
[docs/milestones.md](docs/milestones.md); M5 Hardening is next. Live GitHub
release, GHCR publication, live Plex login and cluster rollout remain pending
verification.

## Prerequisites

- Node.js 24 and npm for the frontend (matches CI).
- Python 3.13 and uv for the backend.
- PostgreSQL 16 database and role for the backend. For local backend tests,
  the default test setup creates and drops disposable `musicbuddy_test_*`
  databases, so the local PostgreSQL role needs `CREATEDB` (or point
  `TEST_DATABASE_URL` at a pre-created `musicbuddy_test_*` database).
- Optional: Docker for the image build, and kubectl for rendering or dry-running
  the Kubernetes manifests.
- `ffmpeg`, `flac`, `chromaprint` and `rsgain` are installed in the container
  image; they are only needed locally for later download-pipeline milestones.

## Quick start

### 1. Standalone frontend demo (no backend)

```sh
cd frontend
npm ci
npm run dev
```

`npm run dev` runs the Vite dev server from `frontend/` with the in-browser
fake API and sample data (`frontend/src/demo.ts`). It needs no backend,
database or network and is a demo, not the production app.

To point the dev server at a real backend instead, start it from `frontend/`
with `VITE_API_PROXY` set (for example `VITE_API_PROXY=http://localhost:8080
npm run dev`; see [docs/configuration.md](docs/configuration.md)). Vite proxies
`/api` and `/auth/plex/callback` to that backend so the Plex callback stays on
the frontend origin. In that mode, set backend `PUBLIC_BASE_URL` to the
frontend dev origin (for example `http://localhost:5173`) so cookies and
`Origin` checks match. `VITE_API_PROXY` is dev-only; a commented example is in
the root `.env.example`, and Vite does not automatically load the root `.env`.

The demo art in `frontend/public/art/` is original generated placeholder art
(see `frontend/public/art/CREDITS.md`).

### 2. Configure the backend environment

From the repository root:

```sh
cp .env.example .env
# Edit .env: set DATABASE_URL, APP_KEY, PUBLIC_BASE_URL and Plex allowlists.
```

See [docs/configuration.md](docs/configuration.md) for every variable and its
defaults. Do not commit `.env`. The app reads the process environment and does
not automatically load `.env`, so export it in each backend terminal before
running any `uv` command.

### 3. Backend web terminal (migrate and web)

```sh
cd backend
uv sync
set -a
. ../.env
set +a
uv run musicbuddy migrate
uv run musicbuddy web
```

`uv run musicbuddy web` applies migrations before serving and listens on
`0.0.0.0:8080`. For local use, `PUBLIC_BASE_URL` must match the browser origin
(for example `http://localhost:8080`); `https://` sets `Secure` cookies.

### 4. Worker terminal

Open a second terminal with the same environment exported before starting the
worker:

```sh
cd backend
set -a
. ../.env
set +a
uv run musicbuddy worker
```

### 5. Production frontend

```sh
cd frontend
npm ci
npm run build
```

`npm run build` writes `frontend/dist/`. `musicbuddy web` serves that built
directory via `STATIC_DIR` (default `../frontend/dist` relative to the backend
working directory; `/app/static` in the container). Rebuild the frontend after
changes and load the app from the backend URL, not the Vite dev server.
Production builds ignore `VITE_API_PROXY` and call the same-origin backend. A
fresh production database shows empty states (no demo data or demo marker)
until real library, play and discovery data exists.

### Tests and checks

```sh
cd backend
uv run pytest
```

The default test fixture creates and drops a fresh `musicbuddy_test_*` database,
so the local PostgreSQL role needs `CREATEDB`. Set `TEST_DATABASE_URL` to reuse
a pre-created `musicbuddy_test_*` database instead. Tests use mock Plex only
(`respx` and `FakePlexProvider`) and make no live external calls.

Local M0 results: 34 backend tests, 26 release version-script tests, 26 Vitest
tests, and 103 Playwright tests passed (1 phone-only test skipped); lint,
type-check, formatting and production build passed. Details are in
[docs/milestones.md](docs/milestones.md).

## Real Plex sign-in vs demo

The frontend Vite dev demo and backend `DEMO_MODE` use fake provider data and
make no live external calls. Production starts with real data (empty states on
a fresh database) and does not show the demo marker.

The real flow (`USR-01`, `USR-03`):

1. `POST /api/auth/plex` creates a plex.tv PIN and returns the Plex app
   authorization URL. The browser completes authorization and returns through
   `/auth/plex/callback`, which verifies the PIN and account. MusicBuddy stores
   the Plex account ID and an encrypted Plex token.
2. The bootstrap admin from `BOOTSTRAP_USERNAME` and `BOOTSTRAP_PASSWORD` is
   created from environment variables on first start and disabled permanently
   once a Plex admin signs in.
3. `PLEX_ADMIN_IDS` and `PLEX_MEMBER_IDS` are comma-separated numeric Plex
   account ID allowlists; other accounts are rejected. Admin and Member
   visibility and permissions beyond login follow `USR-04`, `USR-05` and
   `USR-08` (later milestones).
4. A real deployment needs PostgreSQL 16, exported configuration,
   `uv run musicbuddy migrate` before start, the web process on 8080, and the
   worker process. Browser traffic sits behind Pangolin; the Plex sign-in path
   stays behind Pangolin auth (see [deploy/README.md](deploy/README.md) and
   `PGN-01` to `PGN-06`).

M0 verification exercises this flow with mock Plex only; live plex.tv sign-in
has not been verified.

## Deployment, checks and docs

- [deploy/README.md](deploy/README.md): Kustomize base, migrations init
  container, storage, Pangolin routing, Secret examples and Flux image
  automation. The base renders 7 Kubernetes objects and passes a client dry-run;
  applying to a real cluster and Flux tag bumps remain pending.
- [docs/configuration.md](docs/configuration.md): environment variables
  (including `VITE_API_PROXY`), frontend dev proxy, Plex login flow,
  sessions/CSRF, CLI commands and endpoints.
- [docs/user-guide.md](docs/user-guide.md): household member and admin guide
  to signing in, library, downloads, calendar, stats, Discover, jobs, settings
  and troubleshooting.
- [docs/operations.md](docs/operations.md): operator guide covering storage,
  secrets, monitoring and alerts, logs, backups, upgrades/rollback, GHCR pull
  access and the release process.
- [docs/milestones.md](docs/milestones.md): milestone gates, verification
  records, requirement-to-path mapping and future requirement IDs by
  milestone.
- [frontend/public/art/CREDITS.md](frontend/public/art/CREDITS.md): demo album
  cover and artist photo credits; review cover rights before distribution.
- [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md): full requirements, CI/CD,
  deployment and acceptance criteria.
- [AGENTS.md](AGENTS.md): contributor rules and lint/test/run commands.
- Shipped automation: `Dockerfile`, `.github/workflows/ci.yml` and
  `.github/workflows/release.yml`. The release path is defined but no live tag,
  GitHub Release or multi-arch GHCR image is claimed yet.
