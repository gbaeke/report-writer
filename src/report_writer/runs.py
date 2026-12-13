"""Run lifecycle: start, follow (the scheduler is the truth for status), answer, cancel. The routers stay thin."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .api.errors import ApiError
from .durable import Runner
from .models import ReportDefinition, Run, RunEvent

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
    session.commit()  # the row exists before the scheduler knows the run: a crash here leaves a visible queued run
    try:
        runner.start(run.id, brief(data))
    except Exception as e:
        finish(session, run, "failed", f"Could not start the run: {e}")
        raise ApiError("start_failed", f"Could not start the run: {e}", 502) from e
    return run


def finish(session: Session, run: Run, status: str, error: str | None = None) -> None:
    run.status, run.error, run.question, run.question_id = status, error, None, None
    run.finished_at = datetime.now(UTC)
    add_event(session, run, "error" if status == "failed" else "status", error or status.capitalize())
    session.commit()


def refresh(session: Session, runner: Runner, run: Run) -> None:
    """Bring the stored status in line with the scheduler. Finished runs are final and never asked again."""
    if run.status in TERMINAL:
        return
    state = runner.state(run.id)
    if state.status == "missing":
        if run.status == "queued":
            return  # just started: the scheduler may not have it yet
        finish(session, run, "failed", state.error)
    elif state.status != "running":
        if state.status == "completed" and not run.report:
            add_event(session, run, "warning", "The agent finished without assembling the report")
        finish(session, run, state.status, state.error)
    elif state.question_id and state.question_id != run.question_id:
        run.status, run.question, run.question_id = "waiting", state.question, state.question_id
        add_event(session, run, "question", state.question or "")
        session.commit()
    elif not state.question_id and run.status != "running":
        run.status, run.question, run.question_id = "running", None, None
        add_event(session, run, "status", "Running")
        session.commit()


def answer(session: Session, runner: Runner, run: Run, text: str) -> None:
    if run.status != "waiting" or not run.question_id:
        raise ApiError("no_question", "This run is not waiting for an answer.", 409)
    runner.answer(run.id, run.question_id, text)
    # keep question_id: until the worker picks the answer up, the scheduler still lists this question as pending,
    # and refresh() must not show it again
    run.status, run.question = "running", None
    session.add(RunEvent(run_id=run.id, kind="answer", message=text, worker="api"))
    session.commit()


def cancel(session: Session, runner: Runner, run: Run) -> None:
    if run.status in TERMINAL:
        raise ApiError("finished", "This run has already finished.", 409)
    runner.cancel(run.id)
    finish(session, run, "cancelled")


def delete(session: Session, runner: Runner, run: Run) -> None:
    if run.status not in TERMINAL:
        raise ApiError("not_finished", "Cancel the run before deleting it.", 409)
    runner.delete(run.id)
    session.delete(run)
    session.commit()


def request_crash(session: Session, run: Run) -> None:
    if run.status not in ("running", "queued"):
        raise ApiError("not_running", "Only a running run has a worker to kill.", 409)
    run.crash_requested = True
    add_event(session, run, "warning", "Demo: kill requested, the worker on the next step exits")
    session.commit()


def is_stalled(session: Session, run: Run, after_seconds: int) -> bool:
    """Running, but no event for a long time: something is stuck (or a step is unusually slow)."""
    if run.status not in ("running", "queued"):
        return False
    last = session.scalar(select(func.max(RunEvent.at)).where(RunEvent.run_id == run.id))
    return last is not None and datetime.now(UTC) - last > timedelta(seconds=after_seconds)
