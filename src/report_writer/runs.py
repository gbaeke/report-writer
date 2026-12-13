"""Run lifecycle: start, admit, follow (the scheduler is the truth for status), answer, cancel. The routers stay thin.

Admission: a new run is "queued" in PostgreSQL first and handed to the scheduler (submitted_at) only while there is
room: at most `max_active_runs` in total and `max_active_runs_per_user` per user, oldest first. The rest wait here,
not in the scheduler, so a burst of starts doesn't become a burst of model calls (and 429s)."""

import asyncio
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .api.errors import ApiError
from .documents import source_name
from .durable import Runner, RunState
from .models import ReportDefinition, Run, RunEvent, SourceFile

log = logging.getLogger(__name__)
START_GRACE = timedelta(seconds=30)
ADMIT_LOCK = 7_301_442  # pg advisory lock: one admission at a time across API replicas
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
    "allow_tables",
    "allow_charts",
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
    if d.get("note"):
        lines.append(f"Instructions for this report: {d['note']}")
    if d.get("sources"):
        lines.append(
            "Source documents (Markdown, in /sources/): "
            + ", ".join(d["sources"])
            + ". Base the report on them and cite them by their original name, without the .md, as"
            " (Customer survey.docx, section or page)."
        )
    lines.append(
        "Tables: allowed. Use a Markdown table where it makes figures easier to compare than prose."
        if d.get("allow_tables", True)
        else "Tables: not allowed. Write figures as prose."
    )
    lines.append(
        "Charts: allowed. Where a comparison or a trend is clearer as a picture, save one with save_chart and place it"
        " in a section with ![caption](chart:name). Only where it adds insight, and only with figures you have."
        if d.get("allow_charts", True)
        else "Charts: not allowed."
    )
    lines.append(
        "Questions to the user: allowed, at most one."
        if d["allow_questions"]
        else "Questions to the user: not allowed."
    )
    return "\n".join(lines)


def add_event(session: Session, run: Run, kind: str, message: str) -> None:
    session.add(RunEvent(run_id=run.id, kind=kind, message=message, worker="api"))


@dataclass(frozen=True)
class Limits:
    total: int
    per_user: int


def start_run(
    session: Session,
    runner: Runner,
    definition: ReportDefinition,
    limits: Limits,
    owner: str = "demo",
    owner_name: str = "",
    extra: dict[str, str] | None = None,
    note: str = "",
) -> Run:
    """`extra` (original name -> Markdown) and `note` belong to this run only, next to the definition's own files."""
    data = snapshot(definition)
    documents = {
        source_name(f.name): f.markdown
        for f in session.scalars(
            select(SourceFile).where(SourceFile.definition_id == definition.id).order_by(SourceFile.name)
        )
    }
    for name, text in (extra or {}).items():
        documents[_unique(source_name(name), documents)] = text
    data["sources"] = list(documents)
    data["note"] = note.strip()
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
    session.commit()
    runner.put_sources(run.id, documents)  # the run's own copy: later changes to the files don't affect it
    admit(session, runner, limits)
    session.refresh(run)
    if run.status == "failed":
        raise ApiError("start_failed", run.error or "Could not start the run", 502)
    return run


def _unique(name: str, taken: dict[str, str]) -> str:
    """A run file with the same name as a definition file gets a suffix instead of replacing it."""
    stem, n = name.removesuffix(".md"), 2
    while name in taken:
        name, n = f"{stem} ({n}).md", n + 1
    return name


def admit(session: Session, runner: Runner, limits: Limits) -> None:
    """Hand queued runs to the scheduler while there is room. Called on every start and by the background sweep."""
    session.execute(select(func.pg_advisory_xact_lock(ADMIT_LOCK)))
    # a run takes a slot from submission until it ends; waiting for an answer uses no worker and no model
    busy = Run.status.in_(("running", "cancelling")) | ((Run.status == "queued") & Run.submitted_at.is_not(None))
    counts = session.execute(select(Run.owner, func.count()).where(busy).group_by(Run.owner))
    per_user: dict[str, int] = dict(counts.all())
    free = limits.total - sum(per_user.values())
    picked: list[Run] = []
    if free > 0:
        waiting = select(Run).where(Run.status == "queued", Run.submitted_at.is_(None)).order_by(Run.created_at)
        for run in session.scalars(waiting.with_for_update(skip_locked=True)):
            if len(picked) == free:
                break
            if per_user.get(run.owner, 0) < limits.per_user:
                per_user[run.owner] = per_user.get(run.owner, 0) + 1
                run.submitted_at = datetime.now(UTC)
                picked.append(run)
    session.commit()  # marked before the call: if we stop in between, recover_missing submits it after START_GRACE
    for run in picked:
        try:
            runner.start(run.id, brief(run.definition))
        except Exception as e:
            log.exception("Could not start run %s", run.id)
            lock_run(session, run)
            finish(session, run, "failed", f"Could not start the run: {e}")
            session.commit()


def queue_positions(session: Session) -> dict[str, int]:
    """How many runs wait ahead of each run in the app's queue (0 = next)."""
    waiting = select(Run.id).where(Run.status == "queued", Run.submitted_at.is_(None)).order_by(Run.created_at)
    return {run_id: i for i, run_id in enumerate(session.scalars(waiting))}


def in_app_queue(run: Run) -> bool:
    return run.status == "queued" and run.submitted_at is None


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
    if run.status in TERMINAL or in_app_queue(run):
        return  # the scheduler doesn't know a run that still waits in the app's queue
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
    if run.submitted_at and datetime.now(UTC) - run.submitted_at < START_GRACE:
        return
    # Reuse the same DTS instance id. Never replay a run that already made progress.
    worked = session.scalar(select(RunEvent.id).where(RunEvent.run_id == run.id, RunEvent.worker != "api"))
    if worked is not None:
        finish(session, run, "failed", error)
        return
    runner.start(run.id, brief(run.definition))
    run.status = "running"
    add_event(session, run, "status", "Recovered interrupted start")


def reconcile(factory: sessionmaker[Session], runner: Runner, limits: Limits) -> None:
    """One sweep for all users, independent of how many browsers have the list open."""
    with factory() as session:
        admit(session, runner, limits)
        ids = list(session.scalars(select(Run.id).where(Run.status.not_in(TERMINAL))))
    for run_id in ids:
        try:
            with factory() as session:
                run = session.get(Run, run_id)
                if run:
                    refresh(session, runner, run)
        except Exception:
            log.exception("Could not reconcile run %s", run_id)


async def follow_runs(factory: sessionmaker[Session], runner: Runner, limits: Limits, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(reconcile, factory, runner, limits)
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
    if in_app_queue(run):
        finish(session, run, "cancelled")  # never reached the scheduler: nothing to stop
        session.commit()
        return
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
        if run.submitted_at:
            runner.delete(run.id)
    except Exception:
        if not stuck:
            raise
        log.warning("Could not purge stuck run %s from the scheduler", run.id, exc_info=True)
    runner.delete_files(run.id)
    session.delete(run)
    session.commit()


def request_crash(session: Session, run: Run) -> None:
    lock_run(session, run)
    if run.status not in ("running", "queued") or in_app_queue(run):
        raise ApiError("not_running", "Only a running run has a worker to kill.", 409)
    run.crash_requested = True
    add_event(session, run, "warning", "Demo: kill requested, the worker on the next step exits")
    session.commit()


def is_throttled(session: Session, run: Run, within_seconds: int = 60) -> bool:
    """Active and the model refused a call with 429 recently: the run is slowed down, not stuck."""
    if run.status in TERMINAL or in_app_queue(run):
        return False
    since = datetime.now(UTC) - timedelta(seconds=within_seconds)
    hit = select(RunEvent.id).where(RunEvent.run_id == run.id, RunEvent.kind == "throttle", RunEvent.at > since)
    return session.scalar(hit.limit(1)) is not None


def is_stalled(session: Session, run: Run, after_seconds: int) -> bool:
    """Active, but no event for a long time: something is stuck (or a step is unusually slow)."""
    if run.status not in ("running", "queued", "cancelling") or in_app_queue(run):
        return False
    last = session.scalar(select(func.max(RunEvent.at)).where(RunEvent.run_id == run.id))
    return last is not None and datetime.now(UTC) - last > timedelta(seconds=after_seconds)
