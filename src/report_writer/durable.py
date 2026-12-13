"""The agent on Durable Task Scheduler (langchain_azure_compute.graph, public preview), with its state in PostgreSQL.

DTS is only the worker system: it schedules every model call and tool call as an activity, re-delivers a step whose
worker died, and holds a run while it waits for an answer. The agent's state (messages, plan) is in LangGraph's
PostgresSaver, never in DTS payloads: the adapter's default in-memory mode loses deep agents' state on a worker change
and can outgrow the scheduler's 4 MB message limit (both measured in the durable-report-writer spike).
"""

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from durabletask.azuremanaged.client import DurableTaskSchedulerClient
from langchain_azure_compute.graph import Registration, attach_durability, sdk_options
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.store.postgres import PostgresStore
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from . import files
from .config import Settings

GRAPH_NAME = "report_writer"  # keep it stable: runs in flight are registered under it
CHECKPOINT_SETUP_LOCK = 0x636B70  # one PostgresSaver.setup() at a time when several workers start together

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

    def start(self, run_id: str, brief: str) -> None: ...
    def state(self, run_id: str) -> RunState: ...
    def answer(self, run_id: str, question_id: str, answer: str) -> None: ...
    def cancel(self, run_id: str) -> None: ...
    def delete(self, run_id: str) -> None: ...
    # the run's file space (files.py): its sources and the agent's notes
    def put_sources(self, run_id: str, documents: dict[str, str]) -> None: ...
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


def checkpoint_pool(settings: Settings) -> ConnectionPool[Connection[DictRow]]:
    """psycopg pool for the checkpointer, separate from SQLAlchemy's engine."""
    return ConnectionPool[Connection[DictRow]](
        settings.database_url,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        max_size=20,  # one per worker thread (durabletask's default pool), so steps never wait for a connection
        check=ConnectionPool.check_connection,  # pyright: ignore[reportArgumentType]  (typed for tuple rows)
        open=True,
    )


def make_store(pool: ConnectionPool[Connection[DictRow]]) -> PostgresStore:
    """LangGraph's PostgresStore for the agents' file spaces (files.py). It creates its own store* tables."""
    store = PostgresStore(pool)  # pyright: ignore[reportArgumentType]
    with pool.connection() as lock:
        lock.execute("SELECT pg_advisory_lock(%s)", (CHECKPOINT_SETUP_LOCK,))
        try:
            store.setup()
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (CHECKPOINT_SETUP_LOCK,))
    return store


def make_checkpointer(pool: ConnectionPool[Connection[DictRow]]) -> PostgresSaver:
    """PostgresSaver on the app's database; it creates and migrates its own checkpoint* tables."""
    saver = PostgresSaver(pool)  # pyright: ignore[reportArgumentType]
    with pool.connection() as lock:
        lock.execute("SELECT pg_advisory_lock(%s)", (CHECKPOINT_SETUP_LOCK,))
        try:
            saver.setup()
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (CHECKPOINT_SETUP_LOCK,))
    return saver


def register(graph: Any, checkpointer: PostgresSaver, name: str = GRAPH_NAME) -> Registration:
    return attach_durability(graph, name=name, checkpointer=checkpointer)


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

    def put_sources(self, run_id: str, documents: dict[str, str]) -> None:
        if self.store and documents:
            files.put_sources(self.store, run_id, documents)

    def list_files(self, run_id: str) -> list[tuple[str, int]]:
        return files.list_files(self.store, run_id) if self.store else []

    def read_file(self, run_id: str, path: str) -> str | None:
        return files.read_file(self.store, run_id, path) if self.store else None

    def delete_files(self, run_id: str) -> None:
        if self.store:
            files.delete_run_files(self.store, run_id)

    def start(self, run_id: str, brief: str) -> None:
        # instance id = thread id = run id: one id to find a run in the app, the DTS dashboard and the checkpoints
        self.client.start({"messages": [{"role": "user", "content": brief}]}, instance_id=run_id, thread_id=run_id)

    def state(self, run_id: str) -> RunState:
        st = self.sdk.get_orchestration_state(run_id, fetch_payloads=False)
        if st is None:
            return RunState("missing", "The scheduler has no record of this run.")
        match st.runtime_status.name:
            case "COMPLETED":
                return RunState("completed")
            case "FAILED":
                details = st.failure_details
                return RunState("failed", details.message if details else "The run failed.")
            case "TERMINATED":
                return RunState("cancelled")
        pending = self.client.attach_run(run_id, run_id).pending_interrupt()
        if pending is None:
            return RunState("running")
        value = pending.value if isinstance(pending.value, dict) else {"question": str(pending.value)}
        return RunState("running", question_id=pending.interrupt_id, question=str(value.get("question", "")))

    def answer(self, run_id: str, question_id: str, answer: str) -> None:
        self.client.attach_run(run_id, run_id).resume(question_id, answer)

    def cancel(self, run_id: str) -> None:
        self.sdk.terminate_orchestration(run_id, output="cancelled by the user")

    def delete(self, run_id: str) -> None:
        """Forget a finished run everywhere: its DTS history and its checkpoints."""
        self.sdk.purge_orchestration(run_id)
        self.checkpointer.delete_thread(run_id)
