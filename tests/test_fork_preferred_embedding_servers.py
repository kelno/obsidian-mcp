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
    monkeypatch.setattr(embeddings, "_OPENAI_CLIENT", embeddings._SharedClient())
    with respx.mock(assert_all_called=False) as mock:
        state = type("State", (), {})()
        state.main = mock.post(f"{MAIN}/embeddings").mock(side_effect=_answer(VECTOR))
        state.fast = mock.post(f"{FAST}/embeddings").mock(side_effect=_answer(VECTOR))
        yield state


async def _checked(provider) -> None:
    provider.check_preferred()
    await provider._preferred[0].check


def _checks_and_requests(route) -> list[list[str]]:
    return [json.loads(call.request.content)["input"] for call in route.calls]


def _sent(route) -> list[list[str]]:
    """The callers' requests, the background check's left out."""
    return [inputs for inputs in _checks_and_requests(route) if inputs != [PREFERRED_CHECK_TEXT]]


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
    assert provider.preferred_servers() == [{"url": FAST, "usable": True}]


async def test_while_it_is_off_the_main_server_gets_no_extra_request(servers):
    servers.fast.mock(side_effect=httpx.ConnectTimeout("off"))
    provider = OpenAIProvider()
    await _checked(provider)
    assert _checks_and_requests(servers.main) == []
    assert not provider._preferred[0].usable


async def test_another_model_is_never_used(servers, caplog):
    servers.fast.mock(side_effect=_answer([0.0, 1.0]))
    provider = OpenAIProvider()
    with caplog.at_level(logging.ERROR):
        await _checked(provider)
    assert "another model" in caplog.text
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

    # And it isn't asked again until a check, which waits its interval.
    await provider.embed_one("second", kind="query")
    assert _sent(servers.fast) == [["question"]]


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


async def test_it_is_used_again_after_a_later_check(servers, monkeypatch):
    provider = OpenAIProvider()
    await _checked(provider)
    servers.fast.mock(side_effect=httpx.ConnectError("off"))
    await provider.embed_one("one", kind="query")
    assert not provider._preferred[0].usable

    servers.fast.mock(side_effect=_answer(VECTOR))
    monkeypatch.setattr(embeddings, "PREFERRED_CHECK_INTERVAL_SECONDS", 0.0)
    await provider.embed_one("two", kind="query")
    await provider._preferred[0].check
    await provider.embed_one("three", kind="query")
    assert _sent(servers.fast) == [["one"], ["three"]]


async def test_a_too_large_input_is_the_main_servers_call(servers):
    """Its refusal doesn't put the preferred server out of use."""
    provider = OpenAIProvider()
    await _checked(provider)
    refusal = Response(400, json={"error": {"message": "too long", "code": "context_length_exceeded"}})
    servers.fast.mock(return_value=refusal)
    assert await provider.embed_one("long", kind="query") == VECTOR
    assert provider._preferred[0].usable
    servers.main.mock(return_value=refusal)
    with pytest.raises(refusals.ProviderInputTooLarge):
        await provider.embed_one("long", kind="query")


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
    assert _checks_and_requests(servers.fast) == _checks_and_requests(servers.main) == [[PREFERRED_CHECK_TEXT]]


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
