# MusicBuddy frontend

React + TypeScript + Vite, Tailwind CSS v4, shadcn/ui (radix), TanStack Router
and Query, lucide icons. Fonts (Geist) are bundled locally.

## Modes

| Command                                            | API                                                      |
| -------------------------------------------------- | -------------------------------------------------------- |
| `npm run dev`                                      | Standalone demo: in-browser fake API (`src/demo.ts`)     |
| `VITE_API_PROXY=http://localhost:8080 npm run dev` | Proxies `/api` to a running backend                      |
| `npm run build`                                    | Always same-origin `/api`; the fake is not in the bundle |

When `GET /api/session` returns `demo: true`, pages show sample content;
otherwise they show production empty states until real data exists.
In the dev demo, set `localStorage["musicbuddy.fake-scenario"] = "empty"` to
preview a production-like session, and sign in as `admin` with any password.

## Themes

Tokens live in `src/styles/themes/` (one CSS block per theme). The preference
is saved per user (`PATCH /api/me/theme`) and cached in `localStorage` so the
inline script in `index.html` applies it before first paint.

## Checks

```sh
npm run lint
npm run build
npm run test        # vitest run
npx prettier --check .
npm run e2e         # Playwright against the dev demo, every page in light and dark
```

The demo art in `frontend/public/art/` is original generated placeholder art
(see `frontend/public/art/CREDITS.md`). Tests and the demo make no remote
requests.
