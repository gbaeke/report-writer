"""The agent's file space: one folder tree per run, in PostgreSQL (LangGraph's PostgresStore), not in the agent state.

deepagents' file tools (ls, read_file, write_file, edit_file, glob, grep) work on it through a StoreBackend whose
namespace is the run id, so runs never see each other's files and checkpoints stay small (a file is a store row; the
conversation only holds what the agent read). Two folders:

- /sources/: the run's source documents as Markdown, copied in when the run is handed to the scheduler. Read-only.
- /notes/: the agent's scratch space (extracted facts, drafts).
"""

from typing import Any

from deepagents.backends import StoreBackend
from deepagents.backends.protocol import DeleteResult, EditResult, WriteResult
from langgraph.config import get_config
from langgraph.store.base import BaseStore

SOURCES = "/sources/"
NOTES = "/notes/"
READ_ONLY = "The files in /sources/ are read-only: put your own notes in /notes/."


def namespace(run_id: str) -> tuple[str, ...]:
    return ("runs", run_id)


def _current_run(_runtime: Any) -> tuple[str, ...]:
    # inside a model or tool call: the LangGraph thread id is the run id (also the Durable Task instance id)
    return namespace(str(get_config().get("configurable", {}).get("thread_id", "")))


class RunFiles(StoreBackend):
    """StoreBackend scoped to the current run, with /sources/ read-only for the agent."""

    def __init__(self, store: BaseStore) -> None:
        super().__init__(store=store, namespace=_current_run)

    def write(self, file_path: str, content: str) -> WriteResult:
        if file_path.startswith(SOURCES):
            return WriteResult(error=READ_ONLY)
        return super().write(file_path, content)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        if file_path.startswith(SOURCES):
            return EditResult(error=READ_ONLY)
        return super().edit(file_path, old_string, new_string, replace_all)

    def delete(self, file_path: str) -> DeleteResult:
        if file_path.startswith(SOURCES):
            return DeleteResult(error=READ_ONLY)
        return super().delete(file_path)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        if file_path.startswith(SOURCES):
            return WriteResult(error=READ_ONLY)
        return await super().awrite(file_path, content)

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        if file_path.startswith(SOURCES):
            return EditResult(error=READ_ONLY)
        return await super().aedit(file_path, old_string, new_string, replace_all)

    async def adelete(self, file_path: str) -> DeleteResult:
        if file_path.startswith(SOURCES):
            return DeleteResult(error=READ_ONLY)
        return await super().adelete(file_path)


def put_sources(store: BaseStore, run_id: str, documents: dict[str, str]) -> None:
    """Copy a run's source documents (name -> Markdown) into its /sources/ folder. Safe to repeat."""
    backend = StoreBackend(store=store, namespace=lambda _rt: namespace(run_id))
    results = backend.upload_files([(f"{SOURCES}{name}", text.encode()) for name, text in documents.items()])
    if len(results) != len(documents) or any(result.error for result in results):
        raise RuntimeError("Incomplete source upload")


def list_files(store: BaseStore, run_id: str) -> list[tuple[str, int]]:
    """The run's files (path, size in characters), sources first."""
    items = store.search(namespace(run_id), limit=1000)
    files = [(item.key, len("".join(item.value.get("content", "")))) for item in items]
    return sorted(files, key=lambda f: (not f[0].startswith(SOURCES), f[0]))


def read_file(store: BaseStore, run_id: str, path: str) -> str | None:
    item = store.get(namespace(run_id), path)
    if item is None:
        return None
    content = item.value.get("content", "")
    return content if isinstance(content, str) else "\n".join(content)


def delete_run_files(store: BaseStore, run_id: str) -> None:
    for item in store.search(namespace(run_id), limit=10_000):
        store.delete(namespace(run_id), item.key)
