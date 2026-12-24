"""The task tools against a real PostgreSQL: the index rows and `list_tasks`.

What needs a database:

* the index pass writes a note's `fork_note_tasks` rows in its own transaction,
  replaces them when the note changes, and loses them with the note (cascade);
* a moved note keeps its rows (same id) and they answer under the new path;
* the extraction-version bump backfills rows for an unchanged note and
  re-embeds nothing;
* a task write re-indexes that note's rows at once, so the next `list_tasks`
  sees it with no pass in between;
* `list_tasks` answers from the caller's own rows only.

Skipped unless `PGVECTOR_TEST_ADMIN_URL` is set — see `_harness.py`.
"""
import hashlib
import json
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.database
from src.auth.session import current_user_id
from src.config import settings
from src.mcp_server import tools
from src.mcp_server.auth import current_permission
from src.models.db import NoteMetadata, ForkNoteTask
from src.services import embeddings as embeddings_service
from src.services import indexer
from src.services.fork_tasks import ids as task_ids, ops as task_ops
from src.services import vault as vault_service
import _harness

pytestmark = [
    _harness.requires_pgvector,
    pytest.mark.asyncio(loop_scope="module"),
]

DIM = int(settings.embedding_dimensions)
TODAY = date(2026, 10, 31)


@pytest.fixture(scope="module")
def migrated_url():
    yield from _harness.throwaway_database("task_tools", DIM)


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def sessionmaker(migrated_url):
    engine = create_async_engine(migrated_url, poolclass=None)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def vault(sessionmaker, monkeypatch, tmp_path):
    root = tmp_path / "vault"
    root.mkdir(parents=True)
    for target in (settings, indexer.settings, tools.settings):
        monkeypatch.setattr(target, "vault_path", str(root), raising=False)
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    monkeypatch.setattr(tools.settings, "write_precondition_required", False)
    monkeypatch.setattr(indexer, "async_session", sessionmaker)
    monkeypatch.setattr(src.database, "async_session", sessionmaker)
    monkeypatch.setattr(tools, "async_session", sessionmaker)
    monkeypatch.setattr(embeddings_service, "async_session", sessionmaker, raising=False)
    monkeypatch.setattr(indexer, "_is_paused", lambda: False)
    monkeypatch.setattr(task_ops, "owner_today", lambda tz, now=None: TODAY)
    vault_service.clear_user_vault_cache()

    async def no_log(*args, **kwargs):
        pass

    monkeypatch.setattr(tools, "_log_usage", no_log)
    async with sessionmaker() as session:
        for table in ("fork_note_tasks", "note_links", "note_embeddings", "notes_metadata", "users"):
            await session.execute(text(f"DELETE FROM {table}"))
        await session.commit()
    permission = current_permission.set("readwrite")
    user = current_user_id.set(None)
    yield root
    current_user_id.reset(user)
    current_permission.reset(permission)


def write(root, rel, body):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


async def task_rows(sessionmaker):
    async with sessionmaker() as session:
        result = await session.execute(
            select(NoteMetadata.file_path, ForkNoteTask.line_number, ForkNoteTask.kind, ForkNoteTask.line, ForkNoteTask.reason)
            .join(NoteMetadata, NoteMetadata.id == ForkNoteTask.note_id)
            .order_by(NoteMetadata.file_path, ForkNoteTask.line_number)
        )
        return [tuple(r) for r in result.all()]


async def test_the_pass_writes_replaces_and_prunes_task_rows(sessionmaker, vault):
    # A second note, so deleting `a.md` is a prune rather than an emptied root
    # (which the pass refuses to prune, #309).
    write(vault, "keep.md", "no tasks here\n")
    write(vault, "a.md", "---\nx: 1\n---\n- [ ] one\n```\n- [ ] code\n```\n-\t[ ] near\n")
    await indexer.index_vault(user_id=None)
    assert await task_rows(sessionmaker) == [
        ("a.md", 4, "task", "- [ ] one", None),
        ("a.md", 8, "problem", "-\t[ ] near", "whitespace_after_marker"),
    ]

    write(vault, "a.md", "- [x] one ✅ 2026-10-01\n")
    await indexer.index_vault(user_id=None)
    assert await task_rows(sessionmaker) == [("a.md", 1, "task", "- [x] one ✅ 2026-10-01", None)]

    (vault / "a.md").unlink()
    await indexer.index_vault(user_id=None)
    assert await task_rows(sessionmaker) == []


async def test_a_moved_note_keeps_its_rows_under_the_new_path(sessionmaker, vault):
    write(vault, "old.md", "- [ ] travel\n")
    await indexer.index_vault(user_id=None)
    (vault / "old.md").rename(vault / "new.md")
    await indexer.index_vault(user_id=None)
    assert await task_rows(sessionmaker) == [("new.md", 1, "task", "- [ ] travel", None)]


async def test_the_version_bump_backfills_an_unchanged_note_without_reembedding(sessionmaker, vault, monkeypatch):
    body = "# N\n- [ ] backfilled\n"
    write(vault, "n.md", body)
    h = hashlib.sha256(body.encode()).hexdigest()
    async with sessionmaker() as session:
        session.add(NoteMetadata(user_id=None, file_path="n.md", title="n", tags=[], frontmatter={},
                                 content_hash=h, embedded_content_hash=h, extraction_version=3))
        await session.commit()

    async def unexpected_provider_call(chunks):
        pytest.fail("the task backfill must not call the embedding provider")

    monkeypatch.setattr(embeddings_service, "get_embeddings_batch", unexpected_provider_call)
    await indexer.index_vault(user_id=None)
    assert await task_rows(sessionmaker) == [("n.md", 2, "task", "- [ ] backfilled", None)]
    async with sessionmaker() as session:
        row = (await session.execute(select(NoteMetadata).where(NoteMetadata.file_path == "n.md"))).scalar_one()
    assert row.extraction_version == indexer.CURRENT_EXTRACTION_VERSION == 6
    assert row.embedded_content_hash == row.content_hash == h


async def test_list_tasks_answers_from_the_index_and_writes_reindex_at_once(sessionmaker, vault):
    write(vault, "Tasks inbox.md", "- [ ] buy milk #next 📅 2026-11-02\n- [x] done thing ✅ 2026-10-01\n")
    write(vault, "projects/Area X/Area X.md", "---\narea_tag: area/area-x\n---\n- [ ] area task #area/area-x\n")
    await indexer.index_vault(user_id=None)

    listed = await tools.fork_list_tasks_impl()
    assert [t.ref for t in listed.tasks] == ["Tasks inbox.md:1", "projects/Area X/Area X.md:4"]
    assert (await tools.fork_list_tasks_impl(area="area-x")).tasks[0].description == "area task #area/area-x"
    assert [t.ref for t in (await tools.fork_list_tasks_impl(status="done")).tasks] == ["Tasks inbox.md:2"]

    # A write is visible to the very next list_tasks, with no pass in between.
    created = await tools.create_task_impl("call the bank", path="projects/Area X/Area X.md")
    assert created.indexed is True, created
    by_area = await tools.fork_list_tasks_impl(area="area-x")
    assert [t.description for t in by_area.tasks] == ["area task #area/area-x", "call the bank #area/area-x"]

    milk = listed.tasks[0]
    done = await tools.set_task_status_impl(milk.path, milk.line, milk.text, milk.content_hash, status="done")
    assert done.indexed is True and done.text == "- [x] buy milk #next 📅 2026-11-02 ✅ 2026-10-31"
    assert [t.ref for t in (await tools.fork_list_tasks_impl(tags=["next"])).tasks] == []

    # A stale write is refused: the hash from before the status change.
    again = await tools.edit_task_impl(milk.path, milk.line, milk.text, milk.content_hash, due="today")
    assert json.loads(again.error.rsplit("\n", 1)[-1].removeprefix("MCP-REFUSAL "))["code"] == "stale_precondition"


async def test_ticking_a_recurring_task_lists_its_next_occurrence_at_once(sessionmaker, vault):
    write(vault, "chores.md", "# Chores\n- [ ] water plants 🔁 every week 📅 2026-10-31\n- [ ] other\n")
    await indexer.index_vault(user_id=None)
    [plants] = (await tools.fork_list_tasks_impl(text="water")).tasks
    done = await tools.set_task_status_impl(plants.path, plants.line, plants.text, plants.content_hash, status="done")
    assert done.indexed is True and done.next_occurrence_line == 2, done
    listed = await tools.fork_list_tasks_impl(path="chores.md", status="any")
    assert [(t.line, t.status_type, t.due) for t in listed.tasks if "water" in t.text] == [
        (2, "TODO", "2026-11-07"), (3, "DONE", "2026-10-31")]
    assert await task_rows(sessionmaker) == [
        ("chores.md", 2, "task", "- [ ] water plants 🔁 every week 📅 2026-11-07", None),
        ("chores.md", 3, "task", "- [x] water plants 🔁 every week 📅 2026-10-31 ✅ 2026-10-31", None),
        ("chores.md", 4, "task", "- [ ] other", None),
    ]


async def test_ids_and_dependencies_are_checked_against_the_whole_vault(sessionmaker, vault):
    write(vault, "mum.md", "# Mum\n- [ ] back up the mailbox 📅 2026-11-05\n")
    write(vault, "other.md", "- [x] old 🆔 taken ✅ 2026-10-01\n")
    await indexer.index_vault(user_id=None)
    [backup] = (await tools.fork_list_tasks_impl(text="back up")).tasks
    named = await tools.edit_task_impl(backup.path, backup.line, backup.text, backup.content_hash, new_id="mum-backup")
    assert named.error is None and named.indexed is True, named

    # Another note's task names it at once, through the index the write refreshed.
    retry = await tools.create_task_impl("retry the cleanup", path="other.md", depends_on=["mum-backup"])
    assert retry.error is None, retry.error
    assert retry.text == "- [ ] retry the cleanup ⛔ mum-backup"

    # An id another note's task carries is refused, naming where it is.
    taken = await tools.create_task_impl("x", path="mum.md", id="taken")
    assert json.loads(taken.error.rsplit("\n", 1)[-1].removeprefix("MCP-REFUSAL "))["code"] == "invalid_argument"
    assert "other.md:1" in taken.error


async def test_a_task_is_found_by_its_id_wherever_it_moved(sessionmaker, vault, monkeypatch):
    """Task ids: the index says which note holds the id, the note on disk says
    which line; `TASKS_ALWAYS_ID` makes one up on create."""
    monkeypatch.setattr(tools.settings, "tasks_always_id", True)
    write(vault, "bank.md", "# Bank\n")
    await indexer.index_vault(user_id=None)
    created = await tools.create_task_impl("call the bank", path="bank.md")
    assert created.error is None and created.id and created.indexed is True, created
    # A line added above by hand, not indexed yet: the id still finds the task.
    (vault / "bank.md").write_text("# Bank\n- [ ] added by hand\n" + created.text + "\n", encoding="utf-8")
    done = await tools.set_task_status_impl(id=created.id, status="done")
    assert done.error is None, done.error
    assert done.line == 3 and done.id == created.id
    assert json.loads((await tools.set_task_status_impl(id="zzzzzz", status="done")).error
                      .rsplit("\n", 1)[-1].removeprefix("MCP-REFUSAL "))["code"] == "task_id_not_found"


async def test_task_writes_record_attributed_feed_events_and_refresh_upstreams_rows(sessionmaker, vault):
    """Like every other note writer (#351, #432): an event attributed to the
    tool, so the next pass records nothing of its own, and upstream's
    `note_tasks` rows refreshed at once."""
    write(vault, "Feed.md", "- [ ] first\n")
    await indexer.index_vault(user_id=None)
    created = await tools.create_task_impl("second", path="Feed.md")
    assert created.indexed is True, created
    first = (await tools.fork_list_tasks_impl(path="Feed.md")).tasks[0]
    done = await tools.set_task_status_impl(first.path, first.line, first.text, first.content_hash, status="done")
    assert done.indexed is True, done
    async with sessionmaker() as session:
        events = (await session.execute(text(
            "SELECT kind, tool, source FROM note_events WHERE path = 'Feed.md' AND tool IS NOT NULL ORDER BY seq"
        ))).all()
        upstream_rows = (await session.execute(text(
            "SELECT t.text, t.status_char FROM note_tasks t JOIN notes_metadata n ON n.id = t.note_id "
            "WHERE n.file_path = 'Feed.md' ORDER BY t.line"
        ))).all()
    assert [(e.kind, e.tool) for e in events] == [("modified", "create_task"), ("modified", "set_task_status")]
    assert [(r.text.split()[0], r.status_char) for r in upstream_rows] == [("first", "x"), ("second", " ")]


async def test_a_tag_filter_matching_other_tags_says_so_and_gives_the_exact_form(sessionmaker, vault):
    """F544: `exclude_tags=["agent"]` also drops #area/agent-personnel's tasks; the note says how many and gives
    the regex that drops #agent alone, which keeps them."""
    write(vault, "Areas/Agent personnel/Agent personnel.md", "---\narea_tag: area/agent-personnel\n---\n"
          "- [ ] owner's #area/agent-personnel\n- [ ] an agent's #agent #area/agent-personnel\n")
    write(vault, "Areas/Agent/Agent.md", "---\narea_tag: area/agent\n---\n- [ ] agent area #area/agent\n")
    await indexer.index_vault(user_id=None)

    dropped = await tools.fork_list_tasks_impl(exclude_tags=["agent"])
    assert dropped.tasks == []
    [note] = dropped.notes
    assert note.startswith("`tags do not include agent` is a substring match, as in Obsidian, so it also left out 2 "
                           "tasks that carry no #agent and match it only through #area/agent, #area/agent-personnel.")
    regex = "/^#agent(\\/|$)/i"
    assert f"give `{regex}` in exclude_tags instead" in note
    exact = await tools.fork_list_tasks_impl(exclude_tags=[regex])
    assert sorted(t.description for t in exact.tasks) == ["agent area #area/agent", "owner's #area/agent-personnel"]
    assert exact.notes is None and f"tags regex does not match {regex}" in exact.query

    by_area = await tools.fork_list_tasks_impl(area="area/agent")
    assert len(by_area.tasks) == 3
    assert ("so 2 tasks it matched carry no #area/agent and match it only through #area/agent-personnel. To match "
            "#area/agent alone "
            "(and its nested tags), give `/^#area\\/agent(\\/|$)/i` in tags instead of area.") in by_area.notes[0]


async def test_list_tasks_reports_a_line_changed_on_disk_as_stale(sessionmaker, vault):
    write(vault, "s.md", "- [ ] before\n")
    await indexer.index_vault(user_id=None)
    write(vault, "s.md", "- [ ] after\n")
    result = await tools.fork_list_tasks_impl()
    assert result.tasks == [] and [s.ref for s in result.stale] == ["s.md:1"]


async def test_list_tasks_only_reads_the_callers_rows(sessionmaker, vault, monkeypatch):
    write(vault, "mine.md", "- [ ] mine\n")
    await indexer.index_vault(user_id=None)
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO users (id, username, password_hash, is_admin, is_active, session_version) "
            "VALUES (77, 'other', 'x', false, true, 1)"
        ))
        note_id = (await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash) "
            "VALUES (77, 'mine.md', 't', '{}', '{}', 'h') RETURNING id"
        ))).scalar()
        await session.execute(text(
            "INSERT INTO fork_note_tasks (note_id, line_number, kind, line) VALUES (:id, 1, 'task', '- [ ] theirs')"
        ), {"id": note_id})
        await session.commit()
    result = await tools.fork_list_tasks_impl()
    assert [t.text for t in result.tasks] == ["- [ ] mine"]
    assert result.stale is None


async def test_with_the_agent_edit_stamp_the_reported_line_is_where_the_task_now_is(sessionmaker, vault, monkeypatch):
    """The stamp adds a three-line block above a note without properties; the
    written task's `ref` and `line` follow it, and the very next status change
    through that line succeeds (fork, 2026-11-10)."""
    monkeypatch.setattr(tools.settings, "last_ai_edit_field", "last_ai_edit")
    write(vault, "plain.md", "- [ ] first\n")
    await indexer.index_vault(user_id=None)
    listed = (await tools.fork_list_tasks_impl(path="plain.md")).tasks[0]
    done = await tools.set_task_status_impl(listed.path, listed.line, listed.text, listed.content_hash, status="done")
    assert done.ref == "plain.md:4" and done.line == 4, done
    on_disk = (vault / "plain.md").read_text(encoding="utf-8").splitlines()
    assert on_disk[0] == "---" and on_disk[1].startswith("last_ai_edit: ") and on_disk[3] == done.text
    again = await tools.set_task_status_impl(done.path, done.line, done.text, done.content_hash, status="todo")
    assert again.line == 4 and again.error is None, again


async def test_the_id_lookups_by_the_ids_a_write_touches(sessionmaker, vault, monkeypatch):
    """The speed work's queries (tasks.md, "Speed"): a made-up id is looked up
    by itself, and the id checks by the ids they touch, against the real index."""
    write(vault, "other.md", "- [ ] old one 🆔 aaaaaa\n- [ ] waits ⛔ x_1\n- [x] done waiter ⛔ y_1 ✅ 2026-10-01\n")
    write(vault, "n.md", "# N\n- [ ] renamed 🆔 x_1\n- [ ] free 🆔 y_1\n- [ ] like 🆔 xx1\n")
    await indexer.index_vault(user_id=None)
    monkeypatch.setattr(tools.settings, "tasks_always_id", True)
    chars = iter("aaaaaa" "bbbbbb")
    monkeypatch.setattr(task_ids.secrets, "choice", lambda alphabet: next(chars))
    created = await tools.create_task_impl("new", path="n.md")
    assert created.error is None and created.id == "bbbbbb", created
    # An open task in another note waits for x_1: renaming it is refused.
    refused = await tools.edit_task_impl(id="x_1", new_id="x2")
    assert json.loads(refused.error.rsplit("\n", 1)[-1].removeprefix("MCP-REFUSAL "))["code"] == "invalid_argument"
    assert "other.md:2" in refused.error
    # Only a done task waits for y_1: the rename goes ahead.
    renamed = await tools.edit_task_impl(id="y_1", new_id="y2")
    assert renamed.error is None and renamed.id == "y2", renamed


async def test_move_task_finds_the_task_by_the_index_and_names_the_notes_linking_to_its_block(sessionmaker, vault):
    """move_task's own lookups against the index (F383): the note holding the id, then the notes whose links
    reach the moved block, and none for a block nothing links to."""
    write(vault, "Old.md", "# Old\n- [ ] linked 🆔 abc123 ^abc123\n- [ ] alone 🆔 def456 ^def456\n")
    write(vault, "New.md", "# New\n")
    write(vault, "linker.md", "See [[Old#^abc123]] and [[Old#^abc1234|a longer id]].\n")
    write(vault, "other.md", "See [[Old]] and [[Old#^abc1234]].\n")
    await indexer.index_vault(user_id=None)
    moved = await tools.fork_move_task_impl("abc123", "New.md")
    assert moved.error is None, moved.error
    assert moved.moved_from == "Old.md:2"
    assert tools._MOVE_BLOCK_LINKED.format(block="abc123", notes="linker.md", link="Old", src="Old.md",
                                           dest="New.md") in moved.notes
    assert (vault / "New.md").read_text(encoding="utf-8") == "# New\n- [ ] linked 🆔 abc123 ^abc123\n"
    alone = await tools.fork_move_task_impl("def456", "New.md")
    assert alone.error is None, alone.error
    assert not any("block id" in n for n in alone.notes or [])
    assert await tools._block_link_holders(None, "Old.md", "abc123") == ["linker.md"]


async def test_the_task_push_reads_open_dated_tasks_less_excluded_tags(sessionmaker, vault, monkeypatch):
    """The `caldav` task push's vault side: the index's open tasks with a date, through the
    Tasks query lines (global query included), less `CALDAV_TASKS_EXCLUDE_TAGS`; private folders
    included; nothing read while the index itself is in trouble."""
    from src.plugins.caldav import config as caldav_config
    from src.plugins.caldav import task_push
    from src.services import indexer_health

    write(vault, "Areas/Home.md", "\n".join([
        "- [ ] sheets 🆔 sheets 🔁 every 2 weeks ⏳ 2026-11-02",
        "- [ ] undated",
        "- [x] done one 📅 2026-11-01 ✅ 2026-10-30",
        "- [ ] for an agent #agent 📅 2026-11-03",
        "- [ ] started 🛫 2026-10-01",
    ]) + "\n")
    write(vault, "People (private)/P.md", "- [ ] call back 📅 2026-11-05\n")
    await indexer.index_vault(user_id=None)
    cfg = caldav_config.CalDavSettings(url="https://x.test/dav", username="u", password="p",
                                       tasks_calendar="T", tasks_exclude_tags=["#agent"])

    monkeypatch.setattr(indexer_health, "index_trouble", lambda: "the index has stalled")
    with pytest.raises(task_push.PushSkipped):
        await task_push.vault_tasks(cfg)

    monkeypatch.setattr(indexer_health, "index_trouble", lambda: None)
    items, today, _gf = await task_push.vault_tasks(cfg)
    assert today == TODAY
    assert sorted((i.path, i.line_number) for i in items) == [
        ("Areas/Home.md", 1), ("Areas/Home.md", 5), ("People (private)/P.md", 1)]
