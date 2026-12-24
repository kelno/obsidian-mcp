"""A link names the note Obsidian would open, in the index and in a `move_note` that rewrites links.

The harm guarded against is `move_note(rewrite_links=True)` repointing a link
that never named the moved note, or leaving one that did behind a success
message; and `get_backlinks` stating either as fact.
"""

import unicodedata

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.database
import src.mcp_server.tools as tools
from src.config import settings
from src.mcp_server.auth import current_permission
from src.services import indexer, vault_fs

import _harness

pytestmark = [_harness.requires_pgvector, pytest.mark.asyncio(loop_scope="module")]

_real_pre_move_refresh = True


@pytest.fixture(scope="module")
def migrated_url():
    yield from _harness.throwaway_database("link_targets", int(settings.embedding_dimensions))


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def sessionmaker(migrated_url):
    engine = create_async_engine(migrated_url)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


class Vault:
    def __init__(self, root):
        self.root = root

    def __setitem__(self, rel, content):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def __getitem__(self, rel):
        return (self.root / rel).read_text(encoding="utf-8")

    async def index(self):
        await indexer.index_vault(user_id=None)

    async def move(self, old, new, rewrite_links=True):
        await self.index()
        return str(await tools.move_note_impl(old, new, rewrite_links=rewrite_links))

    async def backlinks(self, rel):
        return str(await tools.get_backlinks_impl(rel))


@pytest_asyncio.fixture(loop_scope="module")
async def vault(sessionmaker, monkeypatch, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(settings, "vault_path", str(root))
    for module in (tools, indexer, src.database):
        monkeypatch.setattr(module, "async_session", sessionmaker)
    monkeypatch.setattr(indexer, "_is_paused", lambda: False)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tools, "_log_usage", noop)
    async with sessionmaker() as session:
        await session.execute(text("DELETE FROM notes_metadata"))
        await session.commit()
    permission = current_permission.set("readwrite")
    vault_fs.reset_filesystem_probe_cache()
    yield Vault(root)
    current_permission.reset(permission)
    vault_fs.reset_filesystem_probe_cache()


@pytest.mark.parametrize("link", [
    "[[Work/Log]]",                                      # a note that is gone, beside a namesake
    "[up](https://github.com/u/r/blob/main/Log.md#use)",  # a web page
    "[up](//example.org/Log.md)",
    "[t](../Work/Log.md)",
])
async def test_a_link_that_only_shares_the_name_is_left_alone(vault, link):
    vault["Perso/Log.md"] = "x\n"
    vault["A/S.md"] = f"see {link}\n"
    await vault.index()
    assert "No backlinks" in await vault.backlinks("Perso/Log.md")
    await vault.move("Perso/Log.md", "Perso/Diary.md")
    assert vault["A/S.md"] == f"see {link}\n"


async def test_a_partial_path_names_the_note_whose_path_ends_with_it(vault):
    vault["Areas/Perso/Log.md"] = vault["Areas/Work/Log.md"] = "x\n"
    vault["S.md"] = "see [[Work/Log]]\n"
    await vault.move("Areas/Perso/Log.md", "Areas/Perso/Diary.md")
    assert vault["S.md"] == "see [[Work/Log]]\n"
    await vault.move("Areas/Work/Log.md", "Areas/Work/Diary.md")
    assert vault["S.md"] == "see [[Areas/Work/Diary]]\n"


NFD = unicodedata.normalize("NFD", "Été")


@pytest.mark.parametrize("old, before, new, after", [
    ("Notes/Old.md", "| [[Notes/Old\\|Old]] | y |", "Notes/New.md", "| [[Notes/New\\|New]] | y |"),
    ("Notes/Old.md", "| [[Notes/Old#H\\|it]] | y |", "Notes/New.md", "| [[Notes/New#H\\|it]] | y |"),
    ("Dog food.md", "[[dog food]]", "Cat food.md", "[[Cat food]]"),
    ("Été.md", f"[[{NFD}]]", "Hiver.md", "[[Hiver]]"),
    ("Old Name.md", "[t](Old%20Name.md)", "New (2).md", "[t](New%20%282%29.md)"),
    ("Été.md", "[t](%C3%89t%C3%A9.md)", "New.md", "[t](New.md)"),
])
async def test_every_spelling_obsidian_opens_is_a_backlink_and_follows_a_move(vault, old, before, new, after):
    vault[old] = "x\n"
    vault["S.md"] = before + "\n"
    await vault.index()
    assert "S.md" in await vault.backlinks(old)
    out = await vault.move(old, new)
    assert vault["S.md"] == after + "\n", out


@pytest.mark.parametrize("quote", ["'", '"', ""])
async def test_a_link_in_a_property_is_a_backlink_and_stays_readable_after_a_move(vault, quote):
    vault["Old.md"] = "x\n"
    value = f"{quote}[[Old]]{quote}" if quote else "|\n  [[Old]]"
    vault["S.md"] = f"---\nup: {value}\n---\nbody\n"
    await vault.index()
    assert "S.md" in await vault.backlinks("Old.md")
    await vault.move("Old.md", "L'été \"chaud\".md")
    assert yaml.safe_load(vault["S.md"].split("---")[1])["up"].strip() == "[[L'été \"chaud\"]]"


async def test_a_bare_link_becomes_a_path_when_the_new_name_opens_another_note(vault):
    vault["Projects/Draft.md"] = vault["Archive/Plan.md"] = "x\n"
    vault["S.md"] = "see [[Draft]]\n"
    await vault.move("Projects/Draft.md", "Projects/Plan.md")
    assert vault["S.md"] == "see [[Projects/Plan]]\n"


async def test_a_move_that_takes_a_namesakes_links_gives_them_back(vault):
    vault["B/Log.md"] = vault["C/Old.md"] = "x\n"
    vault["S.md"] = "see [[Log]]\n"
    await vault.move("C/Old.md", "A/Log.md")
    assert vault["S.md"] == "see [[B/Log]]\n"


async def test_the_moved_notes_own_links_keep_naming_the_same_notes(vault):
    vault["Work/Index.md"] = vault["P/Index.md"] = vault["B/Other.md"] = "x\n"
    vault["Work/Old.md"] = "[[Index]] [o](../B/Other.md) [[B/Other|o]]\n"
    await vault.move("Work/Old.md", "P/Deep/Old.md")
    assert vault["P/Deep/Old.md"] == "[[Work/Index]] [o](../../B/Other.md) [[B/Other|o]]\n"


async def test_a_link_follows_the_notes_that_come_and_go_though_its_own_note_is_unchanged(vault):
    vault["A/Foo.md"] = "a\n"
    vault["Z/Foo.md"] = "z\n"
    vault["S.md"] = "see [[Foo]]\n"
    await vault.index()
    assert "S.md" in await vault.backlinks("A/Foo.md")
    (vault.root / "A/Foo.md").unlink()
    await vault.index()
    assert "S.md" in await vault.backlinks("Z/Foo.md")
    vault["Foo.md"] = "nearer\n"
    await vault.index()
    assert "S.md" in await vault.backlinks("Foo.md")
    assert "No backlinks" in await vault.backlinks("Z/Foo.md")


async def test_a_rename_on_disk_breaks_the_links_it_breaks_in_obsidian(vault):
    vault["Areas/Old.md"] = "x\n"
    vault["S.md"] = "see [[Areas/Old|it]]\n"
    await vault.index()
    (vault.root / "Areas/Old.md").rename(vault.root / "Areas/New.md")
    await vault.index()
    assert "No backlinks" in await vault.backlinks("Areas/New.md")
    assert "1 dangling" in str(await tools.get_links_impl("S.md"))


async def test_an_empty_note_does_not_inherit_a_deleted_ones_links(vault):
    vault["Untitled.md"] = ""
    vault["S.md"] = "see [[Untitled]]\n"
    await vault.index()
    (vault.root / "Untitled.md").unlink()
    vault["Groceries.md"] = ""
    await vault.index()
    assert "No backlinks" in await vault.backlinks("Groceries.md")


async def test_a_plain_move_names_the_notes_whose_links_it_broke(vault):
    vault["Old.md"] = "x\n"
    vault["S.md"] = "see [[Old]]\n"
    out = await vault.move("Old.md", "New.md", rewrite_links=False)
    assert "1 note(s) still link to Old.md" in out and "S.md" in out
    vault["T.md"] = "see [[New]]\n"
    out = await vault.move("New.md", "Folder/New.md", rewrite_links=False)
    assert "still link" not in out, "a bare link still finds the note in its new folder"


async def test_a_link_form_the_rewriter_does_not_write_is_reported(vault):
    vault["Old.md"] = "x\n"
    vault["S.md"] = "[[Old]] and [t](<Old.md>)\n"
    out = await vault.move("Old.md", "New.md")
    assert vault["S.md"] == "[[New]] and [t](<Old.md>)\n"
    assert "1 note(s) still link to Old.md" in out and "by hand" in out


@pytest.mark.parametrize("to", ["Done", "Projects/New", "Projects/"])
async def test_a_destination_without_md_is_refused_with_both_readings(vault, to):
    vault["Old.md"] = "x\n"
    out = await vault.move("Old.md", to)
    assert "invalid_argument" in out and vault["Old.md"] == "x\n"
    assert f"{to.rstrip('/')}.md" in out and f"{to.rstrip('/')}/Old.md" in out


@pytest.mark.parametrize("notes, source, link, named", [
    (["Log.md", "A/Log.md"], "A/S.md", "[[Log]]", "Log.md"),                          # the root first
    (["Archive/log2.md", "B/A/log2.md"], "B/S.md", "[[log2]]", "B/A/log2.md"),        # then under the source's folder
    (["A/Deep/Log.md", "Zed/Log.md"], "S/S.md", "[[Log]]", "Zed/Log.md"),             # then the shortest path
    (["Archive/Plan.md", "A/Archive/Plan.md"], "A/S.md", "[p](Archive/Plan.md)", "Archive/Plan.md"),
    (["Archive/Plan.md", "A/Archive/Plan.md"], "A/S.md", "[p](./Archive/Plan.md)", "A/Archive/Plan.md"),
    (["A/Log.md"], "S.md", "[[Log.MD]]", "A/Log.md"),
])
async def test_among_namesakes_a_link_names_the_one_obsidian_opens(vault, notes, source, link, named):
    for note in notes:
        vault[note] = "x\n"
    vault[source] = f"see {link}\n"
    await vault.index()
    assert [note for note in notes if source in await vault.backlinks(note)] == [named]


async def test_each_property_takes_the_new_name_as_its_own_quotes_need(vault):
    """One escape was used for the whole block: `"[[Old]]"` became `"[[L''été]]"`, a link to nothing."""
    vault["Old.md"] = "x\n"
    vault["S.md"] = (
        "---\nup: '[[Old|l''ancien]]'\nrelated:\n  - \"[[Old|a \\\"b\\\"]]\"\nplain: see [[Old]] too\nflow: [[Old]]\n"
        "text: |\n  [[Old]]\n# [[Old]]\n---\nx [[Old]]\n")
    out = await vault.move("Old.md", "L'été.md")
    new = "[[L'été]]"
    block, body = vault["S.md"].split("---\n")[1:]
    assert yaml.safe_load(block) == {
        "up": "[[L'été|l'ancien]]", "related": ['[[L\'été|a "b"]]'], "plain": f"see {new} too",
        "flow": [["L'été"]], "text": f"{new}\n"}, out
    assert f"# {new}\n" in block and body == f"x {new}\n"


async def test_a_name_a_property_cannot_hold_as_written_is_refused(vault):
    vault["Old.md"] = "x\n"
    vault["S.md"] = "---\nup: [[Old]]\n---\nx [[Old]]\n"
    out = await vault.move("Old.md", "A, B.md")
    assert "content_unsafe" in out and vault["Old.md"] == "x\n"


async def test_a_rewritten_href_names_the_moved_note(vault):
    vault["Archive/Plan.md"] = vault["A/Plan.md"] = "x\n"
    vault["A/S.md"] = "see [p](Plan.md)\n"
    await vault.move("A/Plan.md", "A/Archive/Plan.md")
    assert vault["A/S.md"] == "see [p](./Archive/Plan.md)\n"
    await vault.index()
    assert "A/S.md" in await vault.backlinks("A/Archive/Plan.md")


async def test_a_bare_link_does_not_care_what_its_folder_is_called(vault):
    vault["Foo.md"] = "x\n"
    vault["S.md"] = "see [[Foo]]\n"
    out = await vault.move("Foo.md", "C#/Foo.md")
    assert "Moved" in out and vault["S.md"] == "see [[Foo]]\n"
    vault["S.md"] = "see [[C/Foo]] [[Foo]]\n"
    out = await vault.move("C#/Foo.md", "D/F#.md")
    assert "invalid_argument" in out and "Choose a name without these" in out


async def test_a_name_taken_from_a_note_no_link_can_path_to_says_which_note_is_in_the_way(vault):
    vault["P [old]/Log.md"] = vault["Trip.md"] = "x\n"
    vault["S.md"] = "see [[Log]]\n"
    out = await vault.move("Trip.md", "A/Log.md")
    assert "P [old]/Log.md" in out and "rename that note first" in out


async def test_a_plain_move_names_the_links_it_takes_from_a_namesake(vault):
    vault["Projects/Log.md"] = vault["Trip.md"] = "x\n"
    vault["S.md"] = "see [[Log]] and [[Log.md]]\n"
    out = await vault.move("Trip.md", "A/Log.md", rewrite_links=False)
    assert "now open A/Log.md: S.md (named Projects/Log.md)" in out


async def test_a_namesake_link_with_its_extension_keeps_its_note_too(vault):
    vault["Projects/Log.md"] = vault["Trip.md"] = "x\n"
    vault["S.md"] = "see [[Log.md]]\n"
    await vault.move("Trip.md", "A/Log.md")
    assert vault["S.md"] == "see [[Projects/Log.md]]\n"


async def test_a_bare_name_obsidian_would_have_to_choose_between_two_notes_is_not_left_to_chance(vault):
    """Of two paths of one length, Obsidian opens whichever it loaded first."""
    vault["B/log2.md"] = vault["New.md"] = vault["A/Log.md"] = vault["B/New2.md"] = "x\n"
    vault["Src/s.md"] = "[[New]]\n"
    vault["Src/t.md"] = "[[Log]]\n"
    await vault.move("New.md", "A/log2.md")
    assert vault["Src/s.md"] == "[[A/log2]]\n"
    await vault.move("B/New2.md", "B/Log.md")
    assert vault["Src/t.md"] == "[[A/Log]]\n"


@pytest.mark.parametrize("name, written", [
    ("L'été", "'[[L''été|l''ancien]]'"),
    ("L'été", '"[[L\'\\xE9t\\xE9]]"'),
    ("a\\b", '"[[a\\\\b#x \\"y\\"]]"'),
])
async def test_a_name_escaped_in_its_quotes_is_the_note_s(vault, name, written):
    """Read as written, `'[[L''été]]'` named no note, so the link stayed behind, unsaid."""
    vault[f"{name}.md"] = f"---\nself: {written}\n---\nx\n"
    vault["S.md"] = f"---\nup: {written}\n---\n[[{name}]]\n"
    before = yaml.safe_load(written)
    out = await vault.move(f"{name}.md", "L'hiver.md")
    now = before.replace(name, "L'hiver")
    assert yaml.safe_load(vault["S.md"].split("---\n")[1]) == {"up": now}, out
    assert yaml.safe_load(vault["L'hiver.md"].split("---\n")[1]) == {"self": now}, out
    assert vault["S.md"].endswith("---\n[[L'hiver]]\n")


async def test_a_property_link_left_behind_is_named(vault, monkeypatch):
    vault["Old.md"] = "x\n"
    vault["S.md"] = '---\nup: "[[Ol\\x64]]"\n---\n[[Old]]\n'
    monkeypatch.setattr(tools, "_as_its_quotes_read", lambda content: lambda start, raw: raw)
    out = await vault.move("Old.md", "New.md")
    assert "S.md" in out and "by hand" in out
