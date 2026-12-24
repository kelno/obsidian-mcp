"""The panel's figures against what happened: the usage totals, the health strip, the empty searches."""

from datetime import datetime, timedelta, timezone
import pytest, pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
import _harness
from src.models.db import NoteMetadata, OAuthClient, OAuthToken, UsageLog
from src.control_panel import routes
from src.services import indexer, indexer_health, usage_filters

pytestmark = [pytest.mark.asyncio(loop_scope="module"), _harness.requires_pgvector]


@pytest.fixture(scope="module")
def url():
    yield from _harness.throwaway_database("panel_figures", 64)


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def maker(url):
    e = create_async_engine(url)
    yield async_sessionmaker(e, class_=AsyncSession, expire_on_commit=False)
    await e.dispose()


async def test_one_oauth_client_is_one_line_in_the_totals(maker, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(indexer, "async_session", maker)
    async with maker() as s:
        s.add(
            OAuthClient(
                client_id="c1",
                client_name="Claude",
                token_endpoint_auth_method="none",
                redirect_uris=["https://claude.ai/cb"],
                scope="readwrite",
                last_used_at=now,
            )
        )
        await s.flush()
        for i, days in enumerate((20, 0)):
            t = OAuthToken(
                token_hash=f"h{i}",
                token_type="access",
                client_id="c1",
                scope="readwrite",
                grant_id="g1",
                grant_issued_at=now - timedelta(days=21),
                created_at=now - timedelta(days=days, minutes=5),
                expires_at=now - timedelta(days=days) + timedelta(hours=1),
            )
            s.add(t)
            await s.flush()
            for n in range(3):
                s.add(
                    UsageLog(
                        tool="read_note",
                        params={},
                        duration_ms=1,
                        response_size=1,
                        oauth_token_id=t.id,
                        actor_kind="oauth",
                        actor_label="Claude",
                        actor_ref="c1",
                        created_at=now - timedelta(days=days, minutes=1),
                    )
                )
        await s.commit()
    await indexer.cleanup_expired_tokens()  # the indexer's own hourly housekeeping
    async with maker() as s:
        f = usage_filters.Filters("30d", None, None, None, None)
        lines = [
            (*routes._usage_actor(r), r.requests)
            for r in await usage_filters.actor_totals(s, f)
        ]
    assert lines == [("Claude", "OAuth · c1", 6)]


async def test_strip_does_not_say_ok_while_the_index_stage_fails(maker, monkeypatch):
    indexer_health.reset()
    monkeypatch.setattr(indexer, "async_session", maker)

    async def boom(**k):
        raise RuntimeError("vault root unreadable")

    async def embed_ok(**k):
        return indexer.EmbedPassResult()

    monkeypatch.setattr(indexer, "index_vault", boom)
    monkeypatch.setattr(indexer, "embed_vault", embed_ok)

    class Admin:
        id = None
        is_admin = True
        username = "admin"

    assert await indexer._index_stage_once(None) is False
    await indexer._embed_stage_once(None)
    async with maker() as s:
        strip = await routes._health_strip(s, Admin())
    assert strip["last_run"]["outcome"] == "failed"

    async def index_ok(**k):
        return None

    monkeypatch.setattr(indexer, "index_vault", index_ok)
    assert await indexer._index_stage_once(None) is True
    async with maker() as s:
        strip = await routes._health_strip(s, Admin())
    indexer_health.reset()
    assert (strip["last_run"]["outcome"], strip["degraded"]) == ("ok", False)


async def test_a_search_whose_matches_were_private_is_not_reported_as_absent(
    maker, monkeypatch
):
    from src.config import settings
    from src.mcp_server import tools
    from src.services import search_analytics

    monkeypatch.setattr(settings, "private_folder_names", ["* (private)"])
    monkeypatch.setattr(settings, "multi_user_mode", False)
    monkeypatch.setattr(tools, "async_session", maker)
    monkeypatch.setattr(tools, "_vault_admission_error", lambda: None)
    async with maker() as s:
        await s.execute(text("DELETE FROM usage_logs"))
        await s.execute(
            text(
                "INSERT INTO notes_metadata (user_id,file_path,title,tags,frontmatter,content_hash,content_tsvector)"
                " VALUES (NULL,'Diary (private)/x.md','x','{}','{}','h',to_tsvector('english','zanzibar trip'))"
            )
        )
        await s.commit()
    out = str(await tools.search_notes_impl("zanzibar"))
    assert "in private folders not shown" in out, (
        out
    )  # the tool told the agent the vault holds it
    async with maker() as s:
        assert (await s.execute(select(UsageLog))).scalars().all(), "logged"
        empty = await search_analytics.zero_result_queries(
            s, "24h", None, "keyword_search"
        )
    # the page's text over this table: "memory the vault was asked for and does not hold"
    assert [r["value"] for r in empty] == []
