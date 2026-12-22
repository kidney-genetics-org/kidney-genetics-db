# Backend Scripts

Essential utility scripts for database and data pipeline management.

## ✅ Active Scripts

### `initialize_database.py`
**Purpose:** Initialize database after migrations
**Usage:** `uv run python scripts/initialize_database.py`
**Called by:** `make db-reset`, `make db-init`
- Creates database views
- Creates admin user
- Clears cache
- Runs initial aggregation

### `create_admin_user.py`
**Purpose:** Create admin user account
**Usage:** `uv run python scripts/create_admin_user.py`
- Uses `ADMIN_USERNAME`, `ADMIN_EMAIL` and `ADMIN_PASSWORD` from the configuration
- Used for initial setup or recovery

### `clean_database.py`
**Purpose:** Remove all data but keep structure
**Usage:** `uv run python scripts/clean_database.py`
- Truncates genes and the tables that reference them, in one transaction
- Refuses, changing nothing, when one of those tables holds records the pipelines cannot
  rebuild (curated associations, assessments, reviews, reports, applications), or when a user
  uploaded panel or literature files (`static_evidence_uploads.uploaded_by` is set)
- Preserves users and configuration
- To refill the database, start the backend: it seeds the panel and literature files and runs
  the automatic sources. `POST /api/datasources/update-all` does the latter on demand

### `cleanup_data_sources.py`
**Purpose:** Sync data_source_progress with config
**Usage:** `uv run python scripts/cleanup_data_sources.py`
- Removes obsolete data sources from progress table
- Adds missing configured sources
- Ensures consistency between config and database

## ❌ Removed Scripts (No Longer Needed)

The following migration-related scripts were removed as database schema is now stable:
- `update_models_to_bigint.py` - Schema refactor (completed)
- `fix_model_columns.py` - Schema refactor (completed)
- `final_fixes.py` - Schema refactor (completed)
- `align_models_with_migration.py` - Schema refactor (completed)
- `analyze_schema_differences.py` - Schema refactor (completed)
- `backfill_clinvar_consequences.py` - Data migration (completed)
- `setup_database.py` - Replaced by Alembic migrations
- `rebuild_data.py`, `run_all_sources.py` - Called functions that no longer exist; pipelines run
  through the API
- `upload_manual_sources.py` - Use the upload endpoints (`/api/ingestion/{source}/upload`)

## Notes

- All scripts use the unified logging system (`app.core.logging`)
- Database connections use `app.core.database.get_db_context()`
- Scripts respect environment configuration from `.env`
- Run scripts from backend directory: `cd backend && uv run python scripts/script_name.py`