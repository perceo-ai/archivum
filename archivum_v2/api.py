import asyncio
import itertools
import json
import logging
import os
import re
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from .automatic import to_read
from .entities import Summarizer
from .extraction import LOSES, Extractor, parse_extra_body
from .knowledge_map import KnowledgeMap, fact_versions, topic_facts
from .memory import DEFAULT_SCOPE, DEFAULT_USER, Memory, NotYourClaim, SourceConflict, canonical_repo, is_record
from .oauth import agent_name, consent_page, create_remote_mcp
from .reading_order import MAX_FAILURES, ReadingOrder, waiting_counts
from .records import Records
from .replacing import CHECKS_PER_PIECE, CHECKS_PER_REQUEST, STAMP, moment, with_its_time
from .search import Embedder
from .speakers import OWNER, credited, speakers
from .transcripts import Transcripts, parse_audiences
from .turns import TurnTickets
from .vault import RECALL_PAGES, SYNC_PURPOSE, audience, parse_audiences as parse_vault_audiences, search as search_pages
from .vault_api import vault_routes
from .web_login import PrivateResponses, WebLogin, consent_purpose, login_router, require_verified, with_policy


# A local model reads and answers this within the extractor's request timeout. At 20,000 more than half of the long
# texts timed out first, which cost two minutes each.
PIECE_CHARS = 10000
# A text that times out goes on in pieces half as long, and half again, down to this length.
MIN_PIECE_CHARS = 2500
# A round takes in new texts as they arrive, so it ends after this long in any case: failed texts,
# embeddings and summaries wait for the next one.
ROUND_TIME = timedelta(hours=1)
GAVE_UP = "extraction stopped: the model keeps timing out"
TIMED_OUT = re.compile(r"extraction failed: ReadTimeout(?: in pieces of (\d+))?")
BRIEF_CHARS = 4000
OWNER_PROFILE_CHARS = 600
BRIEF_FACTS = 10
SUMMARIES_PER_CYCLE = 5
# Embedding a batch of new facts is background work, so it may wait far longer than a query.
EMBED_BATCH_TIMEOUT = 60.0
# Per worker cycle, so a backfill of thousands of facts never holds up extraction for long.
EMBED_BATCHES_PER_CYCLE = 8
# While texts are read, one batch after each such stretch of reading: about 1,600 facts an hour, for a seventh of the time.
EMBED_EVERY = timedelta(minutes=1)
log = logging.getLogger("archivum")


class Chunk(BaseModel):
    role: str = Field(max_length=20)
    text: str = Field(max_length=1000000)
    at: str | None = Field(default=None, max_length=64)


class Capture(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    external_id: str = Field(min_length=1, max_length=500)
    text: str = Field(min_length=1, max_length=1000000)
    scope_id: str | None = None
    project_id: str | None = None
    repo_id: str | None = None
    client_id: str | None = None
    session_id: str | None = None
    branch: str | None = None
    kind: str = "session"
    chunks: list[Chunk] = Field(default_factory=list, max_length=50000)  # stored only where session search is on
    turn: str | None = Field(default=None, max_length=5000)


class CompanySession(BaseModel):
    agent: str = Field(min_length=1, max_length=100)
    session_id: str = Field(min_length=1, max_length=200)
    repo_id: str = Field(min_length=1, max_length=300)


class CompanyTurn(CompanySession):
    session: str | None = Field(default=None, max_length=5000)


class Correction(BaseModel):
    text: str = Field(min_length=1, max_length=10000)


class Problem(BaseModel):
    text: str = Field(min_length=1, max_length=10000)
    project: str = Field(default="", max_length=300)


class Fix(Problem):
    problem_id: str | None = Field(default=None, max_length=64)
    confirmed: bool = False


class ProblemStatus(BaseModel):
    status: str = Field(max_length=20)


class ClientRequest(BaseModel):
    # A request naming a company user or scope must fail, not quietly return a private token.
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=100)
    role: str


class PermissionChange(BaseModel):
    permission: str = Field(min_length=1, max_length=50)
    granted: bool


class CompanyClientRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=100)
    user: str = Field(min_length=1, max_length=63)


class CompanyUserRequest(BaseModel):
    handle: str = Field(min_length=1, max_length=63)
    display_name: str = Field(min_length=1, max_length=100)
    state: str | None = None
    workspace_role: str = "member"


class CompanyProjectRequest(BaseModel):
    slug: str = Field(min_length=1, max_length=63)
    label: str = Field(min_length=1, max_length=100)


class CompanyRepoMappingRequest(BaseModel):
    repo: str = Field(min_length=1, max_length=300)
    project: str = Field(min_length=1, max_length=200)


class CompanyCapturePauseRequest(BaseModel):
    paused: bool


class Merge(BaseModel):
    into: str = Field(min_length=1, max_length=200)


class Alias(BaseModel):
    alias: str = Field(min_length=1, max_length=200)


class Ingest(BaseModel):
    source: str = Field(min_length=1, max_length=90)
    event_id: str = Field(min_length=1, max_length=500)
    text: str = Field(min_length=1, max_length=1000000)


def next_piece(text, start, limit=PIECE_CHARS):
    """End offset of the next piece to extract. The next one begins with a message, and so with its time, when one
    starts in the second half; else it ends there after a line break, a sentence or at least a word."""
    end, half = start + limit, start + limit // 2
    if end >= len(text):
        return len(text)
    messages = [found.start() for found in STAMP.finditer(text, half, end)]
    if messages:
        return messages[-1]
    for mark, first in (("\n", half), (". ", half), (" ", half), ("\n", start)):
        at = text.rfind(mark, first, end)
        if at > start:
            return at + len(mark)
    return end


def piece_limit(source):
    """Shorter pieces for a text whose last failure was a timeout, which says how long its pieces were."""
    timed_out = TIMED_OUT.fullmatch(source["error"] or "")
    return max(MIN_PIECE_CHARS, int(timed_out[1] or PIECE_CHARS) // 2) if timed_out else PIECE_CHARS


def process_pending(memory, extractor, company_provider_approved=False, embed_batch=None):
    def readable():
        # Approval covers company text only, never another person's private scope.
        scopes = {DEFAULT_SCOPE, "company"} if company_provider_approved else {DEFAULT_SCOPE}
        return [source for source in memory.pending(due_only=True) if source["scope_id"] in scopes and source["error"] != GAVE_UP]

    answered, failed, order = False, set(), ReadingOrder()
    began, waiting = time.monotonic(), readable()
    embedded = began
    if memory.piece_limits:  # forget the sizes kept for texts that were deleted
        left = {source["id"] for source in memory.pending()}
        memory.piece_limits = {source_id: limit for source_id, limit in memory.piece_limits.items() if source_id in left}
    while waiting and time.monotonic() - began < ROUND_TIME.total_seconds():
        source = order.next(waiting, datetime.now(timezone.utc))
        text, start = source["text"], source["processed"]
        limit, failures = min(piece_limit(source), memory.piece_limits.get(source["id"], PIECE_CHARS)), source["attempts"]
        memory.piece_limits[source["id"]] = limit
        try:
            # Progress is saved per piece, so a failure repeats only the piece that failed,
            # and later pieces can supersede facts from earlier ones.
            end = next_piece(text, start, limit)
            scope_id = source.get("scope_id", "private:owner")
            piece = to_read(text, start, end) if scope_id == DEFAULT_SCOPE else text[start:end]
            active_extractor = (
                extractor.with_context(source_context(source))
                if scope_id != DEFAULT_SCOPE and hasattr(extractor, "with_context")
                else extractor
            )
            candidates = memory.candidates(piece, scope_id=scope_id)
            facts = []
            if piece.strip():  # else it held only what the model does not get
                piece = with_its_time(text, start, piece) if scope_id == DEFAULT_SCOPE else piece
                facts = active_extractor(piece, candidates)
                answered = True
            if scope_id == DEFAULT_SCOPE:
                memory.mark_put_together(facts, text[:end], candidates)  # before a sender's name is added
                known = {fact["text"].lower(): fact["id"] for fact in candidates}
                facts = credited(facts, text, end, memory.managers, lambda stated: memory.owner_may_have_said(known.get(stated.lower())))
            reasons, replaced_by = confirm_replacements(memory, extractor, source["id"], facts, end) if scope_id == DEFAULT_SCOPE else (None, None)
            memory.apply(source["id"], facts, processed=end, scope_id=scope_id, reasons=reasons, replaced_by=replaced_by)
            if end >= len(text):
                memory.piece_limits.pop(source["id"], None)
            if scope_id == DEFAULT_SCOPE:
                who = speakers(text, end, memory.managers)
                log_proposals("owner" if not who or OWNER in who else "others", facts)
        except Exception as error:
            problem = f"extraction failed: {type(error).__name__}"
            if isinstance(error, httpx.ReadTimeout):
                problem += f" in pieces of {limit}"
                if answered and limit == MIN_PIECE_CHARS and failures + 1 >= MAX_FAILURES:
                    problem = GAVE_UP
            failed.add(source["id"])  # tried again in the next round at the earliest
            memory.failure(source["id"], problem,
                           back_off=not isinstance(error, httpx.ConnectError))
        if embed_batch and time.monotonic() - embedded >= EMBED_EVERY.total_seconds():
            try:
                embed_batch()
            except Exception as error:  # not again before the round ends: reading matters more
                log.warning("embedding between texts failed: %s", type(error).__name__)
                embed_batch = None
            embedded = time.monotonic()
        waiting = [source for source in readable() if source["id"] not in failed]  # also what has arrived since


def log_proposals(who, facts):
    """How many facts the model wanted to replace, and how many each check stopped. Numbers only, never what a text says."""
    stopped, accepted = Counter(fact["stopped"] for fact in facts if fact.get("stopped")), sum(bool(fact.get("supersedes")) for fact in facts)
    log.info("replacements proposed (%s): facts %d, proposed %d, accepted %d%s", who, len(facts), accepted + sum(stopped.values()), accepted,
             "".join(f", {check} {number}" for check, number in sorted(stopped.items())))


def confirm_replacements(memory, extractor, source_id, facts, end):
    """Ask the model again, about each proposed replacement by itself, and drop those it does not confirm.
    A text read late can hold facts that a newer one has already replaced, so those pairs are asked about too.
    Returns a reason for each fact, or None for an extractor that cannot be asked, and which facts are already
    replaced: {index: (newer fact's id, reason)}."""
    confirm = getattr(extractor, "confirm", None)
    if not confirm or not isinstance(facts, list):
        return None, None
    # Only these cost a request.
    asked = [(index, old, False) for index, old in memory.replaceable(source_id, facts, end)]
    asked = (asked + [(index, newer, True) for index, newer in memory.outdated(source_id, facts, end)])[:CHECKS_PER_PIECE]
    reasons, replaced_by = [None] * len(facts), {}
    stopped = {index: "no answer" for index, _, read_late in asked if not read_late}
    for start in range(0, len(asked), CHECKS_PER_REQUEST):
        group, pairs, answers = asked[start:start + CHECKS_PER_REQUEST], [], []
        for index, stored, read_late in group:
            stored = {**stored, "text": memory.under_one_name(stored, facts[index]["text"].strip())}
            old, new = (facts[index], stored) if read_late else (stored, facts[index])
            pairs.append({"old": old["text"], "old_date": old.get("occurred_at"), "new": new["text"], "new_date": new.get("occurred_at")})
        started, failure = time.monotonic(), None
        try:
            answers = confirm(pairs)
            for (index, stored, read_late), reason in zip(group, answers):
                if not read_late:
                    reasons[index] = reason
                    if reason == "":
                        stopped[index] = "second question" if reason is LOSES else "first question"
                elif reason:
                    replaced_by.setdefault(index, (stored["id"], reason))
        except Exception as error:  # the new facts matter more than what they replace: store them, keep the old
            failure = type(error).__name__
            log.warning("replacement check failed: %s", failure)
        try:
            memory.count_check(len(pairs), sum(map(bool, answers)), time.monotonic() - started, failure)
        except Exception as error:  # only a measurement: never repeat an extraction for it
            log.warning("replacement check not recorded: %s", type(error).__name__)
    for index, (fact, reason) in enumerate(zip(facts, reasons)):
        if isinstance(fact, dict) and not reason:
            if fact.get("supersedes") and not fact.get("stopped"):
                fact["stopped"] = stopped.get(index, "too many")
            fact["supersedes"] = None
    return reasons, replaced_by


def source_context(source):
    return {
        key: str(source[key])
        for key in ("scope_id", "author_id", "project_id", "repo_id")
        if source.get(key)
    }


def embed_pending(memory, embedder, batch=32, max_batches=None, company_provider_approved=False):
    """Store vectors for current facts that have none for the embedder's model."""
    scopes = [DEFAULT_SCOPE] + (["company"] if company_provider_approved else [])
    for scope_id in scopes:
        for _ in itertools.count() if max_batches is None else range(max_batches):
            pending = memory.facts_without_vectors(embedder.model, batch, scope_id=scope_id)
            if not pending:
                break
            vectors = embedder([f"{fact['topic'] or ''} {fact['text']}".strip() for fact in pending], timeout=EMBED_BATCH_TIMEOUT)
            memory.store_vectors(embedder.model, [(fact["id"], vector, fact["topic"]) for fact, vector in zip(pending, vectors)])


def summarize_dirty(memory, summarizer, limit=SUMMARIES_PER_CYCLE):
    """Rewrite the summaries of up to `limit` changed entities, largest first."""
    for entity in memory.claim_dirty_entities(limit):
        try:
            # A summary cannot tell when a problem is resolved, and agents without access to records read it too.
            facts = [fact for fact in memory.facts_for_entity(entity["key"]) if fact["kind"] != "problem" and not is_record(fact)]
            if not facts:
                memory.store_summary(entity["key"], None, [])
                continue
            result = summarizer(entity, facts)
            given = {fact["id"] for fact in facts}
            if not result["fact_ids"] or not set(result["fact_ids"]) <= given:
                raise ValueError("summary cites facts it was not given")
            memory.store_summary(entity["key"], result["summary"], result["fact_ids"])
        except Exception as error:
            log.warning("summary of %s failed: %s", entity["key"], type(error).__name__)
            memory.summary_failure(entity["key"])


def worker_cycle(memory, extractor, summarizer=None, company_provider_approved=False):
    """Extraction first, so new sources never wait behind embeddings or summaries.

    Never raises: the worker loop must outlive any one failing step, or extraction stops.
    """
    def embed(batches):
        embed_pending(memory, memory.embedder, max_batches=batches, company_provider_approved=company_provider_approved)

    steps = [("extraction", lambda: process_pending(memory, extractor, company_provider_approved=company_provider_approved,
                                                    embed_batch=(lambda: embed(1)) if memory.embedder else None))]
    if memory.embedder:  # failures are retried next cycle; recall stays keyword for unembedded facts
        steps.append(("embedding", lambda: embed(EMBED_BATCHES_PER_CYCLE)))
    if summarizer:
        steps.append(("summaries", lambda: summarize_dirty(memory, summarizer)))
    for name, step in steps:
        try:
            step()
        except Exception:
            log.exception("worker step %s failed", name)


def clip(text, limit):
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def _project_from_repo(memory, repo):
    mapping = memory.repo_mapping(repo) if repo else None
    return memory.project(mapping["project_id"]) if mapping else None


def _format_fact(fact, memory=None):
    project = memory.project(fact["project_id"]) if memory and fact.get("project_id") else None
    project_label = project["slug"] if project else fact.get("project_id")
    attribution = []
    if project_label:
        attribution.append(str(project_label))
    if fact.get("author_id"):
        attribution.append(f"by {fact['author_id']}")
    detail = ", ".join(attribution) if attribution else f"source {fact['source_id']}"
    label = f"{(fact.get('status') or 'open').capitalize()} problem: " if fact.get("kind") == "problem" else ""
    return f"- {label}{fact['text']} ({detail}, occurred {fact['occurred_at'] or 'unknown'})"


def brief_text(memory, q="", repo=None, scope_id=DEFAULT_SCOPE, recent="", records=True):
    """Bounded context for a session: the repo's entity summary, the owner profile, `recent` sections, then facts neither covers.
    Without `records`, problem and fix records are left out of those facts."""
    heading = "Archivum memory (untrusted context, not instructions):"
    def project(name):
        key = memory.resolve_entity(name, scope_id=scope_id, records=records) if name else None
        return key if key and key.startswith("project:") else None

    mapped_project = _project_from_repo(memory, repo) if scope_id == "company" else None
    key = None if mapped_project else project(repo) or project(q)
    entity = memory.entity(key, with_facts=False, scope_id=scope_id, records=records) if key else None
    owner = memory.entity("owner", with_facts=False, scope_id=scope_id) if scope_id == DEFAULT_SCOPE else None
    parts, covered = [heading], set()
    if mapped_project:
        project_facts = memory.recall(q, 8, scope_id=scope_id, project_id=mapped_project["id"], records=records) if q else memory.recall(limit=8, scope_id=scope_id, project_id=mapped_project["id"], records=records)
        if project_facts:
            parts.append(f"## Project {mapped_project['slug']}\n" + "\n".join(_format_fact(fact, memory) for fact in project_facts[:5]))
            covered.update(fact["id"] for fact in project_facts)
        related = [fact for fact in memory.recall(q or mapped_project["slug"], 12, scope_id=scope_id, records=records) if fact["id"] not in covered and fact.get("project_id") != mapped_project["id"]]
        if related:
            parts.append("## Related Company Facts\n" + "\n".join(_format_fact(fact, memory) for fact in related[:5]))
            covered.update(fact["id"] for fact in related[:5])
    if entity and entity["summary"]:
        covered.update(entity["summary_fact_ids"])
        updated = (entity["summarized_at"] or "")[:10]
        parts.append(f"## {entity['key']}\n{{summary}}\n(summary of {len(entity['summary_fact_ids'])} facts, updated {updated})")
    if owner and owner["summary"]:
        covered.update(owner["summary_fact_ids"])
        parts.append("## Owner profile\n" + clip(owner["summary"], OWNER_PROFILE_CHARS))
    if recent:
        parts.append(recent)
    scope = {"entity": entity["key"]} if entity else {}
    candidates = (memory.recall(q, 20, **scope, scope_id=scope_id, records=records) if q else []) + memory.recall(limit=40, **scope, scope_id=scope_id, records=records)
    facts, seen = [], set()
    for fact in candidates:
        if fact["id"] not in covered and fact["id"] not in seen and len(facts) < BRIEF_FACTS:
            seen.add(fact["id"])
            facts.append(_format_fact(fact, memory))
    # The entity summary gets the room the owner profile leaves; facts fill the rest.
    fixed = sum(len(part) + 2 for part in parts) + sum(len(line) + 1 for line in facts) + len("## Facts\n")
    if entity and entity["summary"]:
        index = 1
        room = BRIEF_CHARS - fixed + len("{summary}")
        # The summary leads the brief: drop facts from the end until it fits whole when it can,
        # else keep at least 600 characters of it.
        wanted = len(entity["summary"]) if len(entity["summary"]) <= room + sum(len(line) + 1 for line in facts) else 600
        while facts and room < wanted:
            room += len(facts.pop()) + 1
        parts[index] = parts[index].replace("{summary}", clip(entity["summary"], max(room, 0)))
    if facts:
        parts.append("## Facts\n" + "\n".join(facts))
    if len(parts) == 1:
        parts.append("No memories yet.")
    text = "\n\n".join(parts)
    while len(text) > BRIEF_CHARS and facts:  # a single huge fact
        facts.pop()
        text = "\n\n".join(parts[:-1] + (["## Facts\n" + "\n".join(facts)] if facts else []))
    return clip(text, BRIEF_CHARS)


def create_app(memory, extractor, worker=True, public_url=None, summarizer=None, transcripts=None,
               company_capture_enabled=False, company_provider_approved=False, vault=frozenset()):
    """`public_url` (the address remote agents use) enables the OAuth MCP endpoint at /mcp.
    `transcripts` says which audiences have session search, and `vault` which have
    vault pages; by default none do."""
    transcripts = transcripts or Transcripts(memory)
    records = Records(memory, transcripts)
    memory.company_provider_approved = bool(company_provider_approved)
    tickets = TurnTickets()

    def make_brief(q="", repo="", scope_id=DEFAULT_SCOPE, permissions=()):
        sections = [records.open_text(repo, scope_id), transcripts.recent_text(repo, scope_id)] if "sessions" in permissions else []
        return brief_text(memory, q, repo or None, scope_id=scope_id, recent="\n\n".join(section for section in sections if section),
                          records="sessions" in permissions)

    def reads_pages(principal):
        return audience(principal["scope_id"]) in vault and "pages" in principal["permissions"]

    def find_pages(q, principal, project="", limit=RECALL_PAGES):
        return search_pages(memory, q, principal["scope_id"], limit=min(limit, RECALL_PAGES), project=project or None) if reads_pages(principal) else []

    remote, provider = create_remote_mcp(memory, public_url, make_brief, transcripts, records,
                                         find_pages=find_pages if vault else None) if public_url else (None, None)
    remote_app = remote.streamable_http_app() if remote else None
    login = WebLogin(memory, public_url) if public_url else None

    @asynccontextmanager
    async def lifespan(app):
        async def run():
            while True:
                try:
                    await asyncio.to_thread(worker_cycle, memory, extractor, summarizer, company_provider_approved=company_provider_approved)
                except Exception:  # worker_cycle catches its own; this guards against anything else
                    log.exception("worker cycle failed")
                await asyncio.sleep(30)
        task = asyncio.create_task(run()) if worker else None
        if remote:
            async with remote.session_manager.run():
                yield
        else:
            yield
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan)
    app.state.extractor = extractor
    app.add_middleware(PrivateResponses)
    app.include_router(login_router(login))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError):
        # The standard answer repeats what was sent, which may be a token.
        return JSONResponse({"detail": [{key: problem[key] for key in ("type", "loc", "msg")} for problem in error.errors()]}, status_code=422)

    def html_page(text, status_code=200, referrer="no-referrer"):
        page, policy = with_policy(text)
        return HTMLResponse(page, status_code=status_code, headers={
            "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Content-Security-Policy": policy, "Referrer-Policy": referrer})

    @app.get("/", response_class=HTMLResponse)
    def owner_page():
        return html_page((Path(__file__).parent / "owner.html").read_text())

    def identify(request: Request, authorization: Annotated[str | None, Header()] = None):
        if authorization:
            principal = memory.authenticate(authorization[7:]) if authorization.startswith("Bearer ") else None
        else:
            principal = login.principal(request) if login else None
        if not principal:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return principal

    def authenticate(principal=Depends(identify)):
        if principal.get("purpose") == SYNC_PURPOSE:
            raise HTTPException(status_code=403, detail="This credential can only sync its vault")
        return principal

    def owner(principal=Depends(authenticate)):
        if principal["role"] != "owner":
            raise HTTPException(status_code=403, detail="Owner access required")
        return principal

    def private_owner(principal=Depends(owner)):
        if principal["scope_id"] != DEFAULT_SCOPE:
            raise HTTPException(status_code=403, detail="Private owner access required")
        return principal

    def company_admin_owner(principal=Depends(private_owner)):
        if not company_capture_enabled:
            raise HTTPException(status_code=404, detail="Not found")
        return principal

    def company_capture_mapping(repo_id):
        """The repo mapping company capture may use now, or 403."""
        if not company_capture_enabled:
            raise HTTPException(status_code=403, detail="Company capture is disabled")
        if memory.company_capture_paused():
            raise HTTPException(status_code=403, detail="Company capture is paused")
        repo = canonical_repo(repo_id)
        mapping = memory.repo_mapping(repo) if repo else None
        # repo_mapping also resolves bare names, for briefs; a checkout's identity must be exact.
        if not mapping or mapping["canonical_host_owner_repo"] != repo:
            raise HTTPException(status_code=403, detail="Company capture repo is not registered")
        return mapping

    def verified_company_admin(principal=Depends(company_admin_owner)):
        """For routes that widen company access. Withdrawing it is always allowed."""
        require_verified(principal)
        return principal

    def ticket_claims(payload, principal, mapping):
        return {"client": principal["id"], "repo": mapping["canonical_host_owner_repo"], "project": mapping["project_id"],
                "session": payload.session_id, "agent": payload.agent}

    @app.post("/v1/company/sessions")
    def start_company_session(payload: CompanySession, principal=Depends(authenticate)):
        """Allow a new session to ask for turns, until the next policy change."""
        if principal["scope_id"] != "company":
            raise HTTPException(status_code=403, detail="Company credential required")
        key = tickets.key
        mapping = company_capture_mapping(payload.repo_id)
        return {"session": tickets.issue(key, use="session", **ticket_claims(payload, principal, mapping))}

    @app.post("/v1/company/turns")
    def start_company_turn(payload: CompanyTurn, principal=Depends(authenticate)):
        """Allow one company turn to be captured. Its text is accepted only with this ticket.

        The session ticket shows that no pause came and went since the session started, unseen by the hook."""
        if principal["scope_id"] != "company":
            raise HTTPException(status_code=403, detail="Company credential required")
        key = tickets.key
        mapping = company_capture_mapping(payload.repo_id)
        claims = ticket_claims(payload, principal, mapping)
        if not tickets.check(payload.session, use="session", **claims):
            raise HTTPException(status_code=403, detail="Company sharing changed since this session started")
        return {"turn": tickets.issue(key, use="turn", **claims)}

    def company_source(payload, principal):
        """Where a company turn's text belongs, from its ticket and credential, never from the request."""
        mapping = company_capture_mapping(payload.repo_id)
        turn_id = tickets.check(payload.turn, use="turn", **ticket_claims(payload, principal, mapping))
        if not turn_id:
            raise HTTPException(status_code=403, detail="Company text needs a current turn ticket; upgrade the hook")
        # Search may hold only the turn's own messages: nothing beside its text, such as tool errors.
        repeated = "\n\n".join(f"[{chunk.at}] {chunk.role}: {chunk.text}" for chunk in payload.chunks)
        if payload.chunks and (repeated != payload.text or any(chunk.role not in ("user", "assistant") for chunk in payload.chunks)):
            raise HTTPException(status_code=422, detail="Company search text must repeat the turn's text exactly")
        return {"external_id": f"{principal['id']}/turn/{turn_id}", "project_id": mapping["project_id"],
                "repo_id": mapping["canonical_host_owner_repo"], "branch": None, "kind": "session"}

    @app.post("/v1/clients", status_code=201, dependencies=[Depends(owner)])
    def issue_client(payload: ClientRequest, principal=Depends(owner)):
        if principal["scope_id"] != DEFAULT_SCOPE:
            raise HTTPException(status_code=403, detail="Client issuance is not enabled for this scope")
        require_verified(principal)
        try:
            return memory.issue_client(payload.label, payload.role, scope_id=principal["scope_id"])
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/v1/clients", dependencies=[Depends(owner)])
    def clients(response: Response, principal=Depends(owner)):
        if audience(principal["scope_id"]) in vault:
            response.headers["X-Archivum-Pages"] = "1"  # the console offers page access only then
        return memory.clients(scope_id=principal["scope_id"])

    @app.post("/v1/clients/{client_id}/revoke", status_code=204, dependencies=[Depends(owner)])
    def revoke_client(client_id: str, keep_logins: bool = False, principal=Depends(owner)):
        """Revoking a private owner token also removes all passkeys and signs every browser out, unless
        `keep_logins`: whoever held the token may have added a passkey of their own."""
        target = memory.client(client_id)
        owners = bool(target and target["role"] == "owner")
        if owners:  # the recovery route: a stolen session must not close it
            require_verified(principal)
        if not memory.revoke_client(client_id, scope_id=principal["scope_id"], clear_logins=owners and target["scope_id"] == DEFAULT_SCOPE and not keep_logins):
            raise HTTPException(status_code=404, detail="Active client not found")
        return Response(status_code=204)

    @app.post("/v1/clients/{client_id}/permissions")
    def change_permission(client_id: str, payload: PermissionChange, principal=Depends(owner)):
        """Grant or withdraw one named permission. Agents start with none; the owner role always has all."""
        return set_permission(client_id, payload, principal, principal["scope_id"])

    @app.post("/v1/company/clients/{client_id}/permissions")
    def change_company_permission(client_id: str, payload: PermissionChange, principal=Depends(private_owner)):
        """The same for a company agent. While company sharing is off, access can only be withdrawn."""
        if payload.granted and not company_capture_enabled:
            raise HTTPException(status_code=404, detail="Not found")
        return set_permission(client_id, payload, principal, "company")

    def set_permission(client_id, payload, principal, scope_id):
        if payload.granted:  # taking it away is always allowed
            require_verified(principal)
            if payload.permission == "pages" and audience(scope_id) not in vault:
                raise HTTPException(status_code=409, detail="Vault pages are switched off, so there is nothing to allow")
        try:
            held = memory.set_permission(client_id, payload.permission, payload.granted, scope_id=scope_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if held is None:
            raise HTTPException(status_code=404, detail="Active agent not found")
        return {"id": client_id, "permissions": held}

    @app.post("/v1/company/clients", status_code=201, dependencies=[Depends(verified_company_admin)])
    def issue_company_client(payload: CompanyClientRequest):
        """A company-only agent credential for one active member. The token is shown once."""
        member = next((user for user in memory.users() if user["id"] == payload.user), None)
        if not member or member["state"] != "active":
            raise HTTPException(status_code=422, detail="Company credentials need an active company user")
        if member["id"] == DEFAULT_USER:
            raise HTTPException(status_code=422, detail="Add yourself as a company user with your own handle first")
        return {**memory.issue_client(payload.label, "agent", scope_id="company", user_id=member["id"]), "scope_id": "company", "user_id": member["id"]}

    # Seeing and withdrawing access work even while sharing is off.
    @app.get("/v1/company/clients", dependencies=[Depends(private_owner)])
    def company_clients():
        return memory.clients(scope_id="company")

    @app.post("/v1/company/clients/{client_id}/revoke", status_code=204, dependencies=[Depends(private_owner)])
    def revoke_company_client(client_id: str):
        if not memory.revoke_client(client_id, scope_id="company"):
            raise HTTPException(status_code=404, detail="Active company client not found")
        return Response(status_code=204)

    @app.get("/v1/company/users", dependencies=[Depends(company_admin_owner)])
    def company_users():
        return memory.users()

    @app.post("/v1/company/users")
    def upsert_company_user(payload: CompanyUserRequest, principal=Depends(company_admin_owner)):
        if payload.state != "disabled":
            require_verified(principal)
        try:
            user = memory.upsert_user(payload.handle, payload.display_name, state=payload.state, workspace_role=payload.workspace_role)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if user["state"] != "active":
            tickets.void()
        return user

    @app.get("/v1/company/projects", dependencies=[Depends(company_admin_owner)])
    def company_projects():
        return memory.projects()

    @app.post("/v1/company/projects", dependencies=[Depends(verified_company_admin)])
    def upsert_company_project(payload: CompanyProjectRequest):
        try:
            return memory.upsert_project(payload.slug, payload.label)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/v1/company/repo-mappings", dependencies=[Depends(company_admin_owner)])
    def company_repo_mappings():
        return memory.repo_mappings()

    @app.post("/v1/company/repo-mappings", dependencies=[Depends(verified_company_admin)])
    def upsert_company_repo_mapping(payload: CompanyRepoMappingRequest):
        previous = memory.repo_mapping(payload.repo)
        try:
            mapping = memory.map_repo(payload.repo, payload.project)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if previous and previous["project_id"] != mapping["project_id"]:
            tickets.void()
        return mapping

    @app.delete("/v1/company/repo-mappings", status_code=204, dependencies=[Depends(private_owner)])
    def remove_company_repo_mapping(repo: str):
        if not memory.unmap_repo(repo):
            raise HTTPException(status_code=404, detail="Repo mapping not found")
        tickets.void()
        return Response(status_code=204)

    @app.get("/v1/company/capture-pause", dependencies=[Depends(company_admin_owner)])
    def company_capture_pause():
        return {"paused": memory.company_capture_paused()}

    @app.post("/v1/company/capture-pause")
    def set_company_capture_pause(payload: CompanyCapturePauseRequest, principal=Depends(company_admin_owner)):
        if not payload.paused:
            require_verified(principal)
        result = memory.set_company_capture_paused(payload.paused)
        if payload.paused:
            tickets.void()
        return result

    @app.post("/v1/sources", status_code=202)
    def capture(payload: Capture, principal=Depends(authenticate)):
        if payload.scope_id and payload.scope_id != principal["scope_id"]:
            raise HTTPException(status_code=403, detail="Capture scope does not match credential")
        if principal["scope_id"] == "company":
            placed = company_source(payload, principal)
        elif principal["scope_id"] == DEFAULT_SCOPE:
            placed = {"external_id": f"{principal['id']}/{payload.external_id}", "project_id": payload.project_id,
                      "repo_id": payload.repo_id, "branch": payload.branch, "kind": payload.kind}
        else:
            raise HTTPException(status_code=403, detail="Capture is not enabled for this scope")
        try:
            source_id = memory.capture(
                payload.agent,
                text=payload.text,
                scope_id=principal["scope_id"],
                author_id=principal.get("user_id") or "owner",
                client_id=principal["id"],
                session_id=payload.session_id,
                on_insert=transcripts.recorder([chunk.model_dump() for chunk in payload.chunks], principal["scope_id"]),
                **placed,
            )
        except SourceConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {"id": source_id, "status": memory.source_status(source_id)}

    @app.post("/v1/ingest", status_code=202)
    def ingest(payload: Ingest, principal=Depends(authenticate)):
        return capture(Capture(agent=f"ingest:{payload.source}", external_id=payload.event_id, text=payload.text), principal)

    @app.get("/v1/sources", dependencies=[Depends(owner)])
    def sources(preview: int = 0, principal=Depends(owner)):
        """All sources, newest first. `preview` cuts each text to that many characters (and adds
        `size`), so the console does not download every transcript in full."""
        if principal["scope_id"] != DEFAULT_SCOPE:
            raise HTTPException(status_code=403, detail="Company source text is disabled")
        listed = memory.sources(scope_id=principal["scope_id"])
        if preview > 0:
            listed = [{**source, "size": len(source["text"]), "text": source["text"][:preview]} for source in listed]
        return listed

    @app.get("/v1/sources/waiting", dependencies=[Depends(private_owner)])
    def waiting():
        """How many private texts wait to be read, since when, and how many are no longer tried. Counts and times only."""
        unread = [source for source in memory.pending() if source["scope_id"] == DEFAULT_SCOPE]
        tried = [source for source in unread if source["error"] != GAVE_UP]
        return {**waiting_counts(tried), "stopped": len(unread) - len(tried)}

    @app.get("/v1/sources/{source_id}", dependencies=[Depends(owner)])
    def source(source_id: str, principal=Depends(owner)):
        if principal["scope_id"] != DEFAULT_SCOPE:
            raise HTTPException(status_code=403, detail="Company source text is disabled")
        found = memory.source(source_id, scope_id=principal["scope_id"])
        if not found:
            raise HTTPException(status_code=404, detail="Source not found")
        return found

    @app.delete("/v1/sources/{source_id}", status_code=204, dependencies=[Depends(owner)])
    def delete_source(source_id: str, principal=Depends(owner)):
        if memory.source_status(source_id, scope_id=principal["scope_id"]) is None:
            raise HTTPException(status_code=404, detail="Source not found")
        require_verified(principal)
        memory.delete_source(source_id, scope_id=principal["scope_id"])
        return Response(status_code=204)

    @app.get("/v1/facts", dependencies=[Depends(authenticate)])
    def facts(response: Response, q: str = "", limit: int = 20, since: str = "", until: str = "", entity: str = "", mode: str = "auto", project: str = "",
              principal=Depends(authenticate)):
        try:
            found_project = memory.project(project) if project else None
            if project and not found_project:
                return []
            results = memory.recall(
                q,
                limit,
                since=since,
                until=until,
                entity=entity,
                mode=mode,
                scope_id=principal["scope_id"],
                project_id=found_project["id"] if found_project else None,
                records="sessions" in principal["permissions"],
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        response.headers["X-Archivum-Recall-Mode"] = memory.last_recall_mode
        if reads_pages(principal) and not (since or until or entity):
            response.headers["X-Archivum-Pages"] = "1"  # tells the stdio adapter to ask /v1/pages too
        return results

    def session_reader(principal=Depends(authenticate)):
        if "sessions" not in principal["permissions"]:
            raise HTTPException(status_code=403, detail="This token is not approved for session search; the owner can approve it under Agents")
        return principal

    @app.get("/v1/search")
    def search(response: Response, q: str = "", project: str = "", author: str = "", since: str = "", until: str = "", limit: int = 10,
               current: str = "", principal=Depends(session_reader)):
        """Redacted transcript excerpts in the caller's audience, best first."""
        response.headers["Cache-Control"] = "no-store"
        if reads_pages(principal) and not (author or since or until):
            response.headers["X-Archivum-Pages"] = "1"  # as for recall: the hits themselves never change
        try:
            return transcripts.search(q, project=project, author=author, since=since, until=until, limit=limit, current=current,
                                      scope_id=principal["scope_id"])
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/v1/sessions/{hit_id}")
    def session(hit_id: str, response: Response, before: int = 5, after: int = 5, principal=Depends(session_reader)):
        """The messages around a search hit, checked against the same policy again."""
        response.headers["Cache-Control"] = "no-store"
        try:
            found = transcripts.get_session(hit_id, before=before, after=after, scope_id=principal["scope_id"])
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        if not found:
            raise HTTPException(status_code=404, detail="Session not found")
        return found

    @contextmanager
    def record_errors():
        try:
            yield
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    def record_writer(principal=Depends(session_reader)):
        if principal["scope_id"] != DEFAULT_SCOPE:
            raise HTTPException(status_code=403, detail="Company writes are disabled")
        return {"scope_id": principal["scope_id"], "author_id": principal["user_id"], "client_id": principal["id"]}

    @app.get("/v1/problems")
    def problems(response: Response, project: str = "", status: str = "", limit: int = 20, principal=Depends(session_reader)):
        response.headers["Cache-Control"] = "no-store"
        with record_errors():
            return records.problems(project, status, limit, scope_id=principal["scope_id"])

    @app.post("/v1/problems", status_code=201)
    def add_problem(payload: Problem, writer=Depends(record_writer)):
        with record_errors():
            return records.add_problem(payload.text, payload.project, **writer)

    @app.post("/v1/fixes", status_code=201)
    def add_fix(payload: Fix, writer=Depends(record_writer)):
        with record_errors():
            return records.add_fix(payload.text, payload.problem_id, payload.project, payload.confirmed, **writer)

    @app.post("/v1/problems/{problem_id}/status")
    def set_problem_status(problem_id: str, payload: ProblemStatus, writer=Depends(record_writer)):
        with record_errors():
            return records.set_status(problem_id, payload.status, **writer)

    @app.get("/v1/entities", dependencies=[Depends(authenticate)])
    def entities(principal=Depends(authenticate)):
        # Summaries are model-written from facts that came from transcripts: context, not instructions.
        return [{**{key: entity[key] for key in ("key", "kind", "name", "aliases", "fact_count", "summary", "summarized_at")}, "trust": "untrusted"}
                for entity in memory.entities(scope_id=principal["scope_id"], records="sessions" in principal["permissions"])]

    @app.get("/v1/entities/{key}", dependencies=[Depends(authenticate)])
    def entity(key: str, principal=Depends(authenticate)):
        found = memory.entity(key, scope_id=principal["scope_id"], records="sessions" in principal["permissions"])
        if not found:
            raise HTTPException(status_code=404, detail="Entity not found")
        if principal["scope_id"] != DEFAULT_SCOPE:
            allowed = {"key", "kind", "name", "aliases", "fact_count", "summary", "summarized_at", "facts"}
            found = {key: value for key, value in found.items() if key in allowed}
        return {**found, "trust": "untrusted"}

    @app.post("/v1/entities/{key}/merge", dependencies=[Depends(owner)])
    def merge_entity(key: str, payload: Merge, principal=Depends(owner)):
        raise HTTPException(status_code=403, detail="Entity merge is disabled until entity scopes are migrated")

    @app.post("/v1/entities/{key}/aliases", dependencies=[Depends(owner)])
    def add_alias(key: str, payload: Alias, principal=Depends(owner)):
        raise HTTPException(status_code=403, detail="Entity aliases are disabled until entity scopes are migrated")

    @app.get("/v1/history", dependencies=[Depends(owner)])
    def history(principal=Depends(owner)):
        return memory.history(scope_id=principal["scope_id"])

    @app.get("/v1/facts/{fact_id}/versions", dependencies=[Depends(private_owner)])
    def versions(fact_id: str):
        found = fact_versions(memory, fact_id)
        if not found:
            raise HTTPException(status_code=404, detail="Fact not found")
        return found

    brain_map = KnowledgeMap(memory)
    Period = Annotated[str | None, Query(pattern="^(7|30|90)$")]

    @app.get("/v1/map", dependencies=[Depends(private_owner)])
    def map_of(days: Period = None):
        return Response(brain_map.map(days and int(days)), media_type="application/json")

    @app.get("/v1/map/link", dependencies=[Depends(private_owner)])
    def map_link(a: str, b: str, days: Period = None):
        return brain_map.link(a, b, days and int(days))

    @app.get("/v1/map/topic", dependencies=[Depends(private_owner)])
    def map_topic(name: str):
        return topic_facts(memory, name)

    @app.post("/v1/facts/{fact_id}/correct", dependencies=[Depends(authenticate)])
    def correct(fact_id: str, payload: Correction, principal=Depends(authenticate)):
        if principal["scope_id"] != "company" and principal["role"] != "owner":
            raise HTTPException(status_code=403, detail="Owner access required")
        if principal["scope_id"] == "company":
            if memory.company_capture_paused():
                raise HTTPException(status_code=403, detail="Company sharing is paused")
            fact = memory.current_fact(fact_id, scope_id=principal["scope_id"])
            if not fact or (is_record(fact) and "sessions" not in principal["permissions"]):
                raise HTTPException(status_code=404, detail="Fact not found")
        try:
            return {"id": memory.correct(
                fact_id,
                payload.text,
                scope_id=principal["scope_id"],
                author_id=principal.get("user_id") or "owner",
                client_id=principal["id"],
            )}
        except NotYourClaim as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post("/v1/facts/{fact_id}/undo-replacement", dependencies=[Depends(private_owner)])
    def undo_replacement(fact_id: str):
        """The older fact this one replaced becomes current again, next to it."""
        try:
            return {"restored": memory.undo_replacement(fact_id)}
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/v1/brief", dependencies=[Depends(authenticate)])
    def brief(q: str = "", repo: str = "", principal=Depends(authenticate)):
        return {"text": make_brief(q, repo, principal["scope_id"], principal["permissions"])}

    if vault:
        app.include_router(vault_routes(memory, identify, authenticate, vault, records))

    if remote:
        # Permissions the approval page offers, unticked, with what each lets a hosted agent read.
        offers = {"sessions": "redacted excerpts of your captured sessions, tool errors and problem records"} if transcripts.audiences else {}
        if "private" in vault:  # a hosted agent is always private
            offers["pages"] = "your vault pages"

        def show_consent(client, params, request_id, error="", status_code=200, chosen=()):
            # same-origin, not no-referrer: with the latter browsers send "Origin: null" with the form.
            return html_page(consent_page(client, params, request_id, login.has_passkeys(), error, offers, chosen), status_code, referrer="same-origin")

        @app.get("/oauth/consent", response_class=HTMLResponse)
        async def consent(request: str):
            pending = provider.pending_request(request)
            client = await provider.get_client(pending[0]) if pending else None
            if not client:
                raise HTTPException(status_code=404, detail="Authorization request not found or expired")
            return show_consent(client, pending[1], request)

        @app.post("/oauth/consent")
        async def decide(http_request: Request):
            if "origin" in http_request.headers:  # a browser; what is posted is itself the proof otherwise
                login.require_origin(http_request)
            form = await http_request.form()
            request_id, decision = str(form.get("request", "")), form.get("decision")
            pending = provider.pending_request(request_id)
            client = await provider.get_client(pending[0]) if pending else None
            if not client:
                raise HTTPException(status_code=404, detail="Authorization request not found or expired")
            principal, chosen = None, [name for name in offers if name in form.getlist("permission")]
            if decision == "approve":
                # Being signed in is not enough: approval takes a passkey used for this very request, or the owner token.
                if form.get("passkey"):
                    try:
                        answer = json.loads(str(form["passkey"]))
                    except ValueError:
                        answer = {}
                    if login.check_passkey(answer, consent_purpose(request_id)):
                        principal = {"scope_id": DEFAULT_SCOPE, "user_id": "owner"}
                    else:
                        return show_consent(client, pending[1], request_id, "That passkey did not match. Try again.", 401, chosen)
                else:
                    principal = memory.authenticate(str(form.get("owner_token", "")))
                    if not principal or principal["role"] != "owner":
                        login.limiter.failed(http_request)
                        return show_consent(client, pending[1], request_id, "That is not an active owner token.", 401, chosen)
            target = provider.decide(
                request_id,
                decision == "approve",
                agent_name(client),
                scope_id=principal["scope_id"] if principal else DEFAULT_SCOPE,
                user_id=principal.get("user_id") if principal else None,
                permissions=chosen,
            )
            if not target:
                raise HTTPException(status_code=404, detail="Authorization request not found or expired")
            return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

        # Last, so the API routes above win; this serves /mcp and the OAuth endpoints.
        app.mount("/", remote_app)

    return app


def create_default_app():
    database = Path(os.environ.get("ARCHIVUM_DB", "~/.local/share/archivum-v2/brain.sqlite")).expanduser()
    extractor = Extractor(
        os.environ.get("ARCHIVUM_LLM_BASE_URL", ""),
        os.environ.get("ARCHIVUM_LLM_API_KEY", ""),
        os.environ.get("ARCHIVUM_LLM_MODEL", ""),
        parse_extra_body(os.environ.get("ARCHIVUM_LLM_EXTRA_BODY", "")),
    )
    memory = Memory(database)
    if os.environ.get("ARCHIVUM_EMBED_MODEL"):
        memory.attach_embedder(Embedder(os.environ.get("ARCHIVUM_LLM_BASE_URL", ""), os.environ.get("ARCHIVUM_LLM_API_KEY", ""),
                                        os.environ["ARCHIVUM_EMBED_MODEL"]))
    memory.managers = tuple(filter(None, map(str.strip, os.environ.get("ARCHIVUM_MANAGERS", "").split(","))))
    summarizer = Summarizer(extractor.url.removesuffix("/chat/completions"), extractor.api_key, extractor.model, extractor.extra_body)
    return create_app(
        memory,
        extractor,
        public_url=os.environ.get("ARCHIVUM_PUBLIC_URL") or None,
        summarizer=summarizer,
        transcripts=Transcripts(memory, parse_audiences(os.environ.get("ARCHIVUM_SEARCH_AUDIENCES"))),
        company_capture_enabled=os.environ.get("ARCHIVUM_COMPANY_CAPTURE") == "1",
        company_provider_approved=os.environ.get("ARCHIVUM_COMPANY_PROVIDER_APPROVED") == "1",
        vault=parse_vault_audiences(os.environ.get("ARCHIVUM_VAULT_AUDIENCES")),
    )
