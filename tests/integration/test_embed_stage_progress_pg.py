"""The embed stage keeps moving: past a provider that is down, notes that always fail, and vectors the
database refuses."""

import os
import pytest, pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
import src.database
from src.config import settings
from src.services import embeddings, indexer, ledger_embed
import _harness

pg = [_harness.requires_pgvector, pytest.mark.asyncio(loop_scope="module")]
DIM = int(settings.embedding_dimensions)


@pytest.fixture(scope="module")
def migrated_url():
    yield from _harness.throwaway_database("embed_stage_progress", DIM)


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def maker(migrated_url):
    engine = create_async_engine(migrated_url)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


class Provider:
    def __init__(self, dim):
        self.dim, self.calls, self.bad = dim, [], None

    async def embed_one(self, t, *, kind):
        return [1.0] + [0.0] * (self.dim - 1)

    async def embed_batch(self, texts, *, kind, on_slice=None):
        self.calls.append(list(texts))
        out = []
        for t in texts:
            v = [1.0] + [0.0] * (self.dim - 1)
            if self.bad and self.bad in t:
                v[1] = float("nan")
            out.append(v)
        if on_slice:
            on_slice(0, out)
        return out


@pytest_asyncio.fixture(loop_scope="module")
async def vault(maker, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "vault_path", str(tmp_path))
    for m in (indexer, src.database, ledger_embed):
        monkeypatch.setattr(m, "async_session", maker)
    monkeypatch.setattr(indexer, "_is_paused", lambda: False)
    indexer.clear_embed_stop_state()
    indexer.clear_sweep_state()
    embeddings.clear_chunk_vector_cache()
    embeddings.clear_query_embedding_cache()
    async with maker() as s:
        for t in ("note_links", "note_embeddings", "notes_metadata"):
            await s.execute(text(f"DELETE FROM {t}"))
        await s.commit()
    yield tmp_path


def use(monkeypatch, p):
    monkeypatch.setattr(embeddings, "get_provider", lambda: p)


class TestStore:
    pytestmark = pg

    async def test_wrong_width_does_not_loop(self, vault, monkeypatch):
        """Every vector is refused at storing: the stage must not spend its
        whole budget and come back 5 s later, for ever."""
        for i in range(12):
            (vault / f"n{i}.md").write_text(f"note number {i}\n")
        await indexer.index_vault(user_id=None)
        p = Provider(DIM // 2)
        use(monkeypatch, p)
        monkeypatch.setattr(settings, "embed_chunk_budget_per_user", 8)
        spent = []
        reticks = []
        for _ in range(3):
            before = len(p.calls)
            assert await indexer._embed_stage_once(None)
            spent.append(len(p.calls) - before)
            reticks.append(indexer.take_embed_backlog_left())
        print("SPENT", spent, "RETICK", reticks)
        assert reticks == [False] * 3, (spent, reticks)

    async def test_refused_note_does_not_starve_the_rest(self, vault, monkeypatch):
        """One big note whose vectors the database refuses, newest, big enough
        for the chunk budget: the notes behind it must still get embedded."""
        for i in range(3):
            f = vault / f"old{i}.md"
            f.write_text(f"small {i}\n")
            os.utime(f, (1e9, 1e9))
        (vault / "big.md").write_text(
            "".join(f"# H{i}\n\n" + f"badword{i} " * 60 + "\n\n" for i in range(12))
        )
        await indexer.index_vault(user_id=None)
        p = Provider(DIM)
        p.bad = "badword3 "
        use(monkeypatch, p)
        monkeypatch.setattr(settings, "embed_chunk_budget_per_user", 5)
        for _ in range(4):
            await indexer._embed_stage_once(None)
        async with indexer.async_session() as s:
            done = (
                (
                    await s.execute(
                        text(
                            "SELECT file_path FROM notes_metadata WHERE embedded_content_hash IS NOT NULL ORDER BY 1"
                        )
                    )
                )
                .scalars()
                .all()
            )
        print("CALLS", [len(c) for c in p.calls])
        assert set(done) >= {"old0.md", "old1.md", "old2.md"}, done

    async def test_wrong_width_query_vector_not_kept(self, vault, monkeypatch):
        """A provider that answered one query badly and was then put right:
        the same search must work."""
        (vault / "a.md").write_text("hello there\n")
        await indexer.index_vault(user_id=None)
        p = Provider(DIM)
        use(monkeypatch, p)
        await indexer._embed_stage_once(None)
        p.dim = DIM // 2
        async with indexer.async_session() as s:
            with pytest.raises(Exception):
                await embeddings.semantic_search(s, "hello")
        p.dim = DIM
        async with indexer.async_session() as s:
            assert [
                r["path"] for r in await embeddings.semantic_search(s, "hello")
            ] == ["a.md"]

    async def _paths_with_vectors(self):
        async with indexer.async_session() as s:
            return set(
                (
                    await s.execute(
                        text(
                            "SELECT DISTINCT n.file_path FROM notes_metadata n JOIN note_embeddings e ON e.note_id=n.id"
                        )
                    )
                ).scalars()
            )

    async def test_sweep_removes_newly_excluded_with_provider_down(
        self, vault, monkeypatch
    ):
        """Patterns change from A/ to B/ while the provider is down: B's
        vectors need no provider call to go, so they must go."""
        for d, when in (("A", 2e9 - 4e8), ("B", 1e9)):
            (vault / d).mkdir()
            for i in range(4):
                f = vault / d / f"{d}{i}.md"
                f.write_text(f"{d} note {i}\n")
                os.utime(f, (when, when))
        monkeypatch.setattr(settings, "embedding_exclude_patterns", ["A/*"])
        await indexer.index_vault(user_id=None)
        p = Provider(DIM)
        use(monkeypatch, p)
        await indexer._embed_stage_once(None)
        assert await self._paths_with_vectors() == {f"B/B{i}.md" for i in range(4)}
        monkeypatch.setattr(settings, "embedding_exclude_patterns", ["B/*"])

        async def down(*a, **k):
            raise RuntimeError("provider down")

        p.embed_batch = down
        for _ in range(3):
            await indexer._embed_stage_once(None)
        assert await self._paths_with_vectors() == set()

    async def test_sweep_three_bad_notes_do_not_block_the_rest(
        self, vault, monkeypatch
    ):
        """A pattern is removed; three newest notes always fail at a healthy
        provider: the others must still get their vectors back."""
        (vault / "A").mkdir()
        for i in range(8):
            f = vault / "A" / f"{i}.md"
            f.write_text(("poison" if i < 3 else "fine") + f" {i}\n")
            os.utime(f, (1.6e9 - i * 1e5,) * 2)
        monkeypatch.setattr(settings, "embedding_exclude_patterns", ["A/*"])
        await indexer.index_vault(user_id=None)
        p = Provider(DIM)
        use(monkeypatch, p)
        await indexer._embed_stage_once(None)
        monkeypatch.setattr(settings, "embedding_exclude_patterns", [])
        good = p.embed_batch

        async def some(texts, **k):
            if any("poison" in t for t in texts):
                raise RuntimeError("500 on this input")
            return await good(texts, **k)

        p.embed_batch = some
        for _ in range(5):
            await indexer._embed_stage_once(None)
        assert await self._paths_with_vectors() == {f"A/{i}.md" for i in range(3, 8)}

    async def test_backlog_note_moved_into_excluded_folder_provider_down(
        self, vault, monkeypatch
    ):
        """A note moved into an excluded folder is behind freshly edited notes
        in the backlog; with the provider down its vectors must still go."""
        for i in range(12):
            f = vault / f"n{i}.md"
            f.write_text(f"plain note {i}\n")
            os.utime(f, (1.5e9, 1.5e9))
        f = vault / "secret.md"
        f.write_text("secret plan\n")
        os.utime(f, (1e9, 1e9))
        monkeypatch.setattr(settings, "embedding_exclude_patterns", ["Private/*"])
        await indexer.index_vault(user_id=None)
        p = Provider(DIM)
        use(monkeypatch, p)
        await indexer._embed_stage_once(None)

        async def down(*a, **k):
            raise RuntimeError("provider down")

        p.embed_batch = down
        (vault / "Private").mkdir()
        (vault / "secret.md").rename(vault / "Private" / "secret.md")
        for i in range(12):
            (vault / f"n{i}.md").write_text(f"edited note {i}\n")
        await indexer.index_vault(user_id=None)
        for _ in range(3):
            await indexer._embed_stage_once(None)
        assert "Private/secret.md" not in await self._paths_with_vectors()
