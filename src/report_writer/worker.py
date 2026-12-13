"""The worker: runs the agent's durable steps. Run two or more; any of them can continue any run.

    uv run report-writer-worker        (settings from .env, like the API)

It holds no state of its own: a run's state is in PostgreSQL (checkpoints) and DTS (what is next), so a worker can
die at any moment and another one carries on with the step that was cut off.
"""

import logging
import signal
import threading

from durabletask.azuremanaged.worker import DurableTaskSchedulerWorker
from sqlalchemy.orm import sessionmaker

from .agent import ThrottleReporter, build_agent, make_model
from .config import get_settings
from .db import make_engine, run_migrations
from .durable import checkpoint_pool, dts_options, make_checkpointer, make_store, register
from .files import RunFiles
from .middleware import setup_logging
from .progress import Progress

log = logging.getLogger(__name__)


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_json)
    run_migrations(settings)  # the app's tables, whichever process starts first (under a lock)
    engine = make_engine(settings)
    progress = Progress(sessionmaker(engine, expire_on_commit=False), settings.worker_name)
    pool = checkpoint_pool(settings)
    model = make_model(settings, ThrottleReporter(progress))
    files = RunFiles(make_store(pool))  # each run's files, in PostgreSQL
    agent = build_agent(model, progress, files=files, settings=settings)
    registration = register(agent, make_checkpointer(pool), attempts=settings.max_step_attempts)

    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    registration.register(worker)
    worker.start()
    log.info("worker %s started on %s (task hub %s)", progress.worker, settings.dts_endpoint, settings.dts_taskhub)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):  # SIGTERM: Container Apps / compose stopping or scaling in
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    log.info("worker %s stopping", progress.worker)
    worker.stop()  # a step still running is re-delivered to another worker by the scheduler
    pool.close()
    engine.dispose()
