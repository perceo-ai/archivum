"""The owner can grant, see and withdraw company access, and cannot get a private token by mistake."""
import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory

REPO = "github.com/hexera/project-a"


class Admin:
    def __init__(self, path):
        self.memory = Memory(path / "brain.sqlite")
        self.owner = self.memory.issue_client("owner", "owner")
        self.serve(True)
        for user in ("alice", "bob"):
            self.memory.upsert_user(user, user.title())
        self.memory.upsert_project("project-a", "Project A")
        self.memory.map_repo(REPO, "project-a")

    def serve(self, enabled):
        self.http = TestClient(create_app(self.memory, lambda text, candidates: [], worker=False, company_capture_enabled=enabled))

    def call(self, method, path, client=None, **options):
        return self.http.request(method, path, headers={"Authorization": f"Bearer {(client or self.owner)['token']}"}, **options)

    def issue(self, user="bob", **extra):
        return self.call("POST", "/v1/company/clients", json={"label": f"{user} laptop", "user": user, **extra})


@pytest.fixture
def admin(tmp_path):
    return Admin(tmp_path)


def test_a_company_credential_is_company_only_and_belongs_to_its_user(admin):
    response = admin.issue()
    assert response.status_code == 201
    principal = admin.memory.authenticate(response.json()["token"])
    assert (principal["scope_id"], principal["user_id"], principal["role"], principal["permitted_audiences"]) == ("company", "bob", "agent", ["company"])


def test_company_credentials_are_listed_without_tokens_and_can_be_revoked(admin):
    bob = admin.issue().json()
    [listed] = admin.call("GET", "/v1/company/clients").json()
    assert (listed["id"], listed["user_id"], listed["revoked_at"]) == (bob["id"], "bob", None)
    assert "token" not in listed
    assert admin.call("GET", "/v1/facts", bob).status_code == 200
    assert admin.call("POST", f"/v1/company/clients/{bob['id']}/revoke").status_code == 204
    assert admin.call("GET", "/v1/facts", bob).status_code == 401
    assert admin.call("GET", "/v1/company/clients").json()[0]["revoked_at"]
    assert admin.call("POST", f"/v1/company/clients/{bob['id']}/revoke").status_code == 404
    assert admin.call("POST", f"/v1/company/clients/{admin.owner['id']}/revoke").status_code == 404


def test_access_can_be_withdrawn_but_not_granted_while_sharing_is_off(admin):
    bob = admin.issue().json()
    admin.serve(False)
    assert admin.issue("alice").status_code == 404
    assert len(admin.call("GET", "/v1/company/clients").json()) == 1
    assert admin.call("POST", f"/v1/company/clients/{bob['id']}/revoke").status_code == 204


def test_no_credential_for_unknown_disabled_or_owner_users(admin):
    admin.memory.upsert_user("bob", "Bob", state="disabled")
    for user in ("nobody", "bob", "owner"):
        assert admin.issue(user).status_code == 422
    assert admin.call("GET", "/v1/company/clients").json() == []


@pytest.mark.parametrize("extra", [{"scope_id": "company"}, {"user_id": "bob"}, {"user": "bob"}, {"permitted_audiences": ["company"]}])
def test_the_private_route_refuses_a_company_request_instead_of_issuing_a_private_token(admin, extra):
    before = len(admin.memory.clients())
    assert admin.call("POST", "/v1/clients", json={"label": "bob laptop", "role": "agent", **extra}).status_code == 422
    assert len(admin.memory.clients()) == before


@pytest.mark.parametrize("extra", [{"scope_id": "private:owner"}, {"role": "owner"}])
def test_the_company_route_cannot_be_asked_for_more(admin, extra):
    assert admin.issue(**extra).status_code == 422


def test_only_the_private_owner_manages_company_access(admin):
    bob = admin.issue().json()
    agent = admin.memory.issue_client("agent", "agent")
    company_owner = admin.memory.issue_client("alice", "owner", scope_id="company", user_id="alice")
    for client in (bob, agent, company_owner):
        assert admin.call("GET", "/v1/company/clients", client).status_code == 403
        assert admin.call("POST", "/v1/company/clients", client, json={"label": "x", "user": "bob"}).status_code == 403
        assert admin.call("POST", f"/v1/company/clients/{bob['id']}/revoke", client).status_code == 403
        assert admin.call("DELETE", "/v1/company/repo-mappings", client, params={"repo": REPO}).status_code == 403


def test_removing_a_mapping_stops_capture_and_drops_open_turns(admin):
    alice = admin.issue("alice").json()
    turn = {"agent": "claude", "session_id": "s", "repo_id": REPO}
    turn["session"] = admin.call("POST", "/v1/company/sessions", alice, json=turn).json()["session"]
    ticket = admin.call("POST", "/v1/company/turns", alice, json=turn).json()["turn"]
    assert admin.call("DELETE", "/v1/company/repo-mappings", params={"repo": f"https://{REPO}.git"}).status_code == 204
    assert admin.call("GET", "/v1/company/repo-mappings").json() == []
    assert admin.call("POST", "/v1/company/turns", alice, json=turn).status_code == 403
    admin.memory.map_repo(REPO, "project-a")
    assert admin.call("POST", "/v1/company/turns", alice, json=turn).status_code == 403  # nor may the same session go on
    late = {**turn, "external_id": "x", "text": "late", "turn": ticket}
    assert admin.call("POST", "/v1/sources", alice, json=late).status_code == 403
    assert admin.call("DELETE", "/v1/company/repo-mappings", params={"repo": "github.com/hexera/unknown"}).status_code == 404
    assert admin.call("DELETE", "/v1/company/repo-mappings", params={"repo": "project-a"}).status_code == 404


def test_the_pause_blocks_company_corrections_and_leaves_private_ones(admin):
    alice = admin.issue("alice").json()
    for scope in ("company", "private:owner"):
        source = admin.memory.capture("manual", scope, "seed", scope_id=scope)
        admin.memory.apply(source, [{"text": "Retry limit is 3", "topic": "project:queue:retry"}], scope_id=scope)
    shared, private = (admin.memory.recall("retry", scope_id=scope)[0]["id"] for scope in ("company", "private:owner"))
    fix = {"json": {"text": "Retry limit is 5"}}
    admin.call("POST", "/v1/company/capture-pause", json={"paused": True})
    assert admin.call("POST", f"/v1/facts/{shared}/correct", alice, **fix).status_code == 403
    assert admin.call("POST", f"/v1/facts/{private}/correct", **fix).status_code == 200
    admin.call("POST", "/v1/company/capture-pause", json={"paused": False})
    assert admin.call("POST", f"/v1/facts/{shared}/correct", alice, **fix).status_code == 200


def contents(admin):
    with admin.memory.connect() as database:
        return [[tuple(row) for row in database.execute(f"SELECT * FROM {table}")] for table in ("users", "projects", "repo_mappings", "clients", "company_settings")]


def browser(admin):
    """A signed-in browser whose last check of the owner is too old."""
    http = TestClient(create_app(admin.memory, lambda text, candidates: [], worker=False, public_url="https://archivum.example", company_capture_enabled=True),
                      base_url="https://archivum.example", headers={"Origin": "https://archivum.example"})
    assert http.post("/v1/session", json={"token": admin.owner["token"]}).status_code == 200
    with admin.memory.connect() as database:
        database.execute("UPDATE web_sessions SET verified_at = 0")
    return http


@pytest.mark.parametrize("path, body", [
    ("/v1/company/clients", {"label": "bob laptop", "user": "bob"}),
    ("/v1/company/users", {"handle": "carol", "display_name": "Carol"}),
    ("/v1/company/users", {"handle": "bob", "display_name": "Bob", "state": "active"}),
    ("/v1/company/projects", {"slug": "project-b", "label": "Project B"}),
    ("/v1/company/repo-mappings", {"repo": "github.com/hexera/other", "project": "project-a"}),
    ("/v1/company/capture-pause", {"paused": False}),
])
def test_widening_company_access_from_a_browser_needs_a_recent_check(admin, path, body):
    admin.memory.set_company_capture_paused(True)
    http, before = browser(admin), contents(admin)
    refused = http.post(path, json=body)
    assert refused.status_code == 403 and refused.headers["x-archivum-verify"] == "1"
    assert contents(admin) == before
    assert http.post("/v1/session/verify", json={"token": admin.owner["token"]}).status_code == 200
    assert http.post(path, json=body).is_success


def test_a_signed_in_browser_can_always_withdraw_company_access(admin):
    bob, http = admin.issue().json(), browser(admin)
    assert http.post("/v1/company/capture-pause", json={"paused": True}).json() == {"paused": True}
    assert http.post("/v1/company/users", json={"handle": "alice", "display_name": "Alice", "state": "disabled"}).json()["state"] == "disabled"
    assert http.post(f"/v1/company/clients/{bob['id']}/revoke").status_code == 204
    assert http.delete("/v1/company/repo-mappings", params={"repo": REPO}).status_code == 204
    assert [listed["id"] for listed in http.get("/v1/company/clients").json()] == [bob["id"]]
