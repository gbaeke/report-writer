"""Entra sign-in to PostgreSQL (Azure): every new connection gets a fresh token as its password, in both pools."""

from sqlalchemy import text
from sqlalchemy.engine import make_url

from report_writer.config import settings_without_env_file
from report_writer.db import make_engine
from report_writer.durable import checkpoint_pool


def test_entra_auth_puts_a_fresh_token_in_every_new_connection(database):
    # the local database's password stands in for the Entra token; the URL carries none, as on Azure
    url = make_url(database)
    tokens: list[str] = []

    def token() -> str:
        tokens.append(url.password or "")
        return tokens[-1]

    settings = settings_without_env_file(
        database_url=url.set(password=None).render_as_string(hide_password=False), database_entra_auth=True
    )
    engine = make_engine(settings, password=token)
    with engine.connect() as c:
        assert c.execute(text("SELECT 1")).scalar() == 1
    engine.dispose()
    with engine.connect() as c:  # a new connection: a new token
        c.execute(text("SELECT 1"))
    engine.dispose()
    assert len(tokens) == 2

    pool = checkpoint_pool(settings, password=token)
    try:
        with pool.connection() as c:
            assert c.execute("SELECT 1 AS one").fetchone() == {"one": 1}
    finally:
        pool.close()
    assert len(tokens) > 2


def test_setup_with_concurrent_index_does_not_deadlock_with_a_waiting_process(database):
    """The first Azure deploy hung: the checkpointer's setup creates indexes CONCURRENTLY, which waits for every
    running statement, while the other processes sat in a blocking pg_advisory_lock waiting for that setup."""
    import threading
    import time

    from report_writer.durable import _setup_once

    settings = settings_without_env_file(database_url=database)
    pool = checkpoint_pool(settings)
    pool.wait()
    with pool.connection() as c:
        c.execute("DROP TABLE IF EXISTS setup_probe")
        c.execute("CREATE TABLE setup_probe (x int)")
    started = threading.Event()

    def slow_setup() -> None:
        started.set()
        time.sleep(1.5)  # the other process is waiting for the lock by now
        with pool.connection() as c:
            c.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS setup_probe_x ON setup_probe (x)")

    first = threading.Thread(target=_setup_once, args=(pool, slow_setup), daemon=True)
    first.start()
    started.wait(5)
    second = threading.Thread(target=_setup_once, args=(pool, lambda: None), daemon=True)
    second.start()
    first.join(20)
    second.join(20)
    try:
        assert not first.is_alive() and not second.is_alive(), "setup deadlocked"
    finally:
        with pool.connection() as c:
            c.execute("DROP TABLE setup_probe")
        pool.close()
