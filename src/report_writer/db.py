from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session

from .config import Settings

ROOT = Path(__file__).resolve().parents[2]  # where alembic.ini and migrations/ are


POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


def entra_password() -> Callable[[], str]:
    """A fresh Entra token for Azure PostgreSQL, as the password of each new connection. DefaultAzureCredential picks
    the managed identity named by AZURE_CLIENT_ID (or your az login on this machine) and caches the token."""
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    return lambda: credential.get_token(POSTGRES_SCOPE).token


def make_engine(settings: Settings, password: Callable[[], str] | None = None) -> Engine:
    # managed PostgreSQL drops idle connections (and a scaled-to-zero app sleeps for hours): test each before use
    engine = create_engine(settings.db_url, pool_pre_ping=True)
    if settings.database_entra_auth:
        token = password or entra_password()

        @event.listens_for(engine, "do_connect")
        def _token(_dialect: Any, _conn: Any, _args: Any, params: dict[str, Any]) -> None:
            params["password"] = token()  # tokens expire after about an hour: one per new connection

    return engine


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
