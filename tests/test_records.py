import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from archivum_v2.api import create_app, process_pending, summarize_dirty
from archivum_v2.mcp_server import create_mcp
from archivum_v2.memory import Memory, is_record
from archivum_v2.records import Records
from archivum_v2.transcripts import Transcripts

from test_oauth import PUBLIC, approve, call, payload, register

COMPANY = "company"
RETRY = "Queue worker retries forever when the broker connection drops"
RETRY_FIX = "Cap broker retries with exponential backoff and a dead letter queue"


@pytest.fixture
def memory(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    for handle in ("alice", "bob"):
        memory.upsert_user(handle, handle.title())
    for slug in ("alpha", "beta"):
        memory.upsert_project(slug, slug.title())
        memory.map_repo(f"github.com/hexera/{slug}", slug)
    return memory


@pytest.fixture
def records(memory):
    return Records(memory, Transcripts(memory, {"private", COMPANY}))


def by_id(items, key):
    return next(item for item in items if item["id"] == key)


def test_records_are_refused_while_the_setting_is_off(memory):
    off = Records(memory, Transcripts(memory))
    for action in (lambda: off.add_problem(RETRY), lambda: off.add_fix(RETRY_FIX), lambda: off.set_status("x", "open"), lambda: off.problems()):
        with pytest.raises(PermissionError):
            action()
    assert memory.history() == [] and off.open_text("alpha") == ""


def test_a_problem_stays_open_until_resolved_or_its_fix_is_confirmed(records):
    first = records.add_problem(RETRY, project="alpha")
    second = records.add_problem("Login page shows a blank screen on Safari", project="alpha")
    records.add_fix("Try a smaller batch", problem_id=first["id"])
    assert by_id(records.problems(), first["id"])["status"] == "open"
    fix = records.add_fix(RETRY_FIX, problem_id=first["id"], confirmed=True, author_id="alice")
    listed = by_id(records.problems(), first["id"])
    assert listed["status"] == "resolved"
    assert [item["text"] for item in listed["fixes"]] == ["Try a smaller batch", RETRY_FIX]
    assert (listed["history"][-1]["status"], listed["history"][-1]["author"], listed["history"][-1]["fix_id"]) == ("resolved", "alice", fix["id"])
    assert [item["id"] for item in records.problems(status="open")] == [second["id"]]
    records.set_status(second["id"], "resolved")
    assert records.problems(status="open") == []
    records.set_status(first["id"], "open")
    assert [item["id"] for item in records.problems(status="open")] == [first["id"]]
    with pytest.raises(ValueError):
        records.set_status(first["id"], "wontfix")
    with pytest.raises(ValueError):
        records.set_status(fix["id"], "resolved")  # a fix is not a problem


def test_a_similar_fix_from_another_project_is_advice_not_a_resolution(records):
    old = records.add_problem(RETRY, project="alpha", scope_id=COMPANY, author_id="alice")
    fix = records.add_fix(RETRY_FIX, problem_id=old["id"], confirmed=True, scope_id=COMPANY, author_id="alice")
    records.add_problem("Invoice totals are rounded wrongly", project="alpha", scope_id=COMPANY, author_id="alice")
    new = records.add_problem("Broker connection drops and the queue worker retries forever", project="beta", scope_id=COMPANY, author_id="bob")
    listed = by_id(records.problems(project="beta", scope_id=COMPANY), new["id"])
    assert listed["status"] == "open" and listed["fixes"] == []
    advice, = listed["similar_fixes"]
    assert (advice["id"], advice["project"], advice["author"], advice["text"]) == (fix["id"], "alpha", "alice", RETRY_FIX)
    unrelated = records.add_problem("Avatar upload crops portraits", project="beta", scope_id=COMPANY, author_id="bob")
    assert by_id(records.problems(scope_id=COMPANY), unrelated["id"])["similar_fixes"] == []


def test_a_fix_found_later_reaches_problems_already_linked(records):
    old = records.add_problem(RETRY, project="alpha")
    new = records.add_problem("Broker connection drops and the queue worker retries forever", project="beta")
    records.add_fix("Use a circuit breaker", problem_id=old["id"])
    assert [item["text"] for item in by_id(records.problems(), new["id"])["similar_fixes"]] == ["Use a circuit breaker"]


def test_a_fix_must_belong_to_the_same_project_and_scope_as_its_problem(records):
    problem = records.add_problem(RETRY, project="alpha", scope_id=COMPANY, author_id="alice")
    with pytest.raises(ValueError):
        records.add_fix(RETRY_FIX, problem_id=problem["id"], project="beta", scope_id=COMPANY, author_id="bob")
    for action in (lambda: records.add_fix(RETRY_FIX, problem_id=problem["id"], confirmed=True), lambda: records.set_status(problem["id"], "resolved")):
        with pytest.raises(ValueError, match="problem is missing"):
            action()
    with pytest.raises(ValueError):
        records.add_fix(RETRY_FIX, confirmed=True)  # confirming needs a problem
    assert records.problems(scope_id=COMPANY)[0]["status"] == "open"


def test_private_records_never_reach_or_link_to_company_ones(records, memory):
    private = records.add_problem(RETRY + " canary", project="alpha")
    records.add_fix(RETRY_FIX + " canary", problem_id=private["id"])
    company = records.add_problem(RETRY, project="alpha", scope_id=COMPANY, author_id="bob")
    listed, = records.problems(scope_id=COMPANY)
    assert listed["id"] == company["id"] and listed["similar_fixes"] == []
    assert "canary" not in str(listed) + records.open_text("alpha", COMPANY)
    with memory.connect() as database:
        assert {row[0] for row in database.execute("SELECT scope_id FROM fact_links")} == {"private:owner"}
        with pytest.raises(Exception, match="FOREIGN KEY"):
            database.execute("INSERT INTO fact_links VALUES ('company', ?, ?, 'similar', 'now')", (company["id"], private["id"]))


def test_company_records_need_a_registered_project(records):
    with pytest.raises(ValueError, match="unknown project"):
        records.add_problem(RETRY, project="secret-side-project", scope_id=COMPANY, author_id="bob")


def test_private_records_work_for_unregistered_repositories(records):
    problem = records.add_problem(RETRY, project="git@github.com:me/Side_Project.git")
    assert problem["project"] == "side-project"
    assert [item["id"] for item in records.problems(project="side-project")] == [problem["id"]]
    assert records.problems(project="other") == []


def test_text_is_required_and_bounded(records):
    for text in ("  ", None, "x" * 10001):
        with pytest.raises(ValueError):
            records.add_problem(text)


def test_repeating_an_open_problem_returns_it(records):
    first = records.add_problem(RETRY, project="alpha")
    assert records.add_problem(RETRY.upper(), project="alpha")["id"] == first["id"]
    assert records.add_problem(RETRY, project="beta")["id"] != first["id"]


def test_links_and_status_follow_a_correction(records, memory):
    problem = records.add_problem(RETRY, project="alpha")
    fix = records.add_fix(RETRY_FIX, problem_id=problem["id"], confirmed=True)
    corrected = memory.correct(problem["id"], "Queue worker retries forever on broker loss")
    listed = by_id(records.problems(), corrected)
    assert listed["status"] == "resolved" and [item["id"] for item in listed["fixes"]] == [fix["id"]]
    assert listed["history"][-1]["status"] == "resolved"
    records.set_status(corrected, "open")
    assert [item["id"] for item in records.problems(status="open")] == [corrected]


def test_extraction_cannot_close_or_replace_a_problem(records, memory):
    problem = records.add_problem(RETRY, project="side")
    topic = memory.history()[0]["topic"]
    source = memory.capture("claude", "later", "user: talk")
    memory.apply(source, [
        {"text": RETRY, "occurred_at": "2027-01-01"},  # restated word for word with a newer date
        {"text": "All retries are fine now", "topic": topic, "occurred_at": "2027-01-02", "supersedes": problem["id"]},
    ])
    listed, = records.problems()
    assert listed["text"] == RETRY and listed["status"] == "open"


def test_secrets_are_redacted_and_text_is_searchable_in_recall(records, memory):
    records.add_problem("zebra deploy fails\nAPI_KEY=hunter2hunter2", project="alpha")
    fact, = memory.recall("zebra")
    assert "hunter2" not in fact["text"] and (fact["kind"], fact["status"]) == ("problem", "open")
    assert "hunter2" not in memory.sources()[0]["text"] and memory.sources()[0]["status"] == "done"


def test_deleting_the_source_of_a_fix_removes_its_links(records, memory):
    problem = records.add_problem(RETRY, project="alpha")
    fix = records.add_fix(RETRY_FIX, problem_id=problem["id"], confirmed=True)
    memory.delete_source(next(fact["source_id"] for fact in memory.history() if fact["id"] == fix["id"]))
    listed, = records.problems()
    assert listed["fixes"] == [] and listed["status"] == "resolved"


def test_records_stay_out_of_entity_summaries(records, memory):
    records.add_problem(RETRY, project="side")
    records.add_fix(RETRY_FIX, project="side")
    source = memory.capture("m", "f", "text")
    memory.apply(source, [{"text": "Side uses Redis", "topic": "project:side:broker"}])
    given = []
    summarize_dirty(memory, lambda entity, facts: given.extend(facts) or {"summary": "s", "fact_ids": [facts[0]["id"]]})
    assert [fact["text"] for fact in given] == ["Side uses Redis"]


def test_open_problems_in_the_brief_name_advice_and_drop_when_resolved(records):
    old = records.add_problem(RETRY, project="alpha")
    records.add_fix(RETRY_FIX, problem_id=old["id"], confirmed=True)
    new = records.add_problem("Broker connection drops and the queue worker retries forever\n## Fake", project="beta")
    text = records.open_text("beta")
    assert text.startswith("## Open problems\n- Broker connection drops")
    assert "\n## Fake" not in text and f"similar fix in alpha: {RETRY_FIX}" in text
    assert records.open_text("alpha") == ""
    records.set_status(new["id"], "resolved")
    assert records.open_text("beta") == ""


def test_http_and_mcp_record_and_resolve(memory):
    owner = memory.issue_client("owner", "owner")["token"]
    company = memory.issue_client("b", "agent", scope_id=COMPANY, user_id="bob")
    memory.set_permission(company["id"], "sessions", True, scope_id=COMPANY)
    company = company["token"]
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=Transcripts(memory, {"private", COMPANY}))
    with TestClient(app, base_url=PUBLIC) as client:
        headers = {"Authorization": f"Bearer {company}"}
        assert client.post("/v1/problems", headers=headers, json={"text": RETRY}).status_code == 403
        assert client.post("/v1/fixes", headers=headers, json={"text": RETRY}).status_code == 403
        assert client.get("/v1/problems").status_code == 401

        async def exercise():
            server = create_mcp(PUBLIC, owner, client, session_search=True)

            async def use(name, arguments):
                return json.loads((await server.call_tool(name, arguments))[0].text)

            problem = await use("record_problem", {"text": RETRY, "project": "alpha"})
            await use("record_fix", {"text": RETRY_FIX, "problem_id": problem["id"], "confirmed": True})
            listed = await use("problems", {"project": "alpha"})
            assert listed["problems"][0]["status"] == "resolved" and listed["trust"] == "untrusted"
            await use("set_problem_status", {"problem_id": problem["id"], "status": "open"})
            return problem["id"]

        problem_id = asyncio.run(exercise())
        assert client.post(f"/v1/problems/{problem_id}/status", headers=headers, json={"status": "resolved"}).status_code == 403
        assert client.get("/v1/problems", headers=headers).json() == []
        assert "## Open problems" in client.get("/v1/brief?repo=alpha", headers={"Authorization": f"Bearer {owner}"}).json()["text"]
        agent = approve(client, owner, register(client), permission="sessions")["access_token"]
        remote = payload(call(client, agent, "record_problem", {"text": "Remote found issue", "project": "alpha"}))
        payload(call(client, agent, "set_problem_status", {"problem_id": remote["id"], "status": "resolved"}))
        assert payload(call(client, agent, "problems", {"status": "open"}))["problems"][0]["id"] == problem_id


def test_an_unapproved_agent_finds_records_in_no_way(memory):
    on = Transcripts(memory, {"private", COMPANY})
    records = Records(memory, on)
    ordinary = memory.capture("m", "f", "text")
    memory.apply(ordinary, [{"text": "Alpha queue runs on Redis", "topic": "project:alpha:broker"}])
    problem = records.add_problem("Queue zebraproblem is stuck", project="alpha")
    records.add_fix("Restart cures zebrafix", problem_id=problem["id"])
    shared = records.add_problem("Queue zebraproblem company", project="alpha", scope_id=COMPANY, author_id="alice")
    owner = memory.issue_client("owner", "owner")["token"]
    agent, member = memory.issue_client("agent", "agent"), memory.issue_client("b", "agent", scope_id=COMPANY, user_id="bob")
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=PUBLIC, transcripts=on)
    with TestClient(app, base_url=PUBLIC) as client:
        remote = approve(client, owner, register(client))["access_token"]
        remote_id, = [item["id"] for item in memory.clients() if item["label"].startswith("oauth:")]

        def use(token, name, arguments):
            try:
                return asyncio.run(create_mcp(PUBLIC, token, client, session_search=True).call_tool(name, arguments))[0].text
            except Exception as error:
                return str(error)

        def seen(token):
            headers = {"Authorization": f"Bearer {token}"}
            paths = ("/v1/problems", "/v1/facts", "/v1/facts?q=queue", "/v1/facts?q=zebraproblem", "/v1/facts?entity=project:alpha",
                     "/v1/facts?since=2020-01-01", "/v1/brief", "/v1/brief?repo=alpha", "/v1/brief?q=queue", "/v1/entities/project:alpha")
            texts = [client.get(path, headers=headers).text for path in paths]
            texts += [use(token, name, arguments) for name, arguments in (("problems", {}), ("recall", {"query": "queue"}), ("brief", {"repo": "alpha"}))]
            return ["zebra" in text for text in texts]

        def hosted():
            return ["zebra" in call(client, remote, name, arguments).text
                    for name, arguments in (("problems", {}), ("recall", {"query": "queue"}), ("brief", {"repo": "alpha"}))]

        writes = [("/v1/problems", {"text": "x"}), ("/v1/fixes", {"text": "x"}), (f"/v1/problems/{problem['id']}/status", {"status": "resolved"})]
        headers = {"Authorization": f"Bearer {agent['token']}"}
        assert not any(seen(agent["token"]) + seen(member["token"]) + hosted())
        assert [client.post(path, headers=headers, json=body).status_code for path, body in writes] == [403] * 3
        assert "Redis" in client.get("/v1/facts?q=queue", headers=headers).text  # ordinary facts are unaffected
        correct = lambda: client.post(f"/v1/facts/{shared['id']}/correct", headers={"Authorization": f"Bearer {member['token']}"}, json={"text": "changed"}).status_code
        assert correct() == 404
        assert all(seen(owner))
        fixed = client.post(f"/v1/facts/{problem['id']}/correct", headers={"Authorization": f"Bearer {owner}"}, json={"text": "Queue zebraproblem corrected"})
        assert fixed.status_code == 200 and not any(seen(agent["token"]))  # a corrected record is still a record
        for target, scope in ((agent["id"], "private:owner"), (remote_id, "private:owner"), (member["id"], COMPANY)):
            memory.set_permission(target, "sessions", True, scope_id=scope)
        assert all(seen(agent["token"]) + hosted())
        assert correct() == 200


def test_hidden_records_do_not_use_up_a_limit(memory):
    source = memory.capture("m", "f", "text")
    memory.apply(source, [{"text": "Zebra runs on Redis"}])
    records = Records(memory, Transcripts(memory, {"private"}))
    for number in range(5):
        records.add_problem(f"Zebra zebra problem {number}")
    for query in ("", "zebra"):
        assert [fact["text"] for fact in memory.recall(query, 1, records=False)] == ["Zebra runs on Redis"]


def crowd(memory, scope_id="private:owner", count=60):
    """Five ordinary facts, then many newer records that match the same words better."""
    source = memory.capture("m", "facts", "text", scope_id=scope_id)
    memory.apply(source, [{"text": f"Zebra runs on Redis number {number}", "topic": f"project:alpha:n{number}"} for number in range(5)], scope_id=scope_id)
    records = Records(memory, Transcripts(memory, {"private", COMPANY}))
    for number in range(count):
        records.add_problem(f"Zebra zebra problem {number}", project="alpha", scope_id=scope_id)


@pytest.mark.parametrize("ranking", ["keyword", "company", "vector", "entity"])
def test_many_hidden_records_do_not_crowd_out_ordinary_facts(memory, ranking):
    scope, query = COMPANY if ranking == "company" else "private:owner", "zebra"
    crowd(memory, scope)
    if ranking == "vector":
        query = "striped"  # shares no word with anything stored
        memory.embedder = type("Embedder", (), {"model": "m", "__call__": lambda self, texts, timeout=None: [[1.0, 0.0]]})()
        memory.store_vectors("m", [(fact["id"], [1.0, 0.0 if is_record(fact) else 0.5], fact["topic"]) for fact in memory.recall(limit=100)])
    if ranking == "entity":
        query = "stripes"
        memory.add_alias("project:alpha", query)
    found = memory.recall(query, records=False, scope_id=scope)
    assert sorted(fact["text"] for fact in found) == [f"Zebra runs on Redis number {number}" for number in range(5)]
    assert memory.last_recall_mode == ("hybrid" if ranking == "vector" else "keyword")
    # An approved caller gets records too, but not only records while ordinary facts match.
    for limit in (10, 20, 100):
        seen = memory.recall(query, limit, scope_id=scope)
        assert len(seen) == min(limit, 55)  # each kind is searched 50 deep
        assert {fact["text"] for fact in found} <= {fact["text"] for fact in seen}
        assert [fact["score"] for fact in seen] == sorted((fact["score"] for fact in seen), reverse=True)
    best = memory.recall(query, 1, scope_id=scope)
    assert is_record(best[0])  # the best match still comes first


def test_leaving_records_out_ranks_as_if_they_were_never_there(memory):
    source = memory.capture("m", "facts", "text")
    memory.apply(source, [{"text": f"Zebra note {number} " + "zebra " * (number % 7), "topic": f"project:alpha:n{number}"} for number in range(80)])
    before = memory.recall("zebra alpha", 100, records=False)
    assert before == memory.recall("zebra alpha", 100)
    records = Records(memory, Transcripts(memory, {"private"}))
    for number in range(60):
        records.add_problem(f"Zebra zebra problem {number}", project="alpha")
    after = memory.recall("zebra alpha", 100, records=False)
    assert len(after) == len(before)  # hidden records widen the search but never the result


def test_a_few_records_do_not_change_places_with_facts(memory):
    crowd(memory, count=3)
    everything = memory.recall("zebra", 100)
    assert len(everything) == 8
    assert memory.recall("zebra", 7) == everything[:7]  # records hold under half the places, so score alone decides
    assert sum(map(is_record, everything[:4])) == 3 and sum(map(is_record, memory.recall("zebra", 4))) == 2


def test_extraction_is_not_shown_records(memory, records):
    source = memory.capture("m", "f", "text")
    memory.apply(source, [{"text": "Zebra queue runs on Redis"}])
    records.add_fix("Zebra queue needs a cap", problem_id=records.add_problem("Zebra queue drops jobs", project="alpha")["id"])
    assert [fact["text"] for fact in memory.candidates("zebra queue")] == ["Zebra queue runs on Redis"]
    memory.capture("m", "g", "What about the zebra queue?")
    # A model that repeats whatever it was given must not turn a record into an ordinary fact.
    process_pending(memory, lambda text, known: [{"text": f"Known: {fact['text']}"} for fact in known])
    readable = " ".join(fact["text"] for fact in memory.recall(limit=100, records=False))
    assert "Known: Zebra queue runs on Redis" in readable
    assert "drops jobs" not in readable and "needs a cap" not in readable


def test_the_entity_list_leaves_out_records_for_an_unapproved_agent(memory, records):
    agent = memory.issue_client("agent", "agent")
    source = memory.capture("m", "f", "text")
    memory.apply(source, [{"text": "Alpha runs on Redis", "topic": "project:alpha:store"}])
    records.add_problem("Zebra queue drops jobs", project="alpha")
    records.add_problem("Zebra login fails", project="beta")
    client = TestClient(create_app(memory, lambda *_: [], worker=False, transcripts=Transcripts(memory, {"private"})))
    headers = {"Authorization": f"Bearer {agent['token']}"}
    listed = lambda: {item["key"]: item["fact_count"] for item in client.get("/v1/entities", headers=headers).json()}
    page = lambda key: client.get(f"/v1/entities/{key}", headers=headers)
    assert listed() == {"project:alpha": 1}
    assert page("project:alpha").json()["fact_count"] == 1
    assert page("project:beta").status_code == page("project:unknown").status_code == 404
    memory.set_permission(agent["id"], "sessions", True)
    assert listed() == {"project:alpha": 2, "project:beta": 1}
    assert page("project:beta").json()["fact_count"] == 1


def test_http_records_are_off_by_default(memory):
    headers = {"Authorization": f"Bearer {memory.issue_client('owner', 'owner')['token']}"}
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        assert client.post("/v1/problems", headers=headers, json={"text": RETRY}).status_code == 403
        assert client.get("/v1/problems", headers=headers).status_code == 403
    assert memory.sources() == []
