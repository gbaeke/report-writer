"""Run lifecycle: start, follow (the scheduler is the truth for status), answer, cancel. The routers stay thin."""

import asyncio
import logging
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .api.errors import ApiError
from .durable import Runner, RunState
from .models import ReportDefinition, Run, RunEvent

log = logging.getLogger(__name__)
START_GRACE = timedelta(seconds=30)
TERMINAL = {"completed", "failed", "cancelled"}
DEFINITION_FIELDS = (
    "name",
    "report_type",
    "topic",
    "audience",
    "tone",
    "length_words",
    "sections",
    "guidance",
    "allow_questions",
)


def snapshot(definition: ReportDefinition) -> dict[str, Any]:
    return {field: getattr(definition, field) for field in DEFINITION_FIELDS}


def brief(d: dict[str, Any]) -> str:
    """The definition as the agent's task."""
    lines = [
        f"Write a {d['report_type'].lower()} on: {d['topic']}",
        f"Audience: {d['audience'] or 'general business readers'}",
        f"Tone: {d['tone'] or 'clear and neutral'}",
        f"Length: about {d['length_words']} words in total",
    ]
    # a budget per section: with only a total, models write short drafts and then rewrite every section longer
    if d["sections"]:
        lines.append("Sections, in this order: " + "; ".join(f"{i}. {s}" for i, s in enumerate(d["sections"], 1)))
        lines.append(f"Write about {d['length_words'] // len(d['sections'])} words per section, right the first time.")
    else:
        lines.append("Sections: decide the outline yourself (4 to 6 sections).")
        lines.append("Split the length over the sections and write each at its full length the first time.")
    if d["guidance"]:
        lines.append(f"Guidance: {d['guidance']}")
    lines.append(
        "Questions to the user: allowed, at most one."
        if d["allow_questions"]
        else "Questions to the user: not allowed."
    )
    return "\n".join(lines)


def add_event(session: Session, run: Run, kind: str, message: str) -> None:
    session.add(RunEvent(run_id=run.id, kind=kind, message=message, worker="api"))


def start_run(
    session: Session, runner: Runner, definition: ReportDefinition, owner: str = "demo", owner_name: str = ""
) -> Run:
    data = snapshot(definition)
    run = Run(
        id=f"run-{uuid.uuid4().hex[:12]}",
        definition_id=definition.id,
        definition=data,
        title=data["name"],
        owner=owner,
        owner_name=owner_name,
        status="queued",
    )
    session.add(run)
    add_event(session, run, "status", "Queued")
    session.commit()  # persist the intent before dispatch; reconciliation recovers interrupted starts
    lock_run(session, run)
    if run.status != "queued":
        return run
    try:
        runner.start(run.id, brief(data))
    except Exception as e:
        finish(session, run, "failed", f"Could not start the run: {e}")
        session.commit()
        raise ApiError("start_failed", f"Could not start the run: {e}", 502) from e
    session.commit()
    return run


def lock_run(session: Session, run: Run) -> None:
    # Replace even an already-loaded identity map entry after waiting for another transaction.
    if session.get(Run, run.id, populate_existing=True, with_for_update=True) is None:
        raise ApiError("not_found", f"Run {run.id} not found", 404)


def finish(session: Session, run: Run, status: str, error: str | None = None) -> None:
    run.status, run.error, run.question, run.question_id = status, error, None, None
    run.finished_at = datetime.now(UTC)
    add_event(session, run, "error" if status == "failed" else "status", error or status.capitalize())


def refresh(session: Session, runner: Runner, run: Run) -> None:
    """Poll without holding a row lock. Discard a reply overtaken by an answer, cancellation or another poll."""
    if run.status in TERMINAL:
        return
    before = run.status, run.question_id
    state = runner.state(run.id)
    lock_run(session, run)
    if before == (run.status, run.question_id):
        apply_state(session, runner, run, state)
    session.commit()


def apply_state(session: Session, runner: Runner, run: Run, state: RunState) -> None:
    if state.status == "missing":
        recover_missing(session, runner, run, state.error)
    elif state.status != "running":
        if state.status == "completed" and not run.report:
            add_event(session, run, "warning", "The agent finished without assembling the report")
        finish(session, run, state.status, state.error)
    elif run.status == "cancelling":
        return
    elif state.question_id and state.question_id != run.question_id:
        run.status, run.question, run.question_id = "waiting", state.question, state.question_id
        add_event(session, run, "question", state.question or "")
    elif not state.question_id and run.status != "running":
        run.status, run.question, run.question_id = "running", None, None
        add_event(session, run, "status", "Running")


def recover_missing(session: Session, runner: Runner, run: Run, error: str | None) -> None:
    if run.status != "queued":
        finish(session, run, "failed", error)
        return
    if datetime.now(UTC) - run.created_at < START_GRACE:
        return
    # Reuse the same DTS instance id. Never replay a run that already made progress.
    worked = session.scalar(select(RunEvent.id).where(RunEvent.run_id == run.id, RunEvent.worker != "api"))
    if worked is not None:
        finish(session, run, "failed", error)
        return
    runner.start(run.id, brief(run.definition))
    run.status = "running"
    add_event(session, run, "status", "Recovered interrupted start")


def reconcile(factory: sessionmaker[Session], runner: Runner) -> None:
    """One sweep for all users, independent of how many browsers have the list open."""
    with factory() as session:
        ids = list(session.scalars(select(Run.id).where(Run.status.not_in(TERMINAL))))
    for run_id in ids:
        try:
            with factory() as session:
                run = session.get(Run, run_id)
                if run:
                    refresh(session, runner, run)
        except Exception:
            log.exception("Could not reconcile run %s", run_id)


async def follow_runs(factory: sessionmaker[Session], runner: Runner, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(reconcile, factory, runner)
        except Exception:
            log.exception("Could not load active runs")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=3)


def answer(session: Session, runner: Runner, run: Run, text: str) -> None:
    question_id = run.question_id
    lock_run(session, run)
    if run.status != "waiting" or not run.question_id or run.question_id != question_id:
        raise ApiError("no_question", "This run is not waiting for an answer.", 409)
    runner.answer(run.id, run.question_id, text)
    # keep question_id: until the worker picks the answer up, the scheduler still lists this question as pending,
    # and refresh() must not show it again
    run.status, run.question = "running", None
    session.add(RunEvent(run_id=run.id, kind="answer", message=text, worker="api"))
    session.commit()


def cancel(session: Session, runner: Runner, run: Run) -> None:
    lock_run(session, run)
    if run.status in TERMINAL:
        raise ApiError("finished", "This run has already finished.", 409)
    if run.status != "cancelling":
        runner.cancel(run.id)
        run.status, run.question, run.question_id = "cancelling", None, None
        add_event(session, run, "status", "Cancellation requested")
    session.commit()
    refresh(session, runner, run)


def delete(session: Session, runner: Runner, run: Run, *, stuck_after: int | None = None) -> None:
    """Delete a finished run. With stuck_after (admins), also a cancel the scheduler never confirmed: a hung
    instance can't be terminated, so the run would otherwise stay "cancelling" for good."""
    lock_run(session, run)
    stuck = stuck_after is not None and run.status == "cancelling" and is_stalled(session, run, stuck_after)
    if run.status not in TERMINAL and not stuck:
        raise ApiError("not_finished", "Cancel the run before deleting it.", 409)
    try:
        runner.delete(run.id)
    except Exception:
        if not stuck:
            raise
        log.warning("Could not purge stuck run %s from the scheduler", run.id, exc_info=True)
    session.delete(run)
    session.commit()


def request_crash(session: Session, run: Run) -> None:
    lock_run(session, run)
    if run.status not in ("running", "queued"):
        raise ApiError("not_running", "Only a running run has a worker to kill.", 409)
    run.crash_requested = True
    add_event(session, run, "warning", "Demo: kill requested, the worker on the next step exits")
    session.commit()


def is_stalled(session: Session, run: Run, after_seconds: int) -> bool:
    """Active, but no event for a long time: something is stuck (or a step is unusually slow)."""
    if run.status not in ("running", "queued", "cancelling"):
        return False
    last = session.scalar(select(func.max(RunEvent.at)).where(RunEvent.run_id == run.id))
    return last is not None and datetime.now(UTC) - last > timedelta(seconds=after_seconds)
