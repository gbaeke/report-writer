"""Sign-in with Entra ID (a fake Entra), and who sees what: own runs for users, everything for admins."""

import json
import time
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr

from report_writer.api.app import create_app
from report_writer.auth import AuthError, MsalEntra, _fernet, session_for
from report_writer.config import settings_without_env_file

TENANT = "tenant-1"
ALICE = {"oid": "oid-alice", "tid": TENANT, "name": "Alice", "preferred_username": "alice@example.com"}
BOB = {"oid": "oid-bob", "tid": TENANT, "name": "Bob", "preferred_username": "bob@example.com"}
ADMIN = {
    "oid": "oid-admin",
    "tid": TENANT,
    "name": "Admin",
    "preferred_username": "admin@example.com",
    "roles": ["Reports.Admin"],
}
DEFINITION = {"name": "Brief", "report_type": "Briefing", "topic": "Anything"}


class FakeEntra:
    def __init__(self) -> None:
        self.claims: dict[str, Any] = ALICE
        self.redirect_uri = ""

    def start(self, redirect_uri: str) -> tuple[str, dict[str, Any]]:
        self.redirect_uri = redirect_uri
        return "https://login.example/authorize?state=s1", {"state": "s1", "code_verifier": "v"}

    def finish(self, flow: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        if params.get("state") != flow["state"] or params.get("code") == "bad":
            raise AuthError("invalid_grant: the code is not valid")
        return self.claims

    def logout_url(self, return_to: str) -> str:
        return f"https://login.example/logout?post_logout_redirect_uri={return_to}"


@pytest.fixture
def auth_settings(settings):
    return settings.model_copy(
        update={
            "entra_tenant_id": TENANT,
            "entra_client_id": "client-1",
            "entra_client_secret": SecretStr("secret"),
            "session_secret": SecretStr("a long random session secret for tests"),
            "demo_mode": True,
        }
    )


@pytest.fixture
def entra() -> FakeEntra:
    return FakeEntra()


@pytest.fixture
def app_client(auth_settings, runner, entra):
    with TestClient(create_app(auth_settings, runner=runner, entra=entra)) as c:
        yield c


def as_user(client: TestClient, settings, claims: dict[str, Any]) -> TestClient:
    client.cookies.set("rw_session", session_for(settings, claims))
    return client


def test_signed_out_api_is_401_and_pages_go_to_sign_in(app_client):
    res = app_client.get("/api/runs")
    assert (res.status_code, res.json()["error"]["code"]) == (401, "unauthenticated")
    page = app_client.get("/runs/run-1?tab=x", follow_redirects=False)
    assert (page.status_code, page.headers["location"]) == (303, "/auth/login?next=/runs/run-1%3Ftab%3Dx")
    assert app_client.get("/api/health").status_code == 200  # the probe stays open


def test_sign_in_round_trip(app_client, entra):
    login = app_client.get("/auth/login?next=/definitions", follow_redirects=False)
    assert login.headers["location"].startswith("https://login.example/authorize")
    assert entra.redirect_uri == "http://testserver/auth/callback"
    assert "rw_auth_flow" in login.headers["set-cookie"]
    assert "HttpOnly" in login.headers["set-cookie"]

    back = app_client.get("/auth/callback?code=c&state=s1", follow_redirects=False)
    assert (back.status_code, back.headers["location"]) == (303, "/definitions")
    cookie = back.headers["set-cookie"]
    assert "rw_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie

    me = app_client.get("/api/me").json()
    assert me == {
        "auth_enabled": True,
        "user": {
            "id": "oid-alice",
            "tenant_id": TENANT,
            "name": "Alice",
            "username": "alice@example.com",
            "is_admin": False,
        },
    }


def test_the_session_holds_no_readable_claims(auth_settings):
    token = session_for(auth_settings, ALICE)
    assert "alice" not in token.lower()  # encrypted, not just signed
    assert json.loads(_fernet(auth_settings).decrypt(token.encode()))["oid"] == "oid-alice"


def test_callback_refuses_what_it_should(app_client, entra):
    assert app_client.get("/auth/callback?code=c&state=s1", follow_redirects=False).headers["location"] == (
        "/auth/login"
    )  # no flow cookie: an old or foreign link

    app_client.get("/auth/login", follow_redirects=False)
    assert app_client.get("/auth/callback?code=c&state=other", follow_redirects=False).status_code == 400  # state
    assert app_client.get("/auth/callback?error=access_denied", follow_redirects=False).status_code == 400

    entra.claims = {**ALICE, "tid": "another-tenant"}
    assert app_client.get("/auth/callback?code=c&state=s1", follow_redirects=False).status_code == 403
    assert app_client.get("/api/me").status_code == 401


@pytest.mark.parametrize("target", ["//evil.example/x", "https://evil.example", "/\\evil.example"])
def test_next_stays_on_this_site(app_client, target):
    app_client.get(f"/auth/login?next={target}", follow_redirects=False)
    assert app_client.get("/auth/callback?code=c&state=s1", follow_redirects=False).headers["location"] == "/"


def test_forged_foreign_or_expired_sessions_are_refused(app_client, auth_settings):
    app_client.cookies.set("rw_session", "not-a-session")
    assert app_client.get("/api/me").status_code == 401

    other = auth_settings.model_copy(update={"session_secret": SecretStr("another secret")})
    app_client.cookies.set("rw_session", session_for(other, ALICE))
    assert app_client.get("/api/me").status_code == 401

    payload = json.dumps({"oid": "oid-alice", "tid": TENANT, "name": "Alice", "username": "", "roles": []})
    old: Fernet = _fernet(auth_settings)
    expired = old.encrypt_at_time(payload.encode(), int(time.time()) - 9 * 3600).decode()  # SESSION_HOURS is 8
    app_client.cookies.set("rw_session", expired)
    assert app_client.get("/api/me").status_code == 401


def test_cross_site_changes_are_refused(app_client, auth_settings):
    as_user(app_client, auth_settings, ADMIN)
    evil = app_client.post("/api/definitions", json=DEFINITION, headers={"Origin": "https://evil.example"})
    assert (evil.status_code, evil.json()["error"]["code"]) == (403, "forbidden")
    ok = app_client.post("/api/definitions", json=DEFINITION, headers={"Origin": "http://testserver"})
    assert ok.status_code == 201


def test_users_see_their_own_runs_and_admins_see_all(app_client, auth_settings):
    definition = as_user(app_client, auth_settings, ADMIN).post("/api/definitions", json=DEFINITION).json()
    start = f"/api/definitions/{definition['id']}/runs"
    alice_run = as_user(app_client, auth_settings, ALICE).post(start).json()
    bob_run = as_user(app_client, auth_settings, BOB).post(start).json()

    assert [r["id"] for r in app_client.get("/api/runs").json()] == [bob_run["id"]]  # Bob is signed in now
    for method, path in [
        ("get", f"/api/runs/{alice_run['id']}"),
        ("post", f"/api/runs/{alice_run['id']}/cancel"),
        ("delete", f"/api/runs/{alice_run['id']}"),
    ]:
        res = app_client.request(method, path)
        assert (res.status_code, res.json()["error"]["code"]) == (404, "not_found")  # not even "it exists"
    res = app_client.post(f"/api/runs/{alice_run['id']}/answer", json={"answer": "x"})
    assert res.status_code == 404

    admin_view = as_user(app_client, auth_settings, ADMIN).get("/api/runs").json()
    assert {(r["id"], r["owner_name"]) for r in admin_view} == {(alice_run["id"], "Alice"), (bob_run["id"], "Bob")}
    assert app_client.get(f"/api/runs/{alice_run['id']}").status_code == 200


def test_only_admins_change_definitions_but_everyone_starts_them(app_client, auth_settings):
    definition = as_user(app_client, auth_settings, ADMIN).post("/api/definitions", json=DEFINITION).json()

    as_user(app_client, auth_settings, ALICE)
    assert app_client.post("/api/definitions", json=DEFINITION).status_code == 403
    assert app_client.put(f"/api/definitions/{definition['id']}", json=DEFINITION).status_code == 403
    assert app_client.delete(f"/api/definitions/{definition['id']}").status_code == 403
    assert len(app_client.get("/api/definitions").json()) == 1
    run = app_client.post(f"/api/definitions/{definition['id']}/runs")
    assert run.status_code == 201

    kill = app_client.post(f"/api/runs/{run.json()['id']}/kill-worker")  # demo button: admins only
    assert kill.status_code == 403


def test_sign_out_ends_both_sessions(app_client, auth_settings):
    as_user(app_client, auth_settings, ALICE)
    res = app_client.get("/auth/logout", follow_redirects=False)
    assert res.headers["location"] == (
        "https://login.example/logout?post_logout_redirect_uri=http://testserver/auth/signed-out"
    )
    assert 'rw_session=""' in res.headers["set-cookie"]
    assert app_client.get("/auth/signed-out").status_code == 200


def test_sign_in_off_is_one_demo_user_who_sees_everything(client):
    assert client.get("/api/me").json()["user"]["is_admin"] is True
    assert client.get("/api/me").json()["auth_enabled"] is False


def test_msal_state_mismatch_returns_safe_error(app_client, auth_settings, entra, monkeypatch):
    app_client.get("/auth/login", follow_redirects=False)

    class InvalidFlow:
        def acquire_token_by_auth_code_flow(self, flow, params):
            raise ValueError("state mismatch: private-state")

    provider = MsalEntra(auth_settings)
    monkeypatch.setattr(provider, "_app", InvalidFlow)
    monkeypatch.setattr(entra, "finish", provider.finish)
    response = app_client.get("/auth/callback?code=c&state=other", follow_redirects=False)
    assert response.status_code == 400
    assert "private-state" not in response.text
    assert app_client.get("/api/me").status_code == 401


def test_on_azure_the_managed_identity_replaces_the_client_secret(monkeypatch):
    signed_in = {"ENTRA_TENANT_ID": TENANT, "ENTRA_CLIENT_ID": "client-1", "SESSION_SECRET": "s"}
    with pytest.raises(ValueError, match="ENTRA_CLIENT_SECRET"):
        settings_without_env_file(**{k.lower(): v for k, v in signed_in.items()})

    class FakeCredential:  # azure.identity's, on Azure the managed identity
        def get_token(self, scope: str) -> Any:
            assert scope == "api://AzureADTokenExchange/.default"
            return type("Token", (), {"token": "mi-token"})()

    monkeypatch.setattr("azure.identity.DefaultAzureCredential", FakeCredential)
    settings = settings_without_env_file(**{k.lower(): v for k, v in signed_in.items()}, entra_managed_identity=True)
    credential = MsalEntra(settings)._credential()
    assert credential["client_assertion"]() == "mi-token"  # asked for each token request, so it never goes stale
