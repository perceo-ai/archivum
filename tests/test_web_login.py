import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from archivum_v2 import web_login
from archivum_v2.api import create_app
from archivum_v2.memory import Memory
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
        self.app = create_app(self.memory, lambda text, candidates: [], worker=False, public_url=ORIGIN)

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


# Limits

def test_wrong_tokens_and_links_are_limited_but_passkeys_still_work(site, clock):
    _, passkey = site.with_passkey()
    browser = site.browser()
    for attempt in range(web_login.ATTEMPTS):
        assert browser.post("/v1/session", json={"token": "wrong"} if attempt % 2 else {"link": "wrong"}).status_code == 401
    blocked = browser.post("/v1/session", json={"token": site.token})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    # Guessing must not let a stranger lock the owner out.
    assert sign_in(browser, passkey).status_code == 200
    clock.now += web_login.ATTEMPT_SECONDS + 1
    assert browser.post("/v1/session", json={"token": site.token}).status_code == 200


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


def test_consent_refuses_other_origins_and_limits_guesses(site):
    browser = site.browser()
    request_id = start_authorization(browser, register(browser))[0]
    assert browser.post("/oauth/consent", data={"request": request_id, "owner_token": site.token, "decision": "approve"},
                        headers={"Origin": "https://evil.example"}).status_code == 403
    for _ in range(web_login.ATTEMPTS):
        assert consent(browser, request_id, owner_token="wrong").status_code == 401
    assert consent(browser, request_id, owner_token=site.token).status_code == 429


# Pages and headers

def test_pages_run_only_their_own_scripts_and_private_answers_are_not_cached(site):
    browser = site.signed_in()
    page = browser.get("/")
    policy = page.headers["content-security-policy"]
    nonce = policy.split("'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in page.text and "<script>" not in page.text
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy and "unsafe-inline" not in policy.split("script-src")[1].split(";")[0]
    assert browser.get("/").headers["content-security-policy"] != policy
    answer = browser.get("/v1/facts")
    assert answer.headers["cache-control"] == "no-store" and answer.headers["x-content-type-options"] == "nosniff"
    assert browser.get("/assets/passkey.js").status_code == 200
    assert browser.get("/assets/../api.py").status_code == 404


def test_without_a_public_url_the_token_works_as_before(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    token = memory.issue_client("owner", "owner")["token"]
    with TestClient(create_app(memory, lambda text, candidates: [], worker=False)) as client:
        assert client.get("/v1/session").json() == {"available": False, "origin": None, "signed_in": False, "passkeys": False}
        assert client.post("/v1/session", json={"token": token}).status_code == 404
        assert client.get("/v1/sources", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_login_tables_leave_the_schema_version_alone(site):
    database = sqlite3.connect(site.path)
    assert database.execute("PRAGMA user_version").fetchone()[0] == 4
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
