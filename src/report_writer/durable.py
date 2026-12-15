"""The agent on Durable Task Scheduler (langchain_azure_compute.graph, public preview), with its state in PostgreSQL.

DTS is only the worker system: it schedules every model call and tool call as an activity, re-delivers a step whose
worker died, and holds a run while it waits for an answer. The agent's state (messages, plan) is in LangGraph's
PostgresSaver, never in DTS payloads: the adapter's default in-memory mode loses deep agents' state on a worker change
and can outgrow the scheduler's 4 MB message limit.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from durabletask.azuremanaged.client import DurableTaskSchedulerClient
from langchain_azure_compute.graph import Limits, Registration, attach_durability, sdk_options
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.store.postgres import PostgresStore
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy.orm import Session

from . import files
from .config import Settings
from .db import entra_password

GRAPH_NAME = "report_writer"  # keep it stable: runs in flight are registered under it
CHECKPOINT_SETUP_LOCK = 0x636B70  # one PostgresSaver.setup() at a time when several workers start together

STEP_LIMIT = re.compile(r"step limit (\d+) reached")  # the integration's RunError for Limits.max_steps

RuntimeStatus = Literal["running", "completed", "failed", "cancelled", "missing"]


@dataclass
class RunState:
    """What the scheduler knows about a run."""

    status: RuntimeStatus
    error: str | None = None
    question_id: str | None = None
    question: str | None = None


class Runner(Protocol):
    """How the API drives runs. DurableRunner below; the tests pass a fake."""

    # instance_id: the Durable Task instance of one round; thread_id: the run's conversation (its checkpoints), the
    # same for every round. The first round uses the run id for both; a revision is a new instance on the same thread.
    def start(self, instance_id: str, message: str, thread_id: str | None = None) -> None: ...
    def state(self, instance_id: str, thread_id: str | None = None) -> RunState: ...
    def answer(self, instance_id: str, question_id: str, answer: str, thread_id: str | None = None) -> None: ...
    def cancel(self, instance_id: str) -> None: ...
    def delete(self, thread_id: str, instance_ids: list[str] | None = None) -> None: ...
    # the run's file space (files.py): its sources and the agent's notes
    def put_sources(self, session: Session, run_id: str, documents: dict[str, str]) -> None: ...
    def list_files(self, run_id: str) -> list[tuple[str, int]]: ...
    def read_file(self, run_id: str, path: str) -> str | None: ...
    def delete_files(self, run_id: str) -> None: ...


def dts_options(settings: Settings) -> dict[str, Any]:
    """Worker and client options: no credential for the local emulator, the managed identity for Azure."""
    credential = None
    if settings.dts_endpoint.startswith("https://"):
        from azure.identity import DefaultAzureCredential

        credential = DefaultAzureCredential()
    return sdk_options(settings.dts_endpoint, taskhub=settings.dts_taskhub, token_credential=credential)


def checkpoint_pool(
    settings: Settings, password: Callable[[], str] | None = None
) -> ConnectionPool[Connection[DictRow]]:
    """psycopg pool for the checkpointer, separate from SQLAlchemy's engine. On Azure each new connection gets a
    fresh Entra token as its password (DATABASE_ENTRA_AUTH), like the engine's."""
    kwargs: dict[str, Any] = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    password = (password or entra_password()) if settings.database_entra_auth else None
    return ConnectionPool[Connection[DictRow]](
        settings.database_url,
        kwargs=(lambda: {**kwargs, "password": password()}) if password else kwargs,
        max_size=20,  # one per worker thread (durabletask's default pool), so steps never wait for a connection
        check=ConnectionPool.check_connection,  # pyright: ignore[reportArgumentType]  (typed for tuple rows)
        open=True,
    )


def _setup_once(pool: ConnectionPool[Connection[DictRow]], setup: Callable[[], None]) -> None:
    """Run a LangGraph setup() in one process at a time (the API and the workers start together).

    Wait by polling pg_try_advisory_lock, never with a blocking pg_advisory_lock: the checkpointer's setup creates its
    indexes CONCURRENTLY, which waits for every statement already running to end. A process blocked inside
    pg_advisory_lock is such a statement, and it waits for the lock that the setup holds: on a new database the two
    wait for each other forever (it happened on the first Azure deploy). A short try per second never blocks it."""
    with pool.connection() as lock:
        while not lock.execute("SELECT pg_try_advisory_lock(%s) AS ok", (CHECKPOINT_SETUP_LOCK,)).fetchone()["ok"]:  # pyright: ignore[reportOptionalSubscript]
            time.sleep(1)
        try:
            setup()
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (CHECKPOINT_SETUP_LOCK,))


def make_store(pool: ConnectionPool[Connection[DictRow]]) -> PostgresStore:
    """LangGraph's PostgresStore for the agents' file spaces (files.py). It creates its own store* tables."""
    store = PostgresStore(pool)  # pyright: ignore[reportArgumentType]
    _setup_once(pool, store.setup)
    return store


def make_checkpointer(pool: ConnectionPool[Connection[DictRow]]) -> PostgresSaver:
    """PostgresSaver on the app's database; it creates and migrates its own checkpoint* tables."""
    saver = PostgresSaver(pool)  # pyright: ignore[reportArgumentType]
    _setup_once(pool, saver.setup)
    return saver


def register(
    graph: Any, checkpointer: PostgresSaver, name: str = GRAPH_NAME, settings: Settings | None = None
) -> Registration:
    """Limits from the settings: how often the scheduler tries a step that raises (MAX_STEP_ATTEMPTS) and how many
    steps a round may take (MAX_RUN_STEPS). The client side (the API) fixes its limits into each run when it starts
    it, so give the API and the workers the same values."""
    settings = settings or Settings.model_construct()  # the defaults, without reading .env
    limits = Limits(retries=settings.max_step_attempts, max_steps=settings.max_run_steps)
    return attach_durability(graph, name=name, checkpointer=checkpointer, limits=limits)


class DurableRunner:
    def __init__(
        self,
        registration: Registration,
        sdk: DurableTaskSchedulerClient,
        checkpointer: PostgresSaver,
        store: PostgresStore | None = None,
    ):
        self.sdk = sdk
        self.client = registration.client(sdk)
        self.checkpointer = checkpointer
        self.store = store

    def put_sources(self, session: Session, run_id: str, documents: dict[str, str]) -> None:
        # Bind the store to the run's transaction. The usual pool would commit each file independently.
        connection = session.connection().connection.driver_connection
        if connection is None:
            raise RuntimeError("The source transaction has no database connection")
        files.put_sources(PostgresStore(connection), run_id, documents)

    def list_files(self, run_id: str) -> list[tuple[str, int]]:
        return files.list_files(self.store, run_id) if self.store else []

    def read_file(self, run_id: str, path: str) -> str | None:
        return files.read_file(self.store, run_id, path) if self.store else None

    def delete_files(self, run_id: str) -> None:
        if self.store:
            files.delete_run_files(self.store, run_id)

    def start(self, instance_id: str, message: str, thread_id: str | None = None) -> None:
        # the first round: instance id = thread id = run id, one id to find a run in the app, the DTS dashboard and
        # the checkpoints. A revision: a new instance (run id + "-r2") that continues the same thread, so the agent
        # gets the message as the next turn of its own conversation.
        self.client.start(
            {"messages": [{"role": "user", "content": message}]},
            instance_id=instance_id,
            thread_id=thread_id or instance_id,
        )

    def state(self, instance_id: str, thread_id: str | None = None) -> RunState:
        st = self.sdk.get_orchestration_state(instance_id, fetch_payloads=False)
        if st is None:
            return RunState("missing", "The scheduler has no record of this run.")
        match st.runtime_status.name:
            case "COMPLETED":
                return RunState("completed")
            case "FAILED":
                return RunState("failed", self._failure(instance_id))
            case "TERMINATED":
                return RunState("cancelled")
        pending = self.client.attach_run(instance_id, thread_id or instance_id).pending_interrupt()
        if pending is None:
            return RunState("running")
        value = pending.value if isinstance(pending.value, dict) else {"question": str(pending.value)}
        return RunState("running", question_id=pending.interrupt_id, question=str(value.get("question", "")))

    def _failure(self, instance_id: str) -> str:
        """Why the instance failed: the innermost error (the step's own), not "Activity task #2 failed". Failure
        details only come with the payloads, so fetch them only for a failed instance."""
        st = self.sdk.get_orchestration_state(instance_id, fetch_payloads=True)
        details = st.failure_details if st else None
        while details and details.inner_failure:
            details = details.inner_failure
        if not details:
            return "The run failed."
        if limit := STEP_LIMIT.fullmatch(details.message):
            return (
                f"Stopped: this round took {limit[1]} steps without finishing (MAX_RUN_STEPS). "
                "The agent may be looping."
            )
        return details.message

    def answer(self, instance_id: str, question_id: str, answer: str, thread_id: str | None = None) -> None:
        self.client.attach_run(instance_id, thread_id or instance_id).resume(question_id, answer)

    def cancel(self, instance_id: str) -> None:
        self.sdk.terminate_orchestration(instance_id, output="cancelled by the user")

    def delete(self, thread_id: str, instance_ids: list[str] | None = None) -> None:
        """Forget a finished run everywhere: the DTS history of every round, and its checkpoints."""
        for instance_id in instance_ids or [thread_id]:
            self.sdk.purge_orchestration(instance_id)
        self.checkpointer.delete_thread(thread_id)
