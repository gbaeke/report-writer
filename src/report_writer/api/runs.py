"""Runs: start one from a definition, list them, follow one, answer its question, cancel, delete, and (demo) kill
the worker it runs on. Status comes from the scheduler in the background and on detail reads (runs.refresh).

Access: a run belongs to the user who started it. Users see and act on their own runs only (someone else's run is a
404, so its existence isn't revealed); admins (the Reports.Admin app role) see every run. Sign-in off: everything."""

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .. import charts, documents, runs
from ..auth import User, UserDep
from ..config import Settings
from ..db import SessionDep
from ..durable import Runner
from ..models import Comment, ReportDefinition, ReportVersion, Run, RunChart, RunEvent, RunSection
from .definitions import DefinitionIn
from .errors import ApiError, get_or_404

router = APIRouter(tags=["runs"])


def get_runner(request: Request) -> Runner:
    return request.app.state.runner


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


RunnerDep = Annotated[Runner, Depends(get_runner)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


class RunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    status: str
    owner_name: str
    definition_id: int | None
    error: str | None
    question: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    queue_position: int | None = None  # waiting for a free slot: how many runs are ahead (0 = next)
    problems: list[str]  # completed, but something was left undone: "Completed with problems"


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    kind: str
    message: str
    worker: str


class SectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    index: int
    title: str
    markdown: str
    worker: str
    updated_at: datetime


class TodoOut(BaseModel):
    content: str
    status: str


class RunDetail(RunSummary):
    definition: DefinitionIn
    note: str  # extra instructions given when this run was started
    version: int  # the round being written (or the latest finished one)
    report: str | None
    stalled: bool
    throttled: bool  # the model is rate limiting this run right now: slower, retrying by itself
    plan: list[TodoOut]
    sections: list[SectionOut]
    events: list[EventOut]


class RunFileOut(BaseModel):
    path: str  # /sources/... (the run's documents, read-only) or /notes/... (the agent's scratch space)
    size: int  # characters


class RunFileContent(RunFileOut):
    content: str


class CommentIn(BaseModel):
    section: int | None = Field(default=None, ge=0)  # 0: title and executive summary
    target: Literal["text", "section", "table", "chart"]  # section: the whole section, from its heading
    target_ref: str = Field(default="", max_length=80)  # table: its number; chart: its name; section: its heading
    quote: str = Field(default="", max_length=2000)  # text: the selected words
    prefix: str = Field(default="", max_length=200)  # a few words before and after, to find a repeated phrase
    suffix: str = Field(default="", max_length=200)
    body: str = Field(min_length=1, max_length=4000)


class CommentEdit(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


class CommentOut(CommentIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    version: int
    author_name: str
    status: str  # open, sent (the agent is working on it), answered
    reply: str | None
    created_at: datetime


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: int
    created_at: datetime


class VersionDetail(VersionOut):
    report: str


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


class InfoOut(BaseModel):
    demo_mode: bool


def detail(session: SessionDep, run: Run, settings: Settings) -> RunDetail:
    events = list(session.scalars(select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.id)))
    sections = session.scalars(select(RunSection).where(RunSection.run_id == run.id).order_by(RunSection.index))
    plan_events = [e for e in events if e.kind == "plan" and isinstance(e.data, dict)]
    todos: list[Any] = plan_events[-1].data.get("todos", []) if plan_events else []  # pyright: ignore[reportOptionalMemberAccess]
    return RunDetail.model_validate(
        {
            **summary(run, runs.queue_positions(session)).model_dump(),
            "definition": run.definition,
            "note": run.definition.get("note", ""),
            "version": run.version,
            "report": run.report,
            "stalled": runs.is_stalled(session, run, settings.stall_after_seconds),
            "throttled": runs.is_throttled(session, run),
            "plan": [TodoOut(content=str(t.get("content", "")), status=str(t.get("status", ""))) for t in todos],
            "sections": [SectionOut.model_validate(s) for s in sections],
            "events": [EventOut.model_validate(e) for e in events],
        }
    )


def limits(settings: Settings) -> runs.Limits:
    return runs.Limits(
        total=settings.max_active_runs,
        per_user=settings.max_active_runs_per_user,
        max_minutes=settings.max_run_minutes,
    )


def summary(run: Run, positions: dict[str, int]) -> RunSummary:
    return RunSummary.model_validate(run).model_copy(update={"queue_position": positions.get(run.id)})


def _run(session: SessionDep, run_id: str, user: User) -> Run:
    """The run, if this user may see it. Someone else's run is "not found", like one that doesn't exist."""
    run = session.get(Run, run_id)
    if run is None or not (user.is_admin or run.owner == user.id):
        raise ApiError("not_found", f"Run {run_id} not found", 404)
    return run


@router.get("/info")
def info(settings: SettingsDep) -> InfoOut:
    return InfoOut(demo_mode=settings.demo_mode)


@router.post("/definitions/{definition_id}/runs", status_code=201)
def start_run(
    definition_id: int,
    session: SessionDep,
    runner: RunnerDep,
    settings: SettingsDep,
    user: UserDep,
    files: Annotated[list[UploadFile], File(description="Documents for this run only")] = [],  # noqa: B006
    note: Annotated[str, Form(max_length=2000, description="Extra instructions for this run")] = "",
) -> RunDetail:
    """Start a run. Optional files and a note apply to this run only; the definition's own files come along too.
    Files are converted before the run exists, so an unreadable one is refused without leaving a run behind."""
    definition = get_or_404(session, ReportDefinition, definition_id)
    extra: list[tuple[str, str]] = []
    for file in files:
        name = (file.filename or "document").strip()
        try:
            extra.append((name, documents.to_markdown(name, file.file.read(documents.MAX_BYTES + 1))))
        except documents.DocumentError as e:
            raise ApiError("unreadable_file", str(e), 422) from e
    run = runs.start_run(
        session, runner, definition, limits(settings), owner=user.id, owner_name=user.name, extra=extra, note=note
    )
    return detail(session, run, settings)


@router.get("/runs")
def list_runs(session: SessionDep, user: UserDep) -> list[RunSummary]:
    query = select(Run).order_by(Run.created_at.desc())
    if not user.is_admin:
        query = query.where(Run.owner == user.id)
    positions = runs.queue_positions(session)
    return [summary(r, positions) for r in session.scalars(query)]


@router.get("/runs/{run_id}")
def get_run(run_id: str, session: SessionDep, runner: RunnerDep, settings: SettingsDep, user: UserDep) -> RunDetail:
    run = _run(session, run_id, user)
    runs.refresh(session, runner, run)
    return detail(session, run, settings)


@router.post("/runs/{run_id}/answer")
def answer_run(
    run_id: str, data: AnswerIn, session: SessionDep, runner: RunnerDep, settings: SettingsDep, user: UserDep
) -> RunDetail:
    run = _run(session, run_id, user)
    runs.answer(session, runner, run, data.answer.strip(), limits(settings))
    return detail(session, run, settings)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, session: SessionDep, runner: RunnerDep, settings: SettingsDep, user: UserDep) -> RunDetail:
    run = _run(session, run_id, user)
    runs.cancel(session, runner, run)
    return detail(session, run, settings)


@router.delete("/runs/{run_id}", status_code=204)
def delete_run(run_id: str, session: SessionDep, runner: RunnerDep, settings: SettingsDep, user: UserDep) -> None:
    stuck_after = settings.stall_after_seconds if user.is_admin else None
    runs.delete(session, runner, _run(session, run_id, user), stuck_after=stuck_after)


@router.post("/runs/{run_id}/kill-worker")
def kill_worker(run_id: str, session: SessionDep, settings: SettingsDep, user: UserDep) -> RunDetail:
    """Demo mode, admins only: the worker that runs this run's next step exits hard (os._exit), the other one takes
    over."""
    if not settings.demo_mode:
        raise ApiError("not_found", "No API endpoint /api/runs/kill-worker", 404)
    if not user.is_admin:
        raise ApiError("forbidden", "Only admins can kill a worker.", 403)
    run = _run(session, run_id, user)
    runs.request_crash(session, run)
    return detail(session, run, settings)


@router.get("/runs/{run_id}/files")
def list_run_files(run_id: str, session: SessionDep, runner: RunnerDep, user: UserDep) -> list[RunFileOut]:
    """The run's file space: its source documents and the notes the agent wrote."""
    run = _run(session, run_id, user)
    return [RunFileOut(path=path, size=size) for path, size in runner.list_files(run.id)]


@router.get("/runs/{run_id}/file")
def read_run_file(run_id: str, path: str, session: SessionDep, runner: RunnerDep, user: UserDep) -> RunFileContent:
    run = _run(session, run_id, user)
    content = runner.read_file(run.id, path)
    if content is None:
        raise ApiError("not_found", f"No file {path} in this run", 404)
    return RunFileContent(path=path, size=len(content), content=content)


@router.get(
    "/runs/{run_id}/report.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The report as PDF"}},
)
def report_pdf(run_id: str, session: SessionDep, user: UserDep) -> Response:
    """The report rendered as PDF, on request, from the latest text."""
    run = _run(session, run_id, user)
    if not run.report:
        raise ApiError("no_report", "This run has no report yet.", 409)
    name = re.sub(r"[^A-Za-z0-9 ._-]+", "", run.title).strip() or "report"
    rendered = {c.name: charts.render(charts.ChartSpec.model_validate(c.spec)) for c in _charts(session, run.id)}
    return Response(
        documents.report_pdf(run.report, rendered),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'},
    )


def _charts(session: SessionDep, run_id: str) -> list[RunChart]:
    return list(session.scalars(select(RunChart).where(RunChart.run_id == run_id)))


@router.get(
    "/runs/{run_id}/charts/{name}.svg",
    response_class=Response,
    responses={200: {"content": {"image/svg+xml": {}}, "description": "The chart as SVG"}},
)
def chart_svg(run_id: str, name: str, session: SessionDep, user: UserDep, version: int | None = None) -> Response:
    """A chart the agent saved, rendered like in the PDF. Sections place it with ![caption](chart:name). With
    `version`: the chart as it was in that version of the report."""
    run = _run(session, run_id, user)
    if version is not None:
        saved = session.get(ReportVersion, (run.id, version))
        spec = (saved.charts or {}).get(name) if saved else None
    else:
        chart = session.get(RunChart, (run.id, name))
        spec = chart.spec if chart else None
    if spec is None:
        raise ApiError("not_found", f"No chart {name} in this run", 404)
    svg = charts.render(charts.ChartSpec.model_validate(spec))
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "private, max-age=5" if version is not None else "no-store"},
    )


# ---- review: comments, revisions, versions ------------------------------------------------------------------------


@router.get("/runs/{run_id}/comments")
def list_comments(run_id: str, session: SessionDep, user: UserDep) -> list[CommentOut]:
    """Every comment on every version, oldest first, with the agent's replies."""
    run = _run(session, run_id, user)
    rows = session.scalars(select(Comment).where(Comment.run_id == run.id).order_by(Comment.id))
    return [CommentOut.model_validate(c) for c in rows]


@router.post("/runs/{run_id}/comments", status_code=201)
def add_comment(
    run_id: str, data: CommentIn, session: SessionDep, user: UserDep, version: int | None = None
) -> CommentOut:
    run = _run(session, run_id, user)
    runs.lock_version(session, run, version)
    if run.status != "completed":
        raise ApiError("not_finished", "Comments go on a finished report.", 409)
    comment = Comment(**data.model_dump(), run_id=run.id, version=run.version, author=user.id, author_name=user.name)
    session.add(comment)
    session.commit()
    return CommentOut.model_validate(comment)


def _open_comment(session: SessionDep, run: Run, comment_id: int) -> Comment:
    runs.lock_run(session, run)
    comment = session.get(Comment, comment_id, populate_existing=True)
    if comment is None or comment.run_id != run.id:
        raise ApiError("not_found", f"Comment {comment_id} not found", 404)
    if run.status != "completed" or comment.version != run.version or comment.status != "open":
        raise ApiError("sent", "This comment was already sent to the agent.", 409)
    return comment


@router.patch("/runs/{run_id}/comments/{comment_id}")
def edit_comment(run_id: str, comment_id: int, data: CommentEdit, session: SessionDep, user: UserDep) -> CommentOut:
    comment = _open_comment(session, _run(session, run_id, user), comment_id)
    comment.body = data.body
    session.commit()
    return CommentOut.model_validate(comment)


@router.delete("/runs/{run_id}/comments/{comment_id}", status_code=204)
def delete_comment(run_id: str, comment_id: int, session: SessionDep, user: UserDep) -> None:
    session.delete(_open_comment(session, _run(session, run_id, user), comment_id))
    session.commit()


@router.post("/runs/{run_id}/revise")
def revise_run(
    run_id: str,
    session: SessionDep,
    runner: RunnerDep,
    settings: SettingsDep,
    user: UserDep,
    version: int | None = None,
) -> RunDetail:
    """Update the report: the open comments go to the agent as the next round of the same conversation."""
    run = _run(session, run_id, user)
    runs.revise(session, runner, run, limits(settings), version)
    return detail(session, run, settings)


@router.post("/runs/{run_id}/retry-revision")
def retry_revision(
    run_id: str,
    session: SessionDep,
    runner: RunnerDep,
    settings: SettingsDep,
    user: UserDep,
    version: int | None = None,
) -> RunDetail:
    """A revision that failed or was cancelled: send the same comments again, as a new attempt."""
    run = _run(session, run_id, user)
    runs.retry_revision(session, runner, run, limits(settings), version)
    return detail(session, run, settings)


@router.get("/runs/{run_id}/versions")
def list_versions(run_id: str, session: SessionDep, user: UserDep) -> list[VersionOut]:
    run = _run(session, run_id, user)
    rows = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run.id).order_by(ReportVersion.version))
    return [VersionOut.model_validate(v) for v in rows]


@router.get("/runs/{run_id}/versions/{version}")
def get_version(run_id: str, version: int, session: SessionDep, user: UserDep) -> VersionDetail:
    run = _run(session, run_id, user)
    saved = session.get(ReportVersion, (run.id, version))
    if saved is None:
        raise ApiError("not_found", f"No version {version} of this report", 404)
    return VersionDetail.model_validate(saved)
