"""Run lifecycle: start, admit, follow (the scheduler is the truth for status), answer, cancel. The routers stay thin.

Admission: a new run is "queued" in PostgreSQL first and handed to the scheduler (submitted_at) only while there is
room: at most `max_active_runs` in total and `max_active_runs_per_user` per user, resumptions first. The rest wait here,
not in the scheduler, so a burst of starts doesn't become a burst of model calls (and 429s)."""

import asyncio
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .api.errors import ApiError
from .documents import source_name
from .durable import Runner, RunState
from .models import Comment, ReportDefinition, ReportVersion, Run, RunChart, RunEvent, RunSection, SourceFile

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
    max_minutes: int = 0  # watchdog: the longest a round may work; 0 = no limit


def start_run(
    session: Session,
    runner: Runner,
    definition: ReportDefinition,
    limits: Limits,
    owner: str = "demo",
    owner_name: str = "",
    extra: list[tuple[str, str]] | None = None,
    note: str = "",
) -> Run:
    """Keep every source, including duplicates and names that normalize to the same path."""
    data = snapshot(definition)
    originals = session.execute(
        select(SourceFile.name, SourceFile.markdown)
        .where(SourceFile.definition_id == definition.id)
        .order_by(SourceFile.name, SourceFile.id)
    )
    documents: dict[str, str] = {}
    for name, text in chain(originals, extra or []):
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
    session.flush()
    if documents:
        try:
            runner.put_sources(session, run.id, documents)
        except Exception as exc:
            session.rollback()
            log.exception("Could not save source documents")
            raise ApiError("source_failed", "Could not save the source documents.", 502) from exc
    session.commit()  # admission can now see the run and all its files together
    admit(session, runner, limits)
    session.refresh(run)
    if run.status == "failed":
        raise ApiError("start_failed", run.error or "Could not start the run", 502)
    return run


def _unique(name: str, taken: dict[str, str]) -> str:
    """Give each file its own path even when names collide after normalization."""
    stem, n = name.removesuffix(".md"), 2
    while name in taken:
        name, n = f"{stem} ({n}).md", n + 1
    return name


def instance(run: Run) -> str:
    """The Durable Task instance of the run's current round (the run id for the first)."""
    return run.instance_id or run.id


def instances(run: Run) -> list[str]:
    """Every instance this run handed to the scheduler: each round, and each retried attempt of one. A submitted run
    that recorded none (started outside admission) has at least its current one."""
    return list(run.instance_ids or ([instance(run)] if run.submitted_at else []))


def submit(runner: Runner, run: Run) -> None:
    runner.start(instance(run), run.pending_input or brief(run.definition), thread_id=run.id)


# A queued answer already has a DTS instance. It retains submitted_at so cancel still reaches that instance.
WAITING_FOR_SLOT = (Run.status == "queued") & (Run.submitted_at.is_(None) | Run.pending_answer.is_not(None))
QUEUE_ORDER = (Run.pending_answer.is_not(None).desc(), Run.created_at, Run.id)


def admit(session: Session, runner: Runner, limits: Limits) -> None:
    """Hand queued runs to the scheduler while there is room. Called on every start and by the background sweep."""
    session.execute(select(func.pg_advisory_xact_lock(ADMIT_LOCK)))
    # a run takes a slot from submission until it ends; waiting for an answer uses no worker and no model
    busy = Run.status.in_(("running", "cancelling", "queued")) & ~WAITING_FOR_SLOT
    counts = session.execute(select(Run.owner, func.count()).where(busy).group_by(Run.owner))
    per_user: dict[str, int] = dict(counts.all())
    free = limits.total - sum(per_user.values())
    picked: list[tuple[Run, bool]] = []
    if free > 0:
        waiting = select(Run).where(WAITING_FOR_SLOT).order_by(*QUEUE_ORDER).execution_options(populate_existing=True)
        for run in session.scalars(waiting.with_for_update(skip_locked=True)):
            if len(picked) == free:
                break
            if per_user.get(run.owner, 0) < limits.per_user:
                per_user[run.owner] = per_user.get(run.owner, 0) + 1
                resume = run.pending_answer is not None
                if resume:
                    run.status = "running"  # reserve capacity before sending the answer
                else:
                    run.submitted_at = datetime.now(UTC)
                    if instance(run) not in (run.instance_ids or []):
                        run.instance_ids = [*(run.instance_ids or []), instance(run)]  # a new list: JSON change
                picked.append((run, resume))
    session.commit()  # release the admission lock before any scheduler calls
    for run, resume in picked:
        if resume:
            try:
                refresh(session, runner, run)  # a later sweep can also deliver after a crash or transient error
            except Exception:
                session.rollback()
                log.exception("Could not deliver queued answer, will retry")
        else:
            start_admitted(session, runner, run)


def start_admitted(session: Session, runner: Runner, run: Run) -> None:
    expected = instance(run)
    try:
        submit(runner, run)
    except Exception as e:
        log.exception("Could not start run %s", run.id)
        lock_run(session, run)
        if instance(run) == expected and run.status == "queued":
            finish(session, run, "failed", f"Could not start the run: {e}")
        session.commit()


def queue_positions(session: Session) -> dict[str, int]:
    """How many runs wait ahead of each run in the app's queue (0 = next)."""
    waiting = select(Run.id).where(WAITING_FOR_SLOT).order_by(*QUEUE_ORDER)
    return {run_id: i for i, run_id in enumerate(session.scalars(waiting))}


def in_app_queue(run: Run) -> bool:
    return run.status == "queued" and (run.submitted_at is None or run.pending_answer is not None)


def lock_run(session: Session, run: Run) -> None:
    # Replace even an already-loaded identity map entry after waiting for another transaction.
    if session.get(Run, run.id, populate_existing=True, with_for_update=True) is None:
        raise ApiError("not_found", f"Run {run.id} not found", 404)


def finish(session: Session, run: Run, status: str, error: str | None = None) -> None:
    run.status, run.error, run.question, run.question_id = status, error, None, None
    run.pending_answer = None
    run.finished_at = datetime.now(UTC)
    add_event(session, run, "error" if status == "failed" else "status", error or status.capitalize())


def refresh(session: Session, runner: Runner, run: Run, max_minutes: int = 0) -> None:
    """Poll without holding a row lock. Discard a reply overtaken by an answer, cancellation or another poll."""
    if run.status in TERMINAL or in_app_queue(run):
        return
    before = instance(run), run.status, run.question_id
    state = runner.state(instance(run), run.id)
    lock_run(session, run)
    if before == (instance(run), run.status, run.question_id):
        apply_state(session, runner, run, state)
        if state.status == "running" and not state.question_id and run.status == "running":
            watchdog(session, runner, run, max_minutes)
    session.commit()


def apply_state(session: Session, runner: Runner, run: Run, state: RunState) -> None:
    if state.status == "missing":
        recover_missing(session, runner, run, state.error)
    elif state.status != "running":
        if state.status == "completed":
            record_completion(session, run)
        finish(session, run, state.status, state.error)
    elif run.status == "cancelling":
        return
    elif state.question_id and state.question_id != run.question_id:
        run.pending_answer = None
        run.status, run.question, run.question_id = "waiting", state.question, state.question_id
        add_event(session, run, "question", state.question or "")
    elif run.pending_answer is not None:
        # Only send to the original interrupt. A lost acknowledgement can leave it already consumed.
        if state.question_id:
            runner.answer(instance(run), state.question_id, run.pending_answer, thread_id=run.id)
        run.pending_answer = None
        add_event(session, run, "resume", "Resumed")
    elif not state.question_id and run.status != "running":
        run.status, run.question, run.question_id = "running", None, None
        add_event(session, run, "status", "Running")


def record_completion(session: Session, run: Run) -> None:
    """Before a completed round is finished: what it left undone, and its report as a version."""
    run.problems = completion_problems(session, run)
    for problem in run.problems:
        add_event(session, run, "warning", problem)
    if run.report:
        save_version(session, run)


def completion_problems(session: Session, run: Run) -> list[str]:
    """What a round that completed left undone. The scheduler only knows the agent stopped, not whether it did
    everything: no report, required sections missing, its own plan unfinished, comments without a reply."""
    problems = []
    if not run.report:
        problems.append("The agent finished without assembling the report")
    required = len(run.definition.get("sections") or [])
    written = session.scalar(select(func.count()).where(RunSection.run_id == run.id)) or 0
    if written < required:
        problems.append(f"{required - written} of the {required} required sections were not written")
    plan = session.scalar(
        select(RunEvent.data)
        .where(RunEvent.run_id == run.id, RunEvent.kind == "plan", RunEvent.at >= (run.submitted_at or run.created_at))
        .order_by(RunEvent.id.desc())
        .limit(1)
    )
    todos = plan.get("todos", []) if isinstance(plan, dict) else []
    open_todos = [t for t in todos if isinstance(t, dict) and t.get("status") != "completed"]
    if open_todos:
        problems.append(f"{len(open_todos)} of the {len(todos)} steps in the agent's plan were not finished")
    unanswered = session.scalar(
        select(func.count()).where(
            Comment.run_id == run.id, Comment.version == run.version - 1, Comment.status == "sent"
        )
    )
    if unanswered:
        problems.append(f"{unanswered} comment{'s' if unanswered != 1 else ''} got no reply")
    return problems


def recover_missing(session: Session, runner: Runner, run: Run, error: str | None) -> None:
    if run.status != "queued":
        finish(session, run, "failed", error)
        return
    if run.submitted_at and datetime.now(UTC) - run.submitted_at < START_GRACE:
        return
    # Reuse the same DTS instance id. Never replay a round that already made progress.
    since = run.submitted_at or run.created_at
    worked = session.scalar(
        select(RunEvent.id).where(RunEvent.run_id == run.id, RunEvent.worker != "api", RunEvent.at >= since)
    )
    if worked is not None:
        finish(session, run, "failed", error)
        return
    submit(runner, run)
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
                    refresh(session, runner, run, limits.max_minutes)
        except Exception:
            log.exception("Could not reconcile run %s", run_id)


def working_since(session: Session, run: Run) -> datetime | None:
    """Count from actual resumption. Older runs recorded only the answer event."""
    if run.status != "running" or run.submitted_at is None:
        return None
    answered = session.scalar(
        select(func.max(RunEvent.at)).where(
            RunEvent.run_id == run.id,
            RunEvent.kind.in_(("answer", "resume")),
            RunEvent.worker == "api",  # the user's answers; the agent's replies to comments come from a worker
            RunEvent.at >= run.submitted_at,
        )
    )
    return max(run.submitted_at, answered) if answered else run.submitted_at


def watchdog(session: Session, runner: Runner, run: Run, max_minutes: int) -> None:
    """Called under the run lock only after a poll confirms the current round is working."""
    if max_minutes <= 0:
        return
    since = working_since(session, run)
    if since is None or datetime.now(UTC) - since < timedelta(minutes=max_minutes):
        return
    try:
        runner.cancel(instance(run))
    except Exception:
        log.warning("Watchdog could not terminate %s", instance(run), exc_info=True)
    # Completion can win even between the poll and the termination request.
    outcome = runner.state(instance(run), run.id)
    if outcome.status in ("completed", "failed") or outcome.question_id:
        apply_state(session, runner, run, outcome)
        return
    reason = (
        f"Stopped by the watchdog: this round was still working after {max_minutes} "
        f"minute{'s' if max_minutes != 1 else ''} "
        "(MAX_RUN_MINUTES). "
        "A step may be stuck, or the agent may be looping."
    )
    finish(session, run, "failed", reason)
    log.warning("Watchdog stopped run %s after %s min", run.id, max_minutes)


async def follow_runs(factory: sessionmaker[Session], runner: Runner, limits: Limits, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(reconcile, factory, runner, limits)
        except Exception:
            log.exception("Could not load active runs")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=3)


def answer(session: Session, runner: Runner, run: Run, text: str, limits: Limits) -> None:
    expected = instance(run), run.question_id
    lock_run(session, run)
    if run.status != "waiting" or not run.question_id or expected != (instance(run), run.question_id):
        raise ApiError("no_question", "This run is not waiting for an answer.", 409)
    # Keep question_id until the worker consumes the answer, even after dispatch.
    run.status, run.question, run.pending_answer = "queued", None, text
    add_event(session, run, "answer", text)
    session.commit()
    admit(session, runner, limits)
    session.refresh(run)


def cancel(session: Session, runner: Runner, run: Run) -> None:
    lock_run(session, run)
    if run.status in TERMINAL:
        raise ApiError("finished", "This run has already finished.", 409)
    if run.status == "queued" and run.submitted_at is None:
        finish(session, run, "cancelled")  # never reached the scheduler: nothing to stop
        session.commit()
        return
    if run.status != "cancelling":
        runner.cancel(instance(run))
        run.status, run.question, run.question_id = "cancelling", None, None
        run.pending_answer = None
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
        if history := instances(run):
            runner.delete(run.id, history)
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


# ---- versions and revisions -----------------------------------------------------------------------------------------


def save_version(session: Session, run: Run) -> None:
    """Keep the report as this round finished it, with its charts (a later round may change both)."""
    charts = {c.name: c.spec for c in session.scalars(select(RunChart).where(RunChart.run_id == run.id))}
    existing = session.get(ReportVersion, (run.id, run.version))
    if existing:
        existing.report, existing.charts = run.report or "", charts
    else:
        session.add(ReportVersion(run_id=run.id, version=run.version, report=run.report or "", charts=charts))


def lock_version(session: Session, run: Run, version: int | None) -> None:
    expected = run.version if version is None else version
    lock_run(session, run)
    if run.version != expected:
        raise ApiError("stale_version", "The report has changed. Reload it before continuing.", 409)


def revise(session: Session, runner: Runner, run: Run, limits: Limits, version: int | None = None) -> None:
    """Send the open comments on the current version to the agent, as the next round of the same conversation."""
    lock_version(session, run, version)
    if run.status != "completed":
        raise ApiError("not_finished", "Only a finished report can be revised.", 409)
    comments = list(
        session.scalars(
            select(Comment)
            .where(Comment.run_id == run.id, Comment.version == run.version, Comment.status == "open")
            .order_by(Comment.id)
        )
    )
    if not comments:
        raise ApiError("no_comments", "Add at least one comment first.", 409)
    titles = dict(session.execute(select(RunSection.index, RunSection.title).where(RunSection.run_id == run.id)).all())
    message = revision_brief(run.version, comments, titles)
    for comment in comments:
        comment.status = "sent"
    run.version += 1
    run.instance_id, run.pending_input = f"{run.id}-r{run.version}", message
    run.status, run.submitted_at, run.finished_at, run.error = "queued", None, None, None
    run.question = run.question_id = None
    add_event(session, run, "status", f"Revision requested: version {run.version}, {len(comments)} comment(s)")
    session.commit()
    admit(session, runner, limits)


def retry_revision(session: Session, runner: Runner, run: Run, limits: Limits, version: int | None = None) -> None:
    """Try a failed or cancelled revision again: the same comments, as a new attempt of the same round, on the same
    conversation. The agent sees what its earlier attempt did, and is told to check it."""
    lock_version(session, run, version)
    if run.status not in ("failed", "cancelled") or run.version < 2:
        raise ApiError("not_retryable", "Only a revision that failed or was cancelled can be tried again.", 409)
    comments = list(
        session.scalars(
            select(Comment).where(Comment.run_id == run.id, Comment.version == run.version - 1).order_by(Comment.id)
        )
    )
    if not comments:
        raise ApiError("no_comments", "This revision has no comments to send again.", 409)
    titles = dict(session.execute(select(RunSection.index, RunSection.title).where(RunSection.run_id == run.id)).all())
    reason = run.error or "it was cancelled"
    message = (
        f"Your previous attempt at version {run.version} stopped before it finished ({reason}). Do the revision again. "
        "Sections and charts you already saved in that attempt are kept: check them against the comments instead of "
        "starting over, and finish with save_report.\n\n" + revision_brief(run.version - 1, comments, titles)
    )
    for comment in comments:
        comment.status = "sent"
    attempt = sum(1 for i in instances(run) if i.startswith(f"{run.id}-r{run.version}")) + 1
    run.instance_id, run.pending_input = f"{run.id}-r{run.version}-a{attempt}", message
    run.status, run.submitted_at, run.finished_at, run.error = "queued", None, None, None
    run.question = run.question_id = run.pending_answer = None
    add_event(session, run, "status", f"Revision retried: version {run.version}, attempt {attempt}")
    session.commit()
    admit(session, runner, limits)


def revision_brief(version: int, comments: list[Comment], titles: dict[int, str]) -> str:
    lines = [
        f"The reader reviewed version {version} of your report and left {len(comments)} comment(s). Write version "
        f"{version + 1}:",
        "- First update the plan with write_todos: one todo per comment.",
        "- Change only what the comments ask for; keep everything else as it is, word for word.",
        "- Check facts in your notes or the sources where a comment needs them; don't invent figures.",
        "- Replace a section with save_section (the whole new text, same index and title unless a comment asks "
        "otherwise), a chart with save_chart (same name), then call save_report again (title and summary).",
        "- For every comment call reply_to_comment with its number and one or two sentences: what you changed, or "
        "why you didn't.",
        "",
        "Comments:",
    ]
    for c in comments:
        lines.append(f"[#{c.id}] {_where(c, titles)}: {c.body}")
    return "\n".join(lines)


def _where(c: Comment, titles: dict[int, str]) -> str:
    section = (
        "the title and executive summary"
        if c.section == 0
        else f'section {c.section} "{titles.get(c.section, "")}"'
        if c.section
        else "the report"
    )
    match c.target:
        case "section":
            return f"{section}, as a whole"
        case "chart":
            return f'chart "{c.target_ref}" (in {section})'
        case "table":
            return f"table {c.target_ref} (in {section})"
        case _:
            return f"{section}, on the text «{c.quote}»"
