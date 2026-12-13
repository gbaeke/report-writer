"""The agent in-process with a scripted model: tools, timeline, question and answer, the tool allowlist, step limits."""

import time

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import select

from report_writer.agent import RunStopped, build_agent
from report_writer.models import Run, RunEvent, RunSection
from report_writer.progress import Progress

from .fakes import call, scripted

TODOS = [{"content": "Section 1: Market size", "status": "in_progress"}, {"content": "Summary", "status": "pending"}]


def make_run(session_factory, run_id: str, allow_questions: bool = True, **options: bool) -> None:
    with session_factory() as s:
        definition = {"allow_questions": allow_questions, **options}
        s.add(Run(id=run_id, definition=definition, title="t", status="running"))
        s.commit()


def events(session_factory, run_id: str) -> list[tuple[str, str]]:
    with session_factory() as s:
        rows = s.scalars(select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.id))
        return [(e.kind, e.message) for e in rows]


def tool_results(result) -> list[str]:
    return [str(m.content) for m in result["messages"] if m.type == "tool"]


@pytest.fixture
def progress(session_factory) -> Progress:
    return Progress(session_factory, "test-worker")


def test_writes_sections_and_report_after_an_answer(session_factory, progress):
    make_run(session_factory, "run-a")
    model = scripted(
        [
            call("write_todos", "c1", todos=TODOS),
            call("ask_user", "c2", question="Which region?"),
            call("research", "c3", query="EV charging Flanders"),
            call("save_section", "c4", index=1, title="Market size", markdown="About 60,000 public points."),
            call("save_report", "c5", title="EV charging", summary="- Growing fast"),
            AIMessage("The report is ready."),
        ]
    )
    agent = build_agent(model, progress, checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "run-a"}}

    first = agent.invoke({"messages": [{"role": "user", "content": "Write it"}]}, config)
    assert first["__interrupt__"][0].value == {"question": "Which region?"}  # the run pauses here

    result = agent.invoke(Command(resume="Flanders"), config)
    assert "The user answered: Flanders" in tool_results(result)
    with session_factory() as s:
        report = s.scalar(select(Run.report).where(Run.id == "run-a"))
        assert [x.title for x in s.scalars(select(RunSection))] == ["Market size"]
    assert report is not None
    assert report.startswith("# EV charging\n\n## Executive summary\n\n- Growing fast\n\n## 1. Market size")

    timeline = events(session_factory, "run-a")
    assert ("plan", "Plan updated: 0 of 2 done") in timeline
    assert ("step", "Writing section 1: Market size") in timeline
    assert ("section", "Section 1 saved: Market size") in timeline
    assert timeline[-1] == ("step", "Finished")


def test_offers_only_its_own_tools(session_factory, progress):
    make_run(session_factory, "run-b")
    model = scripted([call("ls", "c1", path="/"), AIMessage("Done.")])
    agent = build_agent(model, progress, checkpointer=InMemorySaver())
    result = agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-b"}})

    assert set(model.offered_tools[0]) == {
        "write_todos",
        "research",
        "save_section",
        "save_chart",
        "save_report",
        "ask_user",
        "reply_to_comment",
    }
    assert tool_results(result) == ["Tool ls is not available."]


def test_questions_switched_off_means_no_interrupt(session_factory, progress):
    make_run(session_factory, "run-c", allow_questions=False)
    model = scripted([call("ask_user", "c1", question="Region?"), AIMessage("Ok.")])
    agent = build_agent(model, progress, checkpointer=InMemorySaver())
    result = agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-c"}})

    assert "__interrupt__" not in result
    assert "Questions are switched off" in tool_results(result)[0]


def chart_call(call_id: str, chart: dict) -> AIMessage:
    args = {"name": "revenue", "chart": chart}  # call()'s own first parameter is called name
    return AIMessage(content="", tool_calls=[{"name": "save_chart", "args": args, "id": call_id, "type": "tool_call"}])


CHART = {"type": "bar", "categories": ["Q2", "Q3"], "series": [{"name": "Revenue", "values": [4120, 4870]}]}


def test_charts_and_tables_follow_the_definition_and_errors_go_back_to_the_model(session_factory, progress):
    make_run(session_factory, "run-c")
    make_run(session_factory, "run-d", allow_tables=False, allow_charts=False)
    table = "| Quarter | Revenue |\n|---|---|\n| Q3 | 4,870 |"
    placed = "Revenue grew.\n\n![Revenue by quarter](chart:revenue)"
    turns = [
        call("save_section", "c1", index=1, title="Results", markdown=placed),  # chart not saved yet
        chart_call("c2", {**CHART, "categories": ["Q3"]}),  # invalid: 1 category
        chart_call("c3", CHART),
        call("save_section", "c4", index=1, title="Results", markdown=f"{placed}\n\n{table}"),
        AIMessage("Done."),
    ]
    agent = build_agent(scripted(turns), progress, checkpointer=InMemorySaver())
    results = tool_results(
        agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-c"}})
    )
    assert results[0].startswith("Not saved: no chart named revenue")
    assert "2 to 24 categories" in results[1]
    assert results[2].startswith("Chart revenue saved")
    assert results[3] == "Section 1 saved."

    agent = build_agent(scripted(turns), progress, checkpointer=InMemorySaver())
    results = tool_results(
        agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-d"}})
    )
    assert all(r.startswith(("Not saved", "Charts are switched off")) or "categories" in r for r in results)
    assert progress.chart_names("run-d") == set()


def test_a_stopped_run_takes_no_more_steps(session_factory, progress):
    """After the watchdog or a cancel, a step handed out again before the terminate lands neither calls the model
    nor writes to the run."""
    make_run(session_factory, "run-e")
    with session_factory.begin() as s:
        s.get_one(Run, "run-e").status = "failed"
    model = scripted([call("save_section", "c1", index=1, title="Late", markdown="Should not be saved.")])
    agent = build_agent(model, progress, checkpointer=InMemorySaver())
    with pytest.raises(RunStopped):
        agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-e"}})
    assert model.offered_tools == []  # the model was never called
    assert events(session_factory, "run-e") == []


@pytest.mark.parametrize("crashes", [2, 3])
def test_a_step_whose_worker_keeps_dying_fails_the_run(settings, session_factory, progress, crashes):
    """The scheduler hands a step whose worker died to the next worker without counting it. Two starts of the first
    model call that never ended: the third try still runs. Three: the run fails and the model is never called."""
    make_run(session_factory, "run-f")
    with session_factory.begin() as s:
        s.get_one(Run, "run-f").step_attempts = {"model:1": crashes}  # one message (the brief) before the first call
    model = scripted([AIMessage("Done.")])
    agent = build_agent(model, progress, checkpointer=InMemorySaver(), settings=settings)
    config: RunnableConfig = {"configurable": {"thread_id": "run-f"}}

    if crashes < settings.max_step_attempts:
        agent.invoke({"messages": [{"role": "user", "content": "x"}]}, config)
        with session_factory() as s:
            run = s.get_one(Run, "run-f")
            assert (run.status, run.step_attempts) == ("running", {})  # a step that ends is forgotten
        return
    with pytest.raises(RunStopped):
        agent.invoke({"messages": [{"role": "user", "content": "x"}]}, config)
    assert model.offered_tools == []
    with session_factory() as s:
        run = s.get_one(Run, "run-f")
        assert run.status == "failed"
        assert run.error is not None
        assert "a model call was started 3 times" in run.error
    assert events(session_factory, "run-f")[-1][0] == "error"


def test_a_tool_that_hangs_is_abandoned_and_the_run_goes_on(settings, session_factory, progress):
    make_run(session_factory, "run-g")

    def slow_source(query: str) -> str:  # a research service that doesn't answer in time
        time.sleep(2)
        return "too late"

    model = scripted([call("research", "c1", query="EV charging"), AIMessage("Done.")])
    agent = build_agent(
        model,
        progress,
        checkpointer=InMemorySaver(),
        settings=settings.model_copy(update={"tool_timeout_seconds": 0.2}),
        research=slow_source,
    )
    result = agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "run-g"}})

    assert tool_results(result)[0].startswith("research did not finish within 0.2 s")
    assert ("error", "research timed out after 0.2 s") in events(session_factory, "run-g")
    assert result["messages"][-1].content == "Done."
