"""The run lifecycle through the API, with a fake runner standing in for Durable Task."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, update

from report_writer import runs
from report_writer.api.errors import ApiError
from report_writer.durable import RunState
from report_writer.models import ReportVersion, Run, RunEvent, RunSection
from report_writer.progress import Progress
from report_writer.runs import Limits, brief

LIMITS = Limits(total=6, per_user=2)

DEFINITION = {
    "name": "EV market",
    "report_type": "Market overview",
    "topic": "Public EV charging in Belgium",
    "sections": ["Market size", "Risks"],
    "allow_questions": True,
}


@pytest.fixture
def run(client):
    definition = client.post("/api/definitions", json=DEFINITION).json()
    res = client.post(f"/api/definitions/{definition['id']}/runs")
    assert res.status_code == 201
    return res.json()


def test_start_snapshots_the_definition_and_starts_the_run(client, runner, run):
    assert run["status"] == "queued"
    assert run["definition"]["topic"] == DEFINITION["topic"]
    assert "Sections, in this order: 1. Market size; 2. Risks" in runner.started[run["id"]]
    assert "Write about 600 words per section" in runner.started[run["id"]]

    # editing the definition later does not change the run
    client.put(f"/api/definitions/{run['definition_id']}", json={**DEFINITION, "topic": "Something else"})
    assert client.get(f"/api/runs/{run['id']}").json()["definition"]["topic"] == DEFINITION["topic"]


def test_status_follows_the_scheduler(client, runner, run):
    assert client.get(f"/api/runs/{run['id']}").json()["status"] == "running"

    runner.states[run["id"]] = RunState("completed")
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert detail["status"] == "completed"
    assert detail["finished_at"] is not None
    # completed without a report: said, not hidden
    problems = ["The agent finished without assembling the report", "2 of the 2 required sections were not written"]
    assert detail["problems"] == problems
    assert [(e["kind"], e["message"]) for e in detail["events"][-3:]] == [
        *[("warning", p) for p in problems],
        ("status", "Completed"),
    ]

    runner.states[run["id"]] = RunState("running")  # a finished run is final: the scheduler isn't asked again
    assert client.get("/api/runs").json()[0]["status"] == "completed"


def test_a_failed_run_shows_the_error(client, runner, run):
    runner.states[run["id"]] = RunState("failed", "Activity task #2 failed: 400 bad request")
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert detail["status"] == "failed"
    assert detail["error"] == "Activity task #2 failed: 400 bad request"
    assert detail["events"][-1] == {**detail["events"][-1], "kind": "error", "worker": "api"}


def test_a_start_the_scheduler_refuses_fails_the_run(client, runner):
    runner.fail_start = True
    definition = client.post("/api/definitions", json=DEFINITION).json()
    res = client.post(f"/api/definitions/{definition['id']}/runs")
    assert res.status_code == 502
    assert res.json()["error"]["code"] == "start_failed"
    assert client.get("/api/runs").json()[0]["status"] == "failed"


def test_question_and_answer(client, runner, run):
    runner.states[run["id"]] = RunState("running", question_id="q1", question="Which region?")
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert (detail["status"], detail["question"]) == ("waiting", "Which region?")

    answered = client.post(f"/api/runs/{run['id']}/answer", json={"answer": "Flanders"}).json()
    assert runner.answers == [(run["id"], "q1", "Flanders")]
    assert answered["status"] == "running"
    assert answered["question"] is None

    # the scheduler still lists the answered question until a worker picks the answer up: not asked twice
    detail = client.get(f"/api/runs/{run['id']}").json()
    assert detail["status"] == "running"
    assert [e["kind"] for e in detail["events"]].count("question") == 1

    assert client.post(f"/api/runs/{run['id']}/answer", json={"answer": "again"}).status_code == 409


def test_cancel_and_delete(client, runner, run):
    assert client.delete(f"/api/runs/{run['id']}").status_code == 409  # still running

    assert client.post(f"/api/runs/{run['id']}/cancel").json()["status"] == "cancelled"
    assert runner.cancelled == [run["id"]]
    assert client.post(f"/api/runs/{run['id']}/cancel").status_code == 409

    assert client.delete(f"/api/runs/{run['id']}").status_code == 204
    assert runner.deleted == [run["id"]]
    assert client.get(f"/api/runs/{run['id']}").status_code == 404


def test_kill_worker_only_in_demo_mode(client, run):
    assert client.post(f"/api/runs/{run['id']}/kill-worker").status_code == 404
    assert client.get("/api/info").json() == {"demo_mode": False}


def test_kill_worker_in_demo_mode_flags_the_run(settings, runner):
    from fastapi.testclient import TestClient

    from report_writer.api.app import create_app

    with TestClient(create_app(settings.model_copy(update={"demo_mode": True}), runner=runner)) as c:
        definition = c.post("/api/definitions", json=DEFINITION).json()
        run_id = c.post(f"/api/definitions/{definition['id']}/runs").json()["id"]
        res = c.post(f"/api/runs/{run_id}/kill-worker")
        assert res.status_code == 200
        assert res.json()["events"][-1]["kind"] == "warning"


def test_a_run_without_events_for_long_is_stalled(client, settings, run):
    assert client.get(f"/api/runs/{run['id']}").json()["stalled"] is False
    engine = create_engine(settings.db_url)
    with engine.begin() as c:
        c.execute(update(RunEvent).values(at=datetime.now(UTC) - timedelta(hours=1)))
    engine.dispose()
    assert client.get(f"/api/runs/{run['id']}").json()["stalled"] is True


def test_brief_without_sections_or_questions():
    text = brief(
        {
            **DEFINITION,
            "length_words": 900,
            "sections": [],
            "allow_questions": False,
            "audience": "",
            "tone": "",
            "guidance": "",
        }
    )
    assert "decide the outline yourself" in text
    assert "Questions to the user: not allowed." in text
    assert "Length: about" in text and "None" not in text


def test_two_requests_with_the_same_question_resume_only_once(client, runner, run, session_factory):
    rid = run["id"]
    runner.states[rid] = RunState("running", question_id="q1", question="Where?")
    client.get(f"/api/runs/{rid}")
    with session_factory() as first, session_factory() as second:
        a, b = first.get_one(Run, rid), second.get_one(Run, rid)
        runs.answer(first, runner, a, "A", LIMITS)
        with pytest.raises(ApiError) as err:
            runs.answer(second, runner, b, "B", LIMITS)
        assert err.value.status == 409
    assert runner.answers == [(rid, "q1", "A")]


def test_completion_reads_latest_report_and_revised_sections(client, runner, run, session_factory, monkeypatch):
    rid = run["id"]
    progress = Progress(session_factory)
    progress.save_section(rid, 1, "First", "old")
    with session_factory() as s:
        original = s.get_one(RunSection, (rid, 1)).updated_at

    def complete(run_id, thread_id=None):
        # The API has already loaded the run when the worker commits its last writes.
        progress.save_report(run_id, "Report", "Summary")
        progress.save_section(run_id, 2, "Second", "added")
        progress.save_section(run_id, 1, "First", "revised")
        return RunState("completed")

    monkeypatch.setattr(runner, "state", complete)
    detail = client.get(f"/api/runs/{rid}").json()
    assert detail["status"] == "completed"
    assert detail["report"].splitlines() == [
        "# Report",
        "",
        "## Executive summary",
        "",
        "Summary",
        "",
        "## 1. First",
        "",
        "revised",
        "",
        "## 2. Second",
        "",
        "added",
    ]
    assert datetime.fromisoformat(detail["sections"][0]["updated_at"]) > original
    assert all(e["kind"] != "warning" for e in detail["events"])
    assert detail["problems"] == []


@pytest.mark.parametrize("outcome", ["cancelled", "completed", "failed"])
def test_cancellation_waits_for_scheduler(client, runner, run, monkeypatch, outcome):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    monkeypatch.setattr(runner, "cancel", runner.cancelled.append)
    assert client.post(f"{path}/cancel").json()["status"] == "cancelling"
    runner.states[rid] = RunState("running", question_id="late", question="Still there?")
    assert client.get(path).json()["status"] == "cancelling"
    assert client.delete(path).status_code == 409
    assert not runner.deleted
    runner.states[rid] = RunState(outcome)
    assert client.get(path).json()["status"] == outcome


def test_reconcile_interrupted_start_without_list_polling(client, runner, run, session_factory, monkeypatch):
    rid = run["id"]
    task = runner.started.pop(rid)
    runner.states[rid] = RunState("missing")
    runs.reconcile(session_factory, runner, LIMITS)
    assert not runner.started
    with session_factory.begin() as s:
        s.get_one(Run, rid).submitted_at -= timedelta(minutes=1)  # pyright: ignore[reportOperatorIssue]
    runs.reconcile(session_factory, runner, LIMITS)
    assert runner.started == {rid: task}
    monkeypatch.setattr(runner, "state", lambda *_: pytest.fail("unexpected scheduler call"))
    assert client.get("/api/runs").json()[0]["status"] == "running"


def test_stale_poll_cannot_reopen_cancelled_run(client, runner, run, session_factory):
    rid = run["id"]
    with session_factory() as s:
        stale = s.get_one(Run, rid)
        client.post(f"/api/runs/{rid}/cancel")
        runner.states[rid] = RunState("running", question_id="q1", question="Where?")
        runs.refresh(s, runner, stale)
        assert stale.status == "cancelled"


def test_admin_can_delete_a_cancel_the_scheduler_never_confirms(client, runner, run, session_factory, monkeypatch):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    monkeypatch.setattr(runner, "cancel", runner.cancelled.append)  # the instance hangs: no "cancelled" ever
    client.post(f"{path}/cancel")
    assert client.delete(path).status_code == 409  # not stuck yet: wait for the scheduler
    with session_factory.begin() as s:
        s.execute(update(RunEvent).where(RunEvent.run_id == rid).values(at=datetime.now(UTC) - timedelta(hours=1)))
    assert client.get(path).json()["stalled"] is True

    def hung(_):
        raise RuntimeError("cannot purge a running instance")

    monkeypatch.setattr(runner, "delete", hung)
    assert client.delete(path).status_code == 204
    assert client.get(path).status_code == 404


def test_runs_over_the_limit_wait_in_the_app_queue(client, runner, session_factory):
    """Per user at most 2 active runs (default): the 3rd and 4th wait unsent, the 4th is cancelled for free,
    and the 3rd goes to the scheduler once a slot frees up."""
    definition = client.post("/api/definitions", json=DEFINITION).json()
    ids = [client.post(f"/api/definitions/{definition['id']}/runs").json()["id"] for _ in range(4)]
    assert list(runner.started) == ids[:2]
    listed = {r["id"]: r["queue_position"] for r in client.get("/api/runs").json()}
    assert [listed[i] for i in ids] == [None, None, 0, 1]

    assert client.post(f"/api/runs/{ids[3]}/cancel").json()["status"] == "cancelled"
    assert not runner.cancelled
    assert client.delete(f"/api/runs/{ids[3]}").status_code == 204
    assert not runner.deleted

    runner.states[ids[0]] = RunState("completed")
    client.get(f"/api/runs/{ids[0]}")
    runs.reconcile(session_factory, runner, LIMITS)
    assert list(runner.started) == ids[:3]
    assert client.get(f"/api/runs/{ids[2]}").json()["queue_position"] is None


def test_a_429_from_the_model_shows_the_run_as_throttled(client, runner, run, session_factory, monkeypatch):
    import httpx

    from report_writer import agent

    rid = run["id"]
    runner.states[rid] = RunState("running")
    monkeypatch.setattr(agent, "get_config", lambda: {"configurable": {"thread_id": rid}})
    reporter = agent.ThrottleReporter(Progress(session_factory, "w1"))
    assert client.get(f"/api/runs/{rid}").json()["throttled"] is False
    for status in (200, 429, 429):  # the second 429 within 30 s is not noted again
        reporter(httpx.Response(status))
    detail = client.get(f"/api/runs/{rid}").json()
    assert detail["throttled"] is True
    assert [e["kind"] for e in detail["events"]].count("throttle") == 1


def test_source_documents_reach_the_run_and_the_report_downloads_as_pdf(client, runner, session_factory):
    definition = client.post("/api/definitions", json=DEFINITION).json()
    files_url = f"/api/definitions/{definition['id']}/files"
    res = client.post(files_url, files={"file": ("figures.csv", b"region,points\nFlanders,60000\n", "text/csv")})
    assert res.status_code == 201, res.text
    assert client.post(files_url, files={"file": ("app.exe", b"MZ", "application/octet-stream")}).status_code == 422
    assert [f["name"] for f in client.get(f"/api/definitions/{definition['id']}").json()["files"]] == ["figures.csv"]

    rid = client.post(f"/api/definitions/{definition['id']}/runs").json()["id"]
    assert "figures.csv.md" in runner.started[rid]  # the brief names the run's sources
    # the run has its own copy: removing the file from the definition doesn't touch it
    assert client.delete(f"{files_url}/{res.json()['id']}").status_code == 204
    assert [f["path"] for f in client.get(f"/api/runs/{rid}/files").json()] == ["/sources/figures.csv.md"]
    content = client.get(f"/api/runs/{rid}/file", params={"path": "/sources/figures.csv.md"}).json()["content"]
    assert "Flanders" in content

    assert client.get(f"/api/runs/{rid}/report.pdf").status_code == 409  # no report yet
    Progress(session_factory).save_report(rid, "EV charging", "- Growing")
    pdf = client.get(f"/api/runs/{rid}/report.pdf")
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")


def test_files_and_a_note_for_one_run_only(client, runner):
    definition = client.post("/api/definitions", json=DEFINITION).json()
    client.post(
        f"/api/definitions/{definition['id']}/files", files={"file": ("brief.txt", b"General brief", "text/plain")}
    )
    res = client.post(
        f"/api/definitions/{definition['id']}/runs",
        files=[
            ("files", ("brief.txt", b"This run's brief", "text/plain")),
            ("files", ("q4.csv", b"q,v\n4,9\n", "text/csv")),
        ],
        data={"note": "Focus on Q4"},
    )
    assert res.status_code == 201, res.text
    run = res.json()
    assert run["note"] == "Focus on Q4"
    assert "Instructions for this report: Focus on Q4" in runner.started[run["id"]]
    paths = sorted(f["path"] for f in client.get(f"/api/runs/{run['id']}/files").json())
    assert paths == ["/sources/brief.txt (2).md", "/sources/brief.txt.md", "/sources/q4.csv.md"]
    # the next run of the same definition gets only the definition's own file
    other = client.post(f"/api/definitions/{definition['id']}/runs").json()["id"]
    assert [f["path"] for f in client.get(f"/api/runs/{other}/files").json()] == ["/sources/brief.txt.md"]

    bad = client.post(f"/api/definitions/{definition['id']}/runs", files=[("files", ("x.exe", b"MZ", "application/x"))])
    assert bad.status_code == 422
    assert len(client.get("/api/runs").json()) == 2  # a refused file leaves no run behind


def test_charts_render_as_svg_and_in_the_pdf(client, run, session_factory):
    rid = run["id"]
    progress = Progress(session_factory)
    spec = {"type": "hbar", "categories": ["Ghent", "Bruges"], "series": [{"name": "Live", "values": [6, 0]}]}
    progress.save_chart(rid, "sites", spec)
    progress.save_section(rid, 1, "Rollout", "Two sites lag.\n\n![Live chargers per site](chart:sites)")
    progress.save_report(rid, "Rollout", "- Ghent is delayed")

    svg = client.get(f"/api/runs/{rid}/charts/sites.svg")
    assert svg.headers["content-type"].startswith("image/svg+xml") and "<title>Ghent: 6</title>" in svg.text
    assert client.get(f"/api/runs/{rid}/charts/nope.svg").status_code == 404
    pdf = client.get(f"/api/runs/{rid}/report.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_review_round_trip(client, runner, run, session_factory):
    """Comments on version 1 -> Update report -> a second round on the same thread -> version 2, replies kept."""
    rid, path = run["id"], f"/api/runs/{run['id']}"
    progress = Progress(session_factory)
    progress.save_section(rid, 1, "Market", "Charging grew fast in Flanders.")
    progress.save_report(rid, "EV", "- Growing")
    assert client.post(f"{path}/comments", json={"target": "text", "body": "x"}).status_code == 409  # not finished
    runner.states[rid] = RunState("completed")
    assert client.get(path).json()["status"] == "completed"
    assert [v["version"] for v in client.get(f"{path}/versions").json()] == [1]

    text = {"section": 1, "target": "text", "quote": "grew fast", "prefix": "Charging ", "body": "How fast?"}
    first = client.post(f"{path}/comments", json=text).json()
    client.post(f"{path}/comments", json={"section": 1, "target": "chart", "target_ref": "sites", "body": "Add uptime"})
    gone = client.post(f"{path}/comments", json={"section": 0, "target": "table", "target_ref": "1", "body": "Drop"})
    assert client.delete(f"{path}/comments/{gone.json()['id']}").status_code == 204
    assert (
        client.patch(f"{path}/comments/{first['id']}", json={"body": "By how much?"}).json()["body"] == "By how much?"
    )

    detail = client.post(f"{path}/revise").json()
    assert (detail["version"], detail["status"]) == (2, "queued")
    message = runner.started[f"{rid}-r2"]  # a new instance; the runner gets the run id as its thread
    assert f'[#{first["id"]}] section 1 "Market", on the text «grew fast»: By how much?' in message
    assert 'chart "sites"' in message and "reply_to_comment" in message
    assert {c["status"] for c in client.get(f"{path}/comments").json()} == {"sent"}
    assert client.patch(f"{path}/comments/{first['id']}", json={"body": "late"}).status_code == 409
    assert client.post(f"{path}/revise").status_code == 409  # not finished

    assert progress.reply_comment(rid, first["id"], "Added: +18% quarter on quarter.")
    progress.save_section(rid, 1, "Market", "Charging grew 18% in Flanders.")
    runner.states[f"{rid}-r2"] = RunState("completed")
    done = client.get(path).json()
    assert done["status"] == "completed"
    # the chart comment got no reply (and the definition's second section was never written)
    assert done["problems"] == ["1 of the 2 required sections were not written", "1 comment got no reply"]
    assert [v["version"] for v in client.get(f"{path}/versions").json()] == [1, 2]
    assert "grew fast" in client.get(f"{path}/versions/1").json()["report"]
    assert "grew 18%" in client.get(f"{path}/versions/2").json()["report"]
    assert client.post(f"{path}/comments?version=1", json=text).status_code == 409
    assert client.post(f"{path}/revise?version=1").json()["error"]["code"] == "stale_version"
    replies = {c["id"]: (c["status"], c["reply"]) for c in client.get(f"{path}/comments").json()}
    assert replies[first["id"]] == ("answered", "Added: +18% quarter on quarter.")

    assert client.delete(path).status_code == 204
    assert runner.purged == [rid, f"{rid}-r2"]  # every round's instance is purged


def test_the_watchdog_stops_a_round_that_works_too_long(client, runner, session_factory):
    definition = client.post("/api/definitions", json=DEFINITION).json()
    slow, waiting, answered = (client.post(f"/api/definitions/{definition['id']}/runs").json()["id"] for _ in range(3))
    with session_factory.begin() as s:
        for rid in (slow, waiting, answered):
            s.get_one(Run, rid).submitted_at = datetime.now(UTC) - timedelta(minutes=11)
        s.get_one(Run, waiting).status = "waiting"  # waiting for the user doesn't count
        s.add(RunEvent(run_id=answered, kind="answer", message="Flanders", worker="api"))  # an answer restarts it
    runner.states[waiting] = RunState("running", question_id="q1", question="Which region?")
    limits = Limits(total=6, per_user=6, max_minutes=10)

    runs.reconcile(session_factory, runner, limits)
    detail = client.get(f"/api/runs/{slow}").json()
    assert detail["status"] == "failed" and "watchdog" in detail["error"]
    assert runner.cancelled == [slow]  # its instance is terminated
    assert client.get(f"/api/runs/{waiting}").json()["status"] == "waiting"
    assert client.get(f"/api/runs/{answered}").json()["status"] != "failed"

    runs.reconcile(session_factory, runner, Limits(total=6, per_user=6, max_minutes=0))  # 0: off
    assert runner.cancelled == [slow]


@pytest.mark.parametrize("outcome", ["completed", "waiting", "cancelled"])
def test_watchdog_checks_scheduler_before_stopping(client, runner, run, session_factory, outcome):
    rid = run["id"]
    with session_factory.begin() as s:
        row = s.get_one(Run, rid)
        row.submitted_at = datetime.now(UTC) - timedelta(hours=1)
        row.status = "running"
        row.report = "Saved report"
    runner.states[rid] = (
        RunState("running", question_id="q", question="Where?") if outcome == "waiting" else RunState(outcome)
    )
    runs.reconcile(session_factory, runner, Limits(2, 1, 10))
    assert not runner.cancelled
    assert client.get("/api/runs").json()[0]["status"] == outcome
    if outcome == "completed":
        assert client.get(f"/api/runs/{rid}/versions/1").json()["report"] == "Saved report"


def test_completion_wins_watchdog_race(client, runner, run, session_factory, monkeypatch):
    rid = run["id"]
    with session_factory.begin() as s:
        s.get_one(Run, rid).submitted_at = datetime.now(UTC) - timedelta(hours=1)
    monkeypatch.setattr(runner, "cancel", lambda key: runner.states.update({key: RunState("completed")}))
    runs.reconcile(session_factory, runner, Limits(2, 1, 10))
    assert client.get("/api/runs").json()[0]["status"] == "completed"


def test_copy_failure_never_publishes_a_run(client, runner, session_factory, monkeypatch):
    definition = client.post("/api/definitions", json=DEFINITION).json()

    def fail_copy(session, run_id, documents):
        with session_factory() as concurrent:
            assert concurrent.get(Run, run_id) is None
            runs.admit(concurrent, runner, LIMITS)
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(runner, "put_sources", fail_copy)
    response = client.post(f"/api/definitions/{definition['id']}/runs", files={"files": ("brief.txt", b"test")})
    assert response.status_code == 502
    runs.reconcile(session_factory, runner, LIMITS)
    assert not runner.started
    assert client.get("/api/runs").json() == []


def test_duplicate_and_normalized_filenames_are_preserved(client, runner):
    definition = client.post("/api/definitions", json=DEFINITION).json()
    path = f"/api/definitions/{definition['id']}"
    for name in ("a!.txt", "a_.txt"):
        assert client.post(f"{path}/files", files={"file": (name, name.encode())}).status_code == 201
    result = client.post(f"{path}/runs", files=[("files", ("a_.txt", text)) for text in (b"one", b"two")])
    docs = runner.files[result.json()["id"]]
    assert set(docs.values()) == {"a!.txt", "a_.txt", "one", "two"}
    assert "/sources/a_.txt (4).md" in docs


@pytest.mark.parametrize("limits", [Limits(1, 5), Limits(5, 1)])
def test_resume_waits_for_capacity_and_precedes_new_work(client, runner, run, session_factory, limits):
    rid = run["id"]
    runner.states[rid] = RunState("running", question_id="q", question="Where?")
    client.get(f"/api/runs/{rid}")
    new = f"/api/definitions/{run['definition_id']}/runs"
    busy = client.post(new).json()["id"]
    with session_factory() as s:
        row = s.get_one(Run, rid)
        runs.answer(s, runner, row, "Gent", limits)
        assert runs.in_app_queue(row)
        assert not runner.answers
        assert row.pending_answer == "Gent"
        assert runs.working_since(s, row) is None
    with session_factory.begin() as s:
        s.add(Run(id="new", title="Next", status="queued", definition={}, pending_input="new"))
        s.get_one(Run, busy).status = "completed"
        s.execute(update(RunEvent).where(RunEvent.run_id == rid).values(at=datetime.now(UTC) - timedelta(hours=1)))
        s.get_one(Run, rid).submitted_at = datetime.now(UTC) - timedelta(hours=1)
    runs.reconcile(session_factory, runner, limits)
    runner.states[rid] = RunState("running")
    runs.reconcile(session_factory, runner, Limits(limits.total, limits.per_user, 1))
    assert runner.answers == [(rid, "q", "Gent")]
    assert "new" not in runner.started
    assert client.get(f"/api/runs/{rid}").json()["status"] == "running"


def test_cancel_queued_answer_terminates_existing_instance(client, runner, run, session_factory):
    rid = run["id"]
    runner.states[rid] = RunState("running", question_id="q", question="Where?")
    client.get(f"/api/runs/{rid}")
    with session_factory() as s:
        runs.answer(s, runner, s.get_one(Run, rid), "Gent", Limits(0, 0))
    assert client.post(f"/api/runs/{rid}/cancel").json()["status"] == "cancelled"
    runs.reconcile(session_factory, runner, LIMITS)
    assert runner.cancelled == [rid]
    assert runner.answers == []


def test_old_poll_cannot_complete_a_new_revision(client, runner, run, session_factory):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    Progress(session_factory).save_report(rid, "Title", "First")
    client.get(path)
    with session_factory() as s:
        old = s.get_one(Run, rid)
        runner.states[rid] = RunState("completed")
        client.get(path)
        client.post(f"{path}/comments", json={"target": "text", "body": "Change it"})
        client.post(f"{path}/revise")
        assert client.get(path).json()["status"] == "running"
        runs.refresh(s, runner, old)
        assert (old.version, old.status) == (2, "running")
        assert s.get(ReportVersion, (rid, 2)) is None


def test_delete_cancelled_queued_revision_purges_prior_history(client, runner, run, session_factory):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    Progress(session_factory).save_report(rid, "Title", "First")
    runner.states[rid] = RunState("completed")
    client.get(path)
    client.post(f"{path}/comments", json={"target": "text", "body": "Change it"})
    with session_factory() as s:
        runs.revise(s, runner, s.get_one(Run, rid), Limits(0, 0))
    assert client.post(f"{path}/cancel").json()["status"] == "cancelled"
    assert client.get(f"{path}/versions/1").json()["report"].endswith("First\n")
    assert client.delete(path).status_code == 204
    assert runner.purged == [rid]
    assert runner.deleted == [rid]


def test_chart_snapshot_survives_revision(client, runner, run, session_factory):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    progress = Progress(session_factory)
    progress.save_report(rid, "Title", "Summary")
    for version in (1, 2):
        spec = {
            "type": "hbar",
            "categories": ["Ghent", "Bruges"],
            "series": [{"name": "Sites", "values": [version, 0]}],
        }
        progress.save_chart(rid, "sites", spec)
        runner.states[rid if version == 1 else f"{rid}-r2"] = RunState("completed")
        assert client.get(path).json()["status"] == "completed"
        if version == 1:
            client.post(f"{path}/comments", json={"target": "chart", "body": "Change it"})
            client.post(f"{path}/revise")
    chart = f"{path}/charts/sites.svg"
    assert client.get(chart).headers["cache-control"] == "no-store"
    for version in (1, 2):
        assert f"Ghent: {version}</title>" in client.get(f"{chart}?version={version}").text


def test_resume_delivery_retried_after_interruption(client, runner, run, session_factory, monkeypatch):
    rid = run["id"]
    runner.states[rid] = RunState("running", question_id="q", question="Where?")
    client.get(f"/api/runs/{rid}")

    def unavailable(*args, **kwargs):
        raise RuntimeError("scheduler temporarily unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "answer", unavailable)
        response = client.post(f"/api/runs/{rid}/answer", json={"answer": "Gent"})
        assert response.status_code == 200
    runs.reconcile(session_factory, runner, LIMITS)
    runs.reconcile(session_factory, runner, LIMITS)
    assert runner.answers == [(rid, "q", "Gent")]


@pytest.mark.parametrize("operation", ["post", "patch", "delete"])
def test_comment_write_overtaken_by_revision(client, runner, run, session_factory, monkeypatch, operation):
    rid = run["id"]
    path = f"/api/runs/{rid}"
    Progress(session_factory).save_report(rid, "Title", "First")
    runner.states[rid] = RunState("completed")
    client.get(path)
    comment = client.post(f"{path}/comments", json={"target": "text", "body": "Original"}).json()
    lock = runs.lock_run

    def revise_first(session, row):
        # The request loaded version 1. Another session submits it before the write gets the lock.
        monkeypatch.setattr(runs, "lock_run", lock)
        with session_factory() as other:
            runs.revise(other, runner, other.get_one(Run, rid), LIMITS)
        lock(session, row)

    monkeypatch.setattr(runs, "lock_run", revise_first)
    url = f"{path}/comments" if operation == "post" else f"{path}/comments/{comment['id']}"
    response = client.request(operation, url, json={"target": "text", "body": "Late"})
    assert response.status_code == 409
    assert [(c["body"], c["status"]) for c in client.get(f"{path}/comments").json()] == [("Original", "sent")]


def test_a_failed_revision_can_be_retried(client, runner, run, session_factory):
    rid, path = run["id"], f"/api/runs/{run['id']}"
    progress = Progress(session_factory)
    progress.save_section(rid, 1, "Market", "Charging grew fast.")
    progress.save_report(rid, "EV", "- Growing")
    runner.states[rid] = RunState("completed")
    client.get(path)
    comment = client.post(
        f"{path}/comments", json={"section": 1, "target": "text", "quote": "fast", "body": "How fast?"}
    )
    assert client.post(f"{path}/retry-revision").status_code == 409  # nothing failed
    client.post(f"{path}/revise")
    runner.states[f"{rid}-r2"] = RunState("failed", "Stopped by the watchdog")
    assert client.get(path).json()["status"] == "failed"

    detail = client.post(f"{path}/retry-revision", params={"version": 2}).json()
    assert (detail["status"], detail["version"]) == ("queued", 2)
    message = runner.started[f"{rid}-r2-a2"]  # a new attempt of the same round
    assert "previous attempt at version 2 stopped" in message and "Stopped by the watchdog" in message
    assert f"[#{comment.json()['id']}]" in message
    assert [c["status"] for c in client.get(f"{path}/comments").json()] == ["sent"]

    progress.save_section(rid, 1, "Market", "Charging grew 18%.")
    runner.states[f"{rid}-r2-a2"] = RunState("completed")
    assert client.get(path).json()["status"] == "completed"
    assert "18%" in client.get(f"{path}/versions/2").json()["report"]
    assert client.delete(path).status_code == 204
    assert runner.purged == [rid, f"{rid}-r2", f"{rid}-r2-a2"]  # every attempt's instance


def test_a_comment_on_a_whole_section(client, runner, run, session_factory):
    rid, path = run["id"], f"/api/runs/{run['id']}"
    progress = Progress(session_factory)
    progress.save_section(rid, 2, "Customers", "Satisfaction rose.")
    progress.save_report(rid, "EV", "- Growing")
    runner.states[rid] = RunState("completed")
    client.get(path)
    body = {"section": 2, "target": "section", "target_ref": "2. Customers", "body": "Make this section shorter."}
    assert client.post(f"{path}/comments", json=body).status_code == 201
    client.post(f"{path}/revise")
    assert 'section 2 "Customers", as a whole: Make this section shorter.' in runner.started[f"{rid}-r2"]


def test_a_round_that_left_work_undone_completes_with_problems(client, runner, run, session_factory):
    """The scheduler only knows the agent stopped. A required section missing and the agent's own plan unfinished
    show up on the run and in the list, not only in the timeline."""
    rid = run["id"]
    progress = Progress(session_factory)
    progress.save_section(rid, 1, "Market size", "About 60,000 points.")
    progress.save_report(rid, "EV charging", "- Growing")
    todos = [{"content": "Market size", "status": "completed"}, {"content": "Risks", "status": "in_progress"}]
    progress.event(rid, "plan", "Plan updated: 1 of 2 done", {"todos": todos})

    runner.states[rid] = RunState("completed")
    detail = client.get(f"/api/runs/{rid}").json()

    assert detail["status"] == "completed"
    assert detail["problems"] == [
        "1 of the 2 required sections were not written",
        "1 of the 2 steps in the agent's plan were not finished",
    ]
    assert client.get("/api/runs").json()[0]["problems"] == detail["problems"]
