"""The agent on the real Durable Task Scheduler (the local emulator), with its state in PostgreSQL.

A worker in this process, a scripted model, and the same runner the API uses: the run asks a question and waits
durably, the answer resumes it, and it completes. Skipped when the emulator isn't running (docker compose up -d dts).
It uses its own task hub (report-writer-test), so workers from scripts/run-local.sh never pick its runs up.
"""

import os
import socket
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlparse

import pytest
from durabletask.azuremanaged.client import DurableTaskSchedulerClient
from durabletask.azuremanaged.worker import DurableTaskSchedulerWorker
from langchain_core.messages import AIMessage
from sqlalchemy import select

from report_writer import runs
from report_writer.agent import build_agent
from report_writer.durable import DurableRunner, RunState, checkpoint_pool, dts_options, make_checkpointer, register
from report_writer.models import Run, RunEvent, RunSection
from report_writer.progress import Progress

from .fakes import call, scripted

TEST_DTS_ENDPOINT = os.environ.get("TEST_DTS_ENDPOINT", "http://localhost:54632")


def _emulator_up() -> bool:
    url = urlparse(TEST_DTS_ENDPOINT)
    try:
        socket.create_connection((url.hostname or "localhost", url.port or 80), timeout=1).close()
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _emulator_up(), reason=f"no DTS emulator at {TEST_DTS_ENDPOINT}")


def wait_for(get: Callable[[], RunState], done: Callable[[RunState], bool], timeout: float = 60) -> RunState:
    deadline = time.monotonic() + timeout
    while True:
        state = get()
        if done(state) or time.monotonic() > deadline:
            return state
        time.sleep(0.5)


@pytest.mark.parametrize("cancel", [False, True], ids=["answer", "cancel"])
def test_waiting_run(settings, session_factory, cancel):
    settings = settings.model_copy(update={"dts_endpoint": TEST_DTS_ENDPOINT, "dts_taskhub": "report-writer-test"})
    progress = Progress(session_factory, "e2e-worker")
    model = scripted(
        [
            call("ask_user", "c1", question="Which region?"),
            call("save_section", "c2", index=1, title="Market size", markdown="About 60,000 public points."),
            call("save_report", "c3", title="EV charging", summary="- Growing fast"),
            AIMessage("The report is ready."),
        ]
    )
    graph_name = f"e2e_{uuid.uuid4().hex[:8]}"  # leftovers of an earlier, aborted test run can't interfere
    pool = checkpoint_pool(settings)
    checkpointer = make_checkpointer(pool)
    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    register(build_agent(model, progress), checkpointer, graph_name).register(worker)
    worker.start()
    sdk = DurableTaskSchedulerClient(**dts_options(settings))
    try:
        client_side = register(build_agent(scripted([]), progress), checkpointer, graph_name)
        runner = DurableRunner(client_side, sdk, checkpointer)
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        with session_factory() as s:
            now = datetime.now(UTC)
            s.add(Run(id=run_id, definition={"allow_questions": True}, title="t", status="queued", submitted_at=now))
            s.commit()

        runner.start(run_id, "Write a short report.")
        state = wait_for(lambda: runner.state(run_id), lambda st: st.question_id is not None or st.status != "running")
        assert (state.status, state.question) == ("running", "Which region?"), state.error

        assert state.question_id is not None
        if cancel:
            with session_factory() as s:
                run = s.get_one(Run, run_id)
                runs.refresh(s, runner, run)
                assert run.status == "waiting"
                runs.cancel(s, runner, run)
                assert run.status in {"cancelling", "cancelled"}
                state = wait_for(lambda: runner.state(run_id), lambda st: st.status != "running")
                assert state.status == "cancelled"
                runs.refresh(s, runner, run)
                assert run.status == "cancelled"
                runs.delete(s, runner, run)
            assert runner.state(run_id).status == "missing"
            return

        runner.answer(run_id, state.question_id, "Flanders")
        state = wait_for(lambda: runner.state(run_id), lambda st: st.status != "running")
        assert state.status == "completed", state.error

        with session_factory() as s:
            report = s.scalar(select(Run.report).where(Run.id == run_id))
            assert report is not None
            assert report.startswith("# EV charging")
            assert [x.title for x in s.scalars(select(RunSection).where(RunSection.run_id == run_id))] == [
                "Market size"
            ]
            workers = set(s.scalars(select(RunEvent.worker).where(RunEvent.run_id == run_id)))
        assert workers == {"e2e-worker"}
        # the agent's state is in PostgreSQL, under the run id, and the answer is in it
        saved = checkpointer.get_tuple({"configurable": {"thread_id": run_id, "checkpoint_ns": ""}})
        assert saved is not None

        runner.delete(run_id)
        assert checkpointer.get_tuple({"configurable": {"thread_id": run_id, "checkpoint_ns": ""}}) is None
    finally:
        worker.stop()
        sdk.close()
        pool.close()
