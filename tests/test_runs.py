"""The run lifecycle through the API, with a fake runner standing in for Durable Task."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, update

from report_writer.durable import RunState
from report_writer.models import RunEvent
from report_writer.runs import brief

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
    assert [(e["kind"], e["message"]) for e in detail["events"][-2:]] == [
        ("warning", "The agent finished without assembling the report"),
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
