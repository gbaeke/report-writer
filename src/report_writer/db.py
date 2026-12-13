from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from .config import Settings

ROOT = Path(__file__).resolve().parents[2]  # where alembic.ini and migrations/ are


def make_engine(settings: Settings) -> Engine:
    # managed PostgreSQL drops idle connections (and a scaled-to-zero app sleeps for hours): test each before use
    return create_engine(settings.db_url, pool_pre_ping=True)


def run_migrations(settings: Settings) -> None:
    """Upgrade the database to the latest migration. The app does this at startup, under a lock (migrations/env.py)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["settings"] = settings
    command.upgrade(cfg, "head")


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]
