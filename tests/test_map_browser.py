from types import SimpleNamespace

import pytest

import synthetic
from browser import Device, chromium, new_memory, serve, wait_until

NASTY = "<img src=x onerror=window.hacked=1><script>window.hacked=1</script>"


@pytest.fixture(scope="module")
def web(tmp_path_factory):
    memory, token = new_memory(tmp_path_factory.mktemp("map") / "brain.sqlite")
    synthetic.fill(memory)
    source = memory.capture("claude", "nasty", NASTY)
    memory.apply(source, [{"text": f"Lighthouse says {NASTY}", "topic": "project:lighthouse:warning"},
                          {"text": "The lighthouse lamp is green", "topic": "project:lighthouse:lamp"}])
    memory.correct(memory.recall("lamp green")[0]["id"], "The lighthouse lamp is amber")
    memory.apply(memory.capture("claude", "walrus", "x"), [{"text": "walrus uses quarklib", "topic": "project:walrus:storage"}])
    memory.apply(memory.capture("claude", "quarklib", "x"), [{"text": "It stores rows", "topic": "tool:quarklib:usage"}])
    memory.apply(memory.capture("claude", "both", "x"), [{"text": "walrus ships weekly", "topic": "project:walrus:release"}, {"text": "zedlib has a lock", "topic": "tool:zedlib:usage"}])
    for number in range(35):
        memory.apply(memory.capture("codex", f"kestrel {number}", "x"), [{"text": f"kestrel-works bought part {number}", "topic": f"org:kestrel-works:part-{number}"},
                                                                         {"text": f"kestrel-box got part {number}", "topic": f"machine:kestrel-box:part-{number}"}])
    memory.store_summary("project:walrus", "Walrus is an invented project that uses quarklib.", [memory.recall("quarklib")[0]["id"]])
    memory.claim_dirty_entities(100)
    memory.store_summary("project:lighthouse", f"Lighthouse is an invented project. {NASTY}", [memory.recall("lamp amber")[0]["id"]])
    with serve(memory) as origin, chromium() as browser:
        yield SimpleNamespace(memory=memory, token=token, origin=origin, browser=browser)


@pytest.fixture(params=["phone", "desktop"])
def size(request):
    return request.param


def open_map(web, size, at="", **options):
    device = Device(web.browser, size, **options)
    # Sign in through the page's own request, so the cookie and origin are the real ones.
    device.page.goto(web.origin)
    device.page.evaluate("token => passkeys.post('/v1/session', { token })", web.token)
    device.page.goto(f"{web.origin}/#/map{at}")
    device.page.reload()
    device.page.locator("#map-canvas .node").first.wait_for()
    settle(device.page)
    return device


def settle(page):
    """The map has caught up with the address and stopped moving."""
    wait_until(page, """() => { const asked = new URLSearchParams(location.hash.split('?')[1]);
        return !document.querySelector('#map-canvas').dataset.moving && mapState.at === (asked.get('at') || '') && mapState.days === (asked.get('recent') || ''); }""")


def node(page, name):
    return page.locator(f'#map-canvas .node[aria-label^="{name},"]')


def check(device):
    """Nothing broke, nothing came from elsewhere, nothing overlaps or falls off the page."""
    page = device.page
    settle(page)
    assert device.errors == []
    assert page.evaluate("window.hacked === undefined")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert all(url.startswith((page.url.split("/#")[0], "data:")) for url in device.urls)
    boxes = page.evaluate("""() => { const canvas = document.querySelector('#map-canvas').getBoundingClientRect();
        return [...document.querySelectorAll('#map-canvas .node')].map(node => { const box = node.getBoundingClientRect();
            return { name: node.getAttribute('aria-label'), x: box.x, y: box.y, right: box.right, bottom: box.bottom,
                     inside: box.x >= canvas.x - 1 && box.right <= canvas.right + 1 && box.y >= canvas.y - 1 && box.bottom <= canvas.bottom + 1 }; }); }""")
    assert "null" not in page.locator("#map-panel").inner_text() and "undefined" not in page.locator("#map-panel").inner_text()
    # Read together: the page may still be scrolling.
    stage, back = page.evaluate("""() => ['#map-canvas', '#map-whole'].map(id => { const box = document.querySelector(id).getBoundingClientRect();
        return { y: box.y, height: box.height, bottom: box.bottom }; })""")
    assert not back["height"] or back["bottom"] <= stage["y"] + 1
    used = max(box["bottom"] for box in boxes) - min(box["y"] for box in boxes)
    assert stage["height"] <= max(used * 1.25, 480) and stage["height"] <= (1000 if len(boxes) > 24 else 780), stage
    assert all(box["inside"] for box in boxes), [box["name"] for box in boxes if not box["inside"]]
    for index, one in enumerate(boxes):
        for other in boxes[index + 1:]:
            across = min(one["right"], other["right"]) - max(one["x"], other["x"])
            down = min(one["bottom"], other["bottom"]) - max(one["y"], other["y"])
            assert across <= 2 or down <= 2, f"{one['name']} overlaps {other['name']}"
    return boxes


def test_opens_with_the_important_things_not_everything(web, size):
    device = open_map(web, size)
    boxes = check(device)
    assert 8 <= len(boxes) <= (14 if size == "phone" else 26)
    assert node(device.page, "You").count() == 1
    device.shot(f"map-1-overview-{size}")
    device.page.get_by_role("button", name="Show more").click()
    settle(device.page)
    assert len(check(device)) > len(boxes)
    device.shot(f"map-2-more-{size}")


def test_the_map_is_easy_to_find(web, size):
    device = Device(web.browser, size)
    device.page.goto(web.origin)
    device.page.evaluate("token => passkeys.post('/v1/session', { token })", web.token)
    device.page.reload()
    device.page.get_by_role("link", name="Open your map").click()
    node(device.page, "You").wait_for()


def test_tapping_a_thing_shows_what_is_known_and_how_it_changed(web, size):
    device = open_map(web, size)
    page = device.page
    page.get_by_role("combobox", name="Find on the map").fill("lighthouse")
    page.get_by_role("option", name="lighthouse project").click()
    panel = page.get_by_role("region", name="Details")
    panel.get_by_role("heading", name="lighthouse").wait_for()
    settle(page)
    assert "at=project%3Alighthouse" in page.url
    panel.get_by_text("Lighthouse is an invented project").wait_for()
    assert NASTY in panel.inner_text()  # shown as the text it is
    device.shot(f"map-3-thing-{size}")
    fact = panel.locator("details.fact", has_text="lamp is amber")
    fact.locator("summary").click()
    fact.get_by_text("The lighthouse lamp is green").wait_for()
    assert fact.get_by_role("button", name="claude").count() == 1
    fact.scroll_into_view_if_needed()
    device.shot(f"map-4-fact-history-{size}")
    fact.get_by_role("button", name="claude").click()
    page.get_by_role("dialog", name="Source").get_by_text("<img src=x").wait_for()
    check(device)


def test_tapping_a_neighbour_moves_there_and_back_returns(web, size):
    device = open_map(web, size, "?at=project%3Alighthouse")
    page = device.page
    neighbour = page.locator("#map-canvas .node:not(.centre):not(.topic)").first
    name = neighbour.get_attribute("aria-label").split(",")[0]
    (neighbour.tap if size == "phone" else neighbour.click)()
    page.get_by_role("region", name="Details").get_by_role("heading", name=name, exact=True).wait_for()
    settle(page)
    check(device)
    page.go_back()
    page.get_by_role("region", name="Details").get_by_role("heading", name="lighthouse", exact=True).wait_for()
    page.get_by_role("button", name="Whole map").click()
    node(page, "You").wait_for()


def test_a_link_says_why_it_is_there(web, size):
    device = open_map(web, size, "?at=project%3Alighthouse")
    page = device.page
    page.get_by_role("button", name="Why").first.click()
    panel = page.get_by_role("region", name="Details")
    panel.get_by_text("Why these are linked").wait_for()
    assert panel.locator("details.fact, .source-line").count() > 0
    device.shot(f"map-5-why-linked-{size}")
    check(device)


def test_a_topic_gathers_the_things_that_share_it(web, size):
    device = open_map(web, size, "?at=project%3Alighthouse")
    page = device.page
    page.locator("#map-canvas .node.topic").first.click()
    settle(page)
    assert "at=topic%3A" in page.url
    assert page.locator("#map-canvas .node").count() > 3
    page.locator("details.fact").first.wait_for()
    device.shot(f"map-6-topic-{size}")
    check(device)


def test_recent_shows_only_what_was_learned_lately(web, size):
    device = open_map(web, size)
    page = device.page
    page.get_by_role("button", name="7 days").click()
    settle(page)
    assert page.get_by_role("button", name="7 days").get_attribute("aria-pressed") == "true"
    recent = {entity["key"] for entity in page.evaluate("mapState.data.nodes.filter(node => node.recent)")}
    shown = set(page.evaluate("[...document.querySelectorAll('#map-canvas .node')].map(node => node.dataset.key)"))
    assert shown - {"owner"} <= recent and len(shown) > 1
    device.shot(f"map-7-recent-{size}")
    check(device)


def test_search_finds_facts_too(web, size):
    device = open_map(web, size)
    page = device.page
    page.get_by_role("combobox", name="Find on the map").fill("amber")
    page.get_by_role("option", name="The lighthouse lamp is amber").wait_for()
    device.shot(f"map-8-search-{size}")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.get_by_role("region", name="Details").get_by_role("heading", name="lighthouse").wait_for()
    assert page.locator("details.fact[open]", has_text="lamp is amber").count() == 1
    check(device)


def test_links_follow_corrections_and_deleted_sources_at_once(web):
    device = open_map(web, "desktop", "?at=project%3Awalrus")
    page = device.page
    panel = page.get_by_role("region", name="Details")
    panel.get_by_role("button", name="Why walrus and quarklib are linked").wait_for()
    assert "out of date" not in panel.inner_text()
    panel.locator("details.fact", has_text="uses quarklib").locator("summary").click()
    panel.get_by_role("button", name="Correct or see more").click()
    page.locator(".drawer textarea").fill("walrus uses flat files")
    page.get_by_role("button", name="Save correction").click()
    panel.get_by_text("may be out of date").wait_for()
    assert panel.get_by_role("button", name="Why walrus and quarklib are linked").count() == 0
    assert node(page, "quarklib").count() == 0 and node(page, "zedlib").count() == 1
    device.shot("map-10-out-of-date-desktop")
    page.on("dialog", lambda dialog: dialog.accept())
    panel.get_by_role("button", name="Why walrus and zedlib are linked").click()
    panel.locator(".source-line").click()
    page.get_by_role("button", name="Delete source").click()
    page.get_by_text("Source deleted").wait_for()
    settle(page)
    wait_until(page, "() => !document.querySelector('#map-canvas .node[aria-label^=\"zedlib,\"]')")
    assert device.errors == []


def test_every_line_in_a_period_has_evidence_from_it(web):
    device = open_map(web, "desktop", "?recent=7")
    page = device.page
    lines = page.evaluate("""async () => { const shown = new Set([...document.querySelectorAll('#map-canvas .node')].map(node => node.dataset.key)), found = [];
        for (const link of mapState.data.links.filter(link => shown.has(link.a) && shown.has(link.b))) {
            const why = await api('/v1/map/link?' + new URLSearchParams({ a: link.a, b: link.b, days: 7 }));
            found.push([why.source_count === link.sources && why.fact_count === link.named, why.source_count + why.fact_count,
                        why.facts.every(fact => Date.now() - new Date(fact.recorded_at) < 7.1 * 864e5)]); }
        return found; }""")
    assert lines and all(same and count and recent for same, count, recent in lines)


def test_leaving_while_the_map_loads_stays_where_you_went(web):
    device = open_map(web, "desktop")
    page = device.page
    page.goto(f"{web.origin}/#/")
    page.get_by_role("heading", name="Good to see you").wait_for()
    waiting = []
    page.route("**/v1/map*", waiting.append)
    page.evaluate("forgetMap(); location.hash = '#/map'")
    wait_until(page, "() => document.querySelector('#main').innerText.includes('Loading')")
    page.evaluate("location.hash = '#/agents'")
    page.get_by_role("heading", name="Agents").wait_for()
    waiting[0].continue_()
    page.wait_for_timeout(400)
    assert page.get_by_role("heading", name="Agents").is_visible() and page.locator("#map-canvas").count() == 0


def test_why_says_how_much_evidence_it_shows_and_back_keeps_the_place(web):
    device = open_map(web, "desktop", "?at=owner")
    page = device.page
    most = page.evaluate("mapState.data.links.filter(link => link.sources > 30).sort((a, b) => b.sources - a.sources)[0]")
    page.evaluate("link => showWhy(link.a, link.b)", most)
    panel = page.get_by_role("region", name="Details")
    panel.get_by_text(f"newest 30 of {most['sources']}").wait_for()
    page.keyboard.press("Enter")  # Back has the focus
    wait_until(page, "() => document.activeElement?.matches('#map-panel .title')")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_lines_can_be_seen(web, scheme):
    device = open_map(web, "phone", "?at=project%3Alighthouse", color_scheme=scheme)
    lowest = device.page.evaluate("""() => {
        const rgb = text => text.match(/[\\d.]+/g).map(Number), light = part => (part /= 255) <= .03928 ? part / 12.92 : ((part + .055) / 1.055) ** 2.4;
        const bright = ([r, g, b]) => .2126 * light(r) + .7152 * light(g) + .0722 * light(b);
        const back = rgb(getComputedStyle(document.querySelector('.map-stage')).backgroundColor);
        return Math.min(...[...document.querySelectorAll('.edge:not(.aside)')].map(edge => { const style = getComputedStyle(edge), share = Number(style.opacity);
            const seen = bright(rgb(style.stroke).slice(0, 3).map((part, index) => part * share + back[index] * (1 - share))), behind = bright(back);
            return (Math.max(seen, behind) + .05) / (Math.min(seen, behind) + .05); })); }""")
    assert lowest >= 3


def test_works_with_the_keyboard_alone(web):
    device = open_map(web, "desktop")
    page = device.page
    node(page, "You").focus()
    for key in ("ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"):
        before = page.evaluate("document.activeElement.dataset.key")
        page.keyboard.press(key)
        assert page.evaluate("document.activeElement.classList.contains('node')")
        assert page.evaluate("document.activeElement.dataset.key") != before
    assert page.locator('#map-canvas .node[tabindex="0"]').count() == 1
    chosen = page.evaluate("document.activeElement.dataset.key")
    page.keyboard.press("Enter")
    settle(page)
    wait_until(page, "key => document.activeElement?.dataset.key === key && document.activeElement.classList.contains('centre')", chosen)
    page.keyboard.press("Escape")
    wait_until(page, "() => document.querySelector('#map-canvas .centre')?.dataset.key === 'owner'")
    check(device)


def test_reduced_motion_moves_nothing(web):
    device = open_map(web, "phone", reduced_motion="reduce")
    page = device.page
    page.evaluate("""() => { window.moved = 0; new MutationObserver(() => window.moved++).observe(document.querySelector('#map-canvas'), { attributes: true, attributeFilter: ['data-moving'] }); }""")
    page.locator("#map-canvas .node:not(.centre)").first.click()
    page.locator('#map-canvas .node.centre:not([data-key="owner"])').wait_for()
    assert page.evaluate("window.moved") == 0


def test_dark_mode(web, size):
    device = open_map(web, size, color_scheme="dark")
    device.shot(f"map-9-dark-overview-{size}")
    device.page.goto(f"{web.origin}/#/map?at=project%3Alighthouse")
    device.page.get_by_role("region", name="Details").get_by_role("heading", name="lighthouse").wait_for()
    settle(device.page)
    device.shot(f"map-9-dark-thing-{size}")
    assert device.page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(11, 11, 12)"
    check(device)


def test_stays_smooth_on_a_slow_phone(web):
    device = open_map(web, "phone")
    page = device.page
    device.cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    page.evaluate("""() => { window.frames_ = []; let last = performance.now();
        const tick = now => { frames_.push(now - last); last = now; if (frames_.length < 40) requestAnimationFrame(tick); }; requestAnimationFrame(tick); }""")
    page.locator("#map-canvas .node:not(.centre)").first.click()
    wait_until(page, "() => frames_.length >= 40")
    frames = sorted(page.evaluate("frames_"))
    print("frame ms: median", round(frames[20]), "worst", round(frames[-1]))
    assert frames[20] < 34
    assert page.locator("#map-canvas *").count() < 400
