# Database setup, migrations and backups

## Application database

* **Development**: SQLite (default `data_store/aikcs.db`, WAL mode, foreign keys on).
* **Production**: PostgreSQL 13+ — set `DATABASE_URL=postgresql://user:pass@host:5432/db?sslmode=require`. Managed options: Neon, Supabase Postgres (used purely
  as Postgres — V2 no longer uses the Supabase SDK or auth), Render Postgres, RDS, etc.
* **Migrations** (`0001` initial schema, `0002` conversation memory): Alembic (`migrations/`, `alembic.ini`). Applied automatically at startup, or `python scripts/migrate.py`.
  Create a new one after changing `app/models`: `alembic revision --autogenerate -m "message"` and review it (a render hook maps the
  custom UTC datetime type to a plain `DateTime(timezone=True)`). The test-suite upgrades an empty database and compares it with the ORM metadata.

## Where data lives

| Data | Location | Persistence note |
|---|---|---|
| Users, documents, chunks, decisions, gaps, audit, history | application DB | Back up with `pg_dump`. |
| Uploaded files, dataset Parquet snapshots, SQLite files for connections | `STORAGE_BACKEND`: local disk **or** DB table `file_blobs` | Use `database` on ephemeral hosts. |
| Vectors | Qdrant | **Rebuildable**: the original files are kept (storage backend), so vectors can be regenerated after a model change or Qdrant loss by re-processing documents (`POST /documents/{id}/reprocess`, or *System → Retry*). To rebuild everything at once use **System → Re-index all documents** (owners), `POST /api/v1/system/reindex`, or `python scripts/reindex.py`. The System page also detects a lost/out-of-sync index automatically (vector count ≠ stored passages). |

## Backups

1. `pg_dump -Fc "$DATABASE_URL" > aikcs-$(date +%F).dump` (covers metadata, chunks and — with `STORAGE_BACKEND=database` — the files).
2. Qdrant: snapshot via its API (`POST /collections/<name>/snapshots`) or rebuild from SQL.
3. With `STORAGE_BACKEND=local`, also back up `DATA_DIR/uploads`.
4. Keep `SECRET_KEY` / `CREDENTIAL_ENCRYPTION_KEY` in your secret manager: without the encryption key stored connection passwords cannot be decrypted.
5. Restore drill: restore the dump into an empty database, start the app, verify `/api/v1/ready`, then re-process documents if the Qdrant data is gone.

## External databases the app can query

PostgreSQL, MySQL/MariaDB (drivers included) and SQLite (uploaded file, always read-only). Recommended: create a dedicated role with `SELECT` only on the
tables you want to expose — the app opens read-only sessions regardless, and *warns* on connection test if the account has write/DDL privileges.

```sql
-- PostgreSQL
CREATE ROLE aikcs_ro LOGIN PASSWORD '…';
GRANT CONNECT ON DATABASE shop TO aikcs_ro;
GRANT USAGE ON SCHEMA public TO aikcs_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO aikcs_ro;
-- MySQL
CREATE USER 'aikcs_ro'@'%' IDENTIFIED BY '…';
GRANT SELECT ON shop.* TO 'aikcs_ro'@'%';
```
Restrict further with *Allowed schemas / Allowed tables* on the connection. Adding another SQL dialect means registering a `DialectSpec` in
`app/integrations/dbconnect.py` (driver URL, read-only session flags) and a sqlglot dialect mapping in `sqlsafe.py`.
