"""Signing the owner in to the console with a passkey, the owner token, or a one-time link.

Only pages served from ARCHIVUM_PUBLIC_URL can use this: that address fixes the passkey's
relying party and the one origin allowed to make changes, so nothing depends on Host or
forwarded headers. Anywhere else the console keeps using a bearer token.

Being signed in is enough to read and correct memory. Anything that hands out access or
destroys something also needs a check (passkey or owner token) from the last few minutes.
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import struct
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import segno
import webauthn
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .memory import DEFAULT_SCOPE, DEFAULT_USER, PERMISSIONS

DAY = 24 * 3600
SESSION_SECONDS = 180 * DAY
IDLE_SECONDS = 30 * DAY
VERIFIED_SECONDS = 300
CHALLENGE_SECONDS = 300
LINK_SECONDS = 180
SEEN_EVERY_SECONDS = 300
ATTEMPTS = 10
ATTEMPT_SECONDS = 300
MAX_BODY = 64 * 1024
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def device_label(user_agent):
    """A name for a browser, built only from fixed words: the header itself is never stored."""
    agent = user_agent or ""
    systems = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Macintosh", "Mac"), ("Windows", "Windows"), ("CrOS", "ChromeOS"), ("Linux", "Linux"))
    browsers = (("Edg", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
    system = next((name for mark, name in systems if mark in agent), None)
    browser = next((name for mark, name in browsers if mark in agent), None)
    return f"{browser or 'Browser'} on {system}" if system else "Unknown browser"


class Limiter:
    """Counts failed guesses per address, in memory."""

    def __init__(self):
        self.failures, self.lock = {}, threading.Lock()

    @staticmethod
    def key(request):
        host = request.client.host if request.client else ""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return host
        # One IPv6 customer usually holds a whole /64.
        return str(ipaddress.ip_network((address, 64), strict=False)) if address.version == 6 else host

    def failed(self, request):
        """Count a wrong secret, and refuse once there were too many. Call it only after checking the secret:
        a right one must always get in, or strangers sharing an address with the owner could lock them out.
        (Slowing guesses down adds nothing to 256-bit secrets; this keeps noise and load in check.)"""
        now, key = time.time(), self.key(request)
        with self.lock:
            if len(self.failures) > 10000:
                self.failures = {name: times for name, times in self.failures.items() if times[-1] > now - ATTEMPT_SECONDS}
            recent = [when for when in self.failures.get(key, []) if when > now - ATTEMPT_SECONDS]
            if len(recent) < ATTEMPTS:
                self.failures[key] = [*recent, now]
                return
        raise HTTPException(status_code=429, detail="Too many wrong attempts. Wait a few minutes.",
                            headers={"Retry-After": str(int(recent[0] + ATTEMPT_SECONDS - now) + 1)})


class WebLogin:
    def __init__(self, memory, public_url):
        self.memory = memory
        parsed = urlparse(public_url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        self.rp_id = parsed.hostname
        self.secure = parsed.scheme == "https"
        self.cookie = "__Host-archivum" if self.secure else "archivum"
        self.link_cookie = f"{self.cookie}-link"
        self.limiter = Limiter()
        self._key, self._used, self._lock = secrets.token_bytes(32), {}, threading.Lock()
        # Additive tables, created like the OAuth ones: no schema version, and older code ignores them.
        # That only holds for this first shape. Any later change to them needs a numbered migration.
        with memory.connect() as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS web_passkeys (
                    id TEXT PRIMARY KEY, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL,
                    label TEXT NOT NULL, created_at REAL NOT NULL, last_used_at REAL
                );
                CREATE TABLE IF NOT EXISTS web_sessions (
                    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, label TEXT NOT NULL, method TEXT NOT NULL,
                    passkey_id TEXT REFERENCES web_passkeys(id) ON DELETE CASCADE, client_id TEXT,
                    created_at REAL NOT NULL, seen_at REAL NOT NULL, verified_at REAL
                );
                CREATE TABLE IF NOT EXISTS web_links (
                    code_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL,
                    session_id TEXT NOT NULL UNIQUE REFERENCES web_sessions(id) ON DELETE CASCADE
                );
            """)

    # Challenges are signed rather than stored, so strangers asking for them cost no memory.
    # Each names its purpose; only the ones that were answered correctly are remembered, to refuse replays.

    def _seal(self, purpose, body):
        return hmac.new(self._key, body + purpose.encode(), hashlib.sha256).digest()

    def challenge(self, purpose):
        body = secrets.token_bytes(16) + struct.pack(">d", time.time() + CHALLENGE_SECONDS)
        return body + self._seal(purpose, body)

    def _answered(self, credential, purpose):
        """The challenge a response answers, if this server issued it for this purpose and it is still good."""
        client_data = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        challenge = base64url_to_bytes(client_data["challenge"])
        body, seal = challenge[:24], challenge[24:]
        if not hmac.compare_digest(seal, self._seal(purpose, body)) or struct.unpack(">d", body[16:])[0] < time.time():
            raise ValueError("challenge is unknown or expired")
        return challenge

    def _spend(self, challenge):
        now = time.time()
        with self._lock:
            self._used = {used: expires for used, expires in self._used.items() if expires >= now}
            if challenge in self._used:
                raise ValueError("challenge was already answered")
            self._used[challenge] = now + CHALLENGE_SECONDS

    # Passkeys

    def has_passkeys(self):
        with self.memory.connect() as database:
            return database.execute("SELECT 1 FROM web_passkeys LIMIT 1").fetchone() is not None

    def sign_options(self, purpose):
        # No list of accepted passkeys: that would tell strangers which ones exist.
        return json.loads(webauthn.options_to_json(webauthn.generate_authentication_options(
            rp_id=self.rp_id, challenge=self.challenge(purpose), timeout=CHALLENGE_SECONDS * 1000, user_verification=UserVerificationRequirement.REQUIRED)))

    def check_passkey(self, credential, purpose):
        """The id of the passkey that signed for this purpose, or None."""
        try:
            challenge = self._answered(credential, purpose)
            passkey_id = bytes_to_base64url(base64url_to_bytes(credential["id"]))
            with self.memory.connect() as database:
                row = database.execute("SELECT * FROM web_passkeys WHERE id = ?", (passkey_id,)).fetchone()
            if not row:
                return None
            verified = webauthn.verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=self.rp_id, expected_origin=self.origin,
                credential_public_key=row["public_key"], credential_current_sign_count=row["sign_count"], require_user_verification=True)
            self._spend(challenge)
        except Exception:  # anything malformed is simply not a valid answer
            return None
        with self.memory.connect() as database:
            database.execute("UPDATE web_passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?", (verified.new_sign_count, time.time(), passkey_id))
        return passkey_id

    def create_options(self, session_id):
        with self.memory.connect() as database:
            known = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(row["id"])) for row in database.execute("SELECT id FROM web_passkeys")]
        return json.loads(webauthn.options_to_json(webauthn.generate_registration_options(
            rp_id=self.rp_id, rp_name="Archivum", user_name="Archivum owner", user_id=hashlib.sha256(b"archivum:owner").digest(),
            challenge=self.challenge(f"create:{session_id}"), timeout=CHALLENGE_SECONDS * 1000, exclude_credentials=known,
            authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED))))

    def add_passkey(self, session_id, credential, label):
        try:
            challenge = self._answered(credential, f"create:{session_id}")
            verified = webauthn.verify_registration_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=self.rp_id, expected_origin=self.origin, require_user_verification=True)
            self._spend(challenge)
        except Exception:
            return None
        passkey_id, now = bytes_to_base64url(verified.credential_id), time.time()
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if not self._live(database, "id", session_id):  # signed out or revoked since the request came in
                return None
            added = database.execute("INSERT OR IGNORE INTO web_passkeys VALUES (?, ?, ?, ?, ?, NULL)",
                                     (passkey_id, verified.credential_public_key, verified.sign_count, label, now)).rowcount
            if added:
                database.execute("UPDATE web_sessions SET verified_at = ? WHERE id = ?", (now, session_id))
        return passkey_id if added else None

    def passkeys(self):
        with self.memory.connect() as database:
            return [dict(row) for row in database.execute("SELECT id, label, created_at, last_used_at FROM web_passkeys ORDER BY created_at")]

    def remove_passkey(self, passkey_id):
        """Also ends every session the passkey opened (by cascade)."""
        with self.memory.connect() as database:
            return database.execute("DELETE FROM web_passkeys WHERE id = ?", (passkey_id,)).rowcount > 0

    # Owner token

    def check_token(self, token):
        """The id of the private owner's client this token belongs to, or None."""
        client = self.memory.authenticate(token)
        return client["id"] if client and client["role"] == "owner" and client["scope_id"] == DEFAULT_SCOPE else None

    # Sessions

    def open(self, label, method, passkey_id=None, client_id=None, replacing=None):
        """A new session that lives only as long as the passkey or owner token behind it. None if that has just gone."""
        token, now = secrets.token_urlsafe(32), time.time()
        with self.memory.connect() as database:
            database.execute("BEGIN IMMEDIATE")
            if passkey_id and not database.execute("SELECT 1 FROM web_passkeys WHERE id = ?", (passkey_id,)).fetchone():
                return None
            database.execute("DELETE FROM web_sessions WHERE created_at < ? OR seen_at < ? OR token_hash = ?",
                             (now - SESSION_SECONDS, now - IDLE_SECONDS, digest(replacing or "")))
            database.execute("INSERT INTO web_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (secrets.token_hex(12), digest(token), label, method, passkey_id, client_id, now, now, None if method == "link" else now))
        return token

    def session(self, token):
        if not token:
            return None
        now = time.time()
        with self.memory.connect() as database:
            row = self._live(database, "token_hash", digest(token))
            if row and row["seen_at"] < now - SEEN_EVERY_SECONDS:
                database.execute("UPDATE web_sessions SET seen_at = ? WHERE id = ?", (now, row["id"]))
        return dict(row) if row else None

    @staticmethod
    def _live(database, column, value):
        """The session, unless it is too old or idle or the owner token behind it was revoked."""
        now = time.time()
        return database.execute(
            f"SELECT * FROM web_sessions s WHERE {column} = ? AND created_at >= ? AND seen_at >= ? "
            "AND (client_id IS NULL OR EXISTS (SELECT 1 FROM clients c WHERE c.id = s.client_id AND c.revoked_at IS NULL))",
            (value, now - SESSION_SECONDS, now - IDLE_SECONDS)).fetchone()

    def principal(self, request):
        """Who a request's cookie signs in, or None. Changes must come from our own page."""
        session = self.session(request.cookies.get(self.cookie))
        if not session:
            return None
        if request.method not in SAFE_METHODS:
            self.require_origin(request)
        return {"id": f"web:{session['id']}", "label": session["label"], "role": "owner", "scope_id": DEFAULT_SCOPE, "user_id": DEFAULT_USER,
                "permissions": list(PERMISSIONS), "session": session, "verified": (session["verified_at"] or 0) > time.time() - VERIFIED_SECONDS}

    def require_origin(self, request):
        if request.headers.get("origin", "").lower() != self.origin:
            raise HTTPException(status_code=403, detail="This request did not come from the Archivum page.")

    def verify(self, session_id):
        with self.memory.connect() as database:
            database.execute("UPDATE web_sessions SET verified_at = ? WHERE id = ?", (time.time(), session_id))

    def devices(self, current):
        now = time.time()
        with self.memory.connect() as database:
            rows = database.execute("SELECT id, label, method, created_at, seen_at FROM web_sessions WHERE created_at >= ? AND seen_at >= ? ORDER BY seen_at DESC",
                                    (now - SESSION_SECONDS, now - IDLE_SECONDS)).fetchall()
        return [{**dict(row), "current": row["id"] == current} for row in rows]

    def close(self, session_id):
        with self.memory.connect() as database:
            return database.execute("DELETE FROM web_sessions WHERE id = ?", (session_id,)).rowcount > 0

    def close_all(self, except_id=None):
        """Links made by a session end with it (by cascade)."""
        with self.memory.connect() as database:
            database.execute("DELETE FROM web_sessions WHERE id IS NOT ?", (except_id,))

    # Links for a new device

    def link(self, session_id):
        """A one-time address. The code sits after '#', which browsers never send, so it stays out of logs."""
        code = secrets.token_urlsafe(32)
        with self.memory.connect() as database:
            database.execute("DELETE FROM web_links WHERE expires_at < ? OR session_id = ?", (time.time(), session_id))
            database.execute("INSERT INTO web_links VALUES (?, ?, ?)", (digest(code), time.time() + LINK_SECONDS, session_id))
        return f"{self.origin}/#link={code}"

    def link_maker(self, code, use=False):
        """The session that made a good link, or None. `use` spends the link, whatever the answer."""
        with self.memory.connect() as database:
            row = database.execute("SELECT session_id FROM web_links WHERE code_hash = ? AND expires_at >= ?", (digest(code or ""), time.time())).fetchone()
            if row and use and not database.execute("DELETE FROM web_links WHERE code_hash = ?", (digest(code),)).rowcount:
                return None  # someone else was quicker
            return self._live(database, "id", row["session_id"]) if row else None


class SignIn(BaseModel):
    passkey: dict | None = None
    token: str | None = Field(None, max_length=500)
    link: str | None = Field(None, max_length=500)
    held_link: bool = False


class HeldLink(BaseModel):
    link: str = Field(max_length=500)


class Check(BaseModel):
    passkey: dict | None = None
    token: str | None = Field(None, max_length=500)


class Asked(BaseModel):
    purpose: str = Field("signin", pattern="^(signin|verify|consent)$")
    request: str = Field("", max_length=200)


class NewPasskey(BaseModel):
    passkey: dict


def require_verified(principal):
    """For actions that hand out access or destroy something. Bearer tokens are their own proof."""
    if principal.get("verified") is False:
        raise HTTPException(status_code=403, detail="Confirm it's you to continue.", headers={"X-Archivum-Verify": "1"})


def consent_purpose(request_id):
    return f"consent:{request_id}"


def login_router(login):
    router = APIRouter()

    def ours(request: Request):
        if not login:
            raise HTTPException(status_code=404, detail="Set ARCHIVUM_PUBLIC_URL to sign in from this page.")
        if request.method not in SAFE_METHODS:
            login.require_origin(request)

    def signed_in(request: Request, _=Depends(ours)):
        principal = login.principal(request)
        if not principal:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return principal

    def verified(principal=Depends(signed_in)):
        require_verified(principal)
        return principal

    @router.get("/v1/session")
    def current(request: Request):
        return {"available": bool(login), "origin": login.origin if login else None,
                "signed_in": bool(login and login.principal(request)), "passkeys": bool(login and login.has_passkeys()),
                "link": bool(login and login.link_maker(request.cookies.get(login.link_cookie)))}

    @router.post("/v1/session/options", dependencies=[Depends(ours)])
    def ask(payload: Asked, request: Request):
        purpose = payload.purpose
        if purpose == "consent":
            purpose = consent_purpose(payload.request)
        elif purpose == "verify":
            purpose = f"verify:{signed_in(request)['session']['id']}"
        return login.sign_options(purpose)

    @router.post("/v1/session", dependencies=[Depends(ours)])
    def sign_in(payload: SignIn, request: Request, response: Response):
        if payload.passkey is not None:
            method, passkey_id, client_id = "passkey", login.check_passkey(payload.passkey, "signin"), None
            accepted = passkey_id
        else:
            passkey_id = client_id = None
            if payload.link is not None or payload.held_link:
                method, accepted = "link", login.link_maker(payload.link or request.cookies.get(login.link_cookie), use=True)
                if accepted:  # so that revoking what is behind the maker ends this browser too
                    passkey_id, client_id = accepted["passkey_id"], accepted["client_id"]
            else:
                method, client_id = "token", login.check_token(payload.token or "")
                accepted = client_id
            if not accepted:
                login.limiter.failed(request)
        token = accepted and login.open(device_label(request.headers.get("user-agent")), method, passkey_id, client_id, replacing=request.cookies.get(login.cookie))
        if not token:
            raise HTTPException(status_code=401, detail={"passkey": "That passkey is not known here.", "link": "That link has expired or was already used.",
                                                         "token": "That is not an active owner token."}[method])
        response.set_cookie(login.cookie, token, max_age=SESSION_SECONDS, path="/", secure=login.secure, httponly=True, samesite="strict")
        if login.link_cookie in request.cookies:
            response.delete_cookie(login.link_cookie, path="/", secure=login.secure, httponly=True, samesite="strict")
        return {"signed_in": True}

    @router.post("/v1/session/link", status_code=204, dependencies=[Depends(ours)])
    def hold_link(payload: HeldLink, request: Request, response: Response):
        """Keep an opened link in a cookie the page cannot read, so a reload does not lose it. This signs nobody in."""
        if not login.link_maker(payload.link):
            login.limiter.failed(request)
            raise HTTPException(status_code=401, detail="That link has expired or was already used.")
        response.set_cookie(login.link_cookie, payload.link, max_age=LINK_SECONDS, path="/", secure=login.secure, httponly=True, samesite="strict")

    @router.post("/v1/session/verify")
    def verify(payload: Check, request: Request, principal=Depends(signed_in)):
        session_id = principal["session"]["id"]
        if payload.passkey is not None:
            accepted = login.check_passkey(payload.passkey, f"verify:{session_id}")
        else:
            accepted = login.check_token(payload.token or "")
            if not accepted:
                login.limiter.failed(request)
        if not accepted:
            raise HTTPException(status_code=401, detail="That did not match. Try again.")
        login.verify(session_id)
        return {"verified": True}

    @router.delete("/v1/session", status_code=204)
    def sign_out(response: Response, principal=Depends(signed_in)):
        login.close(principal["session"]["id"])
        response.delete_cookie(login.cookie, path="/", secure=login.secure, httponly=True, samesite="strict")

    @router.get("/v1/devices")
    def devices(principal=Depends(signed_in)):
        return {"devices": login.devices(principal["session"]["id"]), "passkeys": login.passkeys()}

    @router.delete("/v1/devices", status_code=204)
    def sign_out_all(everywhere: bool = False, principal=Depends(signed_in)):
        """Every other browser, or with `everywhere` this one too."""
        login.close_all(None if everywhere else principal["session"]["id"])

    @router.delete("/v1/devices/{device_id}", status_code=204)
    def sign_out_device(device_id: str, principal=Depends(signed_in)):
        if not login.close(device_id):
            raise HTTPException(status_code=404, detail="Device not found")

    @router.post("/v1/device-links", status_code=201)
    def new_link(principal=Depends(verified)):
        url = login.link(principal["session"]["id"])
        return {"url": url, "qr": segno.make(url, error="m").svg_data_uri(scale=6, border=3, dark="#000", light="#fff"), "expires_in": LINK_SECONDS}

    def may_add_passkey(principal=Depends(signed_in)):
        # A device that just came in by link has nothing to verify with yet; let it add its passkey.
        session = principal["session"]
        if not (session["method"] == "link" and session["created_at"] > time.time() - VERIFIED_SECONDS):
            require_verified(principal)
        return principal

    @router.post("/v1/passkeys/options")
    def passkey_options(principal=Depends(may_add_passkey)):
        return login.create_options(principal["session"]["id"])

    @router.post("/v1/passkeys", status_code=201)
    def add_passkey(payload: NewPasskey, principal=Depends(may_add_passkey)):
        passkey_id = login.add_passkey(principal["session"]["id"], payload.passkey, principal["label"])
        if not passkey_id:
            raise HTTPException(status_code=400, detail="That passkey could not be added. Try again.")
        return {"id": passkey_id}

    @router.delete("/v1/passkeys/{passkey_id}", status_code=204)
    def remove_passkey(passkey_id: str, principal=Depends(verified)):
        if not login.remove_passkey(passkey_id):
            raise HTTPException(status_code=404, detail="Passkey not found")

    return router


def with_policy(page):
    """The page with its script files written into it, and a policy that lets exactly those scripts run.

    The policy names each script by its hash. A nonce would not do: Cloudflare copies it to the analytics script it
    adds. Neither would 'self', which also covers what a proxy serves at our address, such as /cdn-cgi/."""
    folder = Path(__file__).parent
    page = re.sub(r'<script src="/assets/(passkey|map)\.js"></script>', lambda match: f"<script>{(folder / f'{match[1]}.js').read_text()}</script>", page)
    hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'" for text in re.findall(r"<script>(.*?)</script>", page, re.DOTALL))
    return page, (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'")


class PrivateResponses:
    """Keeps private answers out of caches, and oversized bodies out of the routes strangers can reach."""

    LIMITED = ("/v1/session", "/v1/passkeys", "/v1/device", "/oauth/consent")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, headers = scope["path"], dict(scope["headers"])
        if path.startswith(self.LIMITED) and scope["method"] not in SAFE_METHODS:
            length = headers.get(b"content-length", b"0")
            if b"transfer-encoding" in headers or not length.isdigit() or int(length) > MAX_BODY:
                return await Response(status_code=413)(scope, receive, send)

        async def sending(message):
            if message["type"] == "http.response.start":
                added = [(b"x-content-type-options", b"nosniff")]
                if path.startswith("/v1/") and b"cache-control" not in {name.lower() for name, _ in message.get("headers", [])}:
                    added.append((b"cache-control", b"no-store"))
                message = {**message, "headers": [*message.get("headers", []), *added]}
            await send(message)

        await self.app(scope, receive, sending)
