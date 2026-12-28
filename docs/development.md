# Development

Local setup, commands and repository layout for the Kidney-Genetics Database.
Repository-wide rules for contributors and coding agents live in [AGENTS.md](../AGENTS.md).

## Tech Stack

| Layer | Technology |
|---|---|
| **Backend** | FastAPI, SQLAlchemy, PostgreSQL, Python 3.14 production image |
| **Frontend** | Vue 3, TypeScript, Vite SSG, Tailwind CSS, Pinia |
| **MCP** | Read-only FastMCP server over an allowlisted public API |
| **Infrastructure** | Docker Compose v2, Redis/ARQ, Alembic, GitHub Actions |
| **Data sources** | HGNC, gnomAD, ClinVar, HPO, GTEx, Descartes, MPO/MGI, STRING, Ensembl, UniProt, PanelApp, ClinGen, GenCC, and PubTator |

## Prerequisites

- Git
- [uv](https://docs.astral.sh/uv/) and Python 3.13 for local development and
  CI. The backend production container deliberately uses Python 3.14.
- Node.js >=22.22.2 and npm for the frontend.
- Docker Engine and Docker Compose v2 (`docker compose`).

Check the local toolchain before troubleshooting setup:

```bash
uv --version
node --version
npm --version
docker compose version
```

## Local setup

Clone the repository and install all locked development dependencies:

```bash
git clone https://github.com/kidney-genetics-org/kidney-genetics-db.git
cd kidney-genetics-db
make install

# Backend configuration is read from backend/.env; never commit this file.
cp backend/.env.example backend/.env
# Before starting the API, set DATABASE_URL, POSTGRES_PASSWORD=kidney_pass,
# a unique JWT_SECRET_KEY of at least 32 characters, and ADMIN_PASSWORD in backend/.env.

# Start PostgreSQL and Redis for local services.
make hybrid-up

# Apply the reviewed schema to a new local database before starting the API.
(cd backend && uv run alembic upgrade head)
```

Then use separate terminals as needed:

```bash
make backend     # FastAPI API at http://localhost:8000/docs
make frontend    # Vite development server at http://localhost:5173
make worker      # Optional ARQ worker; requires Redis
make mcp         # Optional read-only MCP server at http://localhost:8789
```

Use `make hybrid-down` to stop the hybrid services. For a fully containerized
development stack, use `make dev-up` and `make dev-down` instead.

### Upgrading an older checkout

The development stacks used to share the Compose project named after the checkout
directory with production. They now use their own project, `kidney-genetics-db-dev`, with
its own volumes. While your database exists only under the old name, `make hybrid-up` and
`make dev-up` stop and ask you to decide:

```bash
make dev-import-volumes     # keep the data: copy the old volumes, once
make hybrid-up FRESH=yes    # or start with an empty database
```

The import stops the old containers and copies the volumes. It never deletes or changes the
old ones, and it refuses to run while production containers run on the host. If it is
interrupted, run it again. If you already started with an empty database, it says how to
replace that one. If the checkout had another directory name when the data was created,
nothing can be detected: run `make dev-import-volumes OLD_DEV_PROJECT=<old-directory-name>`
before the first start.

A bare `docker compose up` does not make these checks. If a start fails because the old
containers still hold the names, remove them with
`docker compose -p <old-directory-name> down`. The production-test stack also starts
with empty volumes; run `make prod-test-down` on the old revision first if it is still
running.

### Access points

- Frontend: <http://localhost:5173>
- API / Swagger: <http://localhost:8000/docs>
- PostgreSQL: `localhost:5432`
- Redis: `localhost:6379`
- MCP: <http://localhost:8789>

## Development Commands

The root Makefile is the stable local interface. Use `make help` to see every
available target.

```bash
# Deterministic, locked installs
make install
make install-backend
make install-frontend
make install-mcp

# Quality checks (lint, format, and contract verification do not rewrite source)
make check-frontend    # includes vue-tsc and the prerender check
make check-mcp
make contract-check-live  # MCP contract against the backend's live OpenAPI document
make scrapers-test     # scraper tests; CI runs the literature part
make services-up       # PostgreSQL and Redis, required before backend checks
make check-backend
make check             # All three checks; therefore also needs PostgreSQL
make ci                # Local CI wrappers; therefore also needs PostgreSQL

# Explicit source-changing maintenance commands
make lint-fix
make format

# Security scans
make security
make bandit
make pip-audit
make npm-audit
```

`make check-backend`, and consequently `make check` and `make ci`, exercise the
backend test suite against a running PostgreSQL service. Tests can write to the
configured database, so use a dedicated local or disposable test database. The
checks do not run Alembic migrations or reset the database; on a newly created
database, apply migrations before testing:

```bash
cd backend && uv run alembic upgrade head
```

Targets that delete data (`db-drop`, `db-reset`, `db-clean`, `db-restore-full`,
`clean-all`) ask you to type their name; scripts can pass `CONFIRM=yes`. They refuse while
production containers run on the host. `db-clean` works on the database that `backend/.env`
points to, the others on the development containers. To refill the source data afterwards,
start the backend or call `POST /api/datasources/update-all`.

`make check-frontend` and `make check-mcp` do not require the application
database. Use `make lint` and `make format-check` for verification-only
maintenance checks; use the explicit fix commands only when you intend to
rewrite source files.

## Production deployment

`docker-compose.prod.yml` runs behind Nginx Proxy Manager. Copy `.env.production.example`
to `.env.production`, fill it in, and use the `make prod-*` targets.

- The targets pass `--env-file .env.production`. If you call `docker compose` yourself, pass
  it too: `docker compose --env-file .env.production -f docker-compose.prod.yml ...`.
  `env_file:` reaches only the backend container, so Compose stops with an error when
  `POSTGRES_PASSWORD` is missing.
- The Compose project is named after the checkout directory, and so are the volumes that
  hold the data (`<directory>_postgres_data`). Do not rename that directory.
- `kidney_genetics_db_backup` dumps the database at container start and every night at
  02:00. It becomes unhealthy when the last dump failed or no dump succeeded within 26
  hours; `make prod-health` then exits with an error. Point your monitoring at it.
- In-app backups and release exports are stored in the `backend_data` volume under
  `/app/data/backups` and `/app/data/exports`. They are on the same host as the database,
  so copy them elsewhere for disaster recovery.
- Set `MCP_SERVICE_TOKEN` to give the MCP server its own rate-limit bucket. Without it, all
  MCP users share the limit of one client IP.

## Repository Structure

```text
backend/                 FastAPI service, Alembic migrations, pipeline, and tests
frontend/                Vue 3 + TypeScript application and Playwright/Vitest tests
mcp/                     Read-only FastMCP sidecar and generated API contract
scrapers/literature/     Independently locked scraper project
scrapers/diagnostics/    Legacy diagnostics utility (not root-managed)
docker-compose*.yml      Development, service-only, and production stacks
.planning/               Design and execution records
```

`scrapers/diagnostics` is a legacy utility with no dependency manifest or
lockfile. Its tests run locally with `make scrapers-test`, but it is deliberately
excluded from root installation, checks, and CI until a dedicated packaging modernization adds those guarantees.

## Versioning

This project uses two independent version streams:

- **Code**: SemVer (`X.Y.Z`) — tagged releases with the Zenodo software DOI.
- **Data**: CalVer (`YYYY.MM`) — API-mediated data releases with dataset DOIs.

### Releasing the code

Update `CHANGELOG.md`, then run `make release-patch` (or `-minor`, `-major`) on `main`. It
updates every file that carries the version, including `backend/uv.lock`, commits, and
tags. After `git push && git push --tags`, the `CD` workflow:

1. runs the complete CI workflow on the tag;
2. builds each image, starts the backend image with an empty PostgreSQL, and scans it with
   Trivy. A critical or high vulnerability that has a fix stops the release: rebuild,
   update the lockfile, or accept it with a reason in `.trivyignore`;
3. pushes the images to GHCR and then creates the GitHub Release, which mints the Zenodo DOI.

If a step fails for a reason outside the code, re-run the failed jobs of the same run.
