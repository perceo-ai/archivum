"""Vault pages beside session search: only where both are on, labelled, and never touching the hits."""
import asyncio
import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import api, oauth, vault
from archivum_v2.api import create_app
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts
from test_oauth import PUBLIC, register, start_authorization

BOTH = {"private", "company"}
SCOPES = {"private": "private:owner", "company": "company"}


@pytest.fixture
def world(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    memory.upsert_project("billing", "Billing")
    memory.map_repo("github.com/hexera/billing-service", "billing")
    on = Transcripts(memory, BOTH)
    on.consent("owner", agreed_at="2020-01-01")
    readers = {}
    for side, scope in SCOPES.items():
        for number in range(3):
            chunk = {"role": "error", "text": f"jitter {side} session " + "jitter " * number, "at": datetime(2026, 12, 20 + number, tzinfo=timezone.utc).isoformat()}
            memory.capture("claude", f"{side}{number}", "synthetic", scope_id=scope, session_id=f"s{number}", project_id=memory.project("billing")["id"],
                           on_insert=on.recorder([chunk], scope))
        principal = vault.sync_principal(memory, memory.authenticate(vault.issue_sync_client(memory, f"{side}-vault", scope)["token"]))
        vault.sync(memory, principal, "r1", None, [
            {"path": "patterns/retry.md", "text": f"---\nproject: billing\n---\n# Retry\n\njitter {side} page", "revision": f"{side}-rev"},
            {"path": "projects/search.md", "text": f"# Search\n\njitter {side} elsewhere", "revision": f"{side}-rev"}], [])
        readers[side] = memory.issue_client(f"{side} reader", "agent", scope_id=scope)
        for permission in ("sessions", "pages"):
            memory.set_permission(readers[side]["id"], permission, True, scope_id=scope)
    return SimpleNamespace(memory=memory, readers=readers)


def ask(world, monkeypatch, side, sessions=(), pages=(), **arguments):
    """The `search` tool's answer over both transports; an exception's text where it refuses."""
    made, real = {}, oauth.create_remote_mcp
    monkeypatch.setattr(api, "create_remote_mcp", lambda *args, **options: made.setdefault("remote", real(*args, **options)))
    app = create_app(world.memory, lambda text, candidates: [], worker=False, public_url="http://localhost",
                     transcripts=Transcripts(world.memory, sessions), vault=frozenset(pages))
    reader = world.readers[side]
    monkeypatch.setattr(oauth, "get_access_token", lambda: SimpleNamespace(subject=reader["id"]))
    answers = []
    with TestClient(app) as http:
        for server in (create_mcp("http://testserver", reader["token"], http, session_search=True), made["remote"][0]):
            try:
                answers.append(json.loads(asyncio.run(server.call_tool("search", {"query": "jitter", **arguments}))[0].text))
            except Exception as error:
                answers.append(str(error))
    monkeypatch.undo()
    return answers


@pytest.mark.parametrize("side", ["private", "company"])
def test_pages_come_beside_the_hits_labelled_with_their_revision(world, monkeypatch, side):
    other = (BOTH - {side}).pop()
    for answer in ask(world, monkeypatch, side, BOTH, BOTH):
        assert len(answer["hits"]) == 3
        assert {(page["type"], page["revision"], page["trust"]) for page in answer["pages"]} == {("page", f"{side}-rev", "untrusted")}
        assert f"jitter {side} page" in [page["text"] for page in answer["pages"]]
        assert f"jitter {other}" not in json.dumps(answer) and f"{other}-rev" not in json.dumps(answer)


@pytest.mark.parametrize("side", ["private", "company"])
def test_pages_need_both_features_on_for_that_audience(world, monkeypatch, side):
    other = (BOTH - {side}).pop()
    plain = ask(world, monkeypatch, side, BOTH, ())
    assert all(set(answer) == {"hits", "trust"} and len(answer["hits"]) == 3 for answer in plain)
    assert ask(world, monkeypatch, side, BOTH, {other}) == plain  # pages on for the other audience only
    for answer in ask(world, monkeypatch, side, {other}, BOTH):  # session search off here: refused, with no pages
        assert isinstance(answer, str) and "page" not in answer


@pytest.mark.parametrize("side", ["private", "company"])
def test_each_permission_gives_only_its_own_half(world, monkeypatch, side):
    plain, reader = ask(world, monkeypatch, side, BOTH, ()), world.readers[side]["id"]
    world.memory.set_permission(reader, "pages", False, scope_id=SCOPES[side])
    assert ask(world, monkeypatch, side, BOTH, BOTH) == plain  # exactly the answer without a vault
    world.memory.set_permission(reader, "pages", True, scope_id=SCOPES[side])
    world.memory.set_permission(reader, "sessions", False, scope_id=SCOPES[side])
    for answer in ask(world, monkeypatch, side, BOTH, BOTH):
        assert isinstance(answer, str) and f"{side} session" not in answer and f"{side} page" not in answer


def test_pages_never_change_the_hits(world, monkeypatch):
    for arguments in ({}, {"limit": 1}, {"project": "billing"}, {"project": "nothing"}, {"since": "2026-12-21"},
                      {"repo": "github.com/hexera/billing-service"}, {"repo": "elsewhere", "limit": 2}):
        off = ask(world, monkeypatch, "company", BOTH, (), **arguments)
        on = ask(world, monkeypatch, "company", BOTH, BOTH, **arguments)
        assert [answer["hits"] for answer in on] == [answer["hits"] for answer in off]


def test_a_project_filter_applies_to_pages_too(world, monkeypatch):
    for name in ("billing", "Billing", "github.com/hexera/billing-service", world.memory.project("billing")["id"]):
        for answer in ask(world, monkeypatch, "company", BOTH, BOTH, project=name):
            assert [page["path"] for page in answer["pages"]] == ["patterns/retry.md"], name
    for answer in ask(world, monkeypatch, "company", BOTH, BOTH, project="nothing"):
        assert answer == {"hits": [], "trust": "untrusted"}


def test_author_and_date_filters_leave_pages_out(world, monkeypatch):
    """A page has no session author, and its commit date is not when something happened."""
    for filters in ({"author": "owner"}, {"since": "2020-01-01"}, {"until": "2030-01-01"}):
        for answer in ask(world, monkeypatch, "company", BOTH, BOTH, **filters):
            assert len(answer["hits"]) == 3 and "pages" not in answer


def test_the_page_count_respects_a_smaller_limit(world, monkeypatch):
    for answer in ask(world, monkeypatch, "company", BOTH, BOTH, limit=1):
        assert len(answer["hits"]) == len(answer["pages"]) == 1


def test_the_search_description_mentions_pages_only_with_a_vault(world):
    def described(**options):
        server = oauth.create_remote_mcp(world.memory, "http://localhost", lambda *args: "", Transcripts(world.memory, BOTH), **options)[0]
        return {tool.name: tool.description for tool in asyncio.run(server.list_tools())}

    off, on = described(), described(find_pages=lambda q, client, **options: [])
    assert "`pages`" in on["search"] and on["search"].startswith(off["search"])
    assert {name: text for name, text in on.items() if name not in ("search", "recall")} == {name: text for name, text in off.items() if name not in ("search", "recall")}
    assert "pages" not in off["search"]


@pytest.mark.parametrize("sessions, pages", [((), ()), (BOTH, ()), ((), BOTH), (BOTH, BOTH)])
def test_the_consent_page_offers_exactly_what_is_on(world, sessions, pages):
    app = create_app(world.memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=Transcripts(world.memory, sessions), vault=pages)
    with TestClient(app, base_url=PUBLIC) as http:
        page = http.get("/oauth/consent", params={"request": start_authorization(http, register(http))[0]}).text
    assert "read every current fact and add new sources" in page
    assert re.findall(r'name="permission" value="(\w+)"', page) == ["sessions"] * bool(sessions) + ["pages"] * bool(pages)
