import re
from types import SimpleNamespace

import pytest

from browser import Device, chromium, new_memory, serve
from test_oauth import REDIRECT

SIGN_IN = "Sign in with"


@pytest.fixture
def web(tmp_path):
    memory, token = new_memory(tmp_path / "brain.sqlite")
    source = memory.capture("claude", "s1", "Synthetic session about the lighthouse project")
    memory.apply(source, [{"text": "Lighthouse deploys to walnut", "topic": "project:lighthouse:deployment"},
                          {"text": "<img src=x onerror=window.hacked=1> is stored text", "topic": "owner:note"}])
    with serve(memory) as origin, chromium() as browser:
        yield SimpleNamespace(memory=memory, token=token, origin=origin, browser=browser, device=lambda size="phone", **options: Device(browser, size, **options))


def use_token(web, device):
    page = device.page
    page.goto(web.origin)
    page.get_by_text("Use owner token").wait_for()
    if not page.get_by_label("Owner token").is_visible():
        page.get_by_text("Use owner token").click()
    page.get_by_label("Owner token").fill(web.token)
    page.get_by_role("button", name="Open memory").click()
    page.get_by_role("heading", name="Good to see you").wait_for()


def add_passkey(device):
    device.page.get_by_role("button", name="Add Face ID or Touch ID").click()
    device.page.get_by_text("Passkey added").first.wait_for()


def open_menu(page, size, name):
    if size == "phone":
        page.get_by_role("button", name="Menu").click()
    page.get_by_role("link", name=name, exact=True).click()


def clean(device):
    assert device.errors == []
    page = device.page
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "page scrolls sideways"
    assert page.evaluate("window.hacked === undefined")
    if page.viewport_size["width"] > 860 and page.locator("#main").is_visible():
        menu, main = page.locator("#sidebar").bounding_box(), page.locator("#main").bounding_box()
        assert menu["x"] == 0 and main["y"] == 0 and main["x"] == menu["width"] == 264


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_token_once_then_face_id(web, size):
    first = web.device(size)
    first.page.goto(web.origin)
    first.shot(f"login-1-first-time-{size}")
    use_token(web, first)
    first.shot(f"login-2-add-passkey-{size}")
    add_passkey(first)
    first.page.reload()
    first.page.get_by_role("heading", name="Good to see you").wait_for()  # still signed in
    clean(first)

    second = web.device(size)
    second.sync_passkeys_from(first)
    second.page.goto(web.origin)
    second.page.get_by_role("button", name=SIGN_IN).wait_for()
    assert not second.page.get_by_label("Owner token").is_visible()
    second.shot(f"login-3-sign-in-{size}")
    second.page.get_by_role("button", name=SIGN_IN).click()
    second.page.get_by_role("heading", name="Good to see you").wait_for()
    clean(second)
    for device in (first, second):
        assert not any(web.token in url for url in device.urls)
        stored = device.page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}, document.cookie])")
        assert web.token not in stored and "archivum=" not in stored


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_link_signs_in_a_new_device_once(web, size):
    owner = web.device("desktop" if size == "phone" else "phone")
    use_token(web, owner)
    open_menu(owner.page, "phone" if size == "desktop" else "desktop", "Devices")
    owner.page.get_by_role("button", name="Sign in another device").click()
    link = owner.page.get_by_label("One-time link").input_value()
    assert owner.page.get_by_alt_text("QR code").evaluate("image => image.complete && image.naturalWidth > 0")
    owner.shot(f"login-4-new-device-link-{'desktop' if size == 'phone' else 'phone'}")

    new = web.device(size)
    new.page.goto(link)
    new.page.get_by_role("button", name="Sign in on this device").wait_for()
    assert "link=" not in new.page.url and new.page.evaluate("history.length") <= 2
    new.shot(f"login-5-open-link-{size}")
    new.page.reload()  # an accidental reload does not cost the owner another scan
    new.page.get_by_role("button", name="Sign in on this device").wait_for()
    new.page.get_by_role("button", name="Sign in on this device").click()
    new.page.get_by_role("heading", name="Good to see you").wait_for()
    owner.page.get_by_text("New device signed in").first.wait_for()
    add_passkey(new)
    code = link.split("link=")[1]
    assert not any(code in url for url in new.urls if "#" not in url)
    clean(new)

    late = web.device(size)
    late.page.goto(link)
    late.page.get_by_text("expired or was already used").wait_for()


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_devices_can_be_seen_and_signed_out(web, size):
    first, second = web.device(size), web.device("desktop")
    use_token(web, first)
    add_passkey(first)
    use_token(web, second)
    page = first.page
    open_menu(page, size, "Devices")
    page.get_by_text("This device", exact=True).wait_for()
    first.shot(f"login-6-devices-{size}")
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Sign out everywhere else").click()
    page.get_by_text("Signed out everywhere else").first.wait_for()
    second.page.reload()
    second.page.get_by_role("button", name=SIGN_IN).wait_for()
    clean(first)
    page.get_by_role("button", name="Sign out everywhere", exact=True).click()
    page.get_by_role("button", name=SIGN_IN).wait_for()
    clean(first)


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_sensitive_actions_ask_for_a_fresh_check(web, size):
    device = web.device(size)
    use_token(web, device)
    add_passkey(device)
    with web.memory.connect() as database:
        database.execute("UPDATE web_sessions SET verified_at = 0")
    page = device.page
    open_menu(page, size, "Agents")
    page.get_by_role("button", name="New agent token").click()
    page.get_by_label("Name").fill("laptop")
    page.get_by_role("button", name="Create token").click()
    page.get_by_role("heading", name="Confirm it's you").wait_for()
    device.shot(f"login-7-confirm-{size}")
    page.get_by_role("dialog", name="Confirm it's you").get_by_role("button", name="Use Face ID or Touch ID").click()
    page.get_by_text("Copy this token").wait_for()
    clean(device)


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_agent_approval_uses_face_id_even_when_signed_in(web, size):
    import httpx
    device = web.device(size)
    use_token(web, device)
    add_passkey(device)
    client = httpx.post(f"{web.origin}/register", json={"client_name": "Example Agent", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
                                                      "grant_types": ["authorization_code", "refresh_token"]}).json()["client_id"]
    query = httpx.QueryParams(response_type="code", client_id=client, redirect_uri=REDIRECT, code_challenge="x" * 43, code_challenge_method="S256", state="s", resource=f"{web.origin}/mcp")
    page = device.page
    page.goto(f"{web.origin}/authorize?{query}")
    page.get_by_text("agent.example").wait_for()
    box = page.get_by_role("checkbox", name="Also let it read")
    assert not box.is_checked()
    tick, words = box.bounding_box(), page.locator(".choice span").bounding_box()
    assert tick["width"] <= 24 and tick["height"] <= 24 and tick["x"] + tick["width"] <= words["x"] and tick["y"] < words["y"] + 24  # beside its text
    box.check()
    device.shot(f"login-8-approve-agent-{size}")
    clean(device)
    device.cdp.send("WebAuthn.setUserVerified", {"authenticatorId": device.authenticator, "isUserVerified": False})
    page.get_by_role("button", name="Approve with your passkey").click()
    page.get_by_text("Cancelled").wait_for()
    assert not any(url.startswith(REDIRECT) for url in device.urls)
    device.cdp.send("WebAuthn.setUserVerified", {"authenticatorId": device.authenticator, "isUserVerified": True})
    with page.expect_request(lambda request: request.url.startswith(REDIRECT)) as back:  # .example never resolves
        page.get_by_role("button", name="Approve with your passkey").click()
    assert "code=" in back.value.url
    assert [client["permissions"] for client in web.memory.clients() if client["role"] == "agent"] == [["sessions"]]


def test_a_signed_in_browser_can_open_everything(web):
    """Git merges the login and session search without a conflict, yet a cookie sign-in once lacked what the pages ask for."""
    device = web.device("desktop")
    use_token(web, device)
    page, failed = device.page, []
    page.on("response", lambda response: response.status >= 400 and failed.append((response.status, response.url)))
    page.on("requestfailed", lambda request: failed.append((request.failure, request.url)))
    for hash_, text in (("#/", "Lighthouse deploys to walnut"), ("#/search?q=lighthouse", "Lighthouse deploys to walnut"), ("#/entity/project%3Alighthouse", "Lighthouse deploys to walnut"),
                        ("#/sources", "claude"), ("#/history", "No fact has been updated yet"), ("#/agents", "owner"), ("#/devices", "This device")):
        page.goto(f"{web.origin}/{hash_}")
        page.locator("#main").get_by_text(text).first.wait_for()
    page.goto(f"{web.origin}/#/")
    page.get_by_text("Lighthouse deploys to walnut").first.click()
    page.locator(".drawer").get_by_text("Never updated.").wait_for()
    clean(device)
    assert failed == []


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_allowing_sessions_asks_for_face_id_and_stopping_does_not(web, size):
    agent = web.memory.issue_client("laptop", "agent")["id"]
    device = web.device(size)
    use_token(web, device)
    add_passkey(device)
    with web.memory.connect() as database:
        database.execute("UPDATE web_sessions SET verified_at = 0")
    page = device.page
    page.on("dialog", lambda dialog: dialog.accept())
    open_menu(page, size, "Agents")
    page.get_by_role("button", name="Allow sessions").click()
    page.get_by_role("heading", name="Confirm it's you").wait_for()
    assert web.memory.client(agent)["permissions"] == []
    page.get_by_role("dialog", name="Confirm it's you").get_by_role("button", name="Use Face ID or Touch ID").click()
    page.get_by_role("button", name="Stop sessions").wait_for()
    assert web.memory.client(agent)["permissions"] == ["sessions"]
    device.shot(f"login-10-agents-{size}")
    with web.memory.connect() as database:
        database.execute("UPDATE web_sessions SET verified_at = 0")
    page.get_by_role("button", name="Stop sessions").click()
    page.get_by_role("button", name="Allow sessions").wait_for()
    assert web.memory.client(agent)["permissions"] == []
    clean(device)


def test_allow_pages_shows_only_while_the_vault_is_on_or_an_agent_has_it(web):
    agent = web.memory.issue_client("laptop", "agent")["id"]
    device = web.device("desktop")
    use_token(web, device)
    page = device.page
    page.on("dialog", lambda dialog: dialog.accept())
    open_menu(page, "desktop", "Agents")
    page.get_by_role("button", name="Allow sessions").wait_for()
    assert page.get_by_role("button", name="Allow pages").count() == 0
    web.memory.set_permission(agent, "pages", True)
    page.reload()
    page.get_by_role("button", name="Stop pages").click()
    page.get_by_role("button", name="Stop pages").wait_for(state="detached")
    assert web.memory.client(agent)["permissions"] == [] and page.get_by_role("button", name="Allow pages").count() == 0
    page.route("**/v1/clients", lambda route: route.fulfill(response=(answer := route.fetch()), headers={**answer.headers, "X-Archivum-Pages": "1"}))
    page.reload()
    page.get_by_role("button", name="Allow pages").wait_for()
    clean(device)


def test_every_page_is_reachable_on_a_phone(web):
    device = web.device("phone")
    use_token(web, device)
    page = device.page
    device.shot("menu-closed-phone")
    page.get_by_role("button", name="Menu").click()
    device.shot("menu-open-phone")
    page.keyboard.press("Escape")
    page.get_by_role("link", name="Sources", exact=True).wait_for(state="hidden")
    for name in ("Search", "Sources", "History", "Agents", "Devices", "Overview"):
        open_menu(page, "phone", name)
        page.get_by_role("heading", level=1).wait_for()
        clean(device)


def test_signing_out_and_ending_a_session_elsewhere_return_to_the_login(web):
    device = web.device("desktop")
    use_token(web, device)
    device.page.get_by_role("button", name="Sign out").click()
    device.page.get_by_label("Owner token").wait_for()
    use_token(web, device)
    with web.memory.connect() as database:
        database.execute("DELETE FROM web_sessions")
    open_menu(device.page, "desktop", "Agents")
    device.page.get_by_text("You were signed out").wait_for()
    clean(device)


def test_other_systems_are_offered_a_passkey_not_face_id(web):
    device = web.device("desktop", user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
    use_token(web, device)
    device.page.get_by_role("button", name="Add a passkey").click()
    device.page.get_by_text("Passkey added").first.wait_for()
    device.page.get_by_role("button", name="Sign out").click()
    device.page.get_by_role("button", name="Sign in with your passkey").click()
    device.page.get_by_role("heading", name="Good to see you").wait_for()
    clean(device)


def test_signing_out_clears_the_other_tabs_too(web):
    device = web.device("desktop")
    use_token(web, device)
    second = device.context.new_page()
    second.goto(web.origin)
    second.get_by_role("heading", name="Good to see you").wait_for()
    device.page.get_by_role("button", name="Sign out").click()
    second.get_by_label("Owner token").wait_for()  # without touching the second tab
    assert "Lighthouse" not in second.locator("body").inner_text()


def test_a_tab_looked_at_again_notices_it_was_signed_out_elsewhere(web):
    device = web.device("phone")
    use_token(web, device)
    with web.memory.connect() as database:
        database.execute("DELETE FROM web_sessions")
    device.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    device.page.get_by_text("You were signed out").wait_for()
    clean(device)


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_revoking_the_owner_token_replaces_it_and_clears_logins_by_default(web, size):
    device = web.device(size)
    use_token(web, device)
    add_passkey(device)
    page = device.page
    open_menu(page, size, "Agents")
    page.get_by_role("button", name="Replace").click()
    dialog = page.get_by_role("dialog", name="Replace this owner token")
    assert dialog.get_by_label("Also remove all passkeys and sign out everywhere").is_checked()
    device.shot(f"login-9-replace-token-{size}")
    dialog.get_by_role("button", name="Make a new token").click()
    token = dialog.locator(".token-box").inner_text()
    assert web.memory.authenticate(web.token)  # the old one still works until the new one is saved
    dialog.get_by_role("button", name="I saved it, revoke the old one").click()
    page.get_by_text("old token is revoked").wait_for()
    assert not web.memory.authenticate(web.token)
    assert not page.get_by_role("button", name=SIGN_IN).is_visible()  # no passkeys are left
    web.token = token
    use_token(web, device)
    clean(device)


@pytest.mark.parametrize("size", ["phone", "desktop"])
def test_scripts_added_on_the_way_never_run(web, size):
    """Cloudflare adds its analytics script to pages it passes on, with the nonce of the page's policy if it has one."""
    device, asked = web.device(size), []

    def add_scripts(route):
        answer = route.fetch()
        nonce = re.search(r"'nonce-([^']+)'", answer.headers["content-security-policy"])
        mark = f' nonce="{nonce[1]}"' if nonce else ""
        added = (f'<script type="module" src="https://static.cloudflareinsights.com/beacon.min.js"{mark}></script>'
                 f'<script src="/cdn-cgi/added.js"{mark}></script><script{mark}>window.outside = "inline"</script>')
        route.fulfill(response=answer, body=answer.text().replace("</body>", added + "</body>"))

    def serve_script(route):
        asked.append(route.request.url)
        route.fulfill(body="window.outside = 'loaded'", content_type="text/javascript", headers={"Access-Control-Allow-Origin": "*"})

    device.page.route(web.origin + "/", add_scripts)
    device.page.route("**/beacon.min.js", serve_script)
    device.page.route("**/cdn-cgi/**", serve_script)
    use_token(web, device)
    assert "cloudflareinsights" in device.page.content()  # it was added, and still did nothing
    assert device.page.evaluate("window.outside") is None and asked == []
    assert len([error for error in device.errors if "Content Security Policy" in error]) == 3 == len(device.errors)
