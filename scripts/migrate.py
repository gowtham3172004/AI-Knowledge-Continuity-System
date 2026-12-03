"""Apply database migrations: ``python scripts/migrate.py`` (uses DATABASE_URL). Also runs automatically at startup
unless AUTO_MIGRATE=false."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.database.migrate import upgrade_to_head  # noqa: E402

if __name__ == "__main__":
    upgrade_to_head(get_settings())
    print("Database is up to date.")
