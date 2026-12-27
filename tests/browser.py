"""Runs the real server and a headless browser with a virtual passkey device, one of each at a time."""
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from archivum_v2.api import create_app
from archivum_v2.memory import Memory
from archivum_v2.transcripts import Transcripts

PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True,
         "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"}
# The page words its buttons for the device, so tests say which one they are instead of using the machine they run on.
DESKTOP = {"viewport": {"width": 1280, "height": 800},
           "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"}
SIZES = {"phone": PHONE, "desktop": DESKTOP}


@contextmanager
def serve(memory):
    """The app on a free local port, at the address its passkeys are bound to."""
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    origin = f"http://localhost:{port}"
    app = create_app(memory, lambda text, candidates: [], worker=False, public_url=origin, transcripts=Transcripts(memory, {"private"}))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    try:
        yield origin
    finally:
        server.should_exit = True
        thread.join(10)


@contextmanager
def chromium():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except api.Error as error:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"no browser: {str(error).splitlines()[0]}")
        try:
            yield browser
        finally:
            browser.close()


class Device:
    """One separate browser profile, with its own cookies and its own Face ID."""

    def __init__(self, browser, size="phone", **options):
        self.context = browser.new_context(**{**SIZES[size], **options})
        self.context.set_default_timeout(5000)
        self.page = self.context.new_page()
        self.errors, self.urls = [], []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("console", lambda message: self.errors.append(message.text) if message.type == "error" and "status of 40" not in message.text else None)
        self.page.on("request", lambda request: self.urls.append(request.url))
        self.cdp = self.context.new_cdp_session(self.page)
        self.cdp.send("WebAuthn.enable")
        self.authenticator = self.cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True, "isUserVerified": True}})["authenticatorId"]

    def passkeys(self):
        return self.cdp.send("WebAuthn.getCredentials", {"authenticatorId": self.authenticator})["credentials"]

    def sync_passkeys_from(self, other):
        """What iCloud Keychain does between the owner's devices."""
        for credential in other.passkeys():
            self.cdp.send("WebAuthn.addCredential", {"authenticatorId": self.authenticator, "credential": credential})

    def shot(self, name):
        folder = os.environ.get("ARCHIVUM_SHOTS")
        if folder:
            self.page.wait_for_timeout(350)
            self.page.screenshot(path=str(Path(folder) / f"{name}.png"))


def wait_until(page, expression, argument=None, seconds=5):
    """page.wait_for_function would need eval inside the page, which its security policy forbids."""
    deadline = time.monotonic() + seconds
    while not page.evaluate(expression, argument):
        assert time.monotonic() < deadline, f"never true: {expression}"
        page.wait_for_timeout(30)


def new_memory(path):
    memory = Memory(path)
    return memory, memory.issue_client("owner", "owner")["token"]
