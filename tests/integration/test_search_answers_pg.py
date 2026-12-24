"""What the search, listing and link tools answer, against a real index.

An agent acts on these answers without a person seeing the query, so each case
is a slip: a note said not to exist, a first page read as the whole set, a
private note's text shown. The vault is written to disk and indexed by a real
pass, then each tool is called as an agent calls it.

Skipped unless `PGVECTOR_TEST_ADMIN_URL` is set, see `_harness.py`.
"""
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.mcp_server.tools as tools
from src.config import settings
from src.services import embeddings as embeddings_service
from src.services import indexer

import _harness

pytestmark = [
    _harness.requires_pgvector,
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest.fixture(scope="module")
def migrated_url():
    yield from _harness.throwaway_database("search_answers", 8)


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def sessionmaker(migrated_url):
    engine = create_async_engine(migrated_url)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def indexed(sessionmaker, monkeypatch, tmp_path):
    """`await indexed({path: text})` writes the notes and runs an index pass."""
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(settings, "vault_path", str(root), raising=False)
    for module in (indexer, tools, embeddings_service):
        monkeypatch.setattr(module, "async_session", sessionmaker, raising=False)
    monkeypatch.setattr(indexer, "_is_paused", lambda: False)

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(tools, "_log_usage", noop)
    async with sessionmaker() as session:
        for table in ("note_links", "note_embeddings", "notes_metadata"):
            await session.execute(text(f"DELETE FROM {table}"))
        await session.commit()

    async def write(files: dict[str, str]):
        for path, body in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(body, encoding="utf-8")
        await indexer.index_vault()
        return root

    return write


async def test_a_title_with_a_spaced_hyphen_is_found(indexed):
    """PostgreSQL reads `- Nocturne` as "without nocturne", which would hide the very note named."""
    await indexed({"Zanzibar - Nocturne.md": "x\n", "Other.md": "zanzibar alone\n"})
    out = str(await tools.search_notes_impl("Zanzibar - Nocturne"))
    assert "`Zanzibar - Nocturne.md`" in out.splitlines()[2] and "match: all" in out.splitlines()[2]
    assert "Other.md" in str(await tools.search_notes_impl("zanzibar -nocturne"))


@pytest.mark.parametrize("call, whole", [
    (lambda n: tools.get_backlinks_impl("Hub.md", limit=n), "Found 3 backlinks"),
    (lambda n: tools.list_notes_impl("Many/", limit=n), "Found 3 notes in 'Many/'"),
    (lambda n: tools.find_orphans_impl("Alone/", limit=n), "Found 3 orphan notes"),
    (lambda n: tools.search_notes_impl("hub", limit=n, folder="Many/"), "Found 3 results"),
], ids=["get_backlinks", "list_notes", "find_orphans", "keyword_search"])
async def test_a_cut_list_never_gives_its_cap_as_the_total(indexed, call, whole):
    await indexed({"Hub.md": "x\n", **{f"Many/{i}.md": "[[Hub]]\n" for i in range(3)},
                   **{f"Alone/{i}.md": "x\n" for i in range(3)}})
    cut = str(await call(2)).splitlines()[0]
    assert "first 2" in cut and "limit" in cut and not cut.startswith("Found 2"), cut
    assert str(await call(4)).startswith(whole)


async def test_the_backlinks_header_gives_the_real_total(indexed):
    await indexed({"Hub.md": "x\n", **{f"Many/{i}.md": "[[Hub]]\n" for i in range(3)}})
    assert "3 backlinks" in str(await tools.get_backlinks_impl("Hub.md", limit=2)).splitlines()[0]


@pytest.mark.parametrize("tag", ["Projet/Maison", "#Projet/Maison", "projet/maison", "projet", "#PROJET"])
async def test_a_tag_filter_matches_as_obsidian_does(indexed, tag):
    """`get_tags` prints `#Projet/Maison`, so the filter takes that spelling, any case, and a parent tag."""
    await indexed({"a.md": "une note #Projet/Maison\n", "b.md": "autre #projets et #pro\n"})
    out = str(await tools.list_notes_impl(tags=[tag]))
    assert "`a.md`" in out and "`b.md`" not in out


async def test_every_listed_tag_is_still_required(indexed):
    await indexed({"a.md": "#un #deux\n", "b.md": "#un\n"})
    out = str(await tools.list_notes_impl(tags=["un", "deux"]))
    assert "`a.md`" in out and "`b.md`" not in out
    assert str(await tools.list_notes_impl(tags=["un", "trois"])).startswith("No markdown files")


async def test_a_tag_holding_like_wildcards_matches_only_itself(indexed):
    await indexed({"a.md": "#a_b/c\n", "b.md": "#axb/c\n"})
    out = str(await tools.list_notes_impl(tags=["a_b"]))
    assert "`a.md`" in out and "`b.md`" not in out


@pytest.mark.parametrize("folder", ["/", ".", "./", "/Food/", "./Food/", "Food/", ""])
async def test_a_folder_is_read_however_it_is_spelled(indexed, folder):
    """`list_notes` itself prints the root as `/`, and `list_files` takes `.`: an empty answer would read as an
    empty vault."""
    await indexed({"Food/Vin.md": "vin\n", "Else.md": "vin\n"})
    out = str(await tools.list_notes_impl(folder=folder))
    assert "`Food/Vin.md`" in out
    assert ("`Else.md`" in out) == (folder.strip("./") == "")
    assert "`Food/Vin.md`" in str(await tools.search_notes_impl("vin", folder=folder))


async def test_an_attachment_is_not_called_a_broken_link(indexed):
    """The index holds notes only, so it can't say an image is missing."""
    root = await indexed({"n.md": "![[photo.png]] [[Gone]] [[Notes v1.2]]\n"})
    (root / "photo.png").write_bytes(b"x")
    out = str(await tools.get_links_impl("n.md"))
    assert "0 resolved, 2 dangling, 1 to files" in out
    dangling, files = out.split("**Dangling:**")[1].split("**Files")
    assert "Gone" in dangling and "v1.2" in dangling and "photo.png" not in dangling
    assert "photo.png" in files and "not checked" in files


async def test_a_private_backlink_shows_no_link_text(indexed, monkeypatch):
    """A display text is the private note's own words; the graph tools show its path and title only (D-116)."""
    monkeypatch.setattr(settings, "private_folder_names", ["* (private)"])
    await indexed({"Someone.md": "x\n", "Diary (private)/d.md": "[[Someone|my secret crush]]\n",
                   "Open.md": "[[Someone|a friend]]\n"})
    out = str(await tools.get_backlinks_impl("Someone.md"))
    assert "`Diary (private)/d.md`" in out and "secret" not in out
    assert "a friend" in out


async def test_a_neighborhood_is_truncated_only_when_a_note_is_left_out(indexed):
    await indexed({"Hub.md": "x\n", **{f"n{i}.md": "[[Hub]]\n" for i in range(3)}})
    assert "truncated" not in str(await tools.get_neighborhood_impl("Hub.md", depth=2, limit=3))
    cut = str(await tools.get_neighborhood_impl("Hub.md", depth=2, limit=2))
    assert "2 notes, truncated" in cut


async def test_a_query_of_stop_words_only_is_not_called_a_miss(indexed, monkeypatch):
    monkeypatch.setattr(settings, "fts_configs", ["english"])
    await indexed({"n.md": "it is there\n"})
    out = str(await tools.search_notes_impl("it is"))
    assert "nothing was searched" in out
    assert str(await tools.search_notes_impl("zorglub")) == "No results for 'zorglub'"


@pytest.mark.parametrize("query", ["mirabelle", "zorglub.py", "levain", "pain au", "src/services/zorglub.py"])
async def test_words_joined_by_a_slash_are_found(indexed, query):
    """PostgreSQL's parser keeps `a/b` as one token, so without help neither word finds the note."""
    await indexed({"n.md": "le vin rouge/mirabelle, src/services/zorglub.py, [[Cook/Pain au levain/Levain]]\n"})
    assert "`n.md`" in str(await tools.search_notes_impl(query))


async def test_a_slash_in_a_title_or_alias_does_not_hide_its_words(indexed):
    await indexed({"n.md": "---\ntitle: Entrée/Sortie\naliases: [Input/Output]\n---\nx\n"})
    for query in ("Sortie", "output"):
        assert "`n.md`" in str(await tools.search_notes_impl(query))


@pytest.mark.parametrize("stored, asked", [("NFD", "NFC"), ("NFC", "NFD")])
async def test_accents_match_whatever_their_unicode_form(indexed, stored, asked):
    """Text pasted from macOS or a PDF holds decomposed accents, which look the same and match nothing."""
    from unicodedata import normalize

    await indexed({"n.md": normalize(stored, "La crème pâtissière\n")})
    out = str(await tools.search_notes_impl(normalize(asked, "pâtissière")))
    assert "`n.md`" in out and "«pâtissière»" in out
