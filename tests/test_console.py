from fastapi.testclient import TestClient

from archivum_v2.api import create_app
from archivum_v2.memory import Memory


def setup(tmp_path):
    memory = Memory(tmp_path / "brain.sqlite")
    owner = {"Authorization": f"Bearer {memory.issue_client('owner', 'owner')['token']}"}
    agent = {"Authorization": f"Bearer {memory.issue_client('agent', 'agent')['token']}"}
    return memory, TestClient(create_app(memory, lambda text, candidates: [], worker=False)), owner, agent


def test_source_previews_and_single_source(tmp_path):
    memory, app, owner, agent = setup(tmp_path)
    source = memory.capture("claude", "s1", "x" * 5000)
    with app as client:
        listed = client.get("/v1/sources?preview=200", headers=owner).json()
        assert len(listed[0]["text"]) == 200 and listed[0]["size"] == 5000
        assert len(client.get("/v1/sources", headers=owner).json()[0]["text"]) == 5000  # unchanged default
        assert client.get(f"/v1/sources/{source}", headers=owner).json()["text"] == "x" * 5000
        assert client.get(f"/v1/sources/{source}", headers=agent).status_code == 403
        assert client.get("/v1/sources/missing", headers=owner).status_code == 404


def test_console_is_self_contained_and_safe(tmp_path):
    _, app, _, _ = setup(tmp_path)
    with app as client:
        page = client.get("/")
        assert page.headers["X-Frame-Options"] == "DENY"
        html = page.text.replace('"http://www.w3.org/2000/svg"', "")  # the name of SVG elements, not an address that is loaded
        assert "Archivum" in html
        for external in ("http://", "https://", "//cdn", "@import"):
            assert external not in html  # no fonts, scripts or styles from elsewhere
        assert "innerHTML" not in html  # memory is rendered as text, never as markup
        assert "localStorage.setItem(\"token" not in html and "sessionStorage" not in html
