"""One acceptance test for each Phase 1 "Ship when" line of the company brain plan.

Text gets in through real hook processes and comes out through a real server on localhost.
Extraction runs the real extractor against a fake provider. All data is synthetic.
"""
import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import zlib

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from archivum_v2 import backup
from archivum_v2.api import worker_cycle
from archivum_v2.extraction import Extractor
from archivum_v2.memory import Memory
from company_world import Company, FakeProvider, Session, old_package, serving
from test_oauth import PUBLIC, approve, call, payload, register


class WordVectors:
    """Synthetic embeddings: texts sharing words are close."""
    model = "synthetic"

    def __call__(self, texts, timeout=None):
        vectors = [[0.01] * 64 for _ in texts]
        for vector, text in zip(vectors, texts):
            for word in re.findall(r"\w+", text.lower()):
                vector[zlib.crc32(word.encode()) % 64] += 1.0
        return vectors


def said(source):
    """The fake model: every `FACT topic | text | date` line in a transcript becomes that fact.

    With `| replaces <id>` added, the model also says it replaces that existing fact."""
    found = re.findall(r"FACT (\S+) \| (.+?) \| (\S+)(?: \| replaces (\w+))?", source)
    return [{"text": text, "topic": topic, "occurred_at": day, "subject": "shared", "supersedes": replaces or None} for topic, text, day, replaces in found]


class World(Company):
    def serve(self):
        self.provider = FakeProvider(said)
        self.memory.attach_embedder(WordVectors())
        return serving(self.app(company_provider_approved=True, public_url=PUBLIC))

    def extract(self):
        extractor = Extractor(self.provider.url, "synthetic", "synthetic")
        worker_cycle(self.memory, extractor, company_provider_approved=True)

    def share(self, user, project, *facts):
        """A company session in which `user` states facts while working on `project`."""
        name = f"{user}-{project}-{len(self.stored())}"
        Session(self, name, user, project).open().turn("\n".join(f"FACT {fact}" for fact in facts))
        self.extract()

    def keep(self, *facts):
        """The owner's private session on the same machine."""
        session = Session(self, f"private-{len(self.memory.sources())}")
        session.write("\n".join(f"FACT {fact}" for fact in facts))
        session.hook("stop", env=session.private())
        self.extract()

    def request(self, method, client, path, **options):
        return httpx.request(method, self.url + path, headers={"Authorization": f"Bearer {client['token']}"}, timeout=10, **options)

    def get(self, client, path):
        return self.request("GET", client, path)

    def recall(self, client, query, **filters):
        return self.request("GET", client, "/v1/facts", params={"q": query, **filters}).json()

    def stdio(self, client, *calls):
        """Results of tool calls through the real stdio MCP server process."""
        async def exercise():
            parameters = StdioServerParameters(command=sys.executable, args=["-m", "archivum_v2.mcp_server"],
                                               env={"ARCHIVUM_URL": self.url, "ARCHIVUM_TOKEN": client["token"]})
            async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                return [(await session.call_tool(name, arguments)).content[0].text for name, arguments in calls]
        return asyncio.run(exercise())

    def remote(self, owner, *calls):
        """The same through the OAuth MCP endpoint, approved with `owner`'s token."""
        with httpx.Client(base_url=self.url, headers={"Host": "localhost"}, timeout=10) as client:
            token = approve(client, owner["token"], register(client))["access_token"]
            return [json.dumps(payload(call(client, token, name, arguments))) for name, arguments in calls]


@pytest.fixture
def world(tmp_path):
    company = World(tmp_path)
    with company.serve() as url:
        company.url = url
        yield company


def texts(facts):
    return [fact["text"] for fact in facts]


READS = [("recall", {"query": query, "mode": mode}) for query in ("", "retry limit", "opal sunrise") for mode in ("keyword", "hybrid")]
READS += [("brief", {}), ("brief", {"query": "retry", "repo": "project-a"})]


def company_view(world, client, approver):
    """Everything a company client can read, by every route. Volatile client ids are not included."""
    paths = [f"/v1/facts?q={query}&mode={mode}{window}" for query in ("", "retry limit", "opal sunrise", "queue")
             for mode in ("keyword", "hybrid", "auto") for window in ("", "&since=2026-01-01", "&entity=project:queue", "&project=project-a")]
    paths += ["/v1/brief", "/v1/brief?q=retry&repo=project-a", "/v1/brief?q=opal", "/v1/entities", "/v1/entities/project:queue",
              "/v1/entities/secret-name", "/v1/history", "/v1/sources"]
    view = {path: (world.get(approver if path in ("/v1/history", "/v1/sources") else client, path)) for path in paths}
    view = {path: (response.status_code, response.text) for path, response in view.items()}
    return {**view, "stdio": world.stdio(client, *READS), "remote": world.remote(approver, *READS)}


@pytest.fixture
def approver(world):
    """A company owner-role credential, needed to approve remote MCP. No route issues one."""
    return world.memory.issue_client("alice admin", "owner", scope_id="company", user_id="alice")


def test_b_finds_as_company_fact_from_another_project_with_attribution(world):
    world.share("alice", "a", "project:queue:retry-fix | Queue retries need capped jitter | 2026-01-01")
    [fact] = world.recall(world.clients["bob"], "queue jitter")
    assert (fact["text"], fact["author_id"], fact["project_id"]) == ("Queue retries need capped jitter", "alice", world.projects["a"])
    brief = Session(world, "bob-session", "bob", "b").start().stdout
    assert "Queue retries need capped jitter (project-a, by alice" in brief


def test_a_project_filter_narrows_the_search(world):
    world.share("alice", "a", "project:queue:retry-limit | Queue retry limit is 3 | 2026-01-01")
    world.share("bob", "b", "project:mailer:retry-limit | Mailer retry limit is 9 | 2026-01-01")
    bob = world.clients["bob"]
    assert set(texts(world.recall(bob, "retry limit"))) == {"Queue retry limit is 3", "Mailer retry limit is 9"}
    assert texts(world.recall(bob, "retry limit", project="project-a")) == ["Queue retry limit is 3"]
    assert world.recall(bob, "retry limit", project="unknown") == []


def test_similar_settings_in_two_projects_do_not_overwrite_each_other(world):
    world.share("alice", "a", "project:queue:retry-limit | Retry limit is 3 | 2026-01-01")
    world.share("bob", "b", "project:queue:retry-limit | Retry limit is 9 | 2026-02-01")
    world.share("bob", "b", "project:queue:retry-limit | Retry limit is 3 | 2026-03-01")
    [first] = [fact for fact in world.recall(world.clients["alice"], "retry limit") if fact["project_id"] == world.projects["a"]]
    # Newer, by the author of the first, and the model wrongly says that it replaces the first.
    world.share("alice", "b", f"project:queue:retry-limit | Retry limit is 12 | 2026-04-01 | replaces {first['id']}")
    world.share("alice", "a", "project:queue:owner | Queue owner is Bob | 2026-01-01")
    [owner] = world.recall(world.clients["alice"], "queue owner", project="project-a", mode="keyword", limit=1)
    world.share("alice", "a", f"project:queue:owner | Queue owner is Carol | 2026-02-01 | replaces {owner['id']}")
    owners = [text for text in texts(world.recall(world.clients["alice"], "queue owner")) if "owner" in text]
    assert owners == ["Queue owner is Carol"], "a replacement within the project must work"
    found = {(fact["text"], fact["project_id"]) for fact in world.recall(world.clients["alice"], "retry limit")}
    assert {("Retry limit is 3", world.projects["a"]), ("Retry limit is 9", world.projects["b"]), ("Retry limit is 12", world.projects["b"])} <= found


def test_a_phrase_from_migrated_private_data_is_nowhere_in_the_company_view(tmp_path):
    old = old_package(tmp_path, "e19aa92")
    seed = ("import sys; from archivum_v2.memory import Memory; m = Memory(sys.argv[1]); s = m.capture('claude', 'old', 'opal-sunrise transcript');"
            "m.apply(s, [{'text': 'The queue phrase is opal-sunrise', 'topic': 'project:queue:phrase', 'occurred_at': '2026-01-01'}]);"
            "m.add_alias('project:queue', 'secret-name'); m.store_summary('project:queue', 'Summary with opal-sunrise', [])")
    subprocess.run([sys.executable, "-c", seed, str(tmp_path / "brain.sqlite")], check=True, env={"PYTHONPATH": str(old)}, cwd=old)
    world = World(tmp_path)
    world.memory.upsert_user("pranav", "Pranav")
    pranav = world.memory.issue_client("pranav", "agent", scope_id="company", user_id="pranav")
    approver = world.memory.issue_client("pranav admin", "owner", scope_id="company", user_id="pranav")
    with world.serve() as world.url:
        world.share("alice", "a", "project:queue:phrase | The queue phrase is amber | 2026-01-01")
        [private] = world.recall(world.owner, "opal")
        assert "opal-sunrise" in private["text"]
        assert "opal-sunrise" in world.stdio(world.owner, ("recall", {"query": "opal"}))[0]
        assert "opal-sunrise" in world.get(world.owner, "/v1/entities/secret-name").text
        view = json.dumps(list(company_view(world, pranav, approver).values()))
        assert "amber" in view and "opal-sunrise" not in view and "secret-name" not in view
        for path in (f"/v1/sources/{private['source_id']}", f"/v1/entities/{private['id']}"):
            foreign, missing = world.get(approver, path), world.get(approver, path[:-4] + "0000")
            assert (foreign.status_code, foreign.text) == (missing.status_code, missing.text)


def test_private_data_changes_no_company_result_or_score(world, approver):
    world.share("alice", "a", "project:queue:retry-limit | Retry limit is 3 | 2026-01-01", "project:queue:owner | Queue owner is Bob | 2026-01-02")
    bob = world.clients["bob"]
    before = company_view(world, bob, approver)
    world.keep("project:queue:retry-limit | Retry limit is 3 | 2026-01-01", "project:queue:retry-limit | Retry limit is 99 | 2027-01-01",
               *(f"project:queue:note-{number} | Retry limit note {number} opal sunrise | 2026-01-01" for number in range(30)))
    assert len(world.recall(world.owner, "opal sunrise", limit=100)) >= 30
    assert company_view(world, bob, approver) == before


def test_b_cannot_correct_or_delete_as_private_fact(world, approver):
    world.keep("owner:editor | The owner prefers vim | 2026-01-01")
    [fact] = world.recall(world.owner, "vim")
    for client in (world.clients["bob"], approver):
        assert world.request("POST", client, f"/v1/facts/{fact['id']}/correct", json={"text": "changed"}).status_code == 404
        assert world.request("DELETE", client, f"/v1/sources/{fact['source_id']}").status_code in (403, 404)
    assert texts(world.recall(world.owner, "vim")) == ["The owner prefers vim"]


def test_revoked_and_wrong_scope_clients_get_no_access(world):
    world.share("alice", "a", "project:queue:retry-limit | Retry limit is 3 | 2026-01-01")
    issued = world.request("POST", world.owner, "/v1/company/clients", json={"label": "bob phone", "user": "bob"}).json()
    session = Session(world, "revoked", "bob").open()
    session.env["ARCHIVUM_TOKEN"] = issued["token"]
    session.start()
    assert texts(world.recall(issued, "retry")) == ["Retry limit is 3"]
    world.request("POST", world.owner, f"/v1/company/clients/{issued['id']}/revoke").raise_for_status()
    session.turn("work after revocation")
    for path in ("/v1/facts", "/v1/brief", "/v1/entities"):
        assert world.get(issued, path).status_code == 401
    assert world.recall(world.owner, "retry") == []  # a private client sees nothing of the company
    assert world.request("POST", world.owner, "/v1/company/turns", json={"agent": "a", "session_id": "s", "repo_id": "github.com/hexera/project-a"}).status_code == 403
    assert len(world.stored()) == 1


def test_an_unknown_checkout_never_writes_company_rows(world):
    session = Session(world).open()
    session.turn("work")
    session.turn("diary", cwd=world.diary)
    session.turn("back at work")
    elsewhere = Session(world, "elsewhere")
    elsewhere.file.write_text("")
    elsewhere.start(cwd=world.path)
    elsewhere.turn("no checkout at all", cwd=world.path)
    assert len(world.stored()) == 1 and "work" in world.stored()[0]


def test_existing_spool_data_never_becomes_company_data(world, tmp_path):
    """Text queued by the released hook while the server was away, then a company session on the same machine."""
    released = old_package(tmp_path, "e19aa92")
    session = Session(world, "before")
    session.write("queued before the upgrade")
    event = json.dumps({"session_id": "before", "transcript_path": str(session.file), "cwd": str(session.cwd)})
    env = {**session.env, **session.private(), "ARCHIVUM_URL": "http://127.0.0.1:1", "PYTHONPATH": str(released), "PATH": "/usr/bin:/bin"}
    subprocess.run([sys.executable, "-m", "archivum_v2.hooks", "stop", "claude"], input=event, text=True, env=env, cwd=released, check=True, capture_output=True)
    with sqlite3.connect(session.env["ARCHIVUM_SPOOL"]) as spool:
        assert spool.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 1
    Session(world, "after").open().turn("company work")
    assert len(world.stored()) == 1 and "company work" in world.stored()[0]


def test_a_mixed_or_resumed_earlier_session_never_writes_company_rows(world):
    resumed = Session(world, "resumed")
    resumed.write("private history")
    resumed.hook("stop", env=resumed.private())
    fork = Session(world, "fork")
    fork.start(source="resume")
    fork.hook("prompt")
    fork.file.write_text(resumed.file.read_text().replace('"resumed"', '"fork"'))  # Claude Code puts the new session's ID on the copied history
    fork.hook("stop")
    fork.turn("forked")
    fork.turn("and a second turn")
    resumed.start(source="resume")
    resumed.turn("continued with company settings")
    resumed.turn("and a second turn")  # the first is never shared in any session
    assert world.stored() == []
    assert "private history" in world.memory.sources()[-1]["text"]


def test_a_scope_change_never_writes_company_rows(world):
    session = Session(world).open()
    session.turn("company work")
    session.start(source="resume", env=session.private())
    session.write("private question")
    session.hook("stop", env=session.private())
    session.start(source="resume")
    session.turn("company again")
    session.turn("and a second turn")
    during = Session(world, "during").open()
    during.hook("prompt")
    during.hook("stop", env=during.private())  # a private hook runs while the company turn is open
    during.write("written with either setting")
    during.hook("stop")
    assert len(world.stored()) == 1 and "company work" in world.stored()[0]


def test_a_pause_never_writes_company_rows(world):
    local = Session(world, "local").open()
    local.hook("prompt", env={"ARCHIVUM_OFF": "1"})
    local.write("paused here")
    local.hook("stop")
    local.turn("after the local pause")
    admin = Session(world, "admin").open()
    world.pause(True)
    admin.turn("paused everywhere")
    world.pause(False)
    admin.hook("stop")
    admin.turn("after the admin pause")
    overlapped = Session(world, "overlapped").open()
    overlapped.hook("prompt")
    overlapped.write("open when the pause began")
    world.pause(True)
    world.pause(False)
    overlapped.hook("stop")
    assert world.stored() == []


def test_private_retain_and_recall_still_work(world):
    world.keep("owner:drink | The owner likes oolong | 2026-01-01")
    retained, _ = world.stdio(world.owner, ("retain", {"text": "FACT owner:city | The owner lives in Oslo | 2026-01-01"}), ("brief", {}))
    assert json.loads(retained)["status"] == "pending"
    world.remote(world.owner, ("retain", {"text": "FACT owner:pet | The owner has a cat | 2026-01-01"}))
    world.extract()
    assert set(texts(world.recall(world.owner, "owner"))) == {"The owner likes oolong", "The owner lives in Oslo", "The owner has a cat"}
    # Only keyword search can find this word: it names no entity, and embeddings are not used.
    assert texts(world.recall(world.owner, "oslo", mode="keyword")) == ["The owner lives in Oslo"]
    assert "oolong" in Session(world, "next").start(env=Session(world).private()).stdout
    assert world.recall(world.clients["alice"], "owner") == []


def test_rollback_to_the_released_version_is_rehearsed(tmp_path):
    released = old_package(tmp_path, "e19aa92")

    def old(code, *arguments):
        return subprocess.run([sys.executable, "-c", "import sys; from archivum_v2.memory import Memory; " + code, *map(str, arguments)],
                              env={"PYTHONPATH": str(released)}, cwd=released, capture_output=True, text=True)

    live, snapshot = tmp_path / "brain.sqlite", tmp_path / "snapshot.sqlite"
    old("m = Memory(sys.argv[1]); s = m.capture('claude', 'old', 'old'); m.apply(s, [{'text': 'The owner likes tea'}]); m.backup(sys.argv[2])",
        live, snapshot).check_returncode()
    world = World(tmp_path)
    with world.serve() as world.url:
        world.share("alice", "a", "project:queue:retry-limit | Retry limit is 3 | 2026-01-01")
        assert texts(world.recall(world.owner, "tea")) == ["The owner likes tea"]
    read = "print([(f['text'], f['scope_id']) for f in Memory(sys.argv[1]).recall(limit=100)])"
    assert old(read, live).returncode != 0  # the released code refuses the upgraded file
    backup.restore_backup(snapshot, live)
    assert old(read, live).stdout.strip() == "[('The owner likes tea', 'private:owner')]"
