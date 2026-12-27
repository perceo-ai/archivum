import base64
import hashlib
import re
import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import web_login
from archivum_v2.api import create_app
from archivum_v2.memory import Memory
from archivum_v2.sign_out import sign_out
from archivum_v2.transcripts import Transcripts
from archivum_v2.web_login import device_label

from passkeys import ORIGIN, Passkey
from test_oauth import register, start_authorization

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
SAME = {"Origin": ORIGIN}


class Site:
    """The server plus as many separate browsers as a test needs."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "brain.sqlite"
        self.memory = Memory(self.path)
        client = self.memory.issue_client("owner", "owner")
        self.token, self.token_id = client["token"], client["id"]
        self.app = create_app(self.memory, lambda text, candidates: [], worker=False, public_url=ORIGIN, transcripts=Transcripts(self.memory, {"private"}))

    def browser(self, **headers):
        return TestClient(self.app, base_url=ORIGIN, headers={**SAME, **headers}, follow_redirects=False)

    def signed_in(self, **headers):
        browser = self.browser(**headers)
        assert browser.post("/v1/session", json={"token": self.token}).status_code == 200
        return browser

    def with_passkey(self):
        browser, passkey = self.signed_in(), Passkey()
        assert add_passkey(browser, passkey).status_code == 201
        return browser, passkey


@pytest.fixture
def site(tmp_path):
    return Site(tmp_path)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = web_login.time.time()
        def time(self):
            return self.now
    clock = Clock()
    monkeypatch.setattr(web_login, "time", clock)
    return clock


def options(browser, **body):
    response = browser.post("/v1/session/options", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def add_passkey(browser, passkey):
    asked = browser.post("/v1/passkeys/options")
    return browser.post("/v1/passkeys", json={"passkey": passkey.create(asked.json())}) if asked.status_code == 200 else asked


def sign_in(browser, passkey, **body):
    return browser.post("/v1/session", json={"passkey": passkey.get(options(browser, **body))})


def new_link(browser):
    response = browser.post("/v1/device-links")
    assert response.status_code == 201, response.text
    return response.json()


def code_of(link):
    return urlparse(link["url"]).fragment.removeprefix("link=")


# Signing in

def test_owner_token_signs_in_once_and_the_cookie_carries_on(site):
    browser = site.browser()
    response = browser.post("/v1/session", json={"token": site.token})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert site.token not in response.text and site.token not in cookie
    assert browser.get("/v1/sources").status_code == 200
    assert browser.get("/v1/session").json()["signed_in"] is True
    assert site.browser().get("/v1/sources").status_code == 401


def test_https_cookie_is_secure_and_bound_to_the_host(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    token = memory.issue_client("owner", "owner")["token"]
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url="https://memory.example")
    browser = TestClient(app, base_url="https://memory.example", headers={"Origin": "https://memory.example"})
    cookie = browser.post("/v1/session", json={"token": token}).headers["set-cookie"]
    assert cookie.startswith("__Host-archivum=") and "Secure" in cookie and "Domain" not in cookie


def test_only_the_private_owner_can_sign_in(site):
    agent = site.memory.issue_client("agent", "agent")["token"]
    company = site.memory.issue_client("company", "owner", scope_id="company")["token"]
    for token in ("", "nope", agent, company):
        assert site.browser().post("/v1/session", json={"token": token}).status_code == 401


def test_passkey_signs_in_a_browser_that_never_saw_the_token(site):
    _, passkey = site.with_passkey()
    browser = site.browser()
    assert sign_in(browser, passkey).status_code == 200
    assert browser.get("/v1/history").status_code == 200


def test_passkey_must_be_known_verified_and_from_this_origin(site):
    _, passkey = site.with_passkey()
    browser = site.browser()
    assert sign_in(browser, Passkey()).status_code == 401
    passkey.verified = False  # present but no Face ID, Touch ID or PIN
    assert sign_in(browser, passkey).status_code == 401
    passkey.verified, passkey.origin = True, "https://evil.example"
    assert sign_in(browser, passkey).status_code == 401
    passkey.origin, passkey.rp_id = ORIGIN, "evil.example"
    assert sign_in(browser, passkey).status_code == 401
    passkey.rp_id = "localhost"
    assert sign_in(browser, passkey).status_code == 200


def test_a_passkey_answer_works_once_and_expires(site, clock):
    _, passkey = site.with_passkey()
    browser = site.browser()
    answer = passkey.get(options(browser))
    assert browser.post("/v1/session", json={"passkey": answer}).status_code == 200
    assert browser.post("/v1/session", json={"passkey": answer}).status_code == 401
    late = passkey.get(options(browser))
    clock.now += web_login.CHALLENGE_SECONDS + 1
    assert browser.post("/v1/session", json={"passkey": late}).status_code == 401


def test_a_challenge_this_server_did_not_make_is_refused(site):
    _, passkey = site.with_passkey()
    browser = site.browser()
    asked = options(browser)
    asked["challenge"] = asked["challenge"][:-4] + ("AAAA" if not asked["challenge"].endswith("AAAA") else "BBBB")
    assert browser.post("/v1/session", json={"passkey": passkey.get(asked)}).status_code == 401
    assert browser.post("/v1/session", json={"passkey": {"id": "x"}}).status_code == 401


def test_unauthenticated_requests_store_nothing(site):
    before = site.path.read_bytes()
    for _ in range(50):
        options(site.browser())
    assert site.path.read_bytes() == before


# Adding and removing passkeys

def test_adding_a_passkey_needs_a_recent_check(site, clock):
    browser, passkey = site.with_passkey()
    clock.now += web_login.VERIFIED_SECONDS + 1
    stale = add_passkey(browser, Passkey())
    assert stale.status_code == 403 and stale.headers["x-archivum-verify"] == "1"
    answer = passkey.get(options(browser, purpose="verify"))
    assert browser.post("/v1/session/verify", json={"passkey": answer}).status_code == 200
    assert add_passkey(browser, Passkey()).status_code == 201
    assert add_passkey(site.browser(), Passkey()).status_code == 401


def test_a_registration_answer_belongs_to_one_session_and_works_once(site):
    first, second = site.signed_in(), site.signed_in()
    answer = {"passkey": Passkey().create(first.post("/v1/passkeys/options").json())}
    assert second.post("/v1/passkeys", json=answer).status_code == 400
    assert first.post("/v1/passkeys", json=answer).status_code == 201
    assert first.post("/v1/passkeys", json=answer).status_code == 400


def test_removing_a_passkey_ends_the_sessions_it_opened(site):
    browser, passkey = site.with_passkey()
    phone = site.browser()
    sign_in(phone, passkey)
    listed = browser.get("/v1/devices").json()["passkeys"]
    assert [set(item) for item in listed] == [{"id", "label", "created_at", "last_used_at"}]
    assert browser.delete(f"/v1/passkeys/{listed[0]['id']}").status_code == 204
    assert phone.get("/v1/sources").status_code == 401
    assert sign_in(site.browser(), passkey).status_code == 401
    assert browser.get("/v1/sources").status_code == 200  # opened with the token


# Requests from other sites

@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://localhost.evil.example", None])
def test_changes_from_another_origin_are_refused(site, origin):
    browser = site.signed_in()
    link = code_of(new_link(browser))
    del browser.headers["Origin"]
    headers = {"Origin": origin} if origin else {}
    for method, path, body in (("POST", "/v1/clients", {"label": "x", "role": "agent"}), ("POST", "/v1/device-links", None),
                               ("POST", "/v1/facts/x/correct", {"text": "x"}), ("DELETE", "/v1/session", None), ("DELETE", "/v1/devices", None),
                               ("DELETE", "/v1/sources/x", None), ("POST", "/v1/session", {"token": site.token}), ("POST", "/v1/session", {"link": link}),
                               ("POST", "/v1/session/options", {})):
        assert browser.request(method, path, json=body, headers=headers).status_code == 403, path
    assert browser.get("/v1/sources").status_code == 200
    assert len(site.memory.clients()) == 1


def test_bearer_tokens_do_not_need_an_origin(site):
    client = TestClient(site.app, base_url=ORIGIN)
    assert client.post("/v1/clients", headers={"Authorization": f"Bearer {site.token}"}, json={"label": "x", "role": "agent"}).status_code == 201


# Stolen and ended sessions

def test_a_session_alone_cannot_create_lasting_access(site, clock):
    browser = site.signed_in()
    source = site.memory.capture("manual", "one", "one")
    clock.now += web_login.VERIFIED_SECONDS + 1
    for method, path, body in (("POST", "/v1/clients", {"label": "x", "role": "agent"}), ("POST", "/v1/device-links", None), ("POST", "/v1/passkeys/options", None),
                               ("POST", f"/v1/clients/{site.token_id}/revoke", None), ("DELETE", f"/v1/sources/{source}", None)):
        refused = browser.request(method, path, json=body)
        assert refused.status_code == 403 and refused.headers["x-archivum-verify"] == "1", path
    assert browser.post("/v1/session/verify", json={"token": site.token}).status_code == 200
    assert browser.post("/v1/clients", json={"label": "x", "role": "agent"}).status_code == 201


def test_a_check_made_for_one_session_does_not_lift_another(site, clock):
    browser, passkey = site.with_passkey()
    other = site.browser()
    sign_in(other, passkey)
    clock.now += web_login.VERIFIED_SECONDS + 1
    answer = passkey.get(options(browser, purpose="verify"))
    assert other.post("/v1/session/verify", json={"passkey": answer}).status_code == 401
    assert other.post("/v1/device-links").status_code == 403


def test_devices_are_listed_and_signed_out_one_or_all(site):
    mac, phone, tablet = site.signed_in(), site.signed_in(**{"User-Agent": IPHONE}), site.signed_in()
    devices = mac.get("/v1/devices").json()["devices"]
    assert len(devices) == 3 and sum(device["current"] for device in devices) == 1
    assert all(set(device) == {"id", "label", "method", "created_at", "seen_at", "current"} for device in devices)
    target = next(device for device in devices if device["label"] == "Safari on iPhone")
    assert mac.delete(f"/v1/devices/{target['id']}").status_code == 204
    assert phone.get("/v1/sources").status_code == 401
    assert mac.delete(f"/v1/devices/{target['id']}").status_code == 404
    assert mac.delete("/v1/devices").status_code == 204
    assert tablet.get("/v1/sources").status_code == 401 and mac.get("/v1/sources").status_code == 200


def test_signing_out_ends_the_session_on_the_server(site):
    browser = site.signed_in()
    stolen = dict(browser.cookies)
    assert browser.delete("/v1/session").status_code == 204
    assert TestClient(site.app, base_url=ORIGIN, cookies=stolen).get("/v1/sources").status_code == 401


def test_sessions_end_when_idle_too_old_or_their_token_is_revoked(site, clock):
    idle, busy, revoked = site.signed_in(), site.signed_in(), site.signed_in()
    for _ in range(web_login.SESSION_SECONDS // web_login.IDLE_SECONDS + 1):
        assert busy.get("/v1/sources").status_code == 200
        clock.now += web_login.IDLE_SECONDS - 60
    assert idle.get("/v1/sources").status_code == 401
    assert busy.get("/v1/sources").status_code == 401  # used throughout, but past the overall limit
    fresh = site.signed_in()
    site.memory.revoke_client(site.token_id)
    assert fresh.get("/v1/sources").status_code == 401 and revoked.get("/v1/sources").status_code == 401


def test_signing_in_again_replaces_the_browsers_old_session(site):
    browser = site.signed_in()
    old = dict(browser.cookies)
    browser.post("/v1/session", json={"token": site.token})
    assert dict(browser.cookies) != old
    assert TestClient(site.app, base_url=ORIGIN, cookies=old).get("/v1/sources").status_code == 401


def test_the_database_never_holds_a_usable_secret(site):
    browser = site.signed_in()
    code = code_of(new_link(browser))
    stored = "\n".join(sqlite3.connect(site.path).iterdump())
    for secret in (site.token, code, *dict(browser.cookies).values()):
        assert secret not in stored


# Links for a new device

def test_a_link_signs_in_one_new_device_and_lets_it_add_a_passkey(site, clock):
    link = new_link(site.signed_in())
    assert link["url"].startswith(f"{ORIGIN}/#link=") and link["qr"].startswith("data:image/svg+xml")
    phone = site.browser()
    assert phone.post("/v1/session", json={"link": code_of(link)}).status_code == 200
    assert phone.get("/v1/sources").status_code == 200
    assert phone.post("/v1/device-links").status_code == 403  # a link cannot spawn more links
    assert site.browser().post("/v1/session", json={"link": code_of(link)}).status_code == 401
    assert add_passkey(phone, Passkey()).status_code == 201


def test_a_linked_device_may_add_a_passkey_only_at_first(site, clock):
    phone = site.browser()
    phone.post("/v1/session", json={"link": code_of(new_link(site.signed_in()))})
    clock.now += web_login.VERIFIED_SECONDS + 1
    assert add_passkey(phone, Passkey()).status_code == 403


def test_links_expire_are_replaced_and_die_with_their_session(site, clock):
    browser = site.signed_in()
    late = code_of(new_link(browser))
    clock.now += web_login.LINK_SECONDS + 1
    assert site.browser().post("/v1/session", json={"link": late}).status_code == 401
    replaced = code_of(new_link(browser))
    ended = code_of(new_link(browser))
    assert site.browser().post("/v1/session", json={"link": replaced}).status_code == 401
    browser.delete("/v1/session")
    assert site.browser().post("/v1/session", json={"link": ended}).status_code == 401


def test_a_linked_browser_ends_with_the_token_or_passkey_behind_it(site):
    by_token, passkey = site.with_passkey()
    by_passkey = site.browser()
    sign_in(by_passkey, passkey)
    linked = {}
    for name, maker in (("token", by_token), ("passkey", by_passkey)):
        linked[name] = site.browser()
        linked[name].post("/v1/session", json={"link": code_of(new_link(maker))})
    # A link made by a linked browser leads back to the same token.
    linked["token"].post("/v1/session/verify", json={"token": site.token})
    second_hand = site.browser()
    second_hand.post("/v1/session", json={"link": code_of(new_link(linked["token"]))})
    unused = {"token": code_of(new_link(by_token)), "passkey": code_of(new_link(by_passkey))}

    key = by_token.get("/v1/devices").json()["passkeys"][0]["id"]
    assert by_token.delete(f"/v1/passkeys/{key}").status_code == 204
    assert linked["passkey"].get("/v1/sources").status_code == 401
    assert site.browser().post("/v1/session", json={"link": unused["passkey"]}).status_code == 401
    assert linked["token"].get("/v1/sources").status_code == 200

    site.memory.revoke_client(site.token_id)
    for browser in (linked["token"], second_hand):
        assert browser.get("/v1/sources").status_code == 401
    assert site.browser().post("/v1/session", json={"link": unused["token"]}).status_code == 401


def test_a_link_from_an_expired_session_is_refused(site, clock, monkeypatch):
    monkeypatch.setattr(web_login, "LINK_SECONDS", web_login.IDLE_SECONDS * 2)
    code = code_of(new_link(site.signed_in()))
    clock.now += web_login.IDLE_SECONDS + 1
    assert site.browser().post("/v1/session", json={"link": code}).status_code == 401


def test_revoking_an_owner_token_removes_passkeys_and_signs_out_unless_asked_not_to(site):
    browser, passkey = site.with_passkey()
    sign_in(browser, passkey)
    spare = site.memory.issue_client("spare", "owner")
    agent = site.memory.issue_client("agent", "agent")
    assert browser.post(f"/v1/clients/{agent['id']}/revoke").status_code == 204
    assert browser.post(f"/v1/clients/{site.token_id}/revoke", params={"keep_logins": True}).status_code == 204
    assert browser.get("/v1/sources").status_code == 200
    assert browser.post(f"/v1/clients/{spare['id']}/revoke").status_code == 204
    assert browser.get("/v1/sources").status_code == 401
    assert sign_in(site.browser(), passkey).status_code == 401


def test_revoking_a_company_owner_token_leaves_the_private_console_alone(site):
    browser = site.signed_in()
    company = [site.memory.issue_client(name, "owner", scope_id="company") for name in ("one", "two")]
    headers = {"Authorization": f"Bearer {company[0]['token']}"}
    assert site.browser().post(f"/v1/clients/{company[1]['id']}/revoke", headers=headers).status_code == 204
    assert browser.get("/v1/sources").status_code == 200


def test_an_opened_link_survives_a_reload_without_being_used_up(site, clock):
    link = code_of(new_link(site.signed_in()))
    phone = site.browser()
    assert phone.get("/v1/session").json()["link"] is False
    held = phone.post("/v1/session/link", json={"link": link})
    assert held.status_code == 204
    cookie = held.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert phone.get("/v1/session").json()["link"] is True
    assert phone.get("/v1/sources").status_code == 401  # opening it signs nobody in
    assert phone.post("/v1/session", json={"held_link": True}).status_code == 200
    assert phone.get("/v1/sources").status_code == 200
    assert phone.get("/v1/session").json()["link"] is False
    assert site.browser().post("/v1/session/link", json={"link": link}).status_code == 401
    assert site.browser().post("/v1/session", json={"held_link": True}).status_code == 401


# Limits

def test_only_wrong_secrets_are_limited_so_a_stranger_cannot_block_the_owner(site, clock):
    owner, passkey = site.with_passkey()
    link = code_of(new_link(owner))
    browser = site.browser()
    for attempt in range(web_login.ATTEMPTS):
        assert browser.post("/v1/session", json={"token": "wrong"} if attempt % 2 else {"link": "wrong"}).status_code == 401
    blocked = browser.post("/v1/session", json={"token": "wrong"})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert owner.post("/v1/session/verify", json={"token": "wrong"}).status_code == 429
    # From the same address, everything that is right still works.
    assert owner.post("/v1/session/verify", json={"token": site.token}).status_code == 200
    assert browser.post("/v1/session", json={"token": site.token}).status_code == 200
    assert site.browser().post("/v1/session", json={"link": link}).status_code == 200
    assert sign_in(site.browser(), passkey).status_code == 200
    clock.now += web_login.ATTEMPT_SECONDS + 1
    assert browser.post("/v1/session", json={"token": "wrong"}).status_code == 401


def test_refused_requests_do_not_repeat_the_secret(site):
    browser = site.signed_in()
    for path, body in (("/v1/session", {"token": "S3CRET" * 200}), ("/v1/session", {"token": ["S3CRET"]}), ("/v1/session", {"link": {"a": "S3CRET"}}),
                       ("/v1/session/verify", {"token": "S3CRET" * 200}), ("/v1/session/link", {"link": "S3CRET" * 200}), ("/v1/passkeys", {"passkey": "S3CRET"})):
        refused = browser.post(path, json=body)
        assert refused.status_code == 422 and "S3CRET" not in refused.text and refused.json()["detail"][0]["msg"], path
    broken = browser.post("/v1/session", content='{"token": "S3CRET', headers={"Content-Type": "application/json"})
    assert broken.status_code == 422 and "S3CRET" not in broken.text


def test_limits_are_per_address_and_large_bodies_are_refused(site):
    noisy = TestClient(site.app, base_url=ORIGIN, headers=SAME, client=("203.0.113.9", 1))
    for _ in range(web_login.ATTEMPTS + 1):
        last = noisy.post("/v1/session", json={"token": "wrong"})
    assert last.status_code == 429
    assert site.browser().post("/v1/session", json={"token": site.token}).status_code == 200
    assert site.browser().post("/v1/session", json={"token": "x" * 100_000}).status_code == 413


# Approving OAuth agents

def consent(browser, request_id, **fields):
    return browser.post("/oauth/consent", data={"request": request_id, "decision": "approve", **fields})


def test_an_agent_is_approved_with_a_passkey_made_for_that_request(site):
    import json
    _, passkey = site.with_passkey()
    browser = site.browser()
    client_id = register(browser)
    first, second = start_authorization(browser, client_id)[0], start_authorization(browser, client_id)[0]
    page = browser.get("/oauth/consent", params={"request": first})
    only_own_scripts(page)
    assert "approve-passkey" in page.text and "agent.example" in page.text
    answer = json.dumps(passkey.get(options(browser, purpose="consent", request=first)))
    assert consent(browser, second, passkey=answer).status_code == 401
    approved = consent(browser, first, passkey=answer)
    assert approved.status_code == 302 and "code" in parse_qs(urlparse(approved.headers["location"]).query)
    assert consent(browser, second, passkey=answer).status_code == 401


def test_being_signed_in_never_approves_an_agent(site):
    import json
    browser, passkey = site.with_passkey()
    request_id = start_authorization(browser, register(browser))[0]
    assert consent(browser, request_id).status_code == 401
    for purpose in ("signin", "verify"):
        answer = json.dumps(passkey.get(options(browser, purpose=purpose)))
        assert consent(browser, request_id, passkey=answer).status_code == 401
    assert not any(client["label"].startswith("oauth") for client in site.memory.clients())


def permissions(site):
    return {client["label"]: client["permissions"] for client in site.memory.clients() if client["role"] == "agent"}


def test_an_agent_reads_sessions_only_if_the_box_was_ticked(site):
    import json
    _, passkey = site.with_passkey()
    browser = site.browser()
    for ticked in ({}, {"permission": "sessions"}):
        request_id = register_as(browser, f"Agent {len(ticked)}", "https://agent.example/cb")
        assert 'value="sessions">' in browser.get("/oauth/consent", params={"request": request_id}).text  # offered, unticked
        answer = json.dumps(passkey.get(options(browser, purpose="consent", request=request_id)))
        assert consent(browser, request_id, passkey=answer, **ticked).status_code == 302
    assert permissions(site) == {"oauth: Agent 0": [], "oauth: Agent 1": ["sessions"]}


def test_a_wrong_answer_keeps_the_box_as_it_was(site):
    browser = site.browser()
    request_id = register_as(browser, "Agent", "https://agent.example/cb")
    for wrong in ({"owner_token": "wrong"}, {"passkey": "{}"}):
        assert 'value="sessions" checked>' in consent(browser, request_id, permission="sessions", **wrong).text
        assert 'value="sessions">' in consent(browser, request_id, **wrong).text


def test_consent_refuses_other_origins_and_limits_guesses(site):
    browser = site.browser()
    request_id = start_authorization(browser, register(browser))[0]
    assert browser.post("/oauth/consent", data={"request": request_id, "owner_token": site.token, "decision": "approve"},
                        headers={"Origin": "https://evil.example"}).status_code == 403
    for _ in range(web_login.ATTEMPTS):
        assert consent(browser, request_id, owner_token="wrong").status_code == 401
    assert consent(browser, request_id, owner_token="wrong").status_code == 429
    assert consent(browser, request_id, owner_token=site.token).status_code == 302  # the right one is never blocked


def register_as(browser, name, redirect):
    registered = browser.post("/register", json={"client_name": name, "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
                                                 "token_endpoint_auth_method": "none"})
    assert registered.status_code == 201, registered.text
    asked = browser.get("/authorize", params={"response_type": "code", "client_id": registered.json()["client_id"], "redirect_uri": redirect,
                                              "code_challenge": "x" * 43, "code_challenge_method": "S256", "resource": f"{ORIGIN}/mcp"})
    return parse_qs(urlparse(asked.headers["location"]).query)["request"][0]


def shown(browser, name, redirect):
    """The name, the address and the whole text of the approval page."""
    import html
    import re
    page = browser.get("/oauth/consent", params={"request": register_as(browser, name, redirect)}).text
    host = re.search(r'<span class="host">(.*?)</span>', page)[1]
    return html.unescape(re.search(r"<h1>Connect <bdi>(.*?)</bdi>", page)[1]), html.unescape(host), page


@pytest.mark.parametrize("redirect,host", [
    ("https://claude.ai:443@evil.example/cb", "evil.example"),
    ("https://claude.ai%2Fcallback:pass@evil.example:8443/claude.ai", "evil.example:8443"),
    ("https://claude.ai\\@evil.example/cb", "claude.ai"),
    ("http://localhost:3118/callback", "localhost:3118"),
    ("https://agent.example/callback?next=claude.ai", "agent.example"),
])
def test_approval_shows_only_where_the_answer_really_goes(site, redirect, host):
    browser = site.browser()
    _, address, _ = shown(browser, "Claude", redirect)
    assert address == host
    # What is shown is where the browser is really sent.
    request_id = register_as(browser, "Claude", redirect)
    target = consent(browser, request_id, owner_token=site.token).headers["location"]
    assert urlparse(target).netloc.rpartition("@")[2].removesuffix(":443") == host


def test_approval_names_an_app_link_by_its_scheme(site):
    _, address, page = shown(site.browser(), "Editor", "cursor://claude.ai/callback")
    assert address == "an app on this device (cursor:)"


def test_approval_shortens_and_cleans_names(site):
    browser = site.browser()
    name, _, page = shown(browser, "Claude" + " padding" * 500, "https://evil.example/cb")
    assert len(name) <= 80 and name.endswith("…")
    assert "padding " * 40 not in page
    name, _, _ = shown(browser, "Cla\u200bude\u202e\n\n\t desktop", "https://evil.example/cb")
    assert name == "Claude desktop"
    name, _, _ = shown(browser, "\u200b\u202e", "https://evil.example/cb")
    assert name == "An agent without a name"


@pytest.mark.parametrize("name,redirect,warned", [
    ("Claude", "https://claude.example/cb", False),
    ("Café Niño 2.0 – beta", "https://claude.example/cb", False),
    ("Cl\u0430ude", "https://claude.example/cb", True),  # Cyrillic a
    ("Cl\u0251ude", "https://claude.example/cb", True),  # Latin alpha
    ("Claude", "https://cl\u0430ude.example/cb", True),
    ("Claude", "https://xn--clude-7ve.example/cb", True),
])
def test_approval_warns_about_look_alike_characters(site, name, redirect, warned):
    _, address, page = shown(site.browser(), name, redirect)
    assert ("can imitate" in page) is warned
    assert address.isascii()


def test_an_approved_agent_is_listed_under_the_cleaned_name(site):
    browser = site.browser()
    request_id = register_as(browser, "Cla\u200bude" + "x" * 300, "https://evil.example/cb")
    assert consent(browser, request_id, owner_token=site.token).status_code == 302
    label = next(client["label"] for client in site.memory.clients() if client["role"] == "agent")
    assert label.startswith("oauth: Claudexxx") and len(label) <= 100


# Together with session search

def test_a_signed_in_browser_reads_and_writes_like_the_owner_token(site):
    source = site.memory.capture("claude", "one", "x")
    site.memory.apply(source, [{"text": "Lighthouse is blue", "topic": "project:lighthouse:color"}])
    browser, token = site.signed_in(), {"Authorization": f"Bearer {site.token}"}
    problem = browser.post("/v1/problems", json={"text": "The lamp flickers", "project": "lighthouse"})
    assert problem.status_code == 201, problem.text
    assert browser.post(f"/v1/problems/{problem.json()['id']}/status", json={"status": "resolved"}).status_code == 200
    for path in ("/v1/facts", "/v1/facts?q=lighthouse", "/v1/entities", "/v1/entities/project:lighthouse", "/v1/history", "/v1/sources", "/v1/clients",
                 "/v1/brief?repo=lighthouse", "/v1/problems", "/v1/search?q=lamp"):
        mine, theirs = browser.get(path), site.browser().get(path, headers=token)
        assert mine.status_code == theirs.status_code == 200, path
        assert mine.json() == theirs.json(), path


def test_letting_an_agent_read_sessions_needs_a_recent_check(site):
    browser, agent = site.signed_in(), site.memory.issue_client("laptop", "agent")
    path = f"/v1/clients/{agent['id']}/permissions"
    with site.memory.connect() as database:
        database.execute("UPDATE web_sessions SET verified_at = 0")
    refused = browser.post(path, json={"permission": "sessions", "granted": True})
    assert refused.status_code == 403 and refused.headers["x-archivum-verify"] == "1"
    assert permissions(site) == {"laptop": []}
    assert browser.post(path, json={"permission": "sessions", "granted": False}).status_code == 200  # taking away is always allowed
    assert browser.post("/v1/session/verify", json={"token": site.token}).status_code == 200
    assert browser.post(path, json={"permission": "sessions", "granted": True}).json()["permissions"] == ["sessions"]


def test_a_passkey_being_added_while_logins_are_cleared_is_not_kept(site, monkeypatch):
    browser, check = site.signed_in(), web_login.webauthn.verify_registration_response

    def cleared_meanwhile(**arguments):
        result = check(**arguments)
        with site.memory.connect() as database:
            sign_out(database, passkeys=True)
        return result

    monkeypatch.setattr(web_login.webauthn, "verify_registration_response", cleared_meanwhile)
    assert add_passkey(browser, Passkey()).status_code == 400
    assert site.browser().get("/v1/session").json()["passkeys"] is False


def test_a_passkey_is_not_kept_when_the_token_behind_the_session_is_revoked_meanwhile(site, monkeypatch):
    browser, check = site.signed_in(), web_login.webauthn.verify_registration_response
    monkeypatch.setattr(web_login.webauthn, "verify_registration_response", lambda **arguments: (check(**arguments), site.memory.revoke_client(site.token_id))[0])
    assert add_passkey(browser, Passkey()).status_code == 400
    assert site.browser().get("/v1/session").json()["passkeys"] is False


# Pages and headers

def only_own_scripts(page):
    """The policy names the exact scripts of the page: no address and no nonce, which a proxy could copy to a script it adds."""
    policy = dict(part.strip().split(" ", 1) for part in page.headers["content-security-policy"].split(";"))
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", page.text, re.DOTALL)
    assert scripts and not any(attributes for attributes, _ in scripts)
    assert policy["script-src"].split() == ["'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'" for _, text in scripts]
    assert policy["default-src"] == "'none'" and policy["frame-ancestors"] == "'none'" and policy["base-uri"] == "'none'" and policy["connect-src"] == "'self'"


def test_pages_run_only_their_own_scripts_and_private_answers_are_not_cached(site):
    browser = site.signed_in()
    page = browser.get("/")
    only_own_scripts(page)
    assert "/assets/" not in page.text and browser.get("/assets/passkey.js").status_code == 404
    answer = browser.get("/v1/facts")
    assert answer.headers["cache-control"] == "no-store" and answer.headers["x-content-type-options"] == "nosniff"


def test_without_a_public_url_the_token_works_as_before(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    token = memory.issue_client("owner", "owner")["token"]
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        assert client.get("/v1/session").json() == {"available": False, "origin": None, "signed_in": False, "passkeys": False, "link": False}
        assert client.post("/v1/session", json={"token": token}).status_code == 404
        assert client.get("/v1/sources", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_login_tables_leave_the_schema_version_alone(site):
    Memory(site.path.with_name("without.sqlite"))
    versions = [sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] for path in (site.path, site.path.with_name("without.sqlite"))]
    assert versions[0] == versions[1]
    Memory(site.path)  # opens again without the login module


@pytest.mark.parametrize("agent,label", [
    (IPHONE, "Safari on iPhone"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36", "Chrome on Mac"),
    ("Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36", "Chrome on Android"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0", "Firefox on Windows"),
    ("<script>alert(1)</script>", "Unknown browser"), ("", "Unknown browser"),
])
def test_device_labels_come_from_a_fixed_list(agent, label):
    assert device_label(agent) == label
