# AGENTS.md

Project instructions for all agents and contributors working on `music-buddy`.

## Process and milestones

- Work must pass through milestone gates before moving to the next milestone. Do not start the next milestone until the current milestone's acceptance checks pass.
- Deliver one or more pull requests (PRs) per milestone. Keep each PR focused, reviewable, and tied to its milestone.
- Use Conventional Commits. Requirement IDs must appear in commit bodies and in PR descriptions.
- Ask before changing the chosen stack, architecture, or major technical decisions. Record ambiguities in the "Open questions" section of `docs/REQUIREMENTS.md` rather than guessing.
- Update `docs/REQUIREMENTS.md` when requirements change, including the Open questions section.

## Testing and verification

- Test-first development: for the first version, write tests covering:
  - picking
  - scoring
  - deduplication (dedupe)
  - path templates
  - the limiter
- No live external calls in tests. All external providers must be accessed through interfaces with fakes.
- Scrub fixtures: remove real personal data, credentials, and sensitive values from test fixtures.
- Lint, type-check, and tests must pass before a change is considered complete.
- Check both light and dark UI appearance for any user-facing visual change.
- Database schema changes require migrations. Do not edit schema without a migration.

## Provider boundaries and configuration

- Access external services through provider interfaces. Provide fakes for `DEMO_MODE` and for tests.
- `DEMO_MODE` must use fakes and make no live external calls.
- Never commit secrets. Provide `.env.example` documenting required environment variables, and document configuration in `docs/configuration.md`.

## Commands

### Backend

```sh
uv sync
uv run ruff check .
uv run mypy src
uv run pytest
uv run musicbuddy migrate
uv run musicbuddy web
uv run musicbuddy worker
```

### Frontend

```sh
npm ci
npm run dev
npm run lint
npm run build
npm run test
npm run e2e
npx prettier --check .
```

## Related documents

- Requirements and open questions: `docs/REQUIREMENTS.md`
- Configuration: `docs/configuration.md`

## User override (2026-12-17)

- Work through the basics M1-M5 in order.
- Use local automated tests per phase.
- Defer user live acceptance until the end.
