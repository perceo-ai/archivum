import base64
import json
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending
from archivum_v2.memory import Memory

PUBLIC = "http://localhost"
REDIRECT = "https://agent.example/callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def setup(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner = memory.issue_client("owner", "owner")["token"]
    app = create_app(memory, lambda text, candidates: [{"text": "The owner flies to Tokyo on 2027-01-10"}], worker=False, public_url=PUBLIC)
    return memory, owner, app


def register(client):
    response = client.post("/register", json={"client_name": "Instinct", "redirect_uris": [REDIRECT],
                                              "grant_types": ["authorization_code", "refresh_token"],
                                              "token_endpoint_auth_method": "none"})
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def start_authorization(client, client_id):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    response = client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                                                "code_challenge": challenge, "code_challenge_method": "S256",
                                                "state": "xyz", "resource": f"{PUBLIC}/mcp"}, follow_redirects=False)
    assert response.status_code == 302, response.text
    consent = urlparse(response.headers["location"])
    assert consent.path == "/oauth/consent"
    return parse_qs(consent.query)["request"][0], verifier


def approve(client, owner, client_id, **fields):
    request_id, verifier = start_authorization(client, client_id)
    page = client.get("/oauth/consent", params={"request": request_id})
    assert page.status_code == 200 and "Instinct" in page.text and "agent.example" in page.text
    response = client.post("/oauth/consent", data={"request": request_id, "owner_token": owner, "decision": "approve", **fields}, follow_redirects=False)
    assert response.status_code == 302
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["state"] == ["xyz"]
    tokens = client.post("/token", data={"grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
                                         "client_id": client_id, "code_verifier": verifier, "resource": f"{PUBLIC}/mcp"})
    assert tokens.status_code == 200, tokens.text
    return tokens.json()


def call(client, token, name, arguments):
    response = client.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return response


def payload(response):
    body = response.json()["result"]
    assert not body["isError"], body
    return json.loads(body["content"][0]["text"])


def test_discovery_points_agents_at_oauth(tmp_path):
    _, _, app = setup(tmp_path)
    with TestClient(app, base_url=PUBLIC) as client:
        unauthorized = client.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert unauthorized.status_code == 401
        assert "oauth-protected-resource" in unauthorized.headers["www-authenticate"]
        resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert resource["resource"] == f"{PUBLIC}/mcp"
        metadata = client.get("/.well-known/oauth-authorization-server").json()
        assert metadata["registration_endpoint"] == f"{PUBLIC}/register"
        assert client.get("/").status_code == 200  # owner console still served


def test_approved_agent_retains_recalls_and_briefs_but_cannot_correct(tmp_path):
    memory, owner, app = setup(tmp_path)
    with TestClient(app, base_url=PUBLIC) as client:
        tokens = approve(client, owner, register(client))
        listed = client.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"},
                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
        assert {tool["name"] for tool in listed["result"]["tools"]} == {"retain", "recall", "brief"}

        retained = payload(call(client, tokens["access_token"], "retain", {"text": "Booked JL1 to Tokyo for Jan 10"}))
        assert retained["status"] == "pending"
        source = memory.sources()[0]
        assert source["agent"] == "mcp:oauth: Instinct"
        process_pending(memory, app.state.extractor)
        recalled = payload(call(client, tokens["access_token"], "recall", {"query": "Tokyo"}))
        assert recalled["facts"][0]["text"] == "The owner flies to Tokyo on 2027-01-10"
        brief = payload(call(client, tokens["access_token"], "brief", {}))
        assert "Tokyo" in brief["text"]
        assert any(c["label"] == "oauth: Instinct" and c["role"] == "agent" for c in memory.clients())


def test_oauth_approval_preserves_the_approving_owner_scope(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    company_owner = memory.issue_client("company owner", "owner", scope_id="company")["token"]
    private = memory.capture("manual", "private", "Private Tokyo note")
    memory.apply(private, [{"text": "Private Tokyo phrase"}])
    company = memory.capture("manual", "company", "Company Tokyo note", scope_id="company")
    memory.apply(company, [{"text": "Company Tokyo phrase"}], scope_id="company")
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC)
    with TestClient(app, base_url=PUBLIC) as client:
        tokens = approve(client, company_owner, register(client))
        agent = next(c for c in memory.clients(scope_id="company") if c["label"] == "oauth: Instinct")
        assert agent["scope_id"] == "company"
        recalled = payload(call(client, tokens["access_token"], "recall", {"query": "Tokyo"}))
        assert [fact["text"] for fact in recalled["facts"]] == ["Company Tokyo phrase"]


def test_oauth_approval_and_retain_use_the_approving_user(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_user("bob", "Bob", workspace_role="admin")
    bob_owner = memory.issue_client("bob owner", "owner", scope_id="private:bob", user_id="bob")["token"]
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC)
    with TestClient(app, base_url=PUBLIC) as client:
        tokens = approve(client, bob_owner, register(client))
        agent = next(c for c in memory.clients(scope_id="private:bob") if c["label"] == "oauth: Instinct")
        assert agent["scope_id"] == "private:bob"
        assert agent["user_id"] == "bob"

        retained = payload(call(client, tokens["access_token"], "retain", {"text": "Bob private note"}))
        source = memory.source(retained["id"], scope_id="private:bob")
        assert source["author_id"] == "bob"
        assert source["client_id"] == agent["id"]

        memory.upsert_user("bob", "Bob", state="disabled", workspace_role="admin")
        assert call(client, tokens["access_token"], "brief", {}).status_code == 401


def test_refresh_rotates_and_owner_revocation_cuts_access(tmp_path):
    memory, owner, app = setup(tmp_path)
    with TestClient(app, base_url=PUBLIC) as client:
        client_id = register(client)
        tokens = approve(client, owner, client_id)
        refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
        renewed = client.post("/token", data=refresh)
        assert renewed.status_code == 200, renewed.text
        assert client.post("/token", data=refresh).status_code == 400  # a refresh token works once
        access = renewed.json()["access_token"]
        assert call(client, access, "brief", {}).status_code == 200

        agent = next(c for c in memory.clients() if c["label"] == "oauth: Instinct")
        assert client.post(f"/v1/clients/{agent['id']}/revoke", headers={"Authorization": f"Bearer {owner}"}).status_code == 204
        assert call(client, access, "brief", {}).status_code == 401
        assert client.post("/token", data={**refresh, "refresh_token": renewed.json()["refresh_token"]}).status_code == 400


def test_consent_requires_the_owner_token_and_codes_work_once(tmp_path):
    memory, owner, app = setup(tmp_path)
    agent_token = memory.issue_client("laptop", "agent")["token"]
    with TestClient(app, base_url=PUBLIC) as client:
        client_id = register(client)
        request_id, verifier = start_authorization(client, client_id)
        for wrong in ("", "nope", agent_token):
            rejected = client.post("/oauth/consent", data={"request": request_id, "owner_token": wrong, "decision": "approve"}, follow_redirects=False)
            assert rejected.status_code == 401
        approved = client.post("/oauth/consent", data={"request": request_id, "owner_token": owner, "decision": "approve"}, follow_redirects=False)
        code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
        # The request is consumed: it cannot be approved again.
        assert client.post("/oauth/consent", data={"request": request_id, "owner_token": owner, "decision": "approve"}).status_code == 404
        exchange = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": client_id, "code_verifier": verifier}
        assert client.post("/token", data={**exchange, "code_verifier": "wrong" * 10}).status_code == 400
        assert client.post("/token", data=exchange).status_code == 200
        assert client.post("/token", data=exchange).status_code == 400


def test_deny_returns_access_denied_without_creating_a_client(tmp_path):
    memory, _, app = setup(tmp_path)
    with TestClient(app, base_url=PUBLIC) as client:
        request_id, _ = start_authorization(client, register(client))
        denied = client.post("/oauth/consent", data={"request": request_id, "decision": "deny"}, follow_redirects=False)
        assert parse_qs(urlparse(denied.headers["location"]).query)["error"] == ["access_denied"]
        assert [c["label"] for c in memory.clients()] == ["owner"]


def test_without_public_url_there_is_no_remote_endpoint(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    app = create_app(memory, lambda text, candidates: [], worker=False)
    with TestClient(app) as client:
        assert client.post("/mcp", json={}).status_code in (404, 405)
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404
