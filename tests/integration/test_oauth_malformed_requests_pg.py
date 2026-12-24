"""A malformed OAuth request is refused as one, instead of raising on its way to the database."""

import httpx
import pytest
from fastapi import FastAPI

import test_oauth_cimd_pkjwt_pg as base
from src.limiter import limiter
from src.oauth import cimd, routes as oauth

pytestmark = base.pytestmark
migrated_url, sessionmaker, db, origin = base.migrated_url, base.sessionmaker, base.db, base.origin

URI = "https://e.example/cb"


@pytest.fixture
def http(db, monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    app = FastAPI()
    app.include_router(oauth.router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="https://testserver")


@pytest.mark.parametrize("extra", [
    {"token_endpoint_auth_method": []},
    {"token_endpoint_auth_method": {}},
    {"client_name": "a\x00b"},
    {"redirect_uris": [URI + "\x00"]},
])
async def test_a_malformed_registration_is_refused(http, extra):
    async with http:
        answer = await http.post("/register", json={"client_name": "x", "redirect_uris": [URI], **extra})
    assert answer.status_code == 400, answer.text


@pytest.mark.parametrize("path, fields, malformed", [
    ("/token", {"grant_type": "authorization_code", "code_verifier": "v" * 43}, "code"),
    ("/token", {"grant_type": "refresh_token"}, "refresh_token"),
    ("/revoke", {"client_id": "c"}, "token"),
])
async def test_a_field_that_is_a_file_or_holds_a_nul_reads_as_missing(http, path, fields, malformed):
    async with http:
        for request in ({"files": {malformed: ("f", b"x")}, "data": fields},
                        {"data": {**fields, malformed: "x", "client_id": "a\x00b"}}):
            answer = await http.post(path, **request)
            assert answer.status_code == (200 if path == "/revoke" else 400), answer.text


async def test_a_key_id_the_database_cannot_hold_is_ignored_when_approving(db, origin, monkeypatch):
    async def fetch(uri, host):
        odd = {**base.pub(base.RSA_A), "kid": "\ud800"}
        return cimd.validate_jwks({"keys": [odd, base.pub(base.RSA_B)]}, host=host), None

    monkeypatch.setattr(cimd, "_fetch_jwks", fetch)
    assert (await base.approve()).status_code == 302
