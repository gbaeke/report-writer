"""Test doubles: a runner instead of Durable Task, and a scripted chat model instead of a real one."""

from collections.abc import Sequence
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from sqlalchemy.orm import Session

from report_writer.durable import RunState


class FakeRunner:
    """Records what the API asked for; tests set `states` to what the scheduler would say."""

    def __init__(self) -> None:
        self.started: dict[str, str] = {}
        self.states: dict[str, RunState] = {}
        self.answers: list[tuple[str, str, str]] = []
        self.cancelled: list[str] = []
        self.deleted: list[str] = []
        self.fail_start = False
        self.files: dict[str, dict[str, str]] = {}
        self.purged: list[str] = []

    def start(self, instance_id: str, message: str, thread_id: str | None = None) -> None:
        if self.fail_start:
            raise RuntimeError("scheduler unreachable")
        self.started[instance_id] = message

    def state(self, instance_id: str, thread_id: str | None = None) -> RunState:
        return self.states.get(instance_id, RunState("running"))

    def answer(self, instance_id: str, question_id: str, answer: str, thread_id: str | None = None) -> None:
        self.answers.append((instance_id, question_id, answer))

    def cancel(self, instance_id: str) -> None:
        self.cancelled.append(instance_id)
        self.states[instance_id] = RunState("cancelled")

    def delete(self, thread_id: str, instance_ids: list[str] | None = None) -> None:
        self.deleted.append(thread_id)
        self.purged.extend(instance_ids or [thread_id])

    # the run's file space, in memory: {run_id: {path: text}}
    def put_sources(self, session: Session, run_id: str, documents: dict[str, str]) -> None:
        for name, text in documents.items():
            self.files.setdefault(run_id, {})[f"/sources/{name}"] = text

    def list_files(self, run_id: str) -> list[tuple[str, int]]:
        return [(path, len(text)) for path, text in self.files.get(run_id, {}).items()]

    def read_file(self, run_id: str, path: str) -> str | None:
        return self.files.get(run_id, {}).get(path)

    def delete_files(self, run_id: str) -> None:
        self.files.pop(run_id, None)


def call(name: str, call_id: str, **args: Any) -> AIMessage:
    """A model turn that calls one tool."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


class ScriptedChatModel(GenericFakeChatModel):
    """Answers with the given messages in order. Records the tool names it was offered."""

    offered_tools: list[list[str]] = []  # noqa: RUF012  (pydantic field, a fresh list per instance)

    def bind_tools(self, tools: Sequence[Any], **_: Any) -> ScriptedChatModel:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.offered_tools.append([t.get("name", "") if isinstance(t, dict) else t.name for t in tools])
        return self


def scripted(responses: list[AIMessage]) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(responses), offered_tools=[])


class FlakyChatModel(ScriptedChatModel):
    """A scripted model whose first `failures` calls raise, as an unreachable model does once its retries ran out."""

    failures: int = 0

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("The model is unreachable")
        return super()._generate(*args, **kwargs)


def flaky(responses: list[AIMessage], failures: int) -> FlakyChatModel:
    return FlakyChatModel(messages=iter(responses), offered_tools=[], failures=failures)
