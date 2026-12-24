"""The vault browser's links must open what they name."""

import re, html
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.control_panel import routes
from src.config import settings
from src.database import get_session


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_mode", False)
    monkeypatch.setattr(settings, "panel_password", None, raising=False)
    app = FastAPI()
    app.include_router(routes.router)

    async def no_db():
        yield None

    app.dependency_overrides[get_session] = no_db
    from src.auth.session import get_current_user, _SingleUserSentinel

    app.dependency_overrides[get_current_user] = lambda: _SingleUserSentinel()
    from starlette.middleware.sessions import SessionMiddleware

    app.add_middleware(SessionMiddleware, secret_key="x")
    return TestClient(app), tmp_path


def hrefs(body):  # as a browser reads them: entities decoded, fragment dropped
    return [
        html.unescape(h.replace("&note=", "&amp;note=")).split("#")[0]
        for h in re.findall(r'href="([^"]*)" class="vault-row', body)
    ] + [
        html.unescape(h.replace("&note=", "&amp;note=")).split("#")[0]
        for h in re.findall(r'href="([^"]*)"\s+class="vault-row vault-row-note', body)
    ]


@pytest.mark.parametrize("name", ["Plain", "R&D", "C# notes", "a+b"])
def test_folder_link(client, name):
    c, root = client
    (root / name).mkdir()
    (root / name / "inside.md").write_text("hello")
    page = c.get("/admin/vault").text
    link = [h for h in hrefs(page) if "folder=" in h and "note=" not in h][0]
    assert "inside" in c.get(link).text, link


@pytest.mark.parametrize("name", ["Plain.md", "Q&A.md", "Issue #12.md", "a+b.md"])
def test_note_link(client, name):
    c, root = client
    (root / name).write_text("the body of it")
    link = [h for h in hrefs(c.get("/admin/vault").text) if "note=" in h][0]
    assert "the body of it" in c.get(link).text, link


def test_link_opens_another_note(client):
    c, root = client
    (root / "Plan.md").write_text("OLD PLAN")
    (root / "Plan.md&x.md").write_text("the right one")
    link = [h for h in hrefs(c.get("/admin/vault").text) if "x.md" in h][0]
    assert "the right one" in c.get(link).text, link


def test_a_missing_folder_is_said(client):
    c, _ = client
    assert "has no folder" in c.get("/admin/vault?folder=Nowhere").text
