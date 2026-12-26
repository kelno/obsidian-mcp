"""Preferred embedding servers (fork, D-129): the first usable one gets each
request, `OPENAI_BASE_URL` gets the rest, and no caller waits on one that is off.

Offline: HTTP is answered by respx.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
import pytest
import respx
from httpx import Response
from pydantic import ValidationError

from src.config import Settings, settings
from src.services import embeddings, refusals
from src.services.embeddings import PREFERRED_CHECK_TEXT, OpenAIProvider

MAIN = "https://main.example.test/v1"
FAST = "https://fast.example.test/v1"
VECTOR = [1.0, 0.0]


def _answer(vector):
    def handler(request: httpx.Request) -> Response:
        inputs = json.loads(request.read())["input"]
        return Response(200, json={"data": [{"index": i, "embedding": vector} for i in range(len(inputs))]})

    return handler


@pytest.fixture
def servers(monkeypatch):
    monkeypatch.setattr(settings, "embedding_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "sk-main-only")
    monkeypatch.setattr(settings, "openai_base_url", MAIN)
    monkeypatch.setattr(settings, "openai_preferred_base_urls", [FAST])
    monkeypatch.setattr(settings, "embedding_dimensions", len(VECTOR))
    monkeypatch.setattr(embeddings, "_OPENAI_CLIENT", embeddings._SharedClient())
    with respx.mock(assert_all_called=False) as mock:
        state = type("State", (), {})()
        state.main = mock.post(f"{MAIN}/embeddings").mock(side_effect=_answer(VECTOR))
        state.fast = mock.post(f"{FAST}/embeddings").mock(side_effect=_answer(VECTOR))
        yield state


async def _checked(provider) -> None:
    provider.check_preferred()
    await provider._preferred[0].check


def _requests(route) -> list[list[str]]:
    return [json.loads(call.request.content)["input"] for call in route.calls]


def _sent(route) -> list[list[str]]:
    """The callers' texts in each request, the check text left out."""
    texts = [[t for t in inputs if t != PREFERRED_CHECK_TEXT] for inputs in _requests(route)]
    return [inputs for inputs in texts if inputs]


async def test_a_checked_server_gets_every_request_and_no_key(servers):
    provider = OpenAIProvider()
    await _checked(provider)

    await provider.embed_one("question", kind="query")
    await provider.embed_batch(["piece"], kind="document")

    assert _sent(servers.fast) == [["question"], ["piece"]]
    assert _sent(servers.main) == []
    assert "authorization" not in servers.fast.calls[0].request.headers


async def test_an_unchecked_server_costs_the_caller_nothing(servers):
    """The request goes to the main server at once, while the check hangs."""
    release = asyncio.Event()

    async def hang(request):
        await release.wait()
        return _answer(VECTOR)(request)

    servers.fast.mock(side_effect=hang)
    provider = OpenAIProvider()
    start = time.monotonic()
    assert await provider.embed_one("question", kind="query") == VECTOR
    assert time.monotonic() - start < 0.5
    assert ["question"] in _sent(servers.main)

    release.set()
    await provider._preferred[0].check
    assert provider.preferred_servers() == [{"url": FAST, "usable": True, "reason": None}]


async def test_while_it_is_off_the_main_server_gets_no_extra_request(servers):
    servers.fast.mock(side_effect=httpx.ConnectTimeout("off"))
    provider = OpenAIProvider()
    await _checked(provider)
    assert _requests(servers.main) == []
    assert not provider._preferred[0].usable


async def test_another_model_is_never_used(servers, caplog):
    # As close as a 4-bit version of the same model gets (0.976).
    servers.fast.mock(side_effect=_answer([0.976, 0.218]))
    provider = OpenAIProvider()
    with caplog.at_level(logging.ERROR):
        await _checked(provider)
    assert "different vectors" in caplog.text
    await provider.embed_one("question", kind="query")
    assert _sent(servers.fast) == []


async def test_another_width_is_another_model(servers):
    servers.fast.mock(side_effect=_answer([1.0, 0.0, 0.0]))
    provider = OpenAIProvider()
    await _checked(provider)
    assert not provider._preferred[0].usable


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("asleep"),
        Response(500),
        Response(404, json={"error": {"message": "model not found"}}),
        Response(200, text="not json"),
        Response(200, json={"data": []}),
        Response(200, json=[1]),
    ],
)
async def test_a_failure_hands_the_same_request_to_the_main_server(servers, failure):
    provider = OpenAIProvider()
    await _checked(provider)
    if isinstance(failure, Response):
        servers.fast.mock(return_value=failure)
    else:
        servers.fast.mock(side_effect=failure)

    assert await provider.embed_one("question", kind="query") == VECTOR
    assert _sent(servers.main) == [["question"]]
    assert _sent(servers.fast) == [["question"]], "a preferred server gets one attempt"

    # And it isn't used again until a check finds it back.
    await provider.embed_one("second", kind="query")
    assert _sent(servers.fast) == [["question"]]
    assert not provider._preferred[0].usable


async def test_a_server_that_hangs_is_dropped_after_its_own_timeout(servers, monkeypatch):
    provider = OpenAIProvider()
    await _checked(provider)

    async def hang(request):
        await asyncio.sleep(30)

    servers.fast.mock(side_effect=hang)
    monkeypatch.setattr(settings, "openai_preferred_connect_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "openai_preferred_request_timeout_seconds", 0.1)
    start = time.monotonic()
    assert await provider.embed_one("question", kind="query") == VECTOR
    assert time.monotonic() - start < 2


async def test_it_is_used_again_after_a_later_check(servers):
    provider = OpenAIProvider()
    await _checked(provider)
    servers.fast.mock(side_effect=httpx.ConnectError("off"))
    await provider.embed_one("one", kind="query")
    assert not provider._preferred[0].usable

    servers.fast.mock(side_effect=_answer(VECTOR))
    provider._preferred[0].next_check = 0.0
    await provider.embed_one("two", kind="query")
    await provider._preferred[0].check
    await provider.embed_one("three", kind="query")
    assert _sent(servers.fast) == [["one"], ["three"]]


CODED_REFUSAL = Response(400, json={"error": {"message": "too long", "code": "context_length_exceeded"}})
LLAMA_CPP_REFUSAL = Response(
    500,
    json={
        "error": {
            "code": 500,
            "message": "input (5002 tokens) is too large to process. "
            "increase the physical batch size (current batch size: 2048)",
            "type": "server_error",
        }
    },
)


@pytest.mark.parametrize("refusal", [CODED_REFUSAL, LLAMA_CPP_REFUSAL], ids=["400", "llama.cpp's 500"])
async def test_a_too_large_input_is_the_main_servers_call(servers, caplog, refusal):
    """Its refusal doesn't put the preferred server out of use, and is said
    once, since a smaller limit there leaves the main server all the work."""
    provider = OpenAIProvider()
    await _checked(provider)
    servers.fast.mock(return_value=refusal)
    assert await provider.embed_one("long", kind="query") == VECTOR
    assert provider._preferred[0].usable
    servers.main.mock(return_value=CODED_REFUSAL)
    with pytest.raises(refusals.ProviderInputTooLarge):
        await provider.embed_one("long", kind="query")
    assert caplog.text.count("calls an input too large") == 1

    # Said again once it has been out of use and come back.
    provider._preferred[0].set_usable()
    servers.main.mock(side_effect=_answer(VECTOR))
    await provider.embed_one("long", kind="query")
    assert caplog.text.count("calls an input too large") == 2


async def test_the_main_servers_500_is_never_read_as_too_large(servers, monkeypatch):
    monkeypatch.setattr(OpenAIProvider, "BASE_DELAY", 0.0)
    provider = OpenAIProvider()
    servers.main.mock(return_value=LLAMA_CPP_REFUSAL)
    with pytest.raises(httpx.HTTPStatusError):
        await provider._ask(embeddings.settings.openai_base_url, ["long"])


async def test_a_server_that_stays_off_is_one_log_line(servers, caplog, monkeypatch):
    monkeypatch.setattr(embeddings, "PREFERRED_CHECK_INTERVAL_SECONDS", 0.0)
    servers.fast.mock(side_effect=httpx.ConnectTimeout("off"))
    provider = OpenAIProvider()
    with caplog.at_level(logging.INFO, logger=embeddings.logger.name):
        for _ in range(3):
            await _checked(provider)
    assert caplog.text.count("is not used") == 1


async def test_the_check_compares_one_text_on_both(servers):
    await _checked(OpenAIProvider())
    assert _requests(servers.fast) == _requests(servers.main) == [[PREFERRED_CHECK_TEXT]]


def _make(**kw):
    kw.setdefault("secret_key", "0123456789abcdef0123456789abcdef")
    return Settings(_env_file=None, **kw)


def test_the_setting_needs_the_openai_provider():
    with pytest.raises(ValidationError, match="OPENAI_PREFERRED_BASE_URLS needs EMBEDDING_PROVIDER=openai"):
        _make(openai_preferred_base_urls=[FAST], embedding_provider="ollama", embedding_allow_plaintext=True)


def test_a_plaintext_preferred_server_needs_the_override():
    kw = dict(embedding_provider="openai", openai_api_key="k", openai_base_url=MAIN,
              openai_preferred_base_urls=["http://fast.example.test:11434/v1"])
    with pytest.raises(ValidationError, match="OPENAI_PREFERRED_BASE_URLS"):
        _make(**kw, embedding_allow_plaintext=False)
    assert _make(**kw, embedding_allow_plaintext=True).openai_preferred_base_urls


async def test_two_senders_send_one_document_slice_at_a_time(servers):
    """The notes' embed stage and the ledger's queue never have two slices at
    the provider at once, so a query waits behind one at most."""
    running = most = 0

    async def slow(request):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return _answer(VECTOR)(request)

    settings.openai_preferred_base_urls.clear()
    servers.main.mock(side_effect=slow)
    provider = OpenAIProvider()
    await asyncio.gather(*(provider.embed_batch([f"{i}"], kind="document") for i in range(4)))
    assert most == 1


async def test_a_model_replaced_while_in_use_is_caught_by_the_next_request(servers, caplog):
    """Nothing failed in between, so only the request itself can tell."""
    provider = OpenAIProvider()
    await _checked(provider)
    servers.fast.mock(side_effect=_answer([0.0, 1.0]))
    assert await provider.embed_batch(["piece"], kind="document") == [VECTOR]
    await provider._preferred[0].check
    assert "different vectors" in caplog.text
    assert not provider._preferred[0].usable


@pytest.mark.parametrize(
    "bad",
    ["[]", "null", "[1.0]", "[0.0, 0.0]", "[null, null]", "[NaN, 1.0]", "[1e999, 0.0]", '["a", "b"]'],
)
@pytest.mark.parametrize("which", ["the check's vector", "the caller's vector"])
async def test_an_unusable_vector_is_never_returned(servers, bad, which):
    provider = OpenAIProvider()
    await _checked(provider)
    first, second = (bad, "[1.0, 0.0]") if which == "the check's vector" else ("[1.0, 0.0]", bad)
    text = f'{{"data": [{{"index": 0, "embedding": {first}}}, {{"index": 1, "embedding": {second}}}]}}'
    servers.fast.mock(return_value=Response(200, text=text))
    assert await provider.embed_one("question", kind="query") == VECTOR
    assert _sent(servers.main) == [["question"]]


async def test_a_bad_vector_fails_the_check(servers):
    servers.fast.mock(return_value=Response(200, text='{"data": [{"index": 0, "embedding": [NaN, NaN]}]}'))
    provider = OpenAIProvider()
    await _checked(provider)
    assert not provider._preferred[0].usable


async def test_one_input_it_cannot_take_costs_the_next_ones_nothing(servers):
    """It answered, so it is checked at once and is back for the next request."""

    def handler(request):
        if "poison" in json.loads(request.read())["input"]:
            return Response(500)
        return _answer(VECTOR)(request)

    provider = OpenAIProvider()
    await _checked(provider)
    servers.fast.mock(side_effect=handler)
    await provider.embed_batch(["poison"], kind="document")
    await provider._preferred[0].check
    await provider.embed_batch(["fine"], kind="document")
    assert _sent(servers.main) == [["poison"]]
    assert _sent(servers.fast) == [["poison"], ["fine"]]


async def _slow_failure(request):
    await asyncio.sleep(0.03)
    return Response(500)


async def _dropped(request):
    await asyncio.sleep(0.03)
    raise httpx.ConnectTimeout("dropped")


def _wait(server) -> float:
    """Seconds until its next check, to the nearest one."""
    return round(max(0.0, server.next_check - time.monotonic()))


@pytest.mark.parametrize(
    ("failure", "in_use_for", "wait"),
    [
        # Unreachable, as when it is stopped: it may be back at any moment.
        (httpx.ConnectError("refused"), 0, embeddings.PREFERRED_CHECK_INTERVAL_SECONDS),
        # The same when the connection is dropped, which takes the whole connect timeout.
        (_dropped, 0, embeddings.PREFERRED_CHECK_INTERVAL_SECONDS),
        # Slow to fail soon after its check, whatever the failure: each try costs a caller that time.
        (_slow_failure, 0, embeddings.PREFERRED_CHECK_LONG_INTERVAL_SECONDS),
        # Slow to fail after a long use, as when it goes to sleep.
        (_slow_failure, embeddings.PREFERRED_STEADY_SECONDS, embeddings.PREFERRED_CHECK_INTERVAL_SECONDS),
    ],
)
async def test_how_long_a_failed_server_is_left_alone(servers, monkeypatch, failure, in_use_for, wait):
    """The wait is the same however many requests fail at once, and whatever
    happened before."""
    monkeypatch.setattr(embeddings, "PREFERRED_QUICK_FAILURE_SECONDS", 0.02)
    provider = OpenAIProvider()
    server = provider._preferred[0]
    for _ in range(3):
        servers.fast.mock(side_effect=_answer(VECTOR))
        server.next_check = 0.0
        await _checked(provider)
        server.usable_since -= in_use_for
        servers.fast.mock(side_effect=failure)
        await asyncio.gather(*(provider.embed_one(f"{i}", kind="query") for i in range(5)))
        assert not server.usable
        assert _wait(server) == wait


async def test_a_late_failure_does_not_put_out_a_server_that_is_back(servers):
    provider = OpenAIProvider()
    server = provider._preferred[0]
    await _checked(provider)
    release = asyncio.Event()

    async def handler(request):
        inputs = json.loads(request.read())["input"]
        if "hangs" in inputs:
            await release.wait()
            raise httpx.ReadTimeout("late")
        return Response(500) if "poison" in inputs else _answer(VECTOR)(request)

    servers.fast.mock(side_effect=handler)
    late = asyncio.create_task(provider.embed_one("hangs", kind="query"))
    await asyncio.sleep(0.01)
    await provider.embed_one("poison", kind="query")
    await server.check
    assert server.usable
    release.set()
    assert await late == VECTOR
    assert server.usable


@pytest.mark.parametrize("main", [Response(400), _answer([0.0, 1.0])], ids=["fails", "differs"])
async def test_a_slow_main_server_is_not_asked_for_its_vector_often(servers, main):
    servers.main.mock(**{"return_value" if isinstance(main, Response) else "side_effect": main})
    provider = OpenAIProvider()
    await _checked(provider)
    assert _wait(provider._preferred[0]) == embeddings.PREFERRED_CHECK_LONG_INTERVAL_SECONDS


async def test_a_main_server_that_is_still_starting_is_asked_soon_again(servers, monkeypatch):
    monkeypatch.setattr(OpenAIProvider, "BASE_DELAY", 0.0)
    servers.main.mock(side_effect=httpx.ConnectError("refused"))
    provider = OpenAIProvider()
    await _checked(provider)
    assert _wait(provider._preferred[0]) == embeddings.PREFERRED_CHECK_INTERVAL_SECONDS


async def test_a_server_that_is_off_is_checked_often(servers):
    servers.fast.mock(side_effect=httpx.ConnectTimeout("off"))
    provider = OpenAIProvider()
    await _checked(provider)
    assert _wait(provider._preferred[0]) == embeddings.PREFERRED_CHECK_INTERVAL_SECONDS


async def test_a_main_server_put_right_is_asked_for_its_vector_again(servers):
    servers.main.mock(side_effect=_answer([0.0, 1.0]))
    provider = OpenAIProvider()
    await _checked(provider)
    assert not provider._preferred[0].usable
    servers.main.mock(side_effect=_answer(VECTOR))
    provider._preferred[0].next_check = 0.0
    await _checked(provider)
    assert provider._preferred[0].usable


async def test_queries_go_first_again_when_a_slice_falls_back(servers):
    """A slice whose preferred server vanished doesn't overtake a query that
    came in while it waited for the answer."""
    provider = OpenAIProvider()
    await _checked(provider)
    asked = asyncio.Event()

    async def vanish(request):
        asked.set()
        await asyncio.sleep(0.05)
        raise httpx.ReadTimeout("gone")

    servers.fast.mock(side_effect=vanish)
    piece = asyncio.create_task(provider.embed_batch(["piece"], kind="document"))
    await asked.wait()
    embeddings._QUERY_PRIORITY.query_started()
    await asyncio.sleep(0.15)
    assert _sent(servers.main) == []
    embeddings._QUERY_PRIORITY.query_finished()
    assert await piece == [VECTOR]


async def test_a_bad_reference_is_not_kept(servers):
    servers.main.mock(side_effect=_answer([0.0, 0.0]))
    provider = OpenAIProvider()
    await _checked(provider)
    assert "OPENAI_BASE_URL, which failed" in provider._preferred[0].reason
    servers.main.mock(side_effect=_answer(VECTOR))
    provider._preferred[0].next_check = 0.0
    await _checked(provider)
    assert provider._preferred[0].usable


async def test_the_reference_goes_ahead_of_document_slices(servers):
    pending = []

    def handler(request):
        pending.append(embeddings._QUERY_PRIORITY.pending)
        return _answer(VECTOR)(request)

    servers.main.mock(side_effect=handler)
    await _checked(OpenAIProvider())
    assert pending == [1] and embeddings._QUERY_PRIORITY.pending == 0


async def test_a_missing_model_is_said_plainly(servers, caplog):
    servers.fast.mock(return_value=Response(404))
    provider = OpenAIProvider()
    with caplog.at_level(logging.WARNING, logger=embeddings.logger.name):
        await _checked(provider)
    assert "HTTP 404" in caplog.text
    assert provider.preferred_servers()[0]["reason"] == "it answers with HTTP 404"


def test_a_slice_waits_for_queries_longer_than_a_slice_takes():
    """85 s is the longest one measured on the slow server (D-129)."""
    assert embeddings.QUERY_PRIORITY_MAX_WAIT_SECONDS > 85


async def test_the_start_checks_and_the_shutdown_stops(servers):
    from src import main

    async def hang(request):
        await asyncio.sleep(30)

    servers.fast.mock(side_effect=hang)
    embeddings.get_provider.cache_clear()
    try:
        await main._warm_embedding_model()
        check = embeddings.get_provider()._preferred[0].check
        assert check is not None and not check.done()
        await embeddings.close_provider_client()
        await asyncio.wait([check], timeout=1)
        assert check.cancelled()
    finally:
        embeddings.get_provider.cache_clear()


def test_the_transport_report_names_each_preferred_server(monkeypatch, caplog):
    import src.config
    from src.services import security_events, transport_security

    monkeypatch.setattr(
        src.config,
        "settings",
        _make(
            embedding_provider="openai",
            openai_api_key="k",
            openai_base_url=MAIN,
            openai_preferred_base_urls=["http://fast.example.test:11434/v1"],
            embedding_allow_plaintext=True,
        ),
    )
    events = []
    monkeypatch.setattr(security_events, "emit", lambda name, **kw: events.append((name, kw["reason"])))
    with caplog.at_level(logging.INFO):
        transport_security.log_embedding_transport()
    assert "preferred server scheme=http host=fast.example.test port=11434" in caplog.text
    assert events == [("internal_transport_plaintext", "embedding")]


def test_the_settings_page_says_which_servers_are_in_use_and_why_not(monkeypatch):
    from fastapi.testclient import TestClient

    from src import main
    from src.control_panel import routes as panel_routes
    from src.database import get_session
    from tests.test_issue_309_panel_confirm_empty import _Session, _user

    monkeypatch.setattr(settings, "embedding_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "sk-main-only")
    monkeypatch.setattr(settings, "openai_preferred_base_urls", [FAST, f"{FAST}/second"])
    monkeypatch.setattr(settings, "multi_user_mode", False)
    admin = _user(1, admin=True)

    async def _get_session():
        yield _Session([admin], counts={None: 5, 1: 5}, strict=False)

    async def _panel_user():
        return admin

    monkeypatch.setitem(main.app.dependency_overrides, get_session, _get_session)
    monkeypatch.setitem(main.app.dependency_overrides, panel_routes.require_user_panel, _panel_user)
    embeddings.get_provider.cache_clear()
    try:
        first, second = embeddings.get_provider()._preferred
        first.set_usable()
        second.set_unusable("it answers with HTTP 404", retry_after=30.0)
        page = TestClient(main.app, base_url="https://localhost").get("/admin/settings").text
    finally:
        embeddings.get_provider.cache_clear()
    assert f"{FAST} (in use)" in page
    assert f"{FAST}/second (not in use: it answers with HTTP 404)" in page
