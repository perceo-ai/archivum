"""Turn tickets: proof that the server allowed a company turn when that turn started.

A hook asks for a ticket at the start of a turn and presents it with the turn's text. Tickets
are signed with a key held only in memory, so `void` (a pause, a disabled user, a changed repo
mapping) and a restart refuse every open turn for good. Hooks that predate tickets have none.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time

TURN_SECONDS = 24 * 3600
CLAIMS = ("client", "repo", "project", "session", "agent")


class TurnTickets:
    def __init__(self):
        self.void()

    def void(self):
        """Refuse every ticket issued so far."""
        self.key = secrets.token_bytes(32)

    @staticmethod
    def _sign(key, body):
        return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()

    def issue(self, key, **claims):
        """A ticket for these claims. `key` is the key read before policy was checked, so a pause
        that lands in between leaves a ticket that is already void."""
        payload = {**{name: claims[name] for name in CLAIMS}, "id": secrets.token_hex(16), "issued": time.time()}
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        return f"{body}.{self._sign(key, body)}"

    def check(self, ticket, **claims):
        """The ticket's id when it is genuine, unexpired and issued for exactly these claims, else None."""
        body, _, signature = (ticket or "").partition(".")
        if not hmac.compare_digest(signature.encode(), self._sign(self.key, body).encode()):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body))
        if time.time() - payload["issued"] > TURN_SECONDS or any(payload[name] != claims[name] for name in CLAIMS):
            return None
        return payload["id"]
