"""The report-writing agent: a LangChain deep agent without sub-agents.

It plans with its todo list, can ask the user one question (a LangGraph interrupt: the run waits durably until the
answer arrives), writes and saves every section itself, then assembles the report. The worker attaches it to Durable
Task (durable.py): every model call and every tool call is a durable step, and the agent's state is in PostgreSQL.

Why no sub-agents: a sub-agent behind deepagents' `task` tool runs inside one tool call, so after a crash it starts
over from scratch.
"""

import contextvars
import math
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from deepagents import create_deep_agent
from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, TodoListMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.config import get_config
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt.tool_node import ToolInvocationError
from langgraph.types import Checkpointer, Command, interrupt

from . import charts
from .config import Settings
from .progress import Progress

# create_deep_agent always adds filesystem tools and `task` (a general-purpose sub-agent): the model never sees them
ALLOWED_TOOLS = {"write_todos", "research", "save_section", "save_chart", "save_report", "ask_user", "reply_to_comment"}
# with a file space (files.RunFiles): deepagents' own file tools, on the run's folder tree in PostgreSQL
FILE_TOOLS = {"ls", "read_file", "write_file", "edit_file", "glob", "grep"}

SYSTEM_PROMPT = """You write business reports. The user message holds the report definition.

Work in this order:
1. If the definition lists source documents: they are in /sources/ (ls, read_file; read long files in parts with
   offset and limit). Read them first and write the facts you need, each with its source, to /notes/ (write_file).
   Base the report on them and cite them. /sources/ is read-only; /notes/ is yours.
2. Make a plan with write_todos: one todo per section, then one for the executive summary. Keep it updated as you go.
   If the definition allows tables or charts, decide here which sections get one and name it in that section's
   todo (e.g. "Section 1: Financial results, with a chart of Q2 vs Q3 revenue and costs").
3. If something essential is unclear, call ask_user once with one short, concrete question. If questions are
   switched off, or nothing essential is unclear, make a reasonable assumption and state it in the report.
4. For each section, in order: gather what it needs (your notes, the sources, or research when the sources
   don't cover it), write it (Markdown, no heading, within the word budget), then
   call save_section with its number, title and text. Visuals are your call, within what the definition allows:
   a table where readers look up or compare exact figures, a chart (save_chart first, then
   ![caption](chart:name) in the text) where a comparison, ranking or trend is clearer as a picture. Most reports
   with figures earn one or two charts; never chart for decoration or without real numbers.
   Text that is not saved with save_section is lost. Never put section text in your replies.
5. Call save_report with the report title and an executive summary of 3 to 5 Markdown bullets.
6. Reply with one sentence. Do not use any other tools."""


class ThrottleReporter:
    """Notes on the run when the model refuses a call with 429 (rate limited). The OpenAI client then retries with
    backoff by itself; this only makes the wait visible: a "throttle" event, at most one per run every `every` s."""

    def __init__(self, progress: Progress, every: float = 30) -> None:
        self.progress, self.every = progress, every
        self.last: dict[str, float] = {}

    def __call__(self, response: httpx.Response) -> None:
        if response.status_code != 429:
            return
        try:
            run_id = run_id_of(get_config())  # the model call runs inside the graph, so its config is in context
        except RuntimeError:
            return
        now = time.monotonic()
        if not run_id or now - self.last.get(run_id, -math.inf) < self.every:
            return
        self.last[run_id] = now
        self.progress.event(run_id, "throttle", "The model is busy (rate limited): waiting and retrying")

    async def async_hook(self, response: httpx.Response) -> None:
        self(response)


def make_model(settings: Settings, throttle: ThrottleReporter | None = None) -> ChatOpenAI:
    """The model through an OpenAI-compatible endpoint, on the Responses API (reasoning models refuse function tools
    on /chat/completions). store=False: the conversation lives in our checkpoints, not at the provider."""
    clients: dict[str, Any] = {}
    if throttle:
        clients["http_client"] = httpx.Client(event_hooks={"response": [throttle]})
        clients["http_async_client"] = httpx.AsyncClient(event_hooks={"response": [throttle.async_hook]})
    api_key: Any = settings.model_api_key
    if settings.model_entra_auth:  # Azure: a token for the managed identity, refreshed before it expires
        from azure.identity import DefaultAzureCredential, get_bearer_token_provider

        api_key = get_bearer_token_provider(DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default")
    return ChatOpenAI(
        model=settings.model_name,
        base_url=settings.model_base_url,
        api_key=api_key,
        timeout=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
        use_responses_api=True,
        store=False,
        include=["reasoning.encrypted_content"],
        **clients,
    )


def run_id_of(config: Any) -> str:
    """The run id: the LangGraph thread id, which is also the Durable Task instance id."""
    return str((config or {}).get("configurable", {}).get("thread_id", ""))


def no_research(query: str) -> str:
    """The research source until a real one (web search, Azure AI Search, an MCP server) is connected."""
    return (
        f"No live research source is connected in this demo (query: {query!r}). Write from general knowledge, "
        "keep figures round and mark uncertain ones as estimates."
    )


def build_agent(
    model: BaseChatModel,
    progress: Progress,
    checkpointer: Checkpointer = None,
    files: BackendProtocol | None = None,
    settings: Settings | None = None,
    research: Callable[[str], str] = no_research,
):
    """The compiled graph. No checkpointer for Durable Task (attach_durability gives it the PostgresSaver); tests
    running it in-process pass one, which interrupt() needs. `settings`: the step limits (the worker's; defaults
    otherwise)."""

    tools = [*_writing_tools(progress, research), *_round_tools(progress)]
    settings = settings or Settings.model_construct()  # the defaults, without reading .env
    middleware: list[AgentMiddleware[Any, Any, Any]] = [
        TodoListMiddleware(),
        RunMiddleware(
            progress,
            ALLOWED_TOOLS | (FILE_TOOLS if files else set()),
            max_attempts=settings.max_step_attempts,
            tool_timeout=settings.tool_timeout_seconds,
        ),
    ]
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        # write_todos (the plan the UI shows) is not a deepagents default for every model: add it explicitly
        middleware=middleware,
        checkpointer=checkpointer,
        backend=files,  # None: deepagents' default (files in the agent state), unused without file tools
    )


class RunMiddleware(AgentMiddleware):
    """Keeps the agent to its tools, writes the timeline, limits how often a step is tried and how long a tool may
    take, and (demo mode) lets a worker die on request."""

    def __init__(
        self, progress: Progress, allowed: set[str] = ALLOWED_TOOLS, max_attempts: int = 3, tool_timeout: float = 0
    ) -> None:
        super().__init__()
        self.progress, self.allowed = progress, allowed
        self.max_attempts, self.tool_timeout = max_attempts, tool_timeout

    # --- model calls
    def _model_step(self, request: ModelRequest) -> tuple[str, str, ModelRequest]:
        run_id = run_id_of(get_config())
        tools = [t for t in request.tools if _tool_name(t) in self.allowed]
        # model calls of one run never overlap; the message count tells them apart (also across revision rounds)
        return run_id, f"model:{len(request.state.get('messages', []))}", request.override(tools=tools)

    def _after_model(self, run_id: str, response: ModelResponse) -> None:
        message = response.result[0] if response.result else None
        calls = getattr(message, "tool_calls", None) or []
        step = "; ".join(_describe(c) for c in calls) if calls else "Finished"
        self.progress.event(run_id, "step", step)

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> Any:
        run_id, step, request = self._model_step(request)
        with self._step(run_id, step, "a model call"):
            response = handler(request)
        self._after_model(run_id, response)
        return response

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> Any:
        run_id, step, request = self._model_step(request)
        with self._step(run_id, step, "a model call"):
            response = await handler(request)
        self._after_model(run_id, response)
        return response

    # --- tool calls
    def wrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]]
    ) -> ToolMessage | Command[Any]:
        call = request.tool_call
        run_id = run_id_of(request.runtime.config)
        if call["name"] not in self.allowed:
            return ToolMessage(f"Tool {call['name']} is not available.", tool_call_id=call["id"] or "", status="error")
        try:
            with self._step(run_id, f"tool:{call['id']}", call["name"]):
                result = self._with_timeout(handler, request)
        except GraphBubbleUp:  # an interrupt (ask_user) is not an error
            raise
        except ToolInvocationError:  # arguments the tool's schema refused: the model gets the reason and retries
            self.progress.event(run_id, "step", f"{call['name']}: arguments refused, the agent corrects them")
            raise
        except ToolTimeout:
            self.progress.event(run_id, "error", f"{call['name']} timed out after {self.tool_timeout:g} s")
            return ToolMessage(
                f"{call['name']} did not finish within {self.tool_timeout:g} s and was abandoned. Go on without it, "
                "or try once more with a simpler request.",
                tool_call_id=call["id"] or "",
                status="error",
            )
        except RunStopped:
            raise
        except Exception as e:
            self.progress.event(run_id, "error", f"{call['name']} failed: {e}")
            raise
        if call["name"] == "write_todos" and not (isinstance(result, ToolMessage) and result.status == "error"):
            todos = call["args"].get("todos", [])
            done = sum(1 for t in todos if t.get("status") == "completed")
            self.progress.event(run_id, "plan", f"Plan updated: {done} of {len(todos)} done", {"todos": todos})
        return result

    @contextmanager
    def _step(self, run_id: str, step: str, what: str) -> Iterator[None]:
        """Around every model and tool call: is the run stopped, was this step tried too often, and (demo) should
        this worker die now?"""
        if not run_id:
            yield
            return
        if self.progress.is_stopped(run_id):
            # the round was cancelled or stopped by the watchdog, but its instance only learns that when a worker
            # handles the terminate: until then a cut-off step can be handed out again. Don't spend a model call
            # or write to a stopped run for it.
            raise RunStopped(f"Run {run_id} was stopped; skipping this step")
        # The scheduler retries a step that raises (Limits.retries), but hands a step whose worker died to the next
        # worker without counting. Count those here: a start that never ended is one whose worker died.
        attempt = self.progress.begin_step(run_id, step)
        try:
            if attempt > self.max_attempts:
                self.progress.fail(
                    run_id,
                    f"Stopped: {what} was started {attempt - 1} times and its worker stopped every time "
                    "(MAX_STEP_ATTEMPTS). Something in this step brings the worker down, such as running out of "
                    "memory.",
                )
                raise RunStopped(f"Run {run_id}: {step} was tried too often")
            if self.progress.take_crash_request(run_id):
                self.progress.event(run_id, "warning", f"Demo: worker {self.progress.worker} was killed in mid-run")
                os._exit(137)  # a hard crash, like a node or container dying: no cleanup, no goodbye to the scheduler
            yield
        finally:
            self.progress.end_step(run_id, step)

    def _with_timeout(
        self, handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]], request: ToolCallRequest
    ) -> ToolMessage | Command[Any]:
        """Run the tool in a thread and stop waiting after tool_timeout. A thread can't be killed: an abandoned
        call finishes (or hangs) in the background and its result is dropped. Tools are safe to run twice anyway,
        and the daemon thread never holds up the worker's exit."""
        if self.tool_timeout <= 0:
            return handler(request)
        context = contextvars.copy_context()  # the graph's config (run id, interrupt()) lives in context variables
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def run() -> None:
            try:
                outcome["result"] = context.run(handler, request)
            except BaseException as e:  # handed to the caller's thread below
                outcome["error"] = e
            finally:
                done.set()

        threading.Thread(target=run, name=f"tool-{request.tool_call['name']}", daemon=True).start()
        if not done.wait(self.tool_timeout):
            raise ToolTimeout
        if "error" in outcome:
            raise outcome["error"]
        return outcome["result"]


class RunStopped(RuntimeError):
    """A step of a run that was already stopped (cancelled, failed by the watchdog, or tried too often)."""


class ToolTimeout(Exception):
    """A tool call that ran longer than TOOL_TIMEOUT_SECONDS."""


def _tool_name(t: Any) -> str:
    return t.get("name", "") if isinstance(t, dict) else getattr(t, "name", "")


TABLE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", re.MULTILINE)  # a table's |---|---| row


def _check_section(progress: Progress, run_id: str, markdown: str) -> str | None:
    """Why a section can't be saved as it is (switched-off tables or charts, a chart that doesn't exist), or None."""
    if TABLE.search(markdown) and not progress.allows(run_id, "allow_tables"):
        return "tables are switched off for this report. Write the figures as prose."
    placed = charts.references(markdown)
    if placed and not progress.allows(run_id, "allow_charts"):
        return "charts are switched off for this report. Remove the chart and describe the figures instead."
    missing = sorted(set(placed) - progress.chart_names(run_id))
    if missing:
        return f"no chart named {', '.join(missing)}. Save it first with save_chart, or remove the reference."
    return None


# how each tool call reads in the timeline
_DESCRIPTIONS: dict[str, Callable[[dict[str, Any]], str]] = {
    "research": lambda a: f"Researching: {a.get('query', '')}",
    "save_section": lambda a: f"Writing section {a.get('index')}: {a.get('title', '')}",
    "save_chart": lambda a: f"Making a chart: {a.get('name', '')}",
    "write_todos": lambda _: "Updating the plan",
    "ask_user": lambda _: "Asking you a question",
    "reply_to_comment": lambda a: f"Answering comment #{a.get('comment_id')}",
    "save_report": lambda _: "Assembling the report",
    "read_file": lambda a: f"Reading {a.get('file_path', '')}",
    "write_file": lambda a: f"Writing {a.get('file_path', '')}",
    "edit_file": lambda a: f"Writing {a.get('file_path', '')}",
    "ls": lambda a: f"Looking at {a.get('path') or '/'}",
    "glob": lambda a: f"Looking at {a.get('pattern') or '/'}",
    "grep": lambda a: f"Searching the files for {a.get('pattern', '')!r}",
}


def _describe(call: Any) -> str:
    describe = _DESCRIPTIONS.get(call["name"])
    return describe(call.get("args") or {}) if describe else f"Calling {call['name']}"


def _writing_tools(progress: Progress, source: Callable[[str], str]) -> list[Any]:
    """Research, sections and charts."""

    @tool
    def research(query: str) -> str:
        """Look up background material for one section of the report."""
        return source(query)

    @tool
    def save_section(index: int, title: str, markdown: str, runtime: ToolRuntime) -> str:
        """Save one section (1-based index). Saving the same index again replaces it."""
        run_id = run_id_of(runtime.config)
        if problem := _check_section(progress, run_id, markdown):
            return f"Not saved: {problem}"
        progress.save_section(run_id, index, title, markdown)
        progress.event(run_id, "section", f"Section {index} saved: {title}", {"index": index})
        return f"Section {index} saved."

    @tool
    def save_chart(name: str, chart: charts.ChartSpec, runtime: ToolRuntime) -> str:
        """Save a chart, to place in a section with ![caption](chart:name). Saving the same name replaces it.

        name: lowercase letters, digits and hyphens, e.g. "revenue-by-quarter". Use only real figures from your
        sources or notes. There are no pie charts: show parts of a whole as bars.
        """
        run_id = run_id_of(runtime.config)
        if not progress.allows(run_id, "allow_charts"):
            return "Charts are switched off for this report: describe the figures in prose or a table instead."
        if not charts.NAME.match(name):
            return "Not saved: the name takes lowercase letters, digits and hyphens, e.g. revenue-by-quarter."
        progress.save_chart(run_id, name, chart.model_dump())
        progress.event(run_id, "step", f"Chart saved: {name}")
        return f"Chart {name} saved. Place it in a section with ![caption](chart:{name})."

    return [research, save_section, save_chart]


def _round_tools(progress: Progress) -> list[Any]:
    """Finishing a round, asking the user, answering comments."""

    @tool
    def reply_to_comment(comment_id: int, reply: str, runtime: ToolRuntime) -> str:
        """Answer a reader's comment (when revising): one or two sentences on what you changed, or why you didn't."""
        run_id = run_id_of(runtime.config)
        if not progress.reply_comment(run_id, comment_id, reply.strip()):
            return f"There is no comment #{comment_id} to answer in this revision."
        progress.event(run_id, "answer", f"Reply to comment #{comment_id}: {reply.strip()}")
        return "Reply saved."

    @tool
    def save_report(title: str, summary: str, runtime: ToolRuntime) -> str:
        """Assemble the final report from the saved sections, with this title and executive summary."""
        run_id = run_id_of(runtime.config)
        count = progress.save_report(run_id, title, summary)
        progress.event(run_id, "step", f"Report assembled from {count} sections")
        return f"The report is saved with {count} sections."

    @tool
    def ask_user(question: str, runtime: ToolRuntime) -> str:
        """Ask the user one short question and wait for the answer."""
        if not progress.allows_questions(run_id_of(runtime.config)):
            return "Questions are switched off for this report: make a reasonable assumption, state it, and go on."
        # The run pauses here until the answer arrives (minutes or days; no worker waits). On resume this tool runs
        # again from the top and interrupt() returns the answer, so nothing above may have side effects.
        answer = interrupt({"question": question})
        return f"The user answered: {answer}"

    return [save_report, ask_user, reply_to_comment]
