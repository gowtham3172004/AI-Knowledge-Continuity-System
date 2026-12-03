"""Run Alembic migrations programmatically (used at startup and by scripts/migrate.py)."""
from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config import Settings, get_settings
from app.database.session import _normalize_url

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(settings: Settings | None = None) -> Config:
    s = settings or get_settings()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["url"] = _normalize_url(s.DATABASE_URL)
    return cfg


def upgrade_to_head(settings: Settings | None = None) -> None:
    url = _normalize_url((settings or get_settings()).DATABASE_URL)
    if url.startswith("sqlite") and ":memory:" not in url:
        Path(url.split("sqlite:///", 1)[-1]).parent.mkdir(parents=True, exist_ok=True)  # first run: create data dir
    command.upgrade(alembic_config(settings), "head")
