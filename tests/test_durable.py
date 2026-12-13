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

from report_writer import files, runs
from report_writer.agent import build_agent
from report_writer.durable import (
    DurableRunner,
    RunState,
    checkpoint_pool,
    dts_options,
    make_checkpointer,
    make_store,
    register,
)
from report_writer.models import Run, RunEvent, RunSection
from report_writer.progress import Progress

from .fakes import call, flaky, scripted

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

        with session_factory() as s:
            run = s.get_one(Run, run_id)
            runs.refresh(s, runner, run)
            runs.answer(s, runner, run, "Flanders", runs.Limits(0, 0))
            assert runs.in_app_queue(run)
        runs.reconcile(session_factory, runner, runs.Limits(1, 1))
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
        assert workers == {"e2e-worker", "api"}
        # the agent's state is in PostgreSQL, under the run id, and the answer is in it
        saved = checkpointer.get_tuple({"configurable": {"thread_id": run_id, "checkpoint_ns": ""}})
        assert saved is not None

        runner.delete(run_id)
        assert checkpointer.get_tuple({"configurable": {"thread_id": run_id, "checkpoint_ns": ""}}) is None
    finally:
        worker.stop()
        sdk.close()
        pool.close()


def test_file_space(settings, session_factory):
    """The agent reads its run's sources and writes notes with deepagents' file tools, from inside durable steps,
    into the run's own folder in PostgreSQL; /sources/ stays read-only."""
    settings = settings.model_copy(update={"dts_endpoint": TEST_DTS_ENDPOINT, "dts_taskhub": "report-writer-test"})
    progress = Progress(session_factory, "e2e-worker")
    model = scripted(
        [
            call("read_file", "c1", file_path="/sources/brief.md"),
            call("write_file", "c2", file_path="/notes/facts.md", content="- 60,000 points in Flanders"),
            call("write_file", "c3", file_path="/sources/brief.md", content="overwritten"),
            AIMessage("Done."),
        ]
    )
    graph_name = f"e2e_{uuid.uuid4().hex[:8]}"
    pool = checkpoint_pool(settings)
    checkpointer, store = make_checkpointer(pool), make_store(pool)
    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    register(build_agent(model, progress, files=files.RunFiles(store)), checkpointer, graph_name).register(worker)
    worker.start()
    sdk = DurableTaskSchedulerClient(**dts_options(settings))
    try:
        client_side = register(build_agent(scripted([]), progress), checkpointer, graph_name)
        runner = DurableRunner(client_side, sdk, checkpointer)
        run_id, other = f"run-{uuid.uuid4().hex[:12]}", f"run-{uuid.uuid4().hex[:12]}"
        with session_factory() as s:
            s.add(Run(id=run_id, definition={}, title="t", status="running", submitted_at=datetime.now(UTC)))
            s.commit()
        with session_factory() as s:
            runner.put_sources(s, run_id, {"partial.md": "Never published"})
            assert files.list_files(store, run_id) == []
            s.rollback()
            assert files.list_files(store, run_id) == []
            runner.put_sources(s, run_id, {"brief.md": "# Brief\n\nThe region is Flanders."})
            s.commit()
            assert files.read_file(store, run_id, "/sources/brief.md") is not None
        files.put_sources(store, other, {"secret.md": "not yours"})

        runner.start(run_id, "Write a short report.")
        state = wait_for(lambda: runner.state(run_id), lambda st: st.status != "running")
        assert state.status == "completed", state.error

        assert files.read_file(store, run_id, "/notes/facts.md") == "- 60,000 points in Flanders"
        assert files.read_file(store, run_id, "/sources/brief.md") == "# Brief\n\nThe region is Flanders."
        assert [path for path, _ in files.list_files(store, run_id)] == ["/sources/brief.md", "/notes/facts.md"]
        reader = build_agent(scripted([]), progress, checkpointer=checkpointer)  # messages are stored as deltas
        messages = reader.get_state({"configurable": {"thread_id": run_id}}).values["messages"]
        tool_results = [m.content for m in messages if m.type == "tool"]
        assert any("The region is Flanders." in str(r) for r in tool_results)  # the read reached the model
        assert any("read-only" in str(r) for r in tool_results)

        runner.delete(run_id)
        files.delete_run_files(store, run_id)
        files.delete_run_files(store, other)
        assert files.list_files(store, run_id) == []
    finally:
        worker.stop()
        sdk.close()
        pool.close()


def test_a_revision_continues_the_same_conversation(settings, session_factory):
    """A second round is a new Durable Task instance on the same LangGraph thread: the agent gets the comments as
    the next turn of its own conversation, so it still knows the first round."""
    settings = settings.model_copy(update={"dts_endpoint": TEST_DTS_ENDPOINT, "dts_taskhub": "report-writer-test"})
    progress = Progress(session_factory, "e2e-worker")
    model = scripted(
        [
            call("save_section", "c1", index=1, title="Market", markdown="First draft."),
            call("save_report", "c2", title="EV", summary="- One"),
            AIMessage("Version 1 is ready."),
            call("save_section", "c3", index=1, title="Market", markdown="Revised after the comment."),
            call("save_report", "c4", title="EV", summary="- One, revised"),
            AIMessage("Version 2 is ready."),
        ]
    )
    graph_name = f"e2e_{uuid.uuid4().hex[:8]}"
    pool = checkpoint_pool(settings)
    checkpointer = make_checkpointer(pool)
    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    register(build_agent(model, progress), checkpointer, graph_name).register(worker)
    worker.start()
    sdk = DurableTaskSchedulerClient(**dts_options(settings))
    try:
        runner = DurableRunner(
            register(build_agent(scripted([]), progress), checkpointer, graph_name), sdk, checkpointer
        )
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        with session_factory() as s:
            s.add(Run(id=run_id, definition={}, title="t", status="running", submitted_at=datetime.now(UTC)))
            s.commit()
        runner.start(run_id, "Write version 1.")
        assert wait_for(lambda: runner.state(run_id), lambda st: st.status != "running").status == "completed"

        # the scheduler may have forgotten the first round (the emulator keeps it in memory only): a revision needs
        # just the conversation in PostgreSQL
        sdk.purge_orchestration(run_id)
        assert runner.state(run_id).status == "missing"

        second = f"{run_id}-r2"
        runner.start(second, "Comment on section 1: make it better.", thread_id=run_id)
        state = wait_for(lambda: runner.state(second, run_id), lambda st: st.status != "running")
        assert state.status == "completed", state.error

        reader = build_agent(scripted([]), progress, checkpointer=checkpointer)
        messages = reader.get_state({"configurable": {"thread_id": run_id}}).values["messages"]
        said = [m.content for m in messages if m.type in ("human", "ai") and m.content]
        assert said == [
            "Write version 1.",
            "Version 1 is ready.",
            "Comment on section 1: make it better.",
            "Version 2 is ready.",
        ]
        with session_factory() as s:
            assert (
                s.scalar(select(RunSection.markdown).where(RunSection.run_id == run_id)) == "Revised after the comment."
            )

        runner.delete(run_id, [second])
        assert runner.state(second).status == "missing"
    finally:
        worker.stop()
        sdk.close()
        pool.close()


@pytest.mark.parametrize("failures", [1, 2], ids=["recovers", "fails"])
def test_a_failing_step_is_retried_then_fails_the_run(settings, session_factory, failures):
    """A step that raises (the model unreachable once its own retries ran out) is tried MAX_STEP_ATTEMPTS times by
    the scheduler. Within that it recovers; beyond it the run fails with the step's own error."""
    settings = settings.model_copy(
        update={"dts_endpoint": TEST_DTS_ENDPOINT, "dts_taskhub": "report-writer-test", "max_step_attempts": 2}
    )
    progress = Progress(session_factory, "e2e-worker")
    model = flaky([call("save_report", "c1", title="EV", summary="- One"), AIMessage("Done.")], failures)
    graph_name = f"e2e_{uuid.uuid4().hex[:8]}"
    pool = checkpoint_pool(settings)
    checkpointer = make_checkpointer(pool)
    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    register(build_agent(model, progress), checkpointer, graph_name, settings).register(worker)
    worker.start()
    sdk = DurableTaskSchedulerClient(**dts_options(settings))
    try:
        # the client side fixes the limits into the run at its start: the API's MAX_STEP_ATTEMPTS is the one that counts
        client_side = register(build_agent(scripted([]), progress), checkpointer, graph_name, settings)
        runner = DurableRunner(client_side, sdk, checkpointer)
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        with session_factory() as s:
            s.add(Run(id=run_id, definition={}, title="t", status="running", submitted_at=datetime.now(UTC)))
            s.commit()
        runner.start(run_id, "Write it.")
        state = wait_for(lambda: runner.state(run_id), lambda st: st.status != "running")

        if failures == 1:
            assert state.status == "completed", state.error
        else:
            assert (state.status, state.error) == ("failed", "The model is unreachable")
            assert model.failures == 0  # tried exactly twice
        runner.delete(run_id)
    finally:
        worker.stop()
        sdk.close()
        pool.close()


def test_a_looping_agent_is_stopped_at_the_step_limit(settings, session_factory):
    """An agent that keeps working without finishing fails at MAX_RUN_STEPS, with a reason the user understands."""
    settings = settings.model_copy(
        update={"dts_endpoint": TEST_DTS_ENDPOINT, "dts_taskhub": "report-writer-test", "max_run_steps": 8}
    )
    progress = Progress(session_factory, "e2e-worker")
    todos = [{"content": "Section 1", "status": "in_progress"}]
    model = scripted([call("write_todos", f"c{i}", todos=todos) for i in range(20)])
    graph_name = f"e2e_{uuid.uuid4().hex[:8]}"
    pool = checkpoint_pool(settings)
    checkpointer = make_checkpointer(pool)
    worker = DurableTaskSchedulerWorker(**dts_options(settings))
    register(build_agent(model, progress), checkpointer, graph_name, settings).register(worker)
    worker.start()
    sdk = DurableTaskSchedulerClient(**dts_options(settings))
    try:
        client_side = register(build_agent(scripted([]), progress), checkpointer, graph_name, settings)
        runner = DurableRunner(client_side, sdk, checkpointer)
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        with session_factory() as s:
            s.add(Run(id=run_id, definition={}, title="t", status="running", submitted_at=datetime.now(UTC)))
            s.commit()
        runner.start(run_id, "Write it.")
        state = wait_for(lambda: runner.state(run_id), lambda st: st.status != "running")

        assert state.status == "failed"
        assert (
            state.error
            == "Stopped: this round took 8 steps without finishing (MAX_RUN_STEPS). The agent may be looping."
        )
        runner.delete(run_id)
    finally:
        worker.stop()
        sdk.close()
        pool.close()
