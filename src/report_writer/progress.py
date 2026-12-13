"""What the agent writes into the app's tables while it works: timeline events, sections and the final report.

These writes are side effects outside the agent's checkpoints. After a crash a cut-off step runs again, so they are
written to be repeated safely: sections and the report overwrite, and an event shows up twice (as it happened).
"""

import os
import socket
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from .models import Comment, Run, RunChart, RunEvent, RunSection


def default_worker_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class Progress:
    def __init__(self, session_factory: sessionmaker[Session], worker: str = "") -> None:
        self.session_factory = session_factory
        self.worker = worker or default_worker_name()

    def event(self, run_id: str, kind: str, message: str, data: Any = None) -> None:
        with self.session_factory() as s:
            s.add(RunEvent(run_id=run_id, kind=kind, message=message, worker=self.worker, data=data))
            s.commit()

    @staticmethod
    def _assemble(s: Session, run: Run) -> int:
        """Both tools lock the parent first, so even parallel tool calls produce one consistent snapshot."""
        sections = s.scalars(select(RunSection).where(RunSection.run_id == run.id).order_by(RunSection.index))
        parts = [run.report_header or ""]
        parts.extend(f"## {sec.index}. {sec.title}\n\n{sec.markdown.strip()}" for sec in sections)
        run.report = "\n\n".join(parts) + "\n"
        return len(parts) - 1

    def save_section(self, run_id: str, index: int, title: str, markdown: str) -> None:
        values = {"title": title, "markdown": markdown, "worker": self.worker}
        stmt = insert(RunSection).values(run_id=run_id, index=index, **values)
        with self.session_factory.begin() as s:
            run = s.get_one(Run, run_id, with_for_update=True)
            s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["run_id", "index"], set_={**values, "updated_at": func.clock_timestamp()}
                )
            )
            if run.report_header is not None:
                self._assemble(s, run)

    def save_report(self, run_id: str, title: str, summary: str) -> int:
        with self.session_factory.begin() as s:
            run = s.get_one(Run, run_id, with_for_update=True)
            run.report_header = f"# {title}\n\n## Executive summary\n\n{summary.strip()}"
            return self._assemble(s, run)

    def allows(self, run_id: str, option: str) -> bool:
        """An allow_* option of the run's definition snapshot (allow_questions, allow_tables, allow_charts).
        Runs from before an option existed get its default: tables and charts on, questions off."""
        with self.session_factory() as s:
            definition = s.scalar(select(Run.definition).where(Run.id == run_id)) or {}
            return bool(definition.get(option, option != "allow_questions"))

    def allows_questions(self, run_id: str) -> bool:
        return self.allows(run_id, "allow_questions")

    def save_chart(self, run_id: str, name: str, spec: dict[str, Any]) -> None:
        stmt = insert(RunChart).values(run_id=run_id, name=name, spec=spec)
        with self.session_factory.begin() as s:
            s.execute(stmt.on_conflict_do_update(index_elements=["run_id", "name"], set_={"spec": spec}))

    def reply_comment(self, run_id: str, comment_id: int, reply: str) -> bool:
        """The agent's answer to a comment it was sent. False if this run has no such comment."""
        stmt = (
            update(Comment)
            .where(Comment.id == comment_id, Comment.run_id == run_id, Comment.status.in_(("sent", "answered")))
            .values(reply=reply, status="answered")
        )
        with self.session_factory.begin() as s:
            return s.execute(stmt).rowcount > 0  # pyright: ignore[reportAttributeAccessIssue]

    def chart_names(self, run_id: str) -> set[str]:
        with self.session_factory() as s:
            return set(s.scalars(select(RunChart.name).where(RunChart.run_id == run_id)))

    def is_stopped(self, run_id: str) -> bool:
        """Cancelled, being cancelled, or failed (e.g. by the watchdog): no more steps should run for it."""
        with self.session_factory() as s:
            return s.scalar(select(Run.status).where(Run.id == run_id)) in ("cancelling", "cancelled", "failed")

    def take_crash_request(self, run_id: str) -> bool:
        """Demo mode: True once if someone asked for this run's worker to die (the flag is cleared atomically)."""
        stmt = update(Run).where(Run.id == run_id, Run.crash_requested).values(crash_requested=False)
        with self.session_factory() as s:
            hit = s.execute(stmt.returning(Run.id)).first() is not None
            s.commit()
            return hit

    def begin_step(self, run_id: str, step: str) -> int:
        """Count one more start of this step and return the count. end_step forgets it again, so only starts that
        never ended (the worker died) add up."""
        stmt = text(
            "UPDATE runs SET step_attempts = step_attempts"
            " || jsonb_build_object(:step, COALESCE((step_attempts->>:step)::int, 0) + 1)"
            " WHERE id = :run_id RETURNING (step_attempts->>:step)::int"
        )
        with self.session_factory.begin() as s:
            return s.scalar(stmt, {"run_id": run_id, "step": step}) or 0

    def end_step(self, run_id: str, step: str) -> None:
        stmt = text("UPDATE runs SET step_attempts = step_attempts - :step WHERE id = :run_id")
        with self.session_factory.begin() as s:
            s.execute(stmt, {"run_id": run_id, "step": step})

    def fail(self, run_id: str, reason: str) -> None:
        """Mark the run failed from a worker. The scheduler's instance then fails by itself: every later step of a
        failed run is refused (agent.RunStopped)."""
        with self.session_factory.begin() as s:
            run = s.get(Run, run_id, with_for_update=True)
            if run is None or run.status in ("completed", "failed", "cancelled"):
                return
            run.status, run.error, run.question, run.question_id = "failed", reason, None, None
            run.pending_answer, run.finished_at = None, datetime.now(UTC)
            s.add(RunEvent(run_id=run_id, kind="error", message=reason, worker=self.worker))
