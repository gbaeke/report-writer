DEFINITION = {
    "name": "Weekly brief",
    "report_type": "Briefing",
    "topic": "What changed in our platform this week",
    "sections": ["Highlights", "  ", "Risks"],
}


def test_create_list_update_delete(client):
    created = client.post("/api/definitions", json=DEFINITION)
    assert created.status_code == 201
    d = created.json()
    assert d["sections"] == ["Highlights", "Risks"]  # blank sections are dropped
    assert d["length_words"] == 1200
    assert d["allow_questions"] is True

    assert [x["name"] for x in client.get("/api/definitions").json()] == ["Weekly brief"]

    updated = client.put(f"/api/definitions/{d['id']}", json={**DEFINITION, "allow_questions": False})
    assert updated.json()["allow_questions"] is False

    assert client.delete(f"/api/definitions/{d['id']}").status_code == 204
    assert client.get(f"/api/definitions/{d['id']}").status_code == 404


def test_validation_uses_the_error_shape(client):
    res = client.post("/api/definitions", json={**DEFINITION, "length_words": 50})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "invalid"
