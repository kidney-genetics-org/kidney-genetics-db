# Kidney Genetics Database - Development Makefile
# Usage: make [command]

.PHONY: help install install-backend install-frontend install-mcp check check-backend check-frontend check-mcp dev-up dev-down dev-logs hybrid-up hybrid-down services-up services-down dev-import-volumes require-dev-volumes require-no-prod db-drop db-reset db-clean db-seed-initial db-backup-full db-restore-full status clean-all clean-backend backend frontend worker worker-debug mcp mcp-build mcp-test lint lint-backend lint-frontend lint-mcp lint-fix lint-fix-backend lint-fix-frontend lint-fix-mcp format format-backend format-frontend format-mcp format-check test test-unit test-integration test-coverage test-failed test-frontend scrapers-test scrapers-test-literature scrapers-test-diagnostics contract-check-live prod-build prod-up prod-down prod-logs prod-restart prod-health prod-test-up prod-test-down prod-test-logs prod-test-health npm-network-create npm-network-check security bandit pip-audit npm-audit ci ci-backend ci-frontend ci-mcp benchmark-pipeline benchmark-pipeline-fresh

# Docker Compose v2 is the supported repository baseline.
DOCKER_COMPOSE := docker compose

# Both development stacks use the project `kidney-genetics-db-dev` (`name:` in the files).
DEV_PROJECT := kidney-genetics-db-dev
DEV_COMPOSE := $(DOCKER_COMPOSE) -p $(DEV_PROJECT) -f docker-compose.yml
SERVICES_COMPOSE := $(DOCKER_COMPOSE) -p $(DEV_PROJECT) -f docker-compose.services.yml
# The database of whichever development stack is running, never a production container.
DEV_POSTGRES := $(SERVICES_COMPOSE) exec -T postgres

# Without --env-file, Compose interpolates ${POSTGRES_PASSWORD} and friends from the shell
# or .env only, not from .env.production. A root .env stays loaded first, as before.
PROD_COMPOSE = $(DOCKER_COMPOSE) $(if $(wildcard .env),--env-file .env) --env-file .env.production -f docker-compose.prod.yml
PROD_TEST_COMPOSE := $(DOCKER_COMPOSE) -f docker-compose.prod.test.yml

# Default target - show help
help:
	@echo "╔════════════════════════════════════════════════════════════════╗"
	@echo "║         Kidney Genetics Database - Development Commands         ║"
	@echo "╚════════════════════════════════════════════════════════════════╝"
	@echo ""
	@echo "📦 BOOTSTRAP (deterministic, locked dependencies):"
	@echo "  make install         - Install backend, frontend, and MCP dependencies"
	@echo "  make install-backend - uv sync --locked --group dev in backend/"
	@echo "  make install-frontend - npm ci in frontend/"
	@echo "  make install-mcp     - uv sync --locked --group dev in mcp/"
	@echo ""
	@echo "✅ QUALITY & CI (lint and format checks do not rewrite source):"
	@echo "  make check           - Run backend, frontend, and MCP quality gates"
	@echo "  make check-backend   - Lock, lint, format, migrations, and backend tests (requires PostgreSQL)"
	@echo "  make check-frontend  - Lint, format, types, build, prerender check, and Vitest"
	@echo "  make check-mcp       - Lock, lint, format, mypy, pytest, and contract drift"
	@echo "  make lint            - Non-mutating lint checks for all components"
	@echo "  make lint-fix        - Apply lint fixes (ruff --fix; frontend eslint --fix)"
	@echo "  make format-check    - Non-mutating formatting checks for all components"
	@echo "  make format          - Apply formatting for all components"
	@echo "  make contract-check-live - Compare the MCP contract with the backend's live OpenAPI"
	@echo "  make scrapers-test   - Run the scraper tests"
	@echo "  make ci              - Run check wrappers used for local CI verification"
	@echo "  Backend checks need PostgreSQL: start it with make services-up"
	@echo ""
	@echo "🚀 HYBRID DEVELOPMENT (Recommended):"
	@echo "  make hybrid-up       - Start PostgreSQL + Redis in Docker for a local API/frontend"
	@echo "  make hybrid-down     - Stop local API/frontend/worker and the Docker services"
	@echo ""
	@echo "🐳 FULL DOCKER DEVELOPMENT:"
	@echo "  make dev-up          - Start all services in Docker"
	@echo "  make dev-down        - Stop all Docker services"
	@echo "  make dev-logs        - Show Docker logs (follow mode)"
	@echo "  make dev-import-volumes - Once: copy data from the old shared Compose project"
	@echo "  FRESH=yes            - Start with an empty database although such old data exists"
	@echo ""
	@echo "🔧 SERVICE MANAGEMENT:"
	@echo "  make services-up     - Start only DB/Redis in Docker"
	@echo "  make services-down   - Stop Docker services"
	@echo "  make backend         - Run backend API locally"
	@echo "  make frontend        - Run frontend locally"
	@echo "  make worker          - Run ARQ background worker"
	@echo "  make worker-debug    - Run ARQ background worker with verbose logging"
	@echo ""
	@echo "🔌 MCP SERVER:"
	@echo "  make mcp             - Run the read-only MCP server locally (port 8789)"
	@echo "  make mcp-build       - Compatibility alias for make install-mcp"
	@echo "  make mcp-test        - Run MCP server tests (pytest)"
	@echo ""
	@echo "🗄️  DATABASE MANAGEMENT:"
	@echo "  Targets marked ! delete data: they ask you to type their name (scripts: CONFIRM=yes)"
	@echo "  and refuse while production containers run on this host."
	@echo "  make db-drop         - ! Drop and recreate the dev database (disconnects users)"
	@echo "  make db-reset        - ! db-drop, then migrate and initialize"
	@echo "  make db-clean        - ! Remove gene data, keep structure (database in backend/.env)"
	@echo "  make db-seed-initial - Load the committed diagnostic panel and literature seed files"
	@echo "  make db-backup-full  - Dump the dev database to backups/<timestamp>/"
	@echo "  make db-restore-full - ! Replace the dev database with such a dump"
	@echo "  make db-verify-complete - Verify schema: db-validate-schema + db-verify-views"
	@echo "  make db-validate-schema - Compare the database with the models (alembic check)"
	@echo "  make db-verify-views - Check that every defined view exists"
	@echo "  make db-show-view-deps - Show view dependency hierarchy"
	@echo "  To refill source data, start the backend or POST /api/datasources/update-all"
	@echo ""
	@echo "📊 MONITORING:"
	@echo "  make status          - Show system status and statistics"
	@echo "  make version         - Show component versions and the schema revision"
	@echo "  make version-check   - Show versions reported by the running API"
	@echo ""
	@echo "🔒 SECURITY:"
	@echo "  make security        - Run all security scans"
	@echo "  make bandit          - Run Python SAST with Bandit"
	@echo "  make pip-audit       - Scan Python dependencies"
	@echo "  make npm-audit       - Scan JavaScript dependencies"
	@echo ""
	@echo "🧪 TESTING:"
	@echo "  make test            - Run all backend tests"
	@echo "  make test-unit       - Run unit tests only (fast)"
	@echo "  make test-integration - Run integration tests"
	@echo "  make test-coverage   - Run tests with coverage report"
	@echo "  make test-failed     - Re-run only failed tests"
	@echo "  make test-frontend   - Run frontend component tests (Vitest)"
	@echo ""
	@echo "📊 BENCHMARKING:"
	@echo "  make benchmark-pipeline       - Benchmark pipeline (uses existing cache)"
	@echo "  make benchmark-pipeline-fresh  - Benchmark pipeline (clears cache first)"
	@echo ""
	@echo "🧹 CLEANUP:"
	@echo "  make clean-backend   - Clean Python cache files (__pycache__, .pyc, etc.)"
	@echo "  make clean-all       - ! Stop dev services, delete the dev database volume and caches"
	@echo ""
	@echo "🏷️  RELEASE (bump, commit, tag; pushing the tag publishes):"
	@echo "  make release-patch | release-minor | release-major"
	@echo "  make release-tag     - Tag the current version without bumping"
	@echo "  make release-verify  - Check that all version files agree"
	@echo ""
	@echo "🚢 PRODUCTION DEPLOYMENT (reads .env.production):"
	@echo "  make prod-build      - Build production images"
	@echo "  make prod-test-up    - Start test mode (ports: 8080/8001; secrets from .env)"
	@echo "  make prod-test-health - Test mode health check"
	@echo "  make prod-test-logs  - Show test-mode Docker logs"
	@echo "  make prod-test-down  - Stop test mode"
	@echo "  make prod-up         - Start production (NPM mode, no ports)"
	@echo "  make prod-health     - Production health, including the age of the last backup"
	@echo "  make prod-logs       - Show production Docker logs"
	@echo "  make prod-restart    - Restart production services"
	@echo "  make prod-down       - Stop production"
	@echo "  make npm-network-create - Create shared $(NPM_SHARED_NETWORK_NAME)"
	@echo "  make npm-network-check  - Check shared $(NPM_SHARED_NETWORK_NAME)"

# ════════════════════════════════════════════════════════════════════
# SAFETY GUARDS
# ════════════════════════════════════════════════════════════════════

# Refuse on a host that runs production (or prod-test) containers. If Docker is installed
# but cannot be asked, refuse too. The dev stacks also use the names of the postgres, redis
# and mcp containers, so those are recognised by the production network instead.
require-no-prod:
	@command -v docker >/dev/null 2>&1 || exit 0; \
	running=$$(docker ps --format '{{.Names}} {{.Networks}}') || { \
		echo "❌ Cannot list containers, so cannot rule out production on this host."; exit 1; }; \
	if echo "$$running" | grep -Eq '^kidney_genetics_(backend|frontend|db_backup)( |$$)|[ ,]kidney_genetics_internal_net(,|$$)'; then \
		echo "❌ Production containers run on this host. Refusing to run a development target."; \
		exit 1; \
	fi

# Prerequisite of every target that deletes data. CONFIRM=yes skips the prompt for scripts.
confirm-%: require-no-prod
	@if [ "$(CONFIRM)" != "yes" ]; then \
		printf '⚠️  "make %s" permanently deletes data. Type "%s" to continue: ' "$*" "$*"; \
		read -r answer || true; \
		[ "$$answer" = "$*" ] || { echo ""; echo "❌ Cancelled, nothing changed."; exit 1; }; \
	fi

# ════════════════════════════════════════════════════════════════════
# HYBRID DEVELOPMENT MODE (DB in Docker, API/Frontend local)
# ════════════════════════════════════════════════════════════════════

# Start hybrid development environment
hybrid-up: services-up
	@echo "✅ Database is running in Docker"
	@echo ""
	@echo "📝 Now run in separate terminals:"
	@echo "   Terminal 1: make backend"
	@echo "   Terminal 2: make frontend"
	@echo ""
	@echo "🌐 Access points:"
	@echo "   Frontend: http://localhost:5173"
	@echo "   Backend:  http://localhost:8000/docs"
	@echo "   Database: localhost:5432"

# Stop hybrid development environment. On a production host, pkill would also hit the
# processes inside the containers.
hybrid-down: require-no-prod
	@echo "Stopping hybrid development environment..."
	@-pkill -f "uvicorn app.main:app" 2>/dev/null || true
	@-pkill -f "vite.*5173" 2>/dev/null || true
	@-pkill -f "arq app.core.arq_worker" 2>/dev/null || true
	@$(MAKE) services-down
	@echo "✅ Hybrid environment stopped"

# ════════════════════════════════════════════════════════════════════
# FULL DOCKER DEVELOPMENT MODE
# ════════════════════════════════════════════════════════════════════

# Start all services in Docker
dev-up: require-dev-volumes
	@echo "Starting full Docker development environment..."
	@mkdir -p backend/.cache backend/data
	@$(DEV_COMPOSE) up -d || { \
		echo "❌ Start failed. If a container name is already in use, stop the stack that owns it;"; \
		echo "   containers from before the dev project rename: make dev-import-volumes"; exit 1; }
	@echo "⏳ Waiting for services to be ready..."
	@sleep 5
	@echo "✅ All services started in Docker"
	@echo ""
	@echo "🌐 Access points:"
	@echo "   Frontend: http://localhost:3000"
	@echo "   Backend:  http://localhost:8000/docs"
	@echo "   Database: localhost:5432"

# Stop all Docker services
dev-down:
	@echo "Stopping Docker development environment..."
	@$(DEV_COMPOSE) down
	@echo "✅ Docker environment stopped"

# Show Docker logs
dev-logs:
	@$(DEV_COMPOSE) logs -f

# ════════════════════════════════════════════════════════════════════
# SERVICE MANAGEMENT
# ════════════════════════════════════════════════════════════════════

# Start database and Redis in Docker
services-up: require-dev-volumes
	@echo "Starting database services in Docker..."
	@$(SERVICES_COMPOSE) up -d --wait || { \
		echo "❌ Start failed. If a container name is already in use, stop the stack that owns it;"; \
		echo "   containers from before the dev project rename: make dev-import-volumes"; exit 1; }
	@echo "✅ PostgreSQL and Redis are ready"
	@echo ""
	@echo "📍 Services:"
	@echo "   PostgreSQL: localhost:5432"
	@echo "   Redis:      localhost:6379"

# Stop Docker services
services-down:
	@echo "Stopping Docker services..."
	@$(SERVICES_COMPOSE) down
	@echo "✅ Docker services stopped"

# Before the dev stacks got their own project name, they shared the project named after the
# checkout directory with production. dev-import-volumes copies the volumes of that old
# project once (docs/development.md). It only ever reads the old ones.
OLD_DEV_PROJECT ?= $(shell basename "$(CURDIR)")
# Compose turns a directory name into a project name like this
OLD_PROJECT := $(shell printf '%s' "$(OLD_DEV_PROJECT)" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g; s/^[_-]*//')
OLD_DEV_DB = $(OLD_PROJECT)_postgres_data
NEW_DEV_DB := $(DEV_PROJECT)_postgres_data
# postgres_data comes last: when it is there, the whole import is finished.
DEV_VOLUMES := backend_cache backend_data redis_data postgres_data
# The volume <new>_importing exists while <new> is being copied. It outlives an interrupted
# import, so that a partial copy is neither started nor taken for a finished one.
IMPORTING := _importing
HAS_VOLUME := has() { docker volume inspect "$$1" >/dev/null 2>&1; }

# Prerequisite of every target that starts a dev stack: do not silently begin with an empty
# database while the old one still waits to be imported.
require-dev-volumes:
	@$(HAS_VOLUME); \
	for v in $(DEV_VOLUMES); do \
		if has $(DEV_PROJECT)_$${v}$(IMPORTING); then \
			echo "❌ The copy of $(DEV_PROJECT)_$$v was interrupted. Repeat it: make dev-import-volumes"; \
			exit 1; \
		fi; \
	done; \
	if [ "$(FRESH)" != yes ] && has $(OLD_DEV_DB) && ! has $(NEW_DEV_DB); then \
		echo "❌ Your database is still in the volume $(OLD_DEV_DB); the dev stacks now use $(NEW_DEV_DB)."; \
		echo "   Keep the data:                make dev-import-volumes"; \
		echo "   Start with an empty database: repeat this command with FRESH=yes (the old volume stays)"; \
		exit 1; \
	fi

dev-import-volumes: require-no-prod
	@$(HAS_VOLUME); \
	[ "$(OLD_PROJECT)" != "$(DEV_PROJECT)" ] || { echo "❌ Old and new project are the same"; exit 1; }; \
	has $(OLD_DEV_DB) || { \
		echo "❌ Nothing imported: there is no volume $(OLD_DEV_DB). If the checkout had another"; \
		echo "   directory name: make dev-import-volumes OLD_DEV_PROJECT=<old-directory-name>"; exit 1; }; \
	if has $(NEW_DEV_DB) && ! has $(NEW_DEV_DB)$(IMPORTING); then \
		echo "❌ Nothing imported: $(NEW_DEV_DB) exists already, from an earlier import or from a"; \
		echo "   start with an empty database. To replace it with a copy of $(OLD_DEV_DB)"; \
		echo "   (this deletes the data now in $(NEW_DEV_DB)):"; \
		echo "     make dev-down && docker volume rm $(NEW_DEV_DB) && make dev-import-volumes"; \
		exit 1; \
	fi
	@$(DOCKER_COMPOSE) -p $(OLD_PROJECT) -f docker-compose.yml down
	@set -e; $(HAS_VOLUME); \
	for v in $(DEV_VOLUMES); do \
		old=$(OLD_PROJECT)_$$v; new=$(DEV_PROJECT)_$$v; marker=$${new}$(IMPORTING); \
		if ! has $$old; then echo "- $$old: not there, skipped"; continue; fi; \
		if has $$marker; then \
			if has $$new; then docker volume rm $$new >/dev/null; fi; \
		elif has $$new; then \
			echo "- $$new: exists already, kept"; continue; \
		fi; \
		docker volume create $$marker >/dev/null; \
		docker volume create --label com.docker.compose.project=$(DEV_PROJECT) \
			--label com.docker.compose.volume=$$v $$new >/dev/null; \
		docker run --rm -v $$old:/from:ro -v $$new:/to redis:7-alpine cp -a /from/. /to/ || { \
			echo "❌ Copying $$old failed. Repeat it: make dev-import-volumes"; exit 1; }; \
		docker volume rm $$marker >/dev/null; \
		echo "✓ $$old -> $$new"; \
	done
	@echo "✅ Done. The $(OLD_PROJECT)_* volumes were kept."

# Run backend locally
backend:
	@echo "Starting backend API..."
	@cd backend && uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000 --log-level debug --access-log --timeout-graceful-shutdown 30

# Run frontend locally
frontend:
	@echo "Starting frontend..."
	@cd frontend && npm run dev

# Run ARQ background worker
worker:
	@echo "Starting ARQ background worker..."
	@echo "⚠️  Requires Redis to be running (make services-up)"
	@cd backend && uv run arq app.core.arq_worker.WorkerSettings

# Run ARQ worker with verbose logging
worker-debug:
	@echo "Starting ARQ background worker (debug mode)..."
	@cd backend && uv run arq app.core.arq_worker.WorkerSettings --verbose

# ════════════════════════════════════════════════════════════════════
# MCP SERVER (read-only FastMCP sidecar over the KGDB REST API)
# ════════════════════════════════════════════════════════════════════

# Run the MCP server locally (binds port 8789)
mcp:
	@echo "Starting Kidney-Genetics-DB MCP server..."
	@echo "⚠️  Requires the backend API (make backend) running on http://localhost:8000"
	@cd mcp && uv run kidney-genetics-mcp

# Deterministic dependency installation for all locally developed components.
install: install-backend install-frontend install-mcp
	@echo "✅ Backend, frontend, and MCP dependencies installed."

install-backend:
	@echo "📦 Installing backend dependencies from backend/uv.lock..."
	@cd backend && uv sync --locked --group dev

install-frontend:
	@echo "📦 Installing frontend dependencies from frontend/package-lock.json..."
	@cd frontend && npm ci

install-mcp:
	@echo "📦 Installing MCP dependencies from mcp/uv.lock..."
	@cd mcp && uv sync --locked --group dev

# Compatibility alias for the historical MCP bootstrap target.
mcp-build: install-mcp

# Run MCP server tests
mcp-test:
	@echo "🧪 Running MCP server tests with pytest..."
	@cd mcp && uv run pytest
	@echo "✅ MCP tests complete!"

# ════════════════════════════════════════════════════════════════════
# DATABASE MANAGEMENT
# ════════════════════════════════════════════════════════════════════

RECREATE_DEV_DB := $(DEV_POSTGRES) psql -v ON_ERROR_STOP=1 -U kidney_user -d postgres \
	-c "DROP DATABASE IF EXISTS kidney_genetics WITH (FORCE)" -c "CREATE DATABASE kidney_genetics"

# Drop and recreate the development database (disconnects all users)
db-drop: confirm-db-drop
	@$(MAKE) services-up
	@echo "🗑️  Dropping database (will disconnect all users)..."
	@$(RECREATE_DEV_DB)
	@echo "✅ Database dropped and recreated"

# Complete database reset (drop and recreate)
db-reset: confirm-db-reset
	@$(MAKE) db-drop CONFIRM=yes
	@echo "📦 Running migrations..."
	@cd backend && uv run alembic upgrade head
	@echo "🔧 Initializing annotation sources..."
	@cd backend && uv run python -m app.scripts.init_annotation_sources
	@echo "🎯 Running full database initialization (includes admin user)..."
	@cd backend && uv run python scripts/initialize_database.py
	@echo "✅ Database reset complete!"

# Clean all data from the database that backend/.env points to (keep structure)
db-clean: confirm-db-clean
	@echo "🧹 Cleaning database data..."
	@cd backend && uv run python scripts/clean_database.py
	@echo "🔄 Re-initializing database (views, admin, cache)..."
	@cd backend && uv run python scripts/initialize_database.py
	@echo "✅ Database cleaned and re-initialized!"

# ════════════════════════════════════════════════════════════════════
# MONITORING
# ════════════════════════════════════════════════════════════════════

# Show system status
status:
	@echo "╔════════════════════════════════════════════════════════════════╗"
	@echo "║                      SYSTEM STATUS                              ║"
	@echo "╚════════════════════════════════════════════════════════════════╝"
	@echo ""
	@echo "🐳 Docker Services:"
	@-docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" | grep kidney || echo "  No services running"
	@echo ""
	@echo "🔄 Local Processes:"
	@-ps aux | grep -E "uvicorn app.main:app" | grep -v grep >/dev/null 2>&1 && echo "  ✓ Backend API running" || echo "  ✗ Backend API not running"
	@-ps aux | grep -E "vite" | grep -v grep >/dev/null 2>&1 && echo "  ✓ Frontend running" || echo "  ✗ Frontend not running"
	@echo ""
	@echo "📊 Database Statistics:"
	@out=$$(cd backend && uv run python -W ignore -c "from sqlalchemy import create_engine, text; from app.core.config import settings; conn = create_engine(settings.DATABASE_URL.get_secret_value()).connect(); [print(f'  {t}: {conn.execute(text(\"SELECT count(*) FROM \" + t)).scalar():,}') for t in ('genes', 'gene_evidence', 'gene_curations')]" 2>&1) \
		&& echo "$$out" || { echo "  Database not accessible:"; echo "$$out" | grep -v '^ *$$' | tail -n 2 | cut -c1-200; }
	@echo ""
	@echo "📡 Data Source Status:"
	@out=$$(curl -sf http://localhost:8000/api/progress/status) \
		&& echo "$$out" | python3 -c "import json, sys; [print(f\"  {s['source_name']}: {s['status']} ({s['progress_percentage']}%)\") for s in json.load(sys.stdin)['data']]" \
		|| echo "  Backend API not accessible on http://localhost:8000"

# ════════════════════════════════════════════════════════════════════
# BENCHMARKING
# ════════════════════════════════════════════════════════════════════

# Run pipeline benchmark (uses existing bulk cache)
benchmark-pipeline:
	@echo "📊 Running pipeline resource benchmark..."
	@echo "⚠️  Requires running backend (make backend) and admin credentials in backend/.env"
	@cd backend && uv run python scripts/benchmark_pipeline.py
	@echo "✅ Benchmark complete! Report: backend/benchmark_report.json"

# Run pipeline benchmark after clearing bulk cache (simulates first run)
benchmark-pipeline-fresh:
	@echo "📊 Running pipeline resource benchmark (fresh, no cache)..."
	@echo "⚠️  Requires running backend (make backend) and admin credentials in backend/.env"
	@cd backend && uv run python scripts/benchmark_pipeline.py --clear-cache
	@echo "✅ Benchmark complete! Report: backend/benchmark_report.json"

# ════════════════════════════════════════════════════════════════════
# CLEANUP
# ════════════════════════════════════════════════════════════════════

# Complete cleanup
clean-all: confirm-clean-all
	@echo "🧹 Performing complete cleanup..."
	@$(MAKE) hybrid-down
	@$(MAKE) dev-down
	@$(MAKE) clean-backend
	@docker volume rm -f $(DEV_PROJECT)_postgres_data
	@rm -rf logs/*.log 2>/dev/null || true
	@echo "✅ Cleanup complete!"

# ════════════════════════════════════════════════════════════════════
# CODE QUALITY
# ════════════════════════════════════════════════════════════════════

# Full quality gate. Backend tests require PostgreSQL; run
# `make services-up` before invoking this target in a local environment.
check: check-backend check-frontend check-mcp
	@echo "✅ All component checks complete!"

check-backend:
	@echo "🔍 Checking backend lock, lint, formatting, and tests..."
	@cd backend && uv lock --check
	@cd backend && uv run ruff check --no-fix app/
	@cd backend && uv run ruff format --check app/
	@cd backend && uv run alembic check
	@cd backend && uv run pytest tests/ -v

check-frontend:
	@echo "🔍 Checking frontend lint, formatting, types, build, and tests..."
	@cd frontend && npm run lint:check
	@cd frontend && npm run format:check
	@cd frontend && npm run typecheck
	@cd frontend && npm run build
	@cd frontend && npm run check:prerender
	@cd frontend && npm run test:run

check-mcp:
	@echo "🔍 Checking MCP lock, lint, formatting, types, tests, and contract drift..."
	@cd mcp && uv lock --check
	@cd mcp && uv run ruff check .
	@cd mcp && uv run ruff format --check .
	@cd mcp && uv run mypy src/
	@cd mcp && uv run pytest
	@$(MAKE) -C mcp contract-verify

# contract-verify only compares generated code with the committed snapshot. This compares the
# API paths the MCP server uses with the OpenAPI document of the backend in this checkout.
contract-check-live:
	@mkdir -p backend/.cache
	@cd backend && uv run python -c "import json; from app.main import app; json.dump(app.openapi(), open('.cache/openapi-live.json', 'w'))"
	@$(MAKE) -C mcp contract-check-live OPENAPI="$(CURDIR)/backend/.cache/openapi-live.json"

scrapers-test: scrapers-test-literature scrapers-test-diagnostics
	@echo "✅ Scraper tests complete!"

scrapers-test-literature:
	@cd scrapers/literature && uv run --locked --with 'pytest==9.0.3' pytest tests -q

# diagnostics/ has no lockfile and declares no dependencies, so they are pinned here. That
# also keeps it out of CI (AGENTS.md).
scrapers-test-diagnostics:
	@cd scrapers/diagnostics && uv run --no-project --with 'beautifulsoup4==4.14.3' --with 'pyyaml==6.0.3' --with 'pytest==9.0.3' pytest tests -q

# Non-mutating lint checks. Ruff's backend configuration enables fixes by
# default, so the backend check must explicitly opt out with --no-fix.
lint: lint-backend lint-frontend lint-mcp
	@echo "✅ All lint checks complete!"

lint-backend:
	@cd backend && uv run ruff check --no-fix app/

lint-frontend:
	@cd frontend && npm run lint:check

lint-mcp:
	@cd mcp && uv run ruff check .

# Mutating lint fixes are intentionally opt-in.
lint-fix: lint-fix-backend lint-fix-frontend lint-fix-mcp
	@echo "✅ Applied available lint fixes. Review the resulting diff."

lint-fix-backend:
	@cd backend && uv run ruff check --fix app/

lint-fix-frontend:
	@cd frontend && npm run lint

lint-fix-mcp:
	@cd mcp && uv run ruff check --fix .

# Mutating formatting is intentionally opt-in.
format: format-backend format-frontend format-mcp
	@echo "✅ Applied formatting. Review the resulting diff."

format-backend:
	@cd backend && uv run ruff format app/

format-frontend:
	@cd frontend && npm run format

format-mcp:
	@cd mcp && uv run ruff format .

# Formatting verification for all components; this target does not rewrite code.
format-check:
	@cd backend && uv run ruff format --check app/
	@cd frontend && npm run format:check
	@cd mcp && uv run ruff format --check .
	@echo "✅ Formatting checks complete!"

# ════════════════════════════════════════════════════════════════════
# SECURITY SCANNING
# ════════════════════════════════════════════════════════════════════

.PHONY: security bandit pip-audit npm-audit

# Run all security scans
security: bandit pip-audit npm-audit
	@echo "✅ All security scans complete!"

# Run Bandit security scan (Python SAST)
bandit:
	@echo "🔒 Running Bandit security scan..."
	@cd backend && uv run bandit -r app/ -c pyproject.toml
	@echo "✅ Bandit scan complete!"

# Run pip-audit (Python dependency scan)
pip-audit:
	@echo "🔒 Running pip-audit dependency scan..."
	@cd backend && uv run pip-audit || true
	@echo "✅ pip-audit scan complete!"

# Run npm audit (JavaScript dependency scan)
npm-audit:
	@echo "🔒 Running npm audit dependency scan..."
	@cd frontend && npm audit --omit=dev || true
	@echo "✅ npm audit scan complete!"

# ════════════════════════════════════════════════════════════════════
# CI/CD LOCAL VERIFICATION
# ════════════════════════════════════════════════════════════════════

# CI wrappers deliberately use the same non-mutating component checks that
# developers run locally.
ci: ci-backend ci-frontend ci-mcp
	@echo "✅ All local CI checks complete!"

ci-backend: check-backend
	@echo "✅ Backend CI check complete!"

ci-frontend: check-frontend
	@echo "✅ Frontend CI check complete!"

ci-mcp: check-mcp
	@echo "✅ MCP CI check complete!"

# Run frontend tests (Vitest)
test-frontend:
	@echo "🧪 Running frontend component tests (vitest)..."
	@cd frontend && npm run test:run
	@echo "✅ Frontend tests complete!"

# ════════════════════════════════════════════════════════════════════
# TESTING
# ════════════════════════════════════════════════════════════════════

# Run backend tests
test:
	@echo "🧪 Running backend tests with pytest..."
	@cd backend && uv run pytest -v
	@echo "✅ Tests complete!"

# Run unit tests only (fast)
test-unit:
	@echo "🧪 Running unit tests only..."
	@cd backend && uv run pytest tests/core -v -m "unit or not integration"
	@echo "✅ Unit tests complete!"

# Run integration tests
test-integration:
	@echo "🧪 Running integration tests..."
	@cd backend && uv run pytest tests -v -m "integration"
	@echo "✅ Integration tests complete!"

# Run tests with coverage report
test-coverage:
	@echo "🧪 Running tests with coverage..."
	@cd backend && uv run pytest --cov=app --cov-report=html --cov-report=term-missing --cov-report=xml
	@echo "✅ Coverage report generated in backend/htmlcov/"
	@echo "📊 Open backend/htmlcov/index.html to view coverage"

# Run only failed tests from last run
test-failed:
	@echo "🧪 Running only failed tests..."
	@cd backend && uv run pytest --lf -v
	@echo "✅ Failed tests re-run complete!"

# Clean backend development cache files
clean-backend:
	@echo "🧹 Cleaning backend cache files..."
	@echo "  Removing Python cache directories..."
	@find backend -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	@find backend -type f -name "*.pyc" -delete 2>/dev/null || true
	@find backend -type f -name "*.pyo" -delete 2>/dev/null || true
	@find backend -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
	@echo "  Removing .cache directory..."
	@rm -rf backend/.cache 2>/dev/null || true
	@echo "  Removing pytest cache..."
	@rm -rf backend/.pytest_cache 2>/dev/null || true
	@echo "  Removing ruff cache..."
	@rm -rf backend/.ruff_cache 2>/dev/null || true
	@echo "  Removing mypy cache..."
	@rm -rf backend/.mypy_cache 2>/dev/null || true
	@echo "✅ Backend cache cleaned!"

# ════════════════════════════════════════════════════════════════════
# BACKUP AND SCHEMA VERIFICATION
# ════════════════════════════════════════════════════════════════════

.PHONY: db-verify-views db-validate-schema db-verify-complete db-show-view-deps

# Dump the development database, with the Alembic revision it belongs to
db-backup-full:
	@set -e; dir=backups/$$(date +%Y%m%d_%H%M%S); mkdir -p $$dir; \
	$(DEV_POSTGRES) pg_dump -U kidney_user -d kidney_genetics > $$dir/database_full.sql; \
	$(DEV_POSTGRES) psql -U kidney_user -d kidney_genetics -Atc "SELECT version_num FROM alembic_version" > $$dir/current_revision.txt; \
	echo "✅ Backup created: $$dir/database_full.sql (revision $$(cat $$dir/current_revision.txt))"

# Replace the development database with a dump made by db-backup-full. A recipe line with
# $(MAKE) runs even under `make -n`, so such a line must do nothing else.
db-restore-full: confirm-db-restore-full
	@$(MAKE) services-up
	@echo "Available full backups:"
	@ls backups/*/database_full.sql 2>/dev/null | cut -d/ -f2 | sed 's/^/  - /' | grep . || echo "  No full backups found"
	@timestamp="$(BACKUP)"; \
	[ -n "$$timestamp" ] || { printf 'Backup to restore (e.g. 20250822_143022, or pass BACKUP=...): '; read -r timestamp; }; \
	dump=backups/$$timestamp/database_full.sql; \
	[ -s "$$dump" ] || { echo "❌ Backup not found or empty: $$dump"; exit 1; }; \
	$(RECREATE_DEV_DB) && \
	$(DEV_POSTGRES) psql -q -v ON_ERROR_STOP=1 --single-transaction -U kidney_user -d kidney_genetics < "$$dump" && \
	echo "✅ Restored $$dump. If the code is newer, run: cd backend && uv run alembic upgrade head"

# Compare the database with the models and check that all migrations are applied
db-validate-schema:
	@echo "🔍 Validating database schema..."
	@cd backend && uv run alembic check

# Verify all database views are created
db-verify-views:
	@echo "🔍 Verifying database views..."
	@cd backend && uv run python -W ignore -c "from sqlalchemy import create_engine, inspect; from app.core.config import settings; from app.db.views import ALL_VIEWS; inspector = inspect(create_engine(settings.DATABASE_URL.get_secret_value())); missing = {v.name for v in ALL_VIEWS} - set(inspector.get_view_names()) - set(inspector.get_materialized_view_names()); raise SystemExit(f'❌ Missing views: {sorted(missing)}' if missing else print('✅ All', len(ALL_VIEWS), 'views present'))"

# Verify complete database schema (tables + views)
db-verify-complete: db-validate-schema db-verify-views
	@echo "✅ Complete schema verification done"

# Seed initial data from backend/app/data/seed/ (DiagnosticPanels + Literature)
db-seed-initial:
	@echo "Seeding initial data from seed files..."
	@cd backend && uv run python -c "import asyncio; from app.core.database import SessionLocal; from app.core.initial_seeder import run_initial_seeding; db = SessionLocal(); print('Results:', asyncio.run(run_initial_seeding(db))); db.close()"
	@echo "Initial seeding complete!"

# Show detailed view dependencies
db-show-view-deps:
	@echo "📊 Views, dependencies first:"
	@cd backend && uv run python -c "from app.db.views import ALL_VIEWS; from app.db.replaceable_objects import topological_sort; [print(f'  - {v.name}' + (f' (depends on: {\", \".join(v.dependencies)})' if v.dependencies else '')) for v in topological_sort(ALL_VIEWS)]"

# Create log directory if it doesn't exist
$(shell mkdir -p logs)
# ════════════════════════════════════════════════════════════════════
# VERSION MANAGEMENT
# ════════════════════════════════════════════════════════════════════

.PHONY: version version-check

# Show all component versions
version:
	@echo "╔════════════════════════════════════════════════════════════════╗"
	@echo "║                    COMPONENT VERSIONS                           ║"
	@echo "╚════════════════════════════════════════════════════════════════╝"
	@echo ""
	@echo "📦 Backend API:"
	@cd backend && uv run python -c "import tomllib; data = tomllib.load(open('pyproject.toml', 'rb')); print(f'   Version: {data[\"project\"][\"version\"]}')"
	@echo ""
	@echo "🖥️  Frontend:"
	@cd frontend && node -p "'   Version: ' + require('./package.json').version"
	@echo ""
	@echo "🗄️  Database Schema:"
	@cd backend && uv run alembic current 2>/dev/null | sed 's/^/   Revision: /' | grep . || echo "   Database not accessible"

# Check version via API (requires running backend)
version-check:
	@echo "🔍 Fetching versions from API..."
	@curl -sf http://localhost:8000/version | python3 -m json.tool || echo "❌ Backend not running on http://localhost:8000"

# ════════════════════════════════════════════════════════════════════
# RELEASE MANAGEMENT
# ════════════════════════════════════════════════════════════════════

.PHONY: release-patch release-minor release-major release-tag release-verify

# Helper: get current version from pyproject.toml
define get_version
$(shell cd backend && uv run python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])")
endef

# Helper: bump the version everywhere (pyproject.toml, uv.lock, package.json, package-lock.json,
# config.py, CITATION.cff, README.md image tags), then commit and tag.
# uv.lock matters: the image build runs `uv sync --locked`, which fails on a stale lock.
# Usage: $(call release_cmd,CURRENT,NEW)
define release_cmd
	@echo "🚀 Release: $(1) → $(2)"
	@cd backend && uv version --no-sync $(2)
	@cd frontend && npm version $(2) --no-git-tag-version --allow-same-version > /dev/null && echo "   package.json: → $(2)"
	@cd backend && sed -i 's/APP_VERSION: str = ".*"/APP_VERSION: str = "$(2)"/' app/core/config.py && echo "   config.py: → $(2)"
	@sed -i -e 's/^version: .*/version: $(2)/' -e "s/^date-released: .*/date-released: \"$$(date +%F)\"/" CITATION.cff && echo "   CITATION.cff: → $(2)"
	@sed -i -E 's#(kidney-genetics-db/(backend|frontend|mcp)):[0-9]+\.[0-9]+\.[0-9]+#\1:$(2)#' README.md && echo "   README.md: → $(2)"
	@$(MAKE) --no-print-directory release-verify
	@git add backend/pyproject.toml backend/uv.lock frontend/package.json frontend/package-lock.json backend/app/core/config.py CITATION.cff README.md
	@git commit -m "chore(release): bump version to $(2)"
	@git tag -a "v$(2)" -m "Release v$(2)"
	@echo ""
	@echo "✅ Tagged v$(2). Now run:"
	@echo "   git push && git push --tags"
endef

# Verify all version files are in sync
release-verify: ## Verify all version files are in sync
	@echo "🔍 Checking version sync..."
	@BACKEND=$$(cd backend && uv run python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])") && \
	FRONTEND=$$(cd frontend && node -p "require('./package.json').version") && \
	CONFIG=$$(grep 'APP_VERSION' backend/app/core/config.py | grep -oP '"[^"]+"' | tr -d '"') && \
	CFF=$$(grep '^version:' CITATION.cff | awk '{print $$2}') && \
	README=$$(grep -oP 'kidney-genetics-db/(backend|frontend|mcp):\K\S+' README.md | sort -u | xargs) && \
	echo "   pyproject.toml: $$BACKEND" && \
	echo "   package.json:   $$FRONTEND" && \
	echo "   config.py:      $$CONFIG" && \
	echo "   CITATION.cff:   $$CFF" && \
	echo "   README.md:      $$README" && \
	(cd backend && uv lock --check >/dev/null 2>&1) || { echo "❌ backend/uv.lock is stale, run: cd backend && uv lock"; exit 1; } && \
	if [ "$$BACKEND" = "$$FRONTEND" ] && [ "$$BACKEND" = "$$CONFIG" ] && [ "$$BACKEND" = "$$CFF" ] && [ "$$BACKEND" = "$$README" ]; then \
		echo "" && echo "✅ All versions in sync: $$BACKEND"; \
	else \
		echo "" && echo "❌ Version mismatch! Run 'make release-patch' or fix manually." && exit 1; \
	fi

# Bump patch (0.2.0 → 0.2.1), commit, and tag
release-patch: ## Bump patch version, commit, tag (then: git push && git push --tags)
	$(eval CURRENT := $(call get_version))
	$(eval NEW := $(shell echo $(CURRENT) | awk -F. '{print $$1"."$$2"."$$3+1}'))
	$(call release_cmd,$(CURRENT),$(NEW))

# Bump minor (0.2.0 → 0.3.0), commit, and tag
release-minor: ## Bump minor version, commit, tag (then: git push && git push --tags)
	$(eval CURRENT := $(call get_version))
	$(eval NEW := $(shell echo $(CURRENT) | awk -F. '{print $$1"."$$2+1".0"}'))
	$(call release_cmd,$(CURRENT),$(NEW))

# Bump major (0.2.0 → 1.0.0), commit, and tag
release-major: ## Bump major version, commit, tag (then: git push && git push --tags)
	$(eval CURRENT := $(call get_version))
	$(eval NEW := $(shell echo $(CURRENT) | awk -F. '{print $$1+1".0.0"}'))
	$(call release_cmd,$(CURRENT),$(NEW))

# Tag current version without bumping (for initial release)
release-tag: ## Tag current version without bumping (then: git push && git push --tags)
	$(eval CURRENT := $(call get_version))
	@$(MAKE) release-verify
	@echo ""
	@git tag -a "v$(CURRENT)" -m "Release v$(CURRENT)"
	@echo "✅ Tagged v$(CURRENT). Now run:"
	@echo "   git push && git push --tags"

# ════════════════════════════════════════════════════════════════════
# PRODUCTION DEPLOYMENT
# ════════════════════════════════════════════════════════════════════

.PHONY: prod-build prod-up prod-down prod-logs prod-restart prod-health
.PHONY: prod-test-up prod-test-down prod-test-logs prod-test-health
.PHONY: npm-network-create npm-network-check

# Production mode (NPM-integrated, no ports exposed)
# docker-compose.prod.yml has no project name: it follows this directory's name, and so do
# the production volumes. Do not rename the checkout directory of a production host.
prod-build:
	@echo "🔨 Building production images..."
	$(PROD_COMPOSE) build --no-cache

prod-up:
	@echo "🚀 Starting production deployment (NPM mode)..."
	@echo "⚠️  Requires '$(NPM_SHARED_NETWORK_NAME)' network to exist!"
	@$(MAKE) npm-network-check
	$(PROD_COMPOSE) up -d

prod-down:
	@echo "🛑 Stopping production deployment..."
	$(PROD_COMPOSE) down

prod-logs:
	$(PROD_COMPOSE) logs -f --tail=100

prod-restart:
	$(PROD_COMPOSE) restart

prod-health:
	@echo "=== Production Health Check ==="
	@docker ps --filter "name=kidney_genetics" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
	@unhealthy=$$(docker ps -q --filter "name=kidney_genetics" --filter health=unhealthy | wc -l); \
	[ "$$unhealthy" -eq 0 ] || { echo "❌ $$unhealthy unhealthy container(s). db_backup is unhealthy when no dump succeeded within 26 h."; exit 1; }

# Test mode (standalone with exposed ports)
# Test mode uses the container names of production, stopped containers included
prod-test-up:
	@if docker ps -a --format '{{.Networks}}' | grep -Eq '(^|,)kidney_genetics_internal_net(,|$$)'; then \
		echo "❌ Production containers exist on this host. Test mode uses the same container names."; \
		exit 1; \
	fi
	@echo "🧪 Starting production TEST mode (ports exposed)..."
	@echo "Access:"
	@echo "  - Frontend: http://localhost:8080"
	@echo "  - Backend API: http://localhost:8001/health"
	$(PROD_TEST_COMPOSE) up -d

prod-test-down:
	@echo "🛑 Stopping test mode..."
	$(PROD_TEST_COMPOSE) down

prod-test-logs:
	$(PROD_TEST_COMPOSE) logs -f --tail=100

prod-test-health:
	@echo "=== Test Mode Health Check ==="
	@echo "Frontend: http://localhost:8080"
	@echo -n "Backend API: "
	@curl -sf http://localhost:8001/health >/dev/null && echo "✅ Healthy" || echo "❌ Unhealthy"
	@echo ""
	@docker ps --filter "name=kidney_genetics" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

# Network management. Compose reads the name for docker-compose.prod.yml from the shell,
# .env.production, .env, or falls back to the default; look in the same places.
env_file_value = $(shell sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$(1)[[:space:]]*=[[:space:]]*[\"']?([A-Za-z0-9_.-]+).*/\2/p" $(2) 2>/dev/null | tail -n 1)
NPM_SHARED_NETWORK_NAME ?= $(or $(call env_file_value,NPM_SHARED_NETWORK_NAME,.env.production),$(call env_file_value,NPM_SHARED_NETWORK_NAME,.env),npm_default)

npm-network-create:
	@echo "🌐 Creating shared $(NPM_SHARED_NETWORK_NAME)..."
	@docker network create $(NPM_SHARED_NETWORK_NAME) 2>/dev/null || echo "✅ Network already exists"

npm-network-check:
	@docker network inspect $(NPM_SHARED_NETWORK_NAME) >/dev/null 2>&1 || \
	(echo "❌ $(NPM_SHARED_NETWORK_NAME) missing! Run: make npm-network-create" && exit 1)
	@echo "✅ $(NPM_SHARED_NETWORK_NAME) exists"
