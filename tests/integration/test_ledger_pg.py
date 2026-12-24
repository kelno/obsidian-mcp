"""The agent ledger against a real PostgreSQL.

What needs a database, and is checked here:

* the schema: the model's CHECKs, keys and foreign keys equal the migration's
  (a `create_all` database compared with the migrated one, since `alembic
  check` does not compare predicates), and the triggers exist;
* what the database itself refuses: deleting an entry, topic, view or line,
  rewriting the history, TRUNCATE, a link between two owners' rows (also in
  single-user mode), a field of the wrong kind, deleting a user who has a
  ledger — and the owner's per-session switch that allows a removal, which
  cascades to the entry's history;
* the eight tools end to end, in single-user mode: refs, refusals with the
  valid values, the expected revision, history, closing statuses, bulk seen,
  search by words and by meaning, summary views and their review flags,
  topics and merges;
* the vectors: written after the entry, never used once outdated, swept by
  the indexer's embed stage within its budget, reset with the notes'.

Skipped unless `PGVECTOR_TEST_ADMIN_URL` is set — see `_harness.py`.
"""
import asyncio
import json
import re
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import src.database
from src.auth.session import current_user_id
from src.config import settings
from src.control_panel import users as panel_users
from src import plugins
from src.plugins.kelno_vault import open_area as kelno_open_area
from src.mcp_server import tools
from src.mcp_server.auth import current_permission
from src.models.db import Base, LedgerEmbedding, LedgerEntry
from src.services import indexer, ledger, ledger_embed
from src.services.fork_tasks import ops as task_ops
from src.services import vault as vault_service
import _harness
from fakes import FakeProvider

pytestmark = [
    _harness.requires_pgvector,
    pytest.mark.asyncio(loop_scope="module"),
]

DIM = int(settings.embedding_dimensions)
TODAY = date(2026, 11, 5)
LEDGER_TABLES = (
    "ledger_case_rules", "ledger_revisions", "ledger_digest_sources", "ledger_digest_lines", "ledger_digest_columns",
    "ledger_digests", "ledger_entry_topics", "ledger_entry_links", "ledger_embeddings", "ledger_entry_words",
    "ledger_entries",
    "ledger_topics", "ledger_ref_counters",
)


@pytest.fixture(scope="module")
def migrated_url():
    yield from _harness.throwaway_database("ledger", DIM)


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def sessionmaker(migrated_url):
    engine = create_async_engine(migrated_url, poolclass=None)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def wipe(sessionmaker):
    async with sessionmaker() as session:
        await session.execute(text("SET LOCAL ledger.allow_delete = 'on'"))
        for table in (*LEDGER_TABLES, "notes_metadata", "users"):
            await session.execute(text(f"DELETE FROM {table}"))
        await session.commit()


@pytest_asyncio.fixture(loop_scope="module")
async def ctx(sessionmaker, monkeypatch, tmp_path):
    root = tmp_path / "vault"
    root.mkdir(parents=True)
    for target in (settings, indexer.settings, tools.settings):
        monkeypatch.setattr(target, "vault_path", str(root), raising=False)
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    for module in (indexer, src.database, tools, ledger_embed):
        monkeypatch.setattr(module, "async_session", sessionmaker)
    monkeypatch.setattr(indexer, "_is_paused", lambda: False)
    monkeypatch.setattr(task_ops, "owner_today", lambda tz, now=None: TODAY)
    provider = FakeProvider()
    monkeypatch.setattr(ledger_embed, "get_embeddings_batch", provider.embed_batch)
    monkeypatch.setattr(ledger_embed, "get_embedding", provider.embed_one)
    monkeypatch.setattr(ledger_embed, "enqueue", lambda entry_id: True)  # embedded explicitly below
    vault_service.clear_user_vault_cache()

    async def no_log(*args, **kwargs):
        pass

    monkeypatch.setattr(tools, "_log_usage", no_log)
    await wipe(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash) VALUES "
            "(NULL, 'projects/Agent personnel/Agent personnel.md', 'Agent personnel', '{}', "
            "'{\"area_tag\": \"area/agent-personnel\", \"description\": \"How agents are set up.\"}', 'h1'), "
            "(NULL, 'projects/Home/Home.md', 'Home', '{}', '{\"area_tag\": \"area/home\"}', 'h2')"))
        await session.commit()
    permission = current_permission.set("readwrite")
    user = current_user_id.set(None)
    yield root
    current_user_id.reset(user)
    current_permission.reset(permission)


def code(result) -> str:
    assert result.error, result
    return json.loads(result.error.rsplit("\n", 1)[-1].removeprefix("MCP-REFUSAL "))["code"]


async def embed_all(sessionmaker):
    async with sessionmaker() as session:
        ids = (await session.execute(select(LedgerEntry.id).where(
            LedgerEntry.embedded_hash.is_distinct_from(LedgerEntry.content_hash)))).scalars().all()
    for entry_id in ids:
        await ledger_embed.embed_entry(entry_id)


async def add_quirk(title, **kw):
    kw.setdefault("details", {"certainty": "tested"})
    result = await tools.ledger_add_impl("quirk", title, **kw)
    assert result.error is None, result.error
    return result


# ── The schema ──────────────────────────────────────────────────────────────

async def _fetch(url, sql):
    import asyncpg

    conn = await asyncpg.connect(_harness.asyncpg_dsn(url))
    try:
        return await conn.fetch(sql)
    finally:
        await conn.close()


async def _constraints(url):
    rows = await _fetch(url, """
        SELECT c.conrelid::regclass::text AS tbl, c.conname, pg_get_constraintdef(c.oid) AS def
        FROM pg_constraint c WHERE c.conrelid::regclass::text LIKE 'ledger%' AND c.contype <> 't'""")
    return {(r["tbl"], r["conname"]): r["def"] for r in rows}


async def test_the_model_declares_exactly_the_migrations_constraints(migrated_url):
    import uuid

    migrated = await _constraints(migrated_url)
    name = f"test_ledger_model_{uuid.uuid4().hex}"
    admin = _harness.PGVECTOR_TEST_ADMIN_URL
    await _harness._run_maintenance(admin, f'CREATE DATABASE "{name}"')
    try:
        url = _harness._with_database(admin, name)
        engine = create_async_engine(url, poolclass=None)
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()
        modelled = await _constraints(url)
    finally:
        await _harness._run_maintenance(admin, f'DROP DATABASE IF EXISTS "{name}" (FORCE)')
    assert len(migrated) > 60
    # Primary keys are unnamed in both and render the same; every CHECK,
    # unique and foreign key must agree by name and definition.
    assert modelled == migrated


async def test_the_triggers_exist(migrated_url):
    rows = await _fetch(migrated_url, """
        SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'trg_ledger%'""")
    names = {r["tgname"] for r in rows}
    for table in ("ledger_entries", "ledger_topics", "ledger_digests", "ledger_digest_lines",
                  "ledger_digest_columns", "ledger_revisions", "ledger_ref_counters"):
        assert f"trg_{table}_no_delete" in names
        assert f"trg_{table}_no_truncate" in names
    assert "trg_ledger_revisions_no_update" in names
    for table in ("ledger_entries", "ledger_topics", "ledger_digest_lines"):
        assert f"trg_{table}_keeps_history" in names
    for table in ("ledger_entry_links", "ledger_entry_topics", "ledger_digest_sources", "ledger_case_rules"):
        assert f"trg_{table}_no_truncate" in names


# ── What the database refuses on its own ─────────────────────────────────────

ENTRY_SQL = (
    "INSERT INTO ledger_entries (user_id, kind, number, ref, status, title, observed_on, created_by, "
    "content_hash, certainty) VALUES ({uid}, 'quirk', {n}, 'Q{n}', 'current', 't', '2026-11-05', 's', 'h', "
    "'tested') RETURNING id"
)


async def test_no_delete_no_rewrite_and_the_owners_switch(sessionmaker, ctx):
    q = await add_quirk("a quirk")
    await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="fix", title="a better quirk")
    async with sessionmaker() as session:
        with pytest.raises(DBAPIError, match="agent ledger: DELETE on ledger_entries is refused"):
            await session.execute(text("DELETE FROM ledger_entries"))
    for statement in ("UPDATE ledger_revisions SET reason = 'x'", "DELETE FROM ledger_revisions",
                      "TRUNCATE ledger_entries CASCADE", "TRUNCATE ledger_entry_topics"):
        async with sessionmaker() as session:
            with pytest.raises(DBAPIError, match="agent ledger"):
                await session.execute(text(statement))
    async with sessionmaker() as session:
        await session.execute(text("SET LOCAL ledger.allow_delete = 'on'"))
        await session.execute(text("DELETE FROM ledger_entries WHERE ref = :r"), {"r": q.ref})
        await session.commit()
    async with sessionmaker() as session:
        assert (await session.execute(text("SELECT count(*) FROM ledger_revisions"))).scalar() == 0
        # The switch was transaction-local: the next transaction is protected again.
        await session.execute(text(ENTRY_SQL.format(uid="NULL", n=900)))
        await session.commit()
        with pytest.raises(DBAPIError, match="refused"):
            await session.execute(text("DELETE FROM ledger_entries"))


async def test_links_between_two_owners_are_refused_also_in_single_user_mode(sessionmaker, ctx):
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO users (id, username, password_hash, is_admin, is_active, session_version) "
            "VALUES (5, 'u5', 'x', false, true, 1)"))
        mine = (await session.execute(text(ENTRY_SQL.format(uid="NULL", n=1)))).scalar()
        theirs = (await session.execute(text(ENTRY_SQL.format(uid=5, n=1)))).scalar()
        await session.commit()
    for statement in (
        f"INSERT INTO ledger_entry_links (user_id, entry_id, related_id) VALUES (NULL, {min(mine, theirs)}, "
        f"{max(mine, theirs)})",
        f"UPDATE ledger_entries SET status = 'superseded', superseded_by = {theirs} WHERE id = {mine}",
        f"UPDATE ledger_entries SET status = 'superseded', superseded_by = {mine} WHERE id = {theirs}",
    ):
        async with sessionmaker() as session:
            with pytest.raises(IntegrityError, match="foreign key"):
                await session.execute(text(statement))
    async with sessionmaker() as session:
        with pytest.raises(IntegrityError, match="foreign key"):
            await session.execute(text("DELETE FROM users WHERE id = 5"))
        await session.rollback()
        assert await panel_users._has_ledger(session, 5)


@pytest.mark.parametrize("statement, constraint", [
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "certainty, subtype) VALUES ('quirk', 7, 'Q7', 'current', 't', now(), 's', 'h', 'tested', 'friction')",
     "ck_ledger_entries_feedback_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "subtype, seen, origin) VALUES ('feedback', 7, 'F7', 'to_triage', 't', now(), 's', 'h', 'friction', false, "
     "'owner')", "ck_ledger_entries_seen"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "certainty) VALUES ('quirk', 7, 'Q8', 'current', 't', now(), 's', 'h', 'tested')", "ck_ledger_entries_ref"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "certainty) VALUES ('quirk', 7, 'Q7', 'open', 't', now(), 's', 'h', 'tested')", "ck_ledger_entries_status"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "target, proposed_text) VALUES ('proposal', 7, 'P7', 'accepted', 't', now(), 's', 'h', 'x', 'y')",
     "ck_ledger_entries_proposal_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "outcome, expected_by) VALUES ('case', 7, 'C7', 'current', 't', now(), 's', 'h', 'slip', 'owner')",
     "ck_ledger_entries_case_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "certainty, outcome) VALUES ('quirk', 7, 'Q7', 'current', 't', now(), 's', 'h', 'tested', 'slip')",
     "ck_ledger_entries_case_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "outcome, expected, expected_by) VALUES ('case', 7, 'C7', 'current', 't', now(), 's', 'h', 'missed', 'e', "
     "'owner')", "ck_ledger_entries_case_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "outcome, expected, expected_by, certainty_note) VALUES ('case', 7, 'C7', 'current', 't', now(), 's', 'h', "
     "'slip', 'e', 'owner', 'n')", "ck_ledger_entries_quirk_fields"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "outcome, expected, expected_by) VALUES ('case', 7, 'C7', 'stale', 't', now(), 's', 'h', 'slip', 'e', "
     "'owner')", "ck_ledger_entries_status"),
    ("INSERT INTO ledger_entries (kind, number, ref, status, title, observed_on, created_by, content_hash, "
     "outcome, expected, expected_by) VALUES ('case', 7, 'P7', 'current', 't', now(), 's', 'h', 'slip', 'e', "
     "'owner')", "ck_ledger_entries_ref"),
    ("INSERT INTO ledger_revisions (entry_id, topic_id, action, reason, before, created_by) VALUES (NULL, NULL, "
     "'update', 'r', '{}', 's')", "ck_ledger_revisions_one_subject"),
])
async def test_the_checks_refuse_fields_of_the_wrong_kind(sessionmaker, ctx, statement, constraint):
    async with sessionmaker() as session:
        with pytest.raises(IntegrityError, match=constraint):
            await session.execute(text(statement))


# ── The tools ───────────────────────────────────────────────────────────────

async def test_add_numbers_refs_refuses_unknowns_and_returns_similar(ctx):
    q1 = await add_quirk("Voice relay cannot read images")
    q2 = await add_quirk("Voice relay cannot read PDF files", area="agent-personnel")
    assert (q1.ref, q2.ref) == ("Q1", "Q2") and q2.revision == 1
    assert [s["ref"] for s in q2.similar] == ["Q1"]

    unknown = await tools.ledger_add_impl("quirk", "x", area="nowhere", details={"certainty": "tested"})
    assert code(unknown) == "invalid_argument"
    assert {a["name"] for a in unknown.allowed} == {"area/agent-personnel", "area/home"}
    assert next(a for a in unknown.allowed if a["name"] == "area/agent-personnel")["description"] == \
        "How agents are set up."
    assert "were read from disk too" in str(unknown.error) and "ledger_update once it is indexed" in str(unknown.error)
    wrong_field = await tools.ledger_add_impl("quirk", "x", details={"certainty": "tested", "subtype": "friction"})
    assert code(wrong_field) == "invalid_argument" and "certainty_note" in str(wrong_field.allowed)
    no_topic = await tools.ledger_add_impl("quirk", "x", topics=["voice"], details={"certainty": "tested"})
    assert code(no_topic) == "invalid_argument"

    f1 = await tools.ledger_add_impl("feedback", "Unclear rule", details={"subtype": "unclear_instruction"})
    assert (f1.ref, f1.status) == ("F1", "to_triage")
    f2 = await tools.ledger_add_impl("feedback", "Owner wish", area="home", origin="owner",
                                     details={"subtype": "suggestion"})
    assert f2.status == "open"
    p = await tools.ledger_add_impl("proposal", "New line", status="rejected",
                                    details={"target": "Common-rules", "proposed_text": "Do X."})
    assert p.ref == "P1"
    missing_final = await tools.ledger_add_impl("proposal", "New", status="accepted",
                                                details={"target": "t", "proposed_text": "x"})
    assert code(missing_final) == "invalid_argument"


async def test_update_needs_the_revision_keeps_history_and_closes(ctx):
    q = await add_quirk("Something about voice")
    stale = await tools.ledger_update_impl(ref=q.ref, expected_revision=7, reason="r", title="t")
    assert code(stale) == "stale_revision" and stale.current_revision == 1
    no_reason = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, title="t")
    assert code(no_reason) == "invalid_argument"

    up = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="seen again", append="Still true.")
    assert up.revision == 2 and up.changed == ["body (appended)"]
    got = (await tools.ledger_get_impl([q.ref], history=True)).entries[0]
    assert got.body.endswith("2026-11-05: Still true.")
    assert [(h["revision"], h["reason"]) for h in got.history] == [(1, "seen again")]
    assert got.history[0]["before"]["body"] == ""

    dup = await add_quirk("Something about voice again")
    sup = await tools.ledger_update_impl(ref=dup.ref, expected_revision=1, reason="duplicate", status="superseded",
                                         superseded_by=q.ref)
    assert sup.status == "superseded"
    assert (await tools.ledger_get_impl([dup.ref])).entries[0].superseded_by == q.ref
    self_sup = await tools.ledger_update_impl(ref=q.ref, expected_revision=2, reason="r", status="superseded",
                                              superseded_by=q.ref)
    assert code(self_sup) == "invalid_argument"

    f = await tools.ledger_add_impl("feedback", "Friction", area="home", details={"subtype": "friction"})
    no_account = await tools.ledger_update_impl(ref=f.ref, expected_revision=1, reason="done", status="handled")
    assert code(no_account) == "invalid_argument"
    done = await tools.ledger_update_impl(ref=f.ref, expected_revision=1, reason="done", status="handled",
                                          handled_account="Fixed the note.")
    assert done.status == "handled"
    reopened = await tools.ledger_update_impl(ref=f.ref, expected_revision=2, reason="came back", status="open")
    assert reopened.status == "open"
    assert (await tools.ledger_get_impl([f.ref])).entries[0].handled_account is None


async def test_seen_is_bulk_without_reason_and_feedback_only(ctx):
    f1 = await tools.ledger_add_impl("feedback", "One", details={"subtype": "friction"})
    f2 = await tools.ledger_add_impl("feedback", "Two", details={"subtype": "friction"})
    q = await add_quirk("A quirk")
    marked = await tools.ledger_update_impl(refs=[f1.ref, f2.ref, q.ref, "F99"], seen=True)
    assert marked.seen == {"marked": ["F1", "F2"], "already_seen": [], "not_feedback": ["Q1"], "not_found": ["F99"]}
    unseen = await tools.ledger_search_impl(unseen=True)
    assert unseen.entries == []
    got = (await tools.ledger_get_impl([f1.ref])).entries[0]
    assert got.seen is True and got.revision == 1


async def test_search_words_and_meaning_are_two_lists(sessionmaker, ctx):
    a = await add_quirk("Claude Code cannot open a browser", body="It needs an extension.")
    b = await add_quirk("Voice cannot show images")
    await tools.ledger_add_impl("feedback", "Browser friction", area="home", details={"subtype": "friction"})
    listed = await tools.ledger_search_impl(kinds=["quirk"])
    assert [e.ref for e in listed.entries] == [b.ref, a.ref]

    before = await tools.ledger_search_impl(query="browser", kinds=["quirk"])
    assert [e.ref for e in before.by_words] == [a.ref]
    assert before.by_meaning == [] and before.not_embedded == 2
    await embed_all(sessionmaker)
    after = await tools.ledger_search_impl(query=ledger.embed_text(
        (await _entry(sessionmaker, a.ref))), kinds=["quirk"])
    assert after.by_meaning[0].ref == a.ref and after.by_meaning[0].similarity == pytest.approx(1.0, abs=1e-4)
    assert after.not_embedded == 0
    by_ref = await tools.ledger_search_impl(query=a.ref, mode="words")
    assert by_ref.by_words[0].ref == a.ref and by_ref.by_meaning is None

    # An outdated vector is never used: changed text, no meaning hit until re-embedded.
    await tools.ledger_update_impl(ref=a.ref, expected_revision=1, reason="r", body="Different now.")
    stale = await tools.ledger_search_impl(query="anything", mode="meaning", kinds=["quirk"])
    assert a.ref not in [e.ref for e in stale.by_meaning] and stale.not_embedded == 1


async def test_an_entry_embedded_during_the_query_call_is_not_also_called_unembedded(sessionmaker, ctx, monkeypatch):
    # Found live: the background queue committed the new entry's vector while
    # the search waited on the provider for the query's, so the entry was in
    # by_meaning and counted in not_embedded at once.
    added = await add_quirk("Smoke test of the ledger tools")
    real = ledger_embed.get_embedding

    async def slow_query_embedding(text_, **kw):
        await embed_all(sessionmaker)  # the queue's worker, finishing meanwhile
        return await real(text_, **kw)

    monkeypatch.setattr(ledger_embed, "get_embedding", slow_query_embedding)
    result = await tools.ledger_search_impl(query="Smoke test of the ledger tools", mode="meaning")
    assert [e.ref for e in result.by_meaning] == [added.ref]
    assert not result.not_embedded and not result.notes


async def test_meaning_list_says_when_the_provider_is_down(ctx, monkeypatch):
    await add_quirk("Something")

    async def down(text_, **_kw):
        raise ConnectionError("refused")

    monkeypatch.setattr(ledger_embed, "get_embedding", down)
    result = await tools.ledger_search_impl(query="something")
    assert [e.ref for e in result.by_words] == ["Q1"]
    assert result.by_meaning == [] and "unavailable" in result.meaning_unavailable


async def _entry(sessionmaker, ref):
    async with sessionmaker() as session:
        kind, number = ledger.parse_ref(ref)
        return (await session.execute(select(LedgerEntry).where(
            LedgerEntry.kind == kind, LedgerEntry.number == number))).scalar_one()


async def test_views_cite_entries_and_are_flagged_when_one_changes(ctx):
    q1 = await add_quirk("Voice: no images")
    q2 = await add_quirk("Code: has a browser")
    created = await tools.ledger_digest_edit_impl("claude-surfaces", "start the matrix", [
        {"op": "create", "layout": "matrix", "title": "What Claude can do", "description": "Read before saying "
         "something must be done by hand.", "columns": ["voice", "claude-code"]},
        {"op": "add", "row": "Images", "column": "voice", "text": "no", "sources": [q1.ref]},
        {"op": "add", "row": "Browser", "column": "claude-code", "text": "yes", "sources": [q2.ref]},
    ])
    assert created.error is None and created.created is True and len(created.applied) == 3
    bad_column = await tools.ledger_digest_edit_impl("claude-surfaces", "r", [
        {"op": "add", "row": "X", "column": "nope", "text": "y"}])
    assert code(bad_column) == "invalid_argument"

    # A source's date is the later of its observed_on (TODAY, frozen above) and the day the database last changed it, which is the day of the run.
    newest = max(TODAY, datetime.now(timezone.utc).date()).isoformat()
    plain = await tools.ledger_digest_impl("claude-surfaces")
    assert f"| Images | no (Q1; newest {newest}) |  |" in plain.markdown and plain.lines is None
    view = await tools.ledger_digest_impl("claude-surfaces", with_ids=True)
    assert f"no (Q1; newest {newest}) [line" in view.markdown
    line = next(l for l in view.lines if l["row"] == "Images")

    # F17: filing or linking the entry (a topic, its area, a related entry) changes nothing a line says: no flag.
    await tools.ledger_topic_edit_impl("create", "voice", "needed", kind="surface", description="Voice")
    filed = await tools.ledger_update_impl(ref=q1.ref, expected_revision=1, reason="file it", topics_add=["voice"],
                                           area="agent-personnel", related=[q2.ref])
    assert filed.error is None and set(filed.changed) == {"topic +voice", "area", f"related +{q2.ref}"}
    assert not filed.flagged_lines
    assert (await tools.ledger_digest_impl("claude-surfaces")).lines_under_review == 0

    # A change to what it says still flags every line citing it.
    up = await tools.ledger_update_impl(ref=q1.ref, expected_revision=2, reason="images work now", status="stale")
    assert [f.line for f in up.flagged_lines] == [line["line"]]
    flagged = await tools.ledger_digest_impl("claude-surfaces", with_ids=True)
    assert flagged.lines_under_review == 1 and "under review: Q1 changed: images work now" in flagged.markdown
    old = await tools.ledger_digest_edit_impl("claude-surfaces", "r", [
        {"op": "resolve", "line": line["line"], "expected_revision": line["revision"]}])
    assert code(old) == "stale_revision"
    fixed = await tools.ledger_digest_edit_impl("claude-surfaces", "images work now", [
        {"op": "replace", "line": line["line"], "expected_revision": line["revision"] + 1, "text": "yes"}])
    assert fixed.error is None
    view = await tools.ledger_digest_impl("claude-surfaces")
    assert f"| Images | yes (Q1 stale; newest {newest}) |" in view.markdown and view.lines_under_review == 0

    listed = await tools.ledger_digest_impl()
    assert [v["slug"] for v in listed.views] == ["claude-surfaces"]


async def test_topics_create_merge_and_count(ctx):
    for slug, kind in (("voice", "surface"), ("voice-bridge", "system"), ("relay", "system")):
        made = await tools.ledger_topic_edit_impl("create", slug, "needed", kind=kind, description=f"{slug} things")
        assert made.error is None and "Tell the owner" in made.notes[0]
    q = await add_quirk("Relay drops", topics=["voice", "relay"])
    merged = await tools.ledger_topic_edit_impl("merge", "relay", "same thing", into="voice-bridge")
    assert merged.moved == [q.ref] and merged.topic["status"] == "merged"
    got = (await tools.ledger_get_impl([q.ref])).entries[0]
    assert got.topics == ["voice", "voice-bridge"]
    use_merged = await tools.ledger_add_impl("quirk", "x", topics=["relay"], details={"certainty": "tested"})
    assert code(use_merged) == "invalid_argument" and "voice-bridge" in use_merged.error
    by_old_name = await tools.ledger_search_impl(topics=["relay"])
    assert [e.ref for e in by_old_name.entries] == [q.ref]
    listed = await tools.ledger_topics_impl()
    counts = {t["name"]: t["entries_active"] for t in listed.topics}
    assert counts == {"voice": 1, "voice-bridge": 1, "relay": 0}
    assert {a["name"] for a in listed.areas} == {"area/agent-personnel", "area/home"}


async def test_the_view_hint_appears_past_the_threshold(ctx, monkeypatch):
    monkeypatch.setattr(settings, "ledger_view_hint_min_quirks", 3)
    await tools.ledger_topic_edit_impl("create", "voice", "needed", kind="surface", description="Voice")
    results = [await add_quirk(f"Voice quirk {i}", topics=["voice"]) for i in range(3)]
    assert results[1].view_hints is None
    assert results[2].view_hints[0]["topic"] == "voice"


async def test_writes_need_write_permission(ctx):
    token = current_permission.set("read")
    try:
        assert code(await tools.ledger_add_impl("quirk", "x", details={"certainty": "tested"})) == "permission_denied"
        assert code(await tools.ledger_update_impl(refs=["F1"], seen=True)) == "permission_denied"
    finally:
        current_permission.reset(token)


# ── Vectors: the sweep, the reset ───────────────────────────────────────────

async def test_the_embed_stage_sweeps_ledger_entries_within_its_budget(sessionmaker, ctx, monkeypatch):
    for i in range(3):
        await add_quirk(f"Entry {i}")
    budget = indexer.EmbedBudget(chunk_budget=1, enforced=True)
    outcome = indexer.EmbedPassResult()
    budget.notes_completed = 1  # a note of the stage already ran
    done = await ledger_embed.sweep(None, budget, outcome, "", lambda: False)
    assert done == 1 and budget.stopped is indexer.EmbedStop.BUDGET
    unlimited = indexer.EmbedBudget()
    assert await ledger_embed.sweep(None, unlimited, indexer.EmbedPassResult(), "", lambda: False) == 2
    async with sessionmaker() as session:
        assert (await session.execute(select(LedgerEmbedding.entry_id))).scalars().all()

    async with sessionmaker() as session:
        await ledger_embed.reset_vectors(session, DIM)
        await session.commit()
        assert (await session.execute(text("SELECT count(*) FROM ledger_embeddings"))).scalar() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM ledger_entries WHERE embedded_hash IS NULL"))).scalar() == 3


async def test_a_vector_for_text_that_changed_meanwhile_is_discarded(sessionmaker, ctx, monkeypatch):
    q = await add_quirk("Before")
    entry_id = (await _entry(sessionmaker, q.ref)).id
    real = ledger_embed.get_embeddings_batch

    async def edit_during_the_call(chunks, **kw):
        await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="r", title="After")
        return await real(chunks, **kw)

    monkeypatch.setattr(ledger_embed, "get_embeddings_batch", edit_during_the_call)
    result = await ledger_embed.embed_entry(entry_id)
    assert result.embedded is False and result.skipped == "changed meanwhile"
    async with sessionmaker() as session:
        assert (await session.execute(text("SELECT count(*) FROM ledger_embeddings"))).scalar() == 0


async def test_get_gives_each_related_entry_with_its_title_both_ways(ctx):
    # F152: a reader tells which related entries matter without opening each one.
    a = await add_quirk("The quirk both point to")
    b = await add_quirk("A second quirk", related=[a.ref])
    c = await tools.ledger_add_impl("feedback", "A suggestion about it", details={"subtype": "suggestion"},
                                    related=[a.ref])
    assert c.error is None, c.error
    renamed = await tools.ledger_update_impl(ref=b.ref, expected_revision=b.revision, reason="clearer",
                                             title="A second quirk, renamed")
    assert renamed.error is None, renamed.error

    got = {e.ref: e for e in (await tools.ledger_get_impl([a.ref, b.ref, c.ref])).entries}
    assert got[a.ref].related == [
        {"ref": b.ref, "kind": "quirk", "title": "A second quirk, renamed", "status": got[b.ref].status},
        {"ref": c.ref, "kind": "feedback", "title": "A suggestion about it", "status": got[c.ref].status},
    ]
    assert got[b.ref].related == [{"ref": a.ref, "kind": "quirk", "title": "The quirk both point to",
                                   "status": got[a.ref].status}]


# ── Import and export ───────────────────────────────────────────────────────

IMPORT_FILE = {
    "topics": [{"slug": "voice", "kind": "surface", "description": "The voice app"}],
    "entries": [
        {"ref": "Q01", "status": "current", "title": "Voice cannot read images", "body": "Seen twice.",
         "area": "area/agent-personnel", "topics": ["voice"], "details": {"certainty": "tested"},
         "observed_on": "2026-10-02", "created_at": "2026-10-02T09:00:00+00:00", "related": ["Q03"]},
        {"ref": "Q02", "status": "superseded", "superseded_by": "Q03", "title": "Old wording",
         "details": {"certainty": "inferred"}, "observed_on": "2026-10-03"},
        {"ref": "Q03", "status": "current", "title": "Newer wording", "details": {"certainty": "docs"},
         "observed_on": "2026-10-04"},
        {"ref": "F1", "status": "handled", "handled_account": "Done by hand.", "title": "Owner asked",
         "origin": "owner", "area": "area/home", "details": {"subtype": "suggestion"},
         "observed_on": "2026-10-05"},
    ],
    "digests": [{"slug": "claude-surfaces", "title": "Surfaces", "description": "Read first.", "layout": "matrix",
                 "columns": ["voice"], "lines": [{"row": "Images", "column": "voice", "text": "no",
                                                  "sources": ["Q01"]}]}],
}


class _NoEngine:
    async def dispose(self):
        pass


async def test_import_keeps_refs_and_dates_and_exports_back(sessionmaker, ctx, monkeypatch, tmp_path):
    import argparse

    from scripts import ledger_export, ledger_import

    for module in (ledger_import, ledger_export):
        monkeypatch.setattr(module, "async_session", sessionmaker)
        monkeypatch.setattr(module, "engine", _NoEngine())
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(IMPORT_FILE), encoding="utf-8")
    args = argparse.Namespace(file=str(path), user=None, single_user=True, dry_run=True, skip_area_check=False)
    dry = await ledger_import.run(args)
    assert dry["quirk"] == 3 and dry["feedback"] == 1
    assert (await tools.ledger_search_impl(status="any")).entries == []

    args.dry_run = False
    await ledger_import.run(args)
    got = (await tools.ledger_get_impl(["Q1", "Q02", "F1"])).entries
    assert [g.ref for g in got] == ["Q01", "Q02", "F1"]
    assert got[0].observed_on == "2026-10-02" and got[0].created_at.startswith("2026-10-02T09:00")
    assert got[0].related == [{"ref": "Q03", "kind": "quirk", "title": "Newer wording", "status": "current"}]
    assert got[1].superseded_by == "Q03"
    assert got[2].seen is True and got[2].handled_account == "Done by hand."
    new = await add_quirk("After the import")
    assert new.ref == "Q4"
    view = await tools.ledger_digest_impl("claude-surfaces")
    assert "| Images | no (Q01; newest" in view.markdown

    with pytest.raises(Exception, match="uq_ledger"):
        await ledger_import.run(args)

    exported = json.loads(ledger_export.as_json(await ledger_export.collect(
        argparse.Namespace(user=None, single_user=True, history=False))))
    assert [e["ref"] for e in exported["entries"]] == ["F1", "Q01", "Q02", "Q03", "Q4"]
    q1 = next(e for e in exported["entries"] if e["ref"] == "Q01")
    assert q1["topics"] == ["voice"] and q1["related"] == ["Q03"] and q1["details"] == {"certainty": "tested"}
    assert exported["digests"][0]["lines"][0]["sources"] == ["Q01"]
    markdown = ledger_export.as_markdown(await ledger_export.collect(
        argparse.Namespace(user=None, single_user=True, history=True)))
    assert "### Q01 · Voice cannot read images" in markdown


async def test_import_refuses_an_unknown_area_and_writes_nothing(sessionmaker, ctx, monkeypatch, tmp_path):
    import argparse

    from scripts import ledger_import

    monkeypatch.setattr(ledger_import, "async_session", sessionmaker)
    monkeypatch.setattr(ledger_import, "engine", _NoEngine())
    bad = {"topics": [{"slug": "voice", "kind": "surface", "description": "d"}],
           "entries": [{"ref": "Q1", "status": "current", "title": "t", "area": "area/nowhere",
                        "details": {"certainty": "tested"}}]}
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ledger_import.ImportError_, match="area/nowhere is declared by no indexed main note"):
        await ledger_import.run(argparse.Namespace(file=str(path), user=None, single_user=True, dry_run=False,
                                                   skip_area_check=False))
    assert (await tools.ledger_search_impl(status="any")).entries == []
    assert (await tools.ledger_topics_impl()).topics == []


# ── Regressions from the adversarial review ─────────────────────────────────

async def test_a_no_op_update_is_refused_not_crashed_and_pointers_count_as_changes(ctx):
    q = await add_quirk("Same title")
    same = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="r", title="Same title")
    assert code(same) == "invalid_argument" and "nothing to change" in same.error
    a, b = await add_quirk("Target A"), await add_quirk("Target B")
    first = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="dup", status="superseded",
                                           superseded_by=a.ref)
    moved = await tools.ledger_update_impl(ref=q.ref, expected_revision=first.revision, reason="wrong target",
                                           superseded_by=b.ref)
    assert moved.error is None and moved.changed == ["superseded_by"]
    f = await tools.ledger_add_impl("feedback", "F", area="home", details={"subtype": "friction"})
    done = await tools.ledger_update_impl(ref=f.ref, expected_revision=1, reason="r", status="handled",
                                          handled_account="first")
    again = await tools.ledger_update_impl(ref=f.ref, expected_revision=done.revision, reason="clearer",
                                           status="handled", handled_account="second")
    assert again.changed == ["handled_account"]


async def test_superseding_refuses_a_closed_target_and_closing_a_target(ctx):
    a, b = await add_quirk("A"), await add_quirk("B")
    await tools.ledger_update_impl(ref=b.ref, expected_revision=1, reason="dup", status="superseded",
                                   superseded_by=a.ref)
    loop = await tools.ledger_update_impl(ref=a.ref, expected_revision=1, reason="dup", status="superseded",
                                          superseded_by=b.ref)
    assert code(loop) == "invalid_argument" and f"{b.ref} is superseded by {a.ref}" in loop.error
    close = await tools.ledger_update_impl(ref=a.ref, expected_revision=1, reason="wrong", status="retracted")
    assert code(close) == "invalid_argument" and f"{b.ref} is superseded by {a.ref}" in close.error
    c, d = await add_quirk("C"), await add_quirk("D")
    await tools.ledger_update_impl(ref=c.ref, expected_revision=1, reason="mistake", status="retracted")
    onto_closed = await tools.ledger_update_impl(ref=d.ref, expected_revision=1, reason="dup",
                                                 status="superseded", superseded_by=c.ref)
    assert code(onto_closed) == "invalid_argument" and "is itself retracted" in onto_closed.error


async def test_the_database_refuses_a_change_without_history(sessionmaker, ctx):
    q = await add_quirk("Kept")
    for statement in ("UPDATE ledger_entries SET title = 'rewritten'",
                      "UPDATE ledger_entries SET title = 'rewritten', revision = revision + 1"):
        async with sessionmaker() as session:
            await session.execute(text(statement))
            with pytest.raises(DBAPIError, match="keeps no history"):
                await session.commit()
    async with sessionmaker() as session:
        await session.execute(text("UPDATE ledger_entries SET embedded_hash = 'x'"))
        await session.commit()
        await session.execute(text("SET LOCAL ledger.allow_delete = 'on'"))
        await session.execute(text("UPDATE ledger_entries SET title = 'by the owner'"))
        await session.commit()
    up = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="r", title="through the tool")
    assert up.error is None and up.revision == 2


async def test_a_matrix_cell_holds_one_live_line(sessionmaker, ctx):
    q = await add_quirk("Q")
    await tools.ledger_digest_edit_impl("m", "start", [
        {"op": "create", "layout": "matrix", "title": "M", "description": "d", "columns": ["voice"]},
        {"op": "add", "row": "Images", "column": "voice", "text": "no", "sources": [q.ref]},
        {"op": "add", "row": "Browser", "column": "voice", "text": "yes"},
    ])
    lines = (await tools.ledger_digest_impl("m", with_ids=True)).lines
    browser = next(l for l in lines if l["row"] == "Browser")
    moved = await tools.ledger_digest_edit_impl("m", "r", [
        {"op": "replace", "line": browser["line"], "expected_revision": browser["revision"], "row": "Images"}])
    assert code(moved) == "already_exists"
    typo = await tools.ledger_digest_edit_impl("m", "r", [
        {"op": "replace", "line": browser["line"], "expected_revision": browser["revision"], "txt": "x"}])
    assert code(typo) == "invalid_argument" and "txt is not a key of replace" in typo.error
    empty = await tools.ledger_digest_edit_impl("m", "r", [
        {"op": "replace", "line": browser["line"], "expected_revision": browser["revision"]}])
    assert code(empty) == "invalid_argument"
    async with sessionmaker() as session:
        with pytest.raises(IntegrityError, match="uq_ledger_digest_lines_live_cell"):
            await session.execute(text(
                "UPDATE ledger_digest_lines SET row_label = 'Images', revision = revision + 1 WHERE id = :i"),
                {"i": browser["line"]})


async def test_a_long_view_is_cut_at_the_response_cap(ctx, monkeypatch):
    monkeypatch.setattr(settings, "max_read_response_chars", 1000)
    ops = [{"op": "create", "layout": "list", "title": "L", "description": "d"}]
    ops += [{"op": "add", "text": f"line {i} " + "x" * 150} for i in range(20)]
    assert (await tools.ledger_digest_edit_impl("long", "r", ops)).error is None
    view = await tools.ledger_digest_impl("long", with_ids=True)
    assert view.lines_not_shown and len(view.lines) == 20 - view.lines_not_shown
    assert len(view.markdown) < 1000


async def test_meaning_search_ranks_entries_not_chunks(sessionmaker, ctx):
    long_body = "\n\n".join(f"paragraph {i} " + "word " * 450 for i in range(6))
    assert len(long_body) < ledger.BODY_MAX
    await tools.ledger_add_impl("proposal", "Long", body=long_body, status="rejected",
                                details={"target": "t", "proposed_text": "p"})
    for i in range(3):
        await add_quirk(f"Short {i}")
    await embed_all(sessionmaker)
    result = await tools.ledger_search_impl(query="paragraph 3", mode="meaning", limit=4, kinds=None)
    assert len(result.by_meaning) == 4
    assert len({e.ref for e in result.by_meaning}) == 4


async def test_entries_failing_at_the_provider_are_tried_last(sessionmaker, ctx, monkeypatch):
    bad = [await add_quirk(f"Rejected {i}") for i in range(3)]
    good = [await add_quirk(f"Fine {i}") for i in range(2)]
    real = ledger_embed.get_embeddings_batch

    async def picky(chunks, **kw):
        if any(c.startswith("Rejected") for c in chunks):
            raise ConnectionError("the provider rejects this one")
        return await real(chunks, **kw)

    monkeypatch.setattr(ledger_embed, "get_embeddings_batch", picky)
    ledger_embed._failed_entries.clear()
    for _ in range(2):
        budget = indexer.EmbedBudget(provider_failure_limit=3)
        await ledger_embed.sweep(None, budget, indexer.EmbedPassResult(), "", lambda: False)
    async with sessionmaker() as session:
        embedded = set((await session.execute(select(LedgerEntry.ref).where(
            LedgerEntry.embedded_hash == LedgerEntry.content_hash))).scalars().all())
    assert embedded == {g.ref for g in good}
    assert not embedded & {b.ref for b in bad}


# ── Task links (ledger_tasks) ───────────────────────────────────────────────

async def _task_note(sessionmaker, root, rel="t.md", body="# T\n"):
    """A note on disk and in the index, for the task tools to write into."""
    (root / rel).write_text(body, encoding="utf-8")
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash) "
            "VALUES (NULL, :p, 't', '{}', '{}', 'h')"), {"p": rel})
        await session.commit()


def without_day(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != "updated"}


async def test_feedback_leads_replace_fix(ctx):
    added = await tools.ledger_add_impl("feedback", "Leads", area="home",
                                        details={"subtype": "friction", "leads": "maybe X"})
    assert added.error is None, added.error
    got = (await tools.ledger_get_impl([added.ref])).entries[0]
    assert got.details["leads"] == "maybe X"
    old_name = await tools.ledger_add_impl("feedback", "Old", area="home",
                                           details={"subtype": "friction", "fix": "x"})
    assert code(old_name) == "invalid_argument" and "leads" in str(old_name.allowed)


async def test_a_task_citing_feedback_is_linked_both_ways(sessionmaker, ctx):
    await _task_note(sessionmaker, ctx)
    entry = await tools.ledger_add_impl("feedback", "Bridge loops", area="home", details={"subtype": "friction"})
    other = await tools.ledger_add_impl("feedback", "Other thing", area="home", details={"subtype": "friction"})

    created = await tools.create_task_impl(f"Fix the loop [{entry.ref.replace('F', 'F0')}]", path="t.md")
    assert created.error is None, created.error
    assert [without_day(r) for r in created.ledger_refs] == [
        {"ref": entry.ref, "kind": "feedback", "title": "Bridge loops", "status": "open", "tasks": "open"}]
    assert created.ledger_refs[0]["updated"]
    got = (await tools.ledger_get_impl([entry.ref])).entries[0]
    assert got.tasks_state == "open" and got.tasks == [
        {"ref": f"t.md:{created.line}", "status": "TODO", "text": created.text}]
    listed = await tools.ledger_search_impl(kinds=["feedback"])
    assert {e.ref: e.tasks for e in listed.entries} == {entry.ref: "open", other.ref: None}
    assert (await tools.ledger_search_impl(tasks="done")).entries == []

    done = await tools.set_task_status_impl("t.md", created.line, created.text, created.content_hash, status="done")
    assert done.error is None, done.error
    assert [without_day(r) for r in done.ledger_refs] == [
        {"ref": entry.ref, "kind": "feedback", "title": "Bridge loops", "status": "open", "tasks": "done"}]
    assert [e.ref for e in (await tools.ledger_search_impl(tasks="done")).entries] == [entry.ref]
    by_query = await tools.ledger_search_impl(query="loops", mode="words", tasks="done")
    assert [e.tasks for e in by_query.by_words] == ["done"]

    # A second task citing it, still open: the entry is open again.
    second = await tools.create_task_impl(f"Check it holds [{entry.ref}]", path="t.md")
    assert second.ledger_refs[0]["tasks"] == "open"
    assert (await tools.ledger_search_impl(tasks="done")).entries == []

    # Only cancelled tasks: the decision was dropped.
    dropped = await tools.create_task_impl(f"Do it [{other.ref}]", path="t.md")
    cancelled = await tools.set_task_status_impl("t.md", dropped.line, dropped.text, dropped.content_hash,
                                                 status="cancelled")
    assert cancelled.ledger_refs[0]["tasks"] == "cancelled"
    assert [e.ref for e in (await tools.ledger_search_impl(tasks="cancelled")).entries] == [other.ref]

    bad = await tools.ledger_search_impl(tasks="closed")
    assert code(bad) == "invalid_argument"


async def test_a_task_writes_citation_check_reads_only_the_cited_refs_tasks(sessionmaker, ctx):
    """The citation check after a task write asks the index for the lines that
    may cite the written line's refs only, and parses those; the states are
    the ones every citing task gives (agent-ledger.md, "Citations checked at
    the moment of writing")."""
    from src.services import ledger_citations, ledger_tasks

    await _task_note(sessionmaker, ctx, "o.md")
    await _task_note(sessionmaker, ctx)
    a = await tools.ledger_add_impl("feedback", "A", area="home", details={"subtype": "friction"})
    b = await tools.ledger_add_impl("feedback", "B", area="home", details={"subtype": "friction"})
    both = await tools.create_task_impl(f"Both [{a.ref}, {b.ref}]", path="o.md")
    both_done = await tools.set_task_status_impl("o.md", both.line, both.text, both.content_hash, status="done")
    b_only = await tools.create_task_impl(f"B only [{b.ref.replace('F', 'F00')}]", path="o.md")
    assert b_only.ledger_refs[0]["tasks"] == "open"
    created = await tools.create_task_impl(f"A again [{a.ref}]", path="t.md")
    assert created.error is None, created.error

    task_settings, registry, _today = await tools._task_context(None)

    def parse(line, path):
        return task_ops.parse_line(line, path, task_settings, registry)

    ref_a = ledger_citations.bracketed(f"[{a.ref}]")[0]
    async with sessionmaker() as session:
        every = ledger_tasks.states(ledger_tasks.link(await ledger_tasks.citing_rows(session, None), parse))
        narrow = await ledger_tasks.citing_rows(session, None, [ref_a])
    assert sorted(r.line for r in narrow) == sorted([both_done.text, created.text])
    assert ledger_tasks.states(ledger_tasks.link(narrow, parse, only=[ref_a])) == {a.ref: every[a.ref]}
    assert created.ledger_refs[0]["tasks"] == every[a.ref] == "open"


async def test_ticking_a_recurring_task_citing_feedback_does_not_say_close_it(sessionmaker, ctx):
    """Its next occurrence still cites the entry, open: no "now all done" nudge."""
    await _task_note(sessionmaker, ctx)
    entry = await tools.ledger_add_impl("feedback", "Weekly chore", area="home", details={"subtype": "friction"})
    created = await tools.create_task_impl(f"Water the plants [{entry.ref}]", path="t.md", due="2026-10-31",
                                           recurrence="every week")
    assert created.error is None, created.error
    done = await tools.set_task_status_impl("t.md", created.line, created.text, created.content_hash, status="done")
    assert done.error is None and done.next_occurrence, done
    assert done.ledger_refs[0]["tasks"] == "open"
    assert not any("all done" in note for note in (done.notes or []))


async def test_a_task_in_a_note_the_index_lacks_still_counts(sessionmaker, ctx):
    """The adversarial review's case: an open task added where the immediate
    re-index cannot run (a new inbox, not yet indexed) beside a done one must
    not report the entry as done."""
    await _task_note(sessionmaker, ctx)
    entry = await tools.ledger_add_impl("feedback", "Half done", area="home", details={"subtype": "friction"})
    first = await tools.create_task_impl(f"Part one [{entry.ref}]", path="t.md")
    await tools.set_task_status_impl("t.md", first.line, first.text, first.content_hash, status="done")
    second = await tools.create_task_impl(f"Part two [{entry.ref}]")  # the inbox, created now
    assert second.error is None and second.created_note is True and second.indexed is False, second
    assert second.ledger_refs[0]["tasks"] == "open"


async def test_task_tools_point_out_a_bare_ref_and_an_unknown_one(sessionmaker, ctx):
    await _task_note(sessionmaker, ctx, "u.md")
    entry = await tools.ledger_add_impl("feedback", "Named", area="home", details={"subtype": "friction"})
    bare = await tools.create_task_impl(f"See {entry.ref} later, F5 key, `[{entry.ref}]` in code", path="u.md")
    assert bare.ledger_refs is None
    assert bare.notes and f"mentions {entry.ref} without brackets" in bare.notes[0] and len(bare.notes) == 1
    assert f"write [{entry.ref}], but a task citing feedback marks the owner's decision" in bare.notes[0]
    unknown = await tools.create_task_impl("Do [F999]", path="u.md")
    assert unknown.ledger_refs == [{"ref": "F999", "status": "unknown"}]
    edited = await tools.edit_task_impl("u.md", bare.line, bare.text, unknown.content_hash,
                                        description=f"See it later [{entry.ref}]")
    assert edited.error is None, edited.error
    assert edited.ledger_refs[0]["ref"] == entry.ref and edited.notes is None


# ── Everything an agent needs, up front (ledger F34) ─────────────────────────

async def test_one_add_refusal_names_every_problem_and_writes_nothing(ctx):
    """Tonight's case: the title's limit, the missing subtype and an unknown
    topic were three refusals in a row; now they are one."""
    result = await tools.ledger_add_impl("feedback", "x" * 151, area="nowhere", topics=["no-such-topic"],
                                         details={"component": "c"}, related=["F404"])
    assert code(result) == "invalid_argument"
    fields = [p["field"] for p in result.problems]
    assert fields == ["title", "details.subtype", "area", "topics", "related"], fields
    by_field = {p["field"]: p for p in result.problems}
    assert {a["name"] for a in by_field["details.subtype"]["allowed"]} == {
        "unclear_instruction", "friction", "suggestion"}
    assert {a["name"] for a in by_field["area"]["allowed"]} == {"area/agent-personnel", "area/home"}
    assert by_field["related"]["code"] == "not_found"
    assert "5 problems" in result.error
    assert (await tools.ledger_search_impl()).entries == []


async def test_a_wrong_kind_skips_the_checks_that_depend_on_it(ctx):
    result = await tools.ledger_add_impl("bug", "fine", details={"certainty": "tested"})
    assert code(result) == "invalid_argument" and result.problems is None
    assert "kind must be one of" in result.error


async def test_a_value_outside_the_published_enum_still_reaches_the_ledgers_refusal(ctx):
    """The enums describe; the server decides: through the registered tool a
    wrong value gets the ledger's own refusal, not a generic validation error."""
    from src.mcp_server.server import mcp

    _, structured = await mcp.call_tool("ledger_add", {
        "kind": "quirk", "title": "x", "details": {"certainty": "sure"}})
    assert "details.certainty must be one of" in structured["error"]


async def test_an_entry_without_topics_is_nudged_with_names_and_suggestions(ctx):
    await tools.ledger_topic_edit_impl("create", "voice-bridge", "needed", kind="system", description="Bridge")
    first = await add_quirk("Relay loses the thread on long answers", area="agent-personnel",
                            topics=["voice-bridge"])
    assert first.areas_and_topics is None and not any("no topics" in n for n in first.notes or [])
    second = await add_quirk("Relay loses the thread again")
    assert second.areas_and_topics == {"areas": "agent-personnel, home", "topics": "voice-bridge"}
    assert second.similar[0]["topics"] == ["voice-bridge"] and second.similar[0]["area"] == "area/agent-personnel"
    nudge = next(n for n in second.notes if "has no topics" in n)
    assert "if none fits, nothing to do" in nudge
    assert "Similar entries carry: voice-bridge." in nudge
    assert f'ref="{second.ref}", expected_revision=1' in nudge
    assert any("has no area" in n for n in second.notes)


async def test_search_results_carry_the_area_and_topic_names(ctx):
    await tools.ledger_topic_edit_impl("create", "voice", "needed", kind="surface", description="Voice")
    for result in (await tools.ledger_search_impl(), await tools.ledger_search_impl(query="anything")):
        assert result.areas_and_topics == {"areas": "agent-personnel, home", "topics": "voice"}


async def test_words_fall_back_to_any_word_when_no_entry_holds_them_all(ctx):
    """The agent test's case: "Homepie brightness preset" found nothing,
    though an entry about brightness existed."""
    await add_quirk("Node-RED light flow ignores brightness below 5%", area="home")
    result = await tools.ledger_search_impl(query="Homepie brightness preset", mode="words")
    assert [e.ref for e in result.by_words] == ["Q1"]
    assert any("No entry within the filters holds every word" in n for n in result.notes)
    assert not any("common words" in n for n in result.notes)
    # A word common in one configured language may be the telling one in another, so the note names them.
    result = await tools.ledger_search_impl(query="the Homepie brightness from preset", mode="words")
    assert any("(common words aside: the, from)" in n for n in result.notes)
    exact = await tools.ledger_search_impl(query="light brightness", mode="words")
    assert [e.ref for e in exact.by_words] == ["Q1"] and not any("every word" in n for n in exact.notes or [])


async def test_an_add_with_nothing_similar_says_so(ctx):
    result = await add_quirk("Zebra unicorn telescope", area="home")
    assert result.similar is None
    assert any("No active entry shares words" in n for n in result.notes)


async def test_one_update_refusal_names_every_problem_and_changes_nothing(ctx):
    q = await add_quirk("Original title")
    result = await tools.ledger_update_impl(
        ref=q.ref, expected_revision=1, reason="r", title="y" * 151, topics_add=["nope"],
        details={"certainty": "sure"}, append="kept?")
    assert code(result) == "invalid_argument"
    assert [p["field"] for p in result.problems] == ["title", "details.certainty", "topics_add"]
    got = (await tools.ledger_get_impl([q.ref])).entries[0]
    assert (got.revision, got.title, got.body) == (1, "Original title", "")


async def test_update_still_refuses_a_stale_revision_alone(ctx):
    q = await add_quirk("Stale one")
    result = await tools.ledger_update_impl(ref=q.ref, expected_revision=3, title="z" * 151)
    assert code(result) == "stale_revision" and result.current_revision == 1 and result.problems is None


async def test_the_guide_lists_the_ledgers_rules_topics_and_areas(ctx):
    await tools.ledger_topic_edit_impl("create", "voice", "needed", kind="surface", description="Voice mode")
    guide = await tools.get_vault_guide_impl()
    section = guide.split("## Logging to the agent ledger (this server)", 1)[1].split("\n---\n", 1)[0]
    assert "- `voice`: Voice mode" in section
    assert "Areas: agent-personnel, home." in section
    assert "seen_once" in section and "unclear_instruction" in section and "150 characters" in section



# ── Citations: any kind, current state at write time, dependants on change ───

async def test_a_task_may_cite_a_quirk_and_the_quirk_shows_it_is_pending(sessionmaker, ctx):
    """F60's case: a decision postponed until some event, as a task citing the quirk."""
    await _task_note(sessionmaker, ctx, "q.md")
    quirk = await add_quirk("The app dropped a call at about 30 s", area="home")
    fb = await tools.ledger_add_impl("feedback", "Pending", area="home", details={"subtype": "friction"})
    created = await tools.create_task_impl(
        f"When the waits are reworked: revisit the cap [{quirk.ref}, {fb.ref}] #when", path="q.md")
    assert created.error is None, created.error
    assert [without_day(r) for r in created.ledger_refs] == [
        {"ref": quirk.ref, "kind": "quirk", "title": "The app dropped a call at about 30 s", "status": "current",
         "certainty": "tested", "tasks": "open"},
        {"ref": fb.ref, "kind": "feedback", "title": "Pending", "status": "open", "tasks": "open"}]

    got = await tools.ledger_get_impl([quirk.ref])
    assert got.entries[0].tasks_state == "open" and got.entries[0].tasks[0]["ref"] == f"q.md:{created.line}"
    assert any(n.startswith(f"{quirk.ref}: 1 open vault task cites it") and "pending" in n for n in got.notes)
    listed = await tools.ledger_search_impl(kinds=["quirk"])
    assert {e.ref: e.tasks for e in listed.entries}[quirk.ref] == "open"
    # The tasks filter stays about feedback: a quirk with open tasks is not listed.
    assert [e.ref for e in (await tools.ledger_search_impl(tasks="open")).entries] == [fb.ref]

    done = await tools.set_task_status_impl("q.md", created.line, created.text, created.content_hash, status="done")
    assert done.error is None, done.error
    got = await tools.ledger_get_impl([quirk.ref])
    assert got.entries[0].tasks_state == "done" and got.notes is None


async def test_a_write_shows_the_current_state_of_what_its_text_cites(ctx):
    """F58's case: "untested (Q14)" written while Q14 said tested."""
    quirk = await add_quirk("Long calls work in the background", area="home",
                            details={"certainty": "tested"})
    added = await tools.ledger_add_impl(
        "feedback", f"Wait loop; a longer cap untested ({quirk.ref})", area="home",
        body="See [P404] and F1 itself.", details={"subtype": "friction", "leads": f"read {quirk.ref} first"})
    assert added.error is None, added.error
    assert [without_day(c) for c in added.cites] == [
        {"ref": quirk.ref, "kind": "quirk", "title": "Long calls work in the background", "status": "current",
         "certainty": "tested"},
        {"ref": "P404", "status": "unknown"}]
    assert added.notes[0].startswith("Entries your text cites, as they stand now")
    assert "unknown ref" in added.notes[0]

    updated = await tools.ledger_update_impl(ref=added.ref, expected_revision=1, reason="more", append="Nothing new.")
    assert updated.error is None, updated.error
    assert updated.cites is None
    assert any(n.startswith(f'Does the title still hold? It reads: "Wait loop; a longer cap untested '
                            f'({quirk.ref})". If not') for n in updated.notes)
    handled = await tools.ledger_update_impl(ref=added.ref, expected_revision=2, reason="done", status="handled",
                                             handled_account=f"Settled by [{quirk.ref}]")
    assert [c["ref"] for c in handled.cites] == [quirk.ref]
    retitled = await tools.ledger_update_impl(ref=added.ref, expected_revision=3, reason="fix",
                                              title=f"Wait loop; longer cap tested [{quirk.ref}]",
                                              append="Fixed the title.")
    assert [c["ref"] for c in retitled.cites] == [quirk.ref]
    assert not any("Does the title still hold" in n for n in retitled.notes)


async def test_an_update_lists_what_cites_the_entry(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(settings, "private_folder_names", ["* (private)"])
    quirk = await add_quirk("The cap is 20 s", area="home")
    citing = await add_quirk("A summary of the cap", area="home", body="An open fence:\n```\nnever closed",
                             details={"certainty": "tested", "sources": f"Per {quirk.ref}, untested."})
    await add_quirk("Unrelated", area="home", body=f"{quirk.ref}0 is another entry")
    await _task_note(sessionmaker, ctx, "plans.md")
    task = await tools.create_task_impl(f"Revisit the cap [{quirk.ref}]", path="plans.md")
    (ctx / "_").mkdir()
    (ctx / "_" / "rules.md").write_text(f"- A rule. [P1, {quirk.ref}]\n- An example: `[{quirk.ref}]`\n",
                                        encoding="utf-8")
    (ctx / "Diary (private)").mkdir()
    (ctx / "Diary (private)" / "d.md").write_text(f"secret [{quirk.ref}]\n", encoding="utf-8")
    (ctx / "Health (Private)").mkdir()
    (ctx / "Health (Private)" / "h.md").write_text("# H\n", encoding="utf-8")
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash) "
            "VALUES (NULL, 'Health (Private)/h.md', 't', '{}', '{}', 'h')"))
        await session.commit()
    secret = await tools.create_task_impl(f"Ask the doctor about it [{quirk.ref}]", path="Health (Private)/h.md")
    assert secret.error is None, secret.error
    async with sessionmaker() as session:
        # The keyword index the note search starts from (the index pass fills it in production).
        for rel, content in (("_/rules.md", f"A rule. [P1, {quirk.ref}]"),
                             ("Diary (private)/d.md", f"secret [{quirk.ref}]")):
            await session.execute(text(
                "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash) "
                "VALUES (NULL, :p, 'n', '{}', '{}', 'h')"), {"p": rel})
        for rel, content in (("_/rules.md", f"A rule. [P1, {quirk.ref}]"),
                             ("Diary (private)/d.md", f"secret [{quirk.ref}]"),
                             ("plans.md", f"Revisit the cap [{quirk.ref}]")):
            await session.execute(text(
                "UPDATE notes_metadata SET content_tsvector = to_tsvector('simple', :c) WHERE file_path = :p"),
                {"p": rel, "c": content})
        await session.commit()

    seen_only = await tools.ledger_update_impl(ref=quirk.ref, expected_revision=1, reason="topic",
                                               area="agent-personnel")
    assert seen_only.error is None and seen_only.cited_by is None, seen_only

    changed = await tools.ledger_update_impl(ref=quirk.ref, expected_revision=2, reason="tested",
                                             append="Tested: longer calls work.")
    assert changed.error is None, changed.error
    by = changed.cited_by
    assert [e["ref"] for e in by["entries"]] == [citing.ref]
    assert by["tasks"] == [{"ref": f"Health (Private)/h.md:{secret.line}", "status": "TODO"},
                           {"ref": f"plans.md:{task.line}", "status": "TODO", "text": task.text}]
    got = (await tools.ledger_get_impl([quirk.ref])).entries[0]
    assert "text" not in got.tasks[0] and got.tasks[1]["text"] == task.text
    assert by["notes"] == [{"ref": "Diary (private)/d.md:1"},
                           {"ref": "_/rules.md:1", "text": f"- A rule. [P1, {quirk.ref}]"}]
    assert changed.notes[0].startswith(
        f"These cite {quirk.ref} (cited_by), so check each still holds after your change. A task or note line "
        "listed without its text is in a private folder, so mention it to the owner only as being in a private "
        "folder. If the owner asked for it")
    assert any("without its text is in a private folder" in n for n in
               (await tools.ledger_get_impl([quirk.ref])).notes)

    # include_private (P98): the same lists, with the text.
    opened = await tools.ledger_update_impl(ref=quirk.ref, expected_revision=3, reason="tested again",
                                            append="Still holds.", include_private=True)
    assert opened.error is None, opened.error
    assert opened.cited_by["tasks"][0]["text"] == secret.text
    assert opened.cited_by["notes"][0] == {"ref": "Diary (private)/d.md:1", "text": f"secret [{quirk.ref}]"}
    assert not any("private folder" in n for n in opened.notes)
    shown = (await tools.ledger_get_impl([quirk.ref], include_private=True))
    assert shown.entries[0].tasks[0]["text"] == secret.text
    assert not any("private folder" in n for n in shown.notes or [])


async def test_an_area_search_finds_entries_through_the_areas_topics(ctx):
    await tools.ledger_topic_edit_impl("create", "voice-bridge", "needed", kind="system", description="Bridge",
                                       area="home")
    own = await add_quirk("Filed under home", area="home")
    other = await add_quirk("Filed elsewhere", area="agent-personnel", topics=["voice-bridge"])
    await add_quirk("Not related", area="agent-personnel")
    listed = await tools.ledger_search_impl(area="home")
    assert {e.ref: e.via_topic for e in listed.entries} == {own.ref: None, other.ref: "voice-bridge"}
    by_words = await tools.ledger_search_impl(query="filed", area="home", mode="words")
    assert {e.ref: e.via_topic for e in by_words.by_words} == {own.ref: None, other.ref: "voice-bridge"}



# ── open_area ────────────────────────────────────────────────────────────────

AREAS_TABLE = """# Areas

| Area | Related folders | Vault folder |
| --- | --- | --- |
| Home sweet home | `D:\\work\\home-repo` (a repo) | [[projects/Home/Home\\|Home]] |
| Agents | (none) | [[projects/Agent personnel/Agent personnel\\|Agent personnel]] |
| Village | `D:\\work\\village` | no folder yet; a game |
| Shared | `D:\\work\\shared` | [[projects/Home/Home\\|Home]] |
| Shared too | `D:\\work\\shared` | [[projects/Agent personnel/Agent personnel\\|Agent personnel]] |
"""


def open_area_impl(**kwargs):
    """`open_area`, a tool of the kelno_vault plugin, wrapped by the core as the server registers it."""
    (tracked,) = [fn for spec, fn in tools.plugin_tool_impls(plugins.load(("kelno_vault",))) if spec.name == "open_area"]
    return tracked(**kwargs)


async def _open_area_vault(sessionmaker, root):
    (root / "Areas").mkdir()
    (root / "Areas" / "Areas.md").write_text(AREAS_TABLE, encoding="utf-8")
    (root / "projects" / "Home").mkdir(parents=True)
    (root / "projects" / "Home" / "Home.md").write_text(
        "---\narea_tag: area/home\n---\nAgents: read this first.\n\n## Current position\n\n- Painting.\n\n"
        "## Tasks\n\n- [ ] #task in the main note #area/home\n\n## Notes\n\n- kept\n", encoding="utf-8")
    await _task_note(sessionmaker, root, "plans.md")
    (root / "Secret (private)").mkdir()
    await _task_note(sessionmaker, root, "Secret (private)/s.md")
    (root / "_").mkdir()
    (root / "_" / "Rule files.md").write_text(
        "Rule files.\n\n```rule-files\n_/agent/*\nCLAUDE.md\n## For agents\n```\n", encoding="utf-8")


async def test_open_area_serves_the_main_notes_rules_for_agents_apart(sessionmaker, ctx, monkeypatch):
    await _open_area_vault(sessionmaker, ctx)
    main = ctx / "projects" / "Home" / "Home.md"
    main.write_text(
        "---\narea_tag: area/home\n---\nIntro.\n\n## For agents\n\n- Paint only with the windows open. [P1]\n"
        "\n## Current position\n\n- Painting.\n\n## Tasks\n\n- [ ] #task t #area/home\n", encoding="utf-8")
    result = await open_area_impl(area="home")
    assert result.for_agents == "- Paint only with the windows open. [P1]\n"
    assert result.main_note_text == "Intro.\n\n## Current position\n\n- Painting.\n"
    fields = list(type(result).model_fields)
    assert fields.index("for_agents") < fields.index("area_conventions") < fields.index("main_note_text")

    # An empty section: no field, no note.
    main.write_text("---\narea_tag: area/home\n---\nIntro.\n\n## For agents\n\n## Current position\n\n- x\n",
                    encoding="utf-8")
    empty = await open_area_impl(area="home")
    assert empty.for_agents is None and "For agents" not in empty.main_note_text

    # Cut past the cap, with a note naming the section to read.
    monkeypatch.setattr(kelno_open_area, "OPEN_AREA_FOR_AGENTS_MAX_CHARS", 10)
    main.write_text("---\narea_tag: area/home\n---\n## For agents\n- A long rule for agents.\n", encoding="utf-8")
    cut = await open_area_impl(area="home")
    assert cut.for_agents == "- A long r"
    assert any('read_note("projects/Home/Home.md", section="For agents") has the rest' in n for n in cut.notes)

    # Without the list of rule files, the section stays in the main note's text, with a note.
    (ctx / "_" / "Rule files.md").unlink()
    unread = await open_area_impl(area="home")
    assert unread.for_agents is None and "## For agents" in unread.main_note_text
    assert any("_/Rule files.md) could not be read (FileNotFoundError)" in n for n in unread.notes)


async def test_open_area_shows_the_code_project_flag_from_the_main_notes_frontmatter(sessionmaker, ctx):
    await _open_area_vault(sessionmaker, ctx)
    plain = await open_area_impl(area="home")
    assert plain.code_project is None and "code_project" not in plain.model_dump()

    main = ctx / "projects" / "Home" / "Home.md"
    main.write_text("---\narea_tag: area/home\ncode_project: true\n---\n## Current position\n\n- x\n",
                    encoding="utf-8")
    flagged = await open_area_impl(area="home")
    assert flagged.code_project is True and "code_project" not in flagged.main_note_text
    fields = list(type(flagged).model_fields)
    assert fields.index("description") < fields.index("code_project") < fields.index("for_agents")


async def test_open_area_gathers_the_note_folders_entries_and_tasks(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(settings, "private_folder_names", ["* (private)"])
    await _open_area_vault(sessionmaker, ctx)
    await tools.ledger_topic_edit_impl("create", "paint", "needed", kind="system", description="Paint", area="home")
    own = await add_quirk("Paint dries slowly", area="home")
    other = await add_quirk("Brushes", area="agent-personnel", topics=["paint"])
    later = await tools.create_task_impl("Buy paint #area/home", path="plans.md", areas=[])
    first = await tools.create_task_impl("Sand the wall #next", path="plans.md", areas=["home"])
    done = await tools.create_task_impl("Old one", path="plans.md", areas=["home"], status="done")
    secret = await tools.create_task_impl("Private step", path="Secret (private)/s.md", areas=["home"])
    elsewhere = await tools.create_task_impl("Agents' work", path="plans.md", areas=["agent-personnel"])
    for r in (later, first, done, secret, elsewhere):
        assert r.error is None, r.error

    result = await open_area_impl(area="Home")
    assert result.error is None, result.error
    assert (result.found, result.area, result.tag, result.name) == (True, "area/home", "#area/home", "Home sweet home")
    assert result.main_note == "projects/Home/Home.md" and result.related_folders == ["D:\\work\\home-repo"]
    assert result.main_note_text.startswith("Agents: read this first.") and "## Current position" in result.main_note_text
    assert "#task" not in result.main_note_text and "## Notes\n\n- kept" in result.main_note_text
    assert result.for_agents is None and not any("rule files" in n for n in result.notes or [])
    assert {e.ref: e.via_topic for e in result.entries} == {own.ref: None, other.ref: "paint"}
    refs = [t.ref for t in result.tasks]
    assert refs[0] == f"plans.md:{first.line}" and result.tasks[0].next is True
    assert set(refs) == {f"plans.md:{first.line}", f"plans.md:{later.line}", f"Secret (private)/s.md:{secret.line}"}
    hidden = next(t for t in result.tasks if t.ref.startswith("Secret"))
    assert hidden.text is None and hidden.status == "TODO"
    assert len(result.instructions) == 4 and "#when" in result.instructions[0]
    assert "Under way" in result.instructions[1]
    assert "_/agent/templates/Work note.md" in result.instructions[2]
    assert '"Work notes" in area_conventions' in result.instructions[2]
    # Opening an area may come before get_vault_guide (the vault's session-start hook calls it first): the result
    # says to read the guide next (ledger F111).
    assert "get_vault_guide" in result.instructions[3] and "before your next vault call" in result.instructions[3]
    assert result.archived is None and result.tasks_total is None
    assert not any("carries #next" in n for n in result.notes or [])


async def test_open_area_by_folder(sessionmaker, ctx, monkeypatch):
    await _open_area_vault(sessionmaker, ctx)
    by_folder = await open_area_impl(folder="d:/WORK/home-repo/src")
    assert by_folder.area == "area/home" and by_folder.matched_folder == "D:\\work\\home-repo"

    nowhere = await open_area_impl(folder="D:\\work\\unknown")
    assert nowhere.found is False and "Ask the owner which area it belongs to" in nowhere.notes[0]
    shared = await open_area_impl(folder="D:\\work\\shared")
    assert shared.found is False and "several areas" in shared.notes[0]
    village = await open_area_impl(folder="D:\\work\\village")
    assert village.found is True and village.area is None and village.name == "Village"
    assert "no main note yet" in village.notes[0]

    # F50: a new area's row and main note, written minutes ago, the main note not indexed yet: read from disk.
    areas_note = ctx / "Areas" / "Areas.md"
    areas_note.write_text(areas_note.read_text(encoding="utf-8")
                          + "| New area | `D:\\work\\new-repo` | [[projects/New area/New area\\|New area]] |\n",
                          encoding="utf-8")
    (ctx / "projects" / "New area").mkdir(parents=True)
    (ctx / "projects" / "New area" / "New area.md").write_text("---\narea_tag: area/new-area\n---\nBody\n",
                                                               encoding="utf-8")
    fresh = await open_area_impl(folder="D:\\work\\new-repo")
    assert fresh.found is True and fresh.area == "area/new-area", fresh

    monkeypatch.setattr(tools.settings, "archive_folder", "projects")
    archived = await open_area_impl(area="home")
    assert archived.archived is True and archived.notes[0].startswith("This area is archived")


async def test_open_area_links_the_main_note_only_when_the_setting_is_on(sessionmaker, ctx, monkeypatch):
    await _open_area_vault(sessionmaker, ctx)
    off = await open_area_impl(area="home")
    assert off.main_note == "projects/Home/Home.md" and off.main_note_open_url is None
    monkeypatch.setattr(tools.settings, "open_note_url", "https://notes.example.org/open?file={path}")
    on = await open_area_impl(area="home")
    assert on.main_note_open_url == "https://notes.example.org/open?file=projects/Home/Home"
    village = await open_area_impl(folder="D:\\work\\village")
    assert village.main_note is None and village.main_note_open_url is None


async def test_open_area_refuses_both_or_neither_and_an_unknown_area(ctx):
    assert code(await open_area_impl()) == "invalid_argument"
    assert code(await open_area_impl(area="home", folder="D:\\x")) == "invalid_argument"
    assert code(await open_area_impl(area="nowhere")) == "not_found"


async def test_open_area_without_the_list_of_areas_still_answers(sessionmaker, ctx):
    result = await open_area_impl(area="home")
    assert result.error is None and result.area == "area/home" and result.related_folders is None
    assert any("list of areas" in n and "was not found" in n for n in result.notes)
    assert code(await open_area_impl(folder="D:\\work\\home-repo")) == "not_found"


async def test_open_area_caps_tasks_and_points_to_list_tasks(sessionmaker, ctx, monkeypatch):
    await _open_area_vault(sessionmaker, ctx)
    monkeypatch.setattr(kelno_open_area, "OPEN_AREA_TASKS_MAX", 2)
    for i in range(3):
        await tools.create_task_impl(f"Step {i}", path="plans.md", areas=["home"])
    result = await open_area_impl(area="home")
    assert len(result.tasks) == 2 and result.tasks_total == 3
    assert "No open task of this area carries #next." in result.notes
    assert any('list_tasks(area="area/home")' in n for n in result.notes)


async def test_open_area_carries_the_working_on_an_area_note(sessionmaker, ctx, monkeypatch):
    await _open_area_vault(sessionmaker, ctx)
    missing = await open_area_impl(area="home")
    assert missing.error is None and missing.area_conventions is None
    assert any("Working on an area.md was not found" in n and "conventions for working on an area" in n
               for n in missing.notes)

    conventions = ctx / "_" / "agent" / "Working on an area.md"
    conventions.parent.mkdir(parents=True)
    conventions.write_text("---\ndescription: x\n---\n\n", encoding="utf-8")
    empty = await open_area_impl(area="home")
    assert empty.error is None and empty.area_conventions is None
    assert any("Working on an area.md is empty" in n for n in empty.notes)

    # The whole note, its frontmatter left out; the vault guide note plays no part.
    conventions.write_text("---\ndescription: x\n---\nFor any agent.\n\n- Keep the Current position.\n",
                           encoding="utf-8")
    first = await open_area_impl(area="home")
    assert first.area_conventions == "For any agent.\n\n- Keep the Current position.\n"
    assert not any("Working on an area" in n for n in first.notes or [])
    conventions.write_text("- Edited.\n", encoding="utf-8")
    assert (await open_area_impl(area="home")).area_conventions == "- Edited.\n"     # read at each call
    village = await open_area_impl(folder="D:\\work\\village")
    assert village.area_conventions == "- Edited.\n" and "no main note yet" in village.notes[0]

    monkeypatch.setattr(kelno_open_area, "OPEN_AREA_CONVENTIONS_MAX_CHARS", 3)
    cut = await open_area_impl(area="home")
    assert cut.area_conventions == "- E"
    assert any("cut at 3 of 10 characters" in n and 'read_note("_/agent/Working on an area.md")' in n
               for n in cut.notes)


async def test_open_area_on_a_git_repo_serves_coding_practices_and_on_an_ai_managed_one_its_guide(sessionmaker, ctx):
    """P464, P471: whether the folder is a repo, and AI-managed, comes from the PC's snapshot; both guides are
    served whole, read now."""
    await _open_area_vault(sessionmaker, ctx)
    guides = ctx / "_" / "agent" / "guides"
    guides.mkdir(parents=True)
    (guides / "coding-practices.md").write_text("Code.\n", encoding="utf-8")
    (guides / "ai-managed-repos.md").write_text("- Commit without asking.\n", encoding="utf-8")
    (ctx / "_" / "agent" / "Vault conventions.md").write_text(
        "## Conventions\n\n### Decision markers\n\n- Marked.\n\n### AI edits\n", encoding="utf-8")
    snap = ctx / "_" / "agent-paths" / "PC.json"
    snap.parent.mkdir(parents=True)

    def repo(folder):
        return {"loads": [{"id": f"file:{folder}/CLAUDE.md", "exists": True,
                           "arrives": "loaded at the start by Claude Code (x)"}],
                "repo": {"root": folder, "agents_md": []}}

    def write(claude_md):
        snap.write_text(json.dumps({
            "format": 2, "machine": "PC", "made": "2026-11-29T10:00:00+01:00", "vault": "D:/vault",
            "home": "C:/Users/me", "hooks": [],
            # unknown: no area lists it; shared: two areas do, at the same depth (`_open_area_vault`).
            "folders": {f: repo(f) for f in ("D:/work/home-repo", "D:/work/unknown", "D:/work/shared")},
            "files": {f"file:{f}/CLAUDE.md": {"text": claude_md}
                      for f in ("D:/work/home-repo", "D:/work/unknown", "D:/work/shared")}}), encoding="utf-8")

    write("This repository is AI-managed.\n")
    managed = await open_area_impl(folder="D:\\work\\home-repo")
    assert managed.area == "area/home" and managed.repo_guide.endswith("\n\nCode.\n")
    assert managed.ai_managed_repos.endswith("\n\n- Commit without asking.\n")
    assert managed.decision_markers.endswith("\n\n### Decision markers\n\n- Marked.\n")   # F444
    fields = list(type(managed).model_fields)
    assert fields.index("area_conventions") < fields.index("repo_guide") < fields.index("ai_managed_repos") \
        < fields.index("decision_markers") < fields.index("main_note_text")
    # Opening no area still hands a repo its guides: none lists the folder (owner, 2026-12-05), or several tie,
    # where the open_area(area=…) the agent is sent to takes no folder.
    for folder, ask in (("D:\\work\\unknown", "Ask the owner which area"), ("D:\\work\\shared", "several areas")):
        unopened = await open_area_impl(folder=folder)
        assert unopened.found is False and ask in unopened.notes[0]
        assert unopened.repo_guide.endswith("\n\nCode.\n")
        assert unopened.ai_managed_repos.endswith("\n\n- Commit without asking.\n")
        assert unopened.decision_markers.endswith("- Marked.\n")

    write("Repo rules.\n")
    plain = await open_area_impl(folder="D:\\work\\home-repo")
    assert plain.repo_guide.endswith("\n\nCode.\n") and plain.ai_managed_repos is None
    assert plain.decision_markers is None   # P656: only ai-managed-repos asks for decision records
    by_name = await open_area_impl(area="home")   # opened by name: no folder, so nothing about a repo
    assert by_name.repo_guide is None and by_name.ai_managed_repos is None and by_name.decision_markers is None


async def _indexed(sessionmaker, path, frontmatter):
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash, file_size, "
            "modified_at) VALUES (NULL, :p, 't', '{}', CAST(:f AS jsonb), 'h', 10, now())"),
            {"p": path, "f": json.dumps(frontmatter)})
        await session.commit()


async def test_open_area_maps_the_areas_folder_from_the_index(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(settings, "private_folder_names", ["* (private)"])
    await _open_area_vault(sessionmaker, ctx)
    home = "projects/Home/"
    await _indexed(sessionmaker, home + "Paint.md", {"description": "Which paint, where."})
    await _indexed(sessionmaker, home + "Bare.md", {})
    await _indexed(sessionmaker, home + "Log/Log.md", {"description": "One note per day."})
    await _indexed(sessionmaker, home + "Log/2026-11-01.md", {"description": "x"})
    await _indexed(sessionmaker, home + "Old/a.md", {"description": 7})
    await _indexed(sessionmaker, home + "Diary (private)/Diary (private).md", {"description": "secret"})
    await _indexed(sessionmaker, "projects/Homeless/Other.md", {"description": "not this area"})

    result = await open_area_impl(area="home")
    assert result.error is None, result.error
    assert result.map == [
        "Bare.md — no description",
        'Paint.md — "Which paint, where."',
        "Diary (private)/ — 1 note, a private folder, so its description is not shown",
        'Log/ — 2 notes — "One note per day."',
        "Old/ — 1 note, no folder note (Old/Old.md)",
        "1 note has no description, so add one when you work on it.",
        "To list a subfolder's notes, call list_notes(folder=\"projects/Home/Log/\"), for example.",
    ]

    monkeypatch.setattr(tools.settings, "list_notes_description_field", "description")
    described = await open_area_impl(area="home")
    assert described.map[-1].startswith("To list a subfolder's notes with their descriptions,")
    listed = await tools.list_notes_impl("projects/Home/Log/")
    assert 'description: "One note per day."' in listed and 'description: "x"' in listed
    hidden = await tools.list_notes_impl(home + "Diary (private)/")
    assert "Diary (private).md" in hidden and "secret" not in hidden


async def test_open_area_has_no_map_without_a_folder_of_its_own(sessionmaker, ctx):
    await _indexed(sessionmaker, "projects/Shed.md", {"area_tag": "area/shed"})
    await _indexed(sessionmaker, "projects/Tools.md", {"description": "Not the shed's."})
    result = await open_area_impl(area="shed")
    assert result.error is None and result.map is None
    assert any("is not its folder's folder note" in n for n in result.notes)



# ── Note writes show the ledger refs on the lines they change ────────────────

RULES = "_/agent/Where agent instructions go.md"


async def _rule_note(sessionmaker, root):
    """Proposals P54 and P80 (accepted, rejected) and a rule note citing them."""
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO ledger_ref_counters (user_id, kind, last_number) VALUES (NULL, 'proposal', 53)"))
        await session.commit()
    p54 = await tools.ledger_add_impl(
        "proposal", "Put agent rules where agents look", area="agent-personnel", status="accepted",
        details={"target": "Where agent instructions go", "proposed_text": "x", "final_text": "y"})
    async with sessionmaker() as session:
        await session.execute(text("UPDATE ledger_ref_counters SET last_number = 79 WHERE kind = 'proposal'"))
        await session.commit()
    p80 = await tools.ledger_add_impl(
        "proposal", "Keep rules in Claude's memory instead", area="agent-personnel", status="rejected",
        details={"target": "Where agent instructions go", "proposed_text": "z"})
    assert (p54.ref, p80.ref) == ("P54", "P80"), (p54, p80)
    (root / "_" / "agent").mkdir(parents=True)
    (root / RULES).write_text(
        "Intro.\n\n- A rule kept only in memory gets forgotten. [P54, P80]\n- Another rule. [P3]\n",
        encoding="utf-8")


async def test_an_edit_lists_the_refs_on_the_lines_it_changes(sessionmaker, ctx):
    await _rule_note(sessionmaker, ctx)
    quirk = await add_quirk("A stale claim", area="home")
    dry = await tools.edit_note_impl(
        RULES, f"- A rule lives in a note. [P54, {quirk.ref}]", find="- A rule kept only in memory gets "
        "forgotten. [P54, P80]", dry_run=True)
    assert dry.startswith("---") and "changed_lines_cite: the lines you changed or removed" in dry
    assert '- P54 (proposal, accepted, updated ' in dry and '): "Put agent rules where agents look"' in dry
    assert '- P80 (proposal, rejected, updated ' in dry
    assert f"cites: refs your new text adds" in dry and f'- {quirk.ref} (quirk, current, tested, updated ' in dry
    assert "- P3" not in dry                                        # its line is untouched

    done = await tools.edit_note_impl(
        RULES, f"- A rule lives in a note. [P54, {quirk.ref}]", find="- A rule kept only in memory gets "
        "forgotten. [P54, P80]")
    assert done.startswith(f"Updated note: {RULES}") and "changed_lines_cite:" in done
    assert "- P3: no such ledger entry." not in done
    unrelated = await tools.edit_note_impl(RULES, "Intro, reworded.", find="Intro.")
    assert "changed_lines_cite" not in unrelated and "cites:" not in unrelated


async def test_create_write_and_delete_report_refs_too(sessionmaker, ctx):
    await _rule_note(sessionmaker, ctx)
    created = await tools.create_note_impl("_/agent/New.md", "- New rule. [P80, F404]\n")
    assert "cites: refs your new text adds" in created and "- F404: no such ledger entry." in created
    assert "changed_lines_cite" not in created
    written = await tools.write_file_impl("_/agent/New.md", "- Rewritten.\n", encoding="text", overwrite=True)
    assert "changed_lines_cite:" in written and "- P80 (proposal, rejected" in written
    unguarded = await tools.delete_note_impl("_/agent/New.md")     # reads nothing, so lists nothing
    assert unguarded.startswith("Soft-deleted:") and "changed_lines_cite" not in unguarded
    from src.services.vault import content_hash_for_bytes
    rules_hash = content_hash_for_bytes((ctx / RULES).read_bytes())
    deleted = await tools.delete_note_impl(RULES, expected_hash=rules_hash)
    assert deleted.startswith("Soft-deleted:") and "- P54 (proposal, accepted" in deleted
    plain = await tools.write_file_impl("notes.txt", "[P54]", encoding="text")
    assert "changed_lines_cite" not in plain and "cites:" not in plain



async def test_note_refs_lists_are_capped_and_unread_text_is_said(sessionmaker, ctx, monkeypatch):
    await _rule_note(sessionmaker, ctx)
    monkeypatch.setattr(tools, "NOTE_REFS_MAX", 1)
    created = await tools.create_note_impl("_/agent/Many.md", "- x [P54, P80, F404]\n")
    assert "- and 2 more" in created
    (ctx / "_" / "agent" / "Latin1.md").write_bytes("- caf\xe9 [P54]\n".encode("latin-1"))
    written = await tools.write_file_impl("_/agent/Latin1.md", "- new [P80]\n", encoding="text", overwrite=True)
    assert "The previous text could not be read" in written and "cites:" in written



# ── Closing the last citing task says what it means for the entry (F51) ─────

async def test_ticking_the_last_citing_task_asks_to_close_the_feedback(sessionmaker, ctx):
    await _task_note(sessionmaker, ctx, "f51.md")
    fb = await tools.ledger_add_impl("feedback", "Ticks leave entries open", area="home",
                                     details={"subtype": "friction"})
    first = await tools.create_task_impl(f"Part one [{fb.ref}]", path="f51.md")
    second = await tools.create_task_impl(f"Part two [{fb.ref}]", path="f51.md")
    one = await tools.set_task_status_impl("f51.md", first.line, first.text, second.content_hash, status="done")
    assert not any("now all done" in n for n in one.notes or [])          # part two is still open
    two = await tools.set_task_status_impl("f51.md", second.line, second.text, one.content_hash, status="done")
    assert len(two.notes) == 1 and two.notes[0].startswith(
        f"{fb.ref}'s tasks are now all done, so close it with ledger_update(ref=\"{fb.ref}\", status=\"handled\", "
        "handled_account=…) saying what was done, unless part of it is still to do")
    again = await tools.set_task_status_impl("f51.md", second.line, two.text, two.content_hash, status="done")
    assert not any("now all done" in n for n in again.notes or [])        # it was already done
    got = (await tools.ledger_get_impl([fb.ref])).entries[0]
    assert got.status == "open"                                           # nothing is closed for the agent


async def test_cancelling_the_last_citing_task_says_undecided_and_a_quirk_gets_one_line(sessionmaker, ctx):
    await _task_note(sessionmaker, ctx, "f51b.md")
    fb = await tools.ledger_add_impl("feedback", "Dropped idea", area="home", details={"subtype": "friction"})
    quirk = await add_quirk("Cap revisited later", area="home")
    task = await tools.create_task_impl(f"When waits are reworked: revisit [{fb.ref}, {quirk.ref}] #when",
                                        path="f51b.md")
    cancelled = await tools.set_task_status_impl("f51b.md", task.line, task.text, task.content_hash,
                                                 status="cancelled")
    assert cancelled.notes == [
        f"{fb.ref}'s tasks are now all cancelled, so no decision on it stands any more, and it stays open, waiting for "
        "the owner's call. Say so to the owner if they don't know.",
        f"{quirk.ref} has no open citing task any more, so nothing is pending on it now, but the quirk itself stays as it is."]
    redone = await tools.set_task_status_impl("f51b.md", task.line, cancelled.text, cancelled.content_hash,
                                              status="done")
    assert any(n.startswith(f"{fb.ref}'s tasks are now all done") for n in redone.notes)


async def test_open_area_flags_feedback_whose_tasks_the_owner_ticked(sessionmaker, ctx):
    await _open_area_vault(sessionmaker, ctx)
    fb = await tools.ledger_add_impl("feedback", "Ticked in Obsidian", area="home", details={"subtype": "friction"})
    other = await tools.ledger_add_impl("feedback", "Still going", area="home", details={"subtype": "friction"})
    with open(ctx / "plans.md", "a", encoding="utf-8") as f:            # ticked by hand, no tool ran
        f.write(f"- [x] #task Fixed it [{fb.ref}] ✅ 2026-11-11\n- [ ] #task Not yet [{other.ref}]\n")
    from src.services.fork_tasks import index as task_index
    await task_index.reindex_note_tasks_now(None, "plans.md", (ctx / "plans.md").read_text(encoding="utf-8"))
    result = await open_area_impl(area="home")
    flag = next(n for n in result.notes if n.startswith("Feedback of this area whose citing tasks are all done"))
    assert f"({fb.ref}, which" in flag and other.ref not in flag and 'status="handled"' in flag


async def test_a_delete_on_done_removal_still_points_to_closing_the_feedback(sessionmaker, ctx):
    """The review's case: the only citing task, with 🏁 delete, disappears when ticked."""
    await _task_note(sessionmaker, ctx, "f51c.md")
    fb = await tools.ledger_add_impl("feedback", "Only one task", area="home", details={"subtype": "friction"})
    task = await tools.create_task_impl(f"Only [{fb.ref}]", path="f51c.md", on_completion="delete")
    done = await tools.set_task_status_impl("f51c.md", task.line, task.text, task.content_hash, status="done")
    assert done.removed is True
    assert any(n.startswith(f"{fb.ref}'s tasks are now all done (the task you ticked was removed by 🏁 delete")
               for n in done.notes or []), done.notes



# ── Bare-name links get the note's full path on the lines a write changes ───

async def test_note_writers_give_bare_name_links_their_full_path(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(plugins, "active", lambda: plugins.load(("kelno_vault",)))   # the link rule is this vault's plugin
    (ctx / "projects" / "Home").mkdir(parents=True)
    (ctx / "projects" / "Home" / "Home.md").write_text("Home\n", encoding="utf-8")
    created = await tools.create_note_impl("links.md", "See [[Home]] and [[Nowhere]].\n")
    assert created.startswith("Created note") and "links_rewritten:" in created
    assert "- line 1: [[Home]] → [[projects/Home/Home|Home]]" in created
    assert "[[Nowhere]] names no indexed note" in created
    # F86: a note on disk the index doesn't have yet is not flagged; a full path to nothing still is.
    (ctx / "projects" / "Fresh").mkdir(parents=True)
    (ctx / "projects" / "Fresh" / "Fresh.md").write_text("Just made\n", encoding="utf-8")
    fresh = await tools.create_note_impl("fresh-links.md", "[[projects/Fresh/Fresh|Fresh]] [[projects/Gone/Gone|g]]\n")
    assert "[[projects/Gone/Gone|g]] names no note" in fresh and "Fresh|Fresh]] names" not in fresh
    assert (ctx / "links.md").read_text(encoding="utf-8").startswith("See [[projects/Home/Home|Home]]")

    (ctx / "kept.md").write_text("Old [[Home]] stays.\n", encoding="utf-8")
    dry = await tools.edit_note_impl("kept.md", "New [[Home#Plan]].", append=True, dry_run=True)
    assert "+New [[projects/Home/Home#Plan|Home > Plan]]." in dry and "would get the note's full path" in dry
    assert "-Old" not in dry                                       # the untouched line stays bare
    written = await tools.write_file_impl("w.md", "[[Home|home]]\n", encoding="text")
    assert "links_rewritten:" in written
    assert (ctx / "w.md").read_text(encoding="utf-8") == "[[projects/Home/Home|home]]\n"

    # A lone-CR note is read line by line: the line the write adds gets the path, the kept one stays bare.
    (ctx / "cr.md").write_bytes(b"Old [[Home]]\r")
    cr = await tools.edit_note_impl("cr.md", "New [[Home]]", append=True)
    assert "links_rewritten:" in cr and "plugin_error" not in cr
    assert (ctx / "cr.md").read_bytes() == b"Old [[Home]]\r\rNew [[projects/Home/Home|Home]]"


# ── Dated note names, where the folder notes declare them ────────────────────

async def _named_folders(sessionmaker, root):
    for folder, value in (("Log", "dated"), ("Reference", "undated")):
        (root / folder).mkdir(exist_ok=True)
        (root / folder / f"{folder}.md").write_text(f"---\nnote_names: {value}\n---\n", encoding="utf-8")
    (root / "Areas" / "Champignons" / "Log").mkdir(parents=True, exist_ok=True)


async def test_a_dated_folder_refuses_a_wrong_name_and_names_the_fix(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(plugins, "active", lambda: plugins.load(("kelno_vault",)))   # this vault's naming rule
    await _named_folders(sessionmaker, ctx)
    wrong = await tools.create_note_impl("Log/2025-10-00 Trip.md", "x\n")
    assert code(_Text(wrong)) == "note_name_date" and not (ctx / "Log" / "2025-10-00 Trip.md").exists()
    assert "Call again with `Log/2025-10-XX Trip.md`" in wrong and "`note_names: dated` in Log/Log.md" in wrong
    mirrored = await tools.create_note_impl("Areas/Champignons/Log/Harvest.md", "x\n")
    assert code(_Text(mirrored)) == "note_name_date"
    assert "which Areas/Champignons/Log follows as a mirror of Log/" in mirrored
    ok = await tools.create_note_impl("Log/2026-11-12 Call.md", "x\n")
    assert ok.startswith("Created note") and "note_name" not in ok
    moved = await tools.move_note_impl("Log/2026-11-12 Call.md", "Log/Call 2026-11-12.md")
    assert code(_Text(moved)) == "note_name_date" and "Call again with `Log/2026-11-12 Call.md`" in moved and "Nothing was moved." in moved
    assert (ctx / "Log" / "2026-11-12 Call.md").exists()
    written = await tools.write_file_impl("Log/notes.md", "x\n", encoding="text")
    assert code(_Text(written)) == "note_name_date"
    folder_note = await tools.edit_note_impl("Log/Log.md", "more", append=True)
    assert folder_note.startswith("Updated note")
    (ctx / "Areas" / "Champignons" / "Log" / "Setup.md").write_text("old\n", encoding="utf-8")
    archived = await tools.move_note_impl("Areas/Champignons/Log/Setup.md", "Archive/Areas/Champignons/Log/Setup.md")
    assert archived.startswith("Moved"), archived                     # archived under its own name: not checked


async def test_an_undated_folder_flags_a_dated_name_and_writes_it(sessionmaker, ctx, monkeypatch):
    monkeypatch.setattr(plugins, "active", lambda: plugins.load(("kelno_vault",)))   # this vault's naming rule
    await _named_folders(sessionmaker, ctx)
    created = await tools.create_note_impl("Reference/2026-11-12 Server.md", "x\n")
    assert created.startswith("Created note")
    assert "note_name: the note was written, but `2026-11-12 Server.md` starts with a date" in created
    assert "`note_names: undated` in Reference/Reference.md" in created
    elsewhere = await tools.create_note_impl("Inbox/whatever.md", "x\n")   # no setting: no check
    assert elsewhere.startswith("Created note") and "note_name" not in elsewhere


class _Text:
    """A string result, shaped for `code()`."""

    def __init__(self, text):
        self.error = text


# ── Rule cases (C): the test battery of rules, tied to them by their proposals ─

CASE = {"outcome": "slip", "expected": "Answer the literal question first, then offer the task.",
        "expected_by": "owner"}


#: The day `add_proposal` adopts its rule unless told otherwise: before any case logged today, so the
#: cases these tests add are "since" the rule (owner's decision, 2026-11-15).
RULE_DAY = "2026-01-01"


async def add_proposal(title, **kw):
    kw.setdefault("status", "adjusted")
    kw.setdefault("observed_on", RULE_DAY)
    kw.setdefault("details", {"target": "Common-rules", "proposed_text": "x", "final_text": "y"})
    result = await tools.ledger_add_impl("proposal", title, **kw)
    assert result.error is None, result.error
    return result


async def add_case(title, rules=None, observed_on=None, **details):
    result = await tools.ledger_add_impl("case", title, details={**CASE, **details}, rules=rules,
                                         body="The owner asked how the bridge works.", observed_on=observed_on)
    assert result.error is None, result.error
    return result


async def test_a_case_is_tied_to_its_rules_and_each_side_shows_the_other(ctx):
    p1 = await add_proposal("Answer the literal question first")
    c1 = await add_case("Answered a how-question with a fix", rules=["P1"],
                        owner_words="je demandais juste comment ça marche", agent_did="Started editing the file.")
    assert (c1.ref, c1.status, c1.rules) == ("C1", "current", ["P1"])
    good = await add_case("Explained first, then offered the change", rules=["p001"], outcome="good")
    case, proposal = (await tools.ledger_get_impl(["C1", p1.ref])).entries
    assert case.details["owner_words"] == "je demandais juste comment ça marche"
    assert case.rules == [{"ref": "P1", "title": "Answer the literal question first", "status": "adjusted",
                           "when": "since"}]
    assert [(c["ref"], c["outcome"]) for c in proposal.cases] == [("C1", "slip"), (good.ref, "good")]
    listed = await tools.ledger_search_impl(rule="P1")
    assert [(e.ref, e.outcome) for e in listed.entries] == [("C2", "good"), ("C1", "slip")]
    assert (await tools.ledger_search_impl(kinds=["case"], query="literal question")).by_words
    assert code(await tools.ledger_search_impl(rule="Q1")) == "invalid_argument"
    assert code(await tools.ledger_search_impl(rule="P9")) == "not_found"


async def test_rules_must_be_proposals_and_only_cases_take_them(ctx):
    q = await add_quirk("Voice drops long calls")
    await add_proposal("Keep replies short")
    both = await tools.ledger_add_impl("case", "x", details=CASE, rules=[q.ref, "P7"])
    assert both.problems and {p["field"] for p in both.problems} == {"rules"}
    assert "is a quirk, not a proposal" in both.error and "P7 not found" in both.error
    on_quirk = await tools.ledger_add_impl("quirk", "y", details={"certainty": "tested"}, rules=["P1"])
    assert code(on_quirk) == "invalid_argument" and "only a case takes rules" in on_quirk.error
    no_expected = await tools.ledger_add_impl("case", "z", details={"outcome": "slip", "expected_by": "agent"})
    assert code(no_expected) == "invalid_argument" and "details.expected" in no_expected.error
    assert (await tools.ledger_search_impl(kinds=["case"], status="any")).entries == []


async def test_the_database_refuses_a_link_to_anything_but_a_proposal(sessionmaker, ctx):
    q = await add_quirk("A quirk")
    p = await add_proposal("A rule")
    c = await add_case("A case")
    ids = {}
    async with sessionmaker() as session:
        for ref in (q.ref, p.ref, c.ref):
            ids[ref] = (await session.execute(text("SELECT id FROM ledger_entries WHERE ref = :r"), {"r": ref})).scalar()
    for case_id, rule_id in ((ids[c.ref], ids[q.ref]), (ids[p.ref], ids[p.ref]), (ids[q.ref], ids[p.ref])):
        async with sessionmaker() as session:
            with pytest.raises(IntegrityError, match="fk_ledger_case_rules"):
                await session.execute(text(
                    f"INSERT INTO ledger_case_rules (user_id, case_id, rule_id) VALUES (NULL, {case_id}, {rule_id})"))
    async with sessionmaker() as session:
        await session.execute(text(
            f"INSERT INTO ledger_case_rules (user_id, case_id, rule_id) VALUES (NULL, {ids[c.ref]}, {ids[p.ref]})"))
        await session.commit()
        with pytest.raises(DBAPIError, match="agent ledger"):
            await session.execute(text("TRUNCATE ledger_case_rules"))


async def test_changing_a_cases_rules_keeps_the_history_and_retired_leaves_the_default_search(ctx):
    await add_proposal("Rule one")
    await add_proposal("Rule two")
    c = await add_case("A case", rules=["P1"])
    moved = await tools.ledger_update_impl(ref=c.ref, expected_revision=1, reason="it tests rule two",
                                           rules_add=["P2"], rules_remove=["P1"])
    assert moved.error is None, moved.error
    assert moved.changed == ["rule +P2", "rule -P1"] and moved.revision == 2
    got = (await tools.ledger_get_impl([c.ref], history=True)).entries[0]
    assert [r["ref"] for r in got.rules] == ["P2"]
    assert got.history[-1]["before"]["rules"] == ["P1"]
    not_on = await tools.ledger_update_impl(ref=c.ref, expected_revision=2, reason="r", rules_remove=["P1"])
    assert code(not_on) == "invalid_argument" and "is not tied to P1" in not_on.error
    on_proposal = await tools.ledger_update_impl(ref="P1", expected_revision=1, reason="r", rules_add=["P2"])
    assert "only a case takes rules" in on_proposal.error
    retired = await tools.ledger_update_impl(ref=c.ref, expected_revision=2, reason="the owner changed their mind",
                                             status="retired")
    assert retired.status == "retired"
    assert (await tools.ledger_search_impl(kinds=["case"])).entries == []
    assert [e.ref for e in (await tools.ledger_search_impl(rule="P2", status="any")).entries] == [c.ref]
    assert (await tools.ledger_get_impl(["P2"])).entries[0].cases[0]["status"] == "retired"


async def test_a_case_write_no_longer_warns_about_repeated_slips(ctx):
    # Owner's decision, 2026-11-16: which rules keep slipping is looked at in
    # the monthly review, not told to whoever logs a case.
    await add_proposal("Answer the literal question first")
    await add_case("Answered with a fix", rules=["P1"])
    second = await add_case("Answered with a fix again", rules=["P1"])
    assert not any("slip" in n for n in second.notes or ()), second.notes
    lone = await add_case("Wrote the ledger entry in French")
    repeat = await add_case("Wrote another ledger entry in French")
    assert not any("no rule" in n for n in repeat.notes or ()), repeat.notes
    tied = await tools.ledger_update_impl(ref=lone.ref, expected_revision=1, reason="covered now", rules_add=["P1"])
    assert tied.error is None, tied.error
    assert not any("slip" in n for n in tied.notes or ()), tied.notes
    assert {e.ref for e in (await tools.ledger_search_impl(rule="P1")).entries} == {"C1", "C2", lone.ref}


async def test_a_note_edit_shows_the_cases_of_the_rules_it_rewords(sessionmaker, ctx):
    await _rule_note(sessionmaker, ctx)
    await add_case("Kept a rule only in memory", rules=["P54"])
    await add_case("Wrote the rule into the note", rules=["P54"], outcome="good")
    dry = await tools.edit_note_impl(
        RULES, "- A rule lives in a note. [P54]", find="- A rule kept only in memory gets forgotten. [P54, P80]",
        dry_run=True)
    # P54 and its cases were logged the same day: before the rule (only dates are kept).
    assert '"Put agent rules where agents look" — current cases: 2; before it: 2 (C1, C2); since: none' in dry
    assert tools.NOTE_CASES_LINE in dry
    p80_line = next(line for line in dry.splitlines() if line.startswith("- P80 "))
    assert "cases" not in p80_line
    other = await tools.edit_note_impl(RULES, "- Another rule, reworded. [P80]", find="- Another rule. [P3]",
                                       dry_run=True)
    assert tools.NOTE_CASES_LINE not in other


async def test_a_task_citing_a_proposal_shows_its_cases_and_a_case_can_be_cited(sessionmaker, ctx):
    await _task_note(sessionmaker, ctx, "cases.md")
    await add_proposal("A rule")
    await add_case("A case", rules=["P1"])
    created = await tools.create_task_impl("Reword the rule [P1, C1]", path="cases.md")
    assert created.error is None, created.error
    by_ref = {r["ref"]: r for r in created.ledger_refs}
    assert by_ref["P1"]["cases"] == {
        "total": 1, "outcomes": {"slip": 1}, "refs": ["C1"],
        "before": {"total": 0, "outcomes": {}, "refs": []},
        "since": {"total": 1, "outcomes": {"slip": 1}, "refs": ["C1"]}}
    assert by_ref["C1"]["kind"] == "case" and by_ref["C1"]["outcome"] == "slip"
    assert (await tools.ledger_get_impl(["C1"])).entries[0].tasks


# ── Before or since the rule (owner's decision, 2026-11-15) ──────────────────

async def test_a_case_on_or_before_its_rules_day_is_before_and_after_it_since(ctx):
    await add_proposal("Answer the literal question first", observed_on="2026-06-01")
    await add_case("Answered with a fix, before the rule", rules=["P1"], observed_on="2026-05-01")
    await add_case("Answered with a fix the day it was adopted", rules=["P1"], observed_on="2026-06-01")
    await add_case("Answered with a fix under the rule", rules=["P1"], observed_on="2026-06-02")
    await add_case("Answered with a fix again", rules=["P1"])
    cases = (await tools.ledger_get_impl(["P1"])).entries[0].cases
    assert [(c["ref"], c["when"]) for c in cases] == [("C1", "before"), ("C2", "before"), ("C3", "since"),
                                                     ("C4", "since")]


async def test_moving_a_case_after_the_rule_by_its_day_makes_it_since(ctx):
    await add_proposal("Answer the literal question first", observed_on="2026-06-01")
    early = await add_case("A slip dated before the rule by mistake", rules=["P1"], observed_on="2026-05-01")
    assert (await tools.ledger_get_impl(["P1"])).entries[0].cases[0]["when"] == "before"
    fixed = await tools.ledger_update_impl(ref=early.ref, expected_revision=1, reason="the date was wrong",
                                           observed_on="2026-07-02")
    assert fixed.error is None, fixed.error
    assert (await tools.ledger_get_impl(["P1"])).entries[0].cases[0]["when"] == "since"


async def test_a_reworded_rule_reads_a_case_as_since_the_old_proposal_and_before_the_new(ctx):
    await add_proposal("Old wording of the rule", observed_on="2026-01-01")
    await add_proposal("New wording of the rule", observed_on="2026-06-01")
    await add_case("A slip under the old wording", rules=["P1", "P2"], observed_on="2026-03-01")
    await add_case("A slip under the new wording", rules=["P1", "P2"], observed_on="2026-07-01")
    await add_case("Kept to the new wording", rules=["P2"], observed_on="2026-07-02", outcome="good")
    case = (await tools.ledger_get_impl(["C1"])).entries[0]
    assert [(r["ref"], r["when"]) for r in case.rules] == [("P1", "since"), ("P2", "before")]
    second = (await tools.ledger_get_impl(["C2"])).entries[0]
    assert [(r["ref"], r["when"]) for r in second.rules] == [("P1", "since"), ("P2", "since")]
    _old, new = (await tools.ledger_get_impl(["P1", "P2"])).entries
    assert [(c["ref"], c["when"]) for c in new.cases] == [("C1", "before"), ("C2", "since"), ("C3", "since")]

    (ctx / "rules.md").write_text("- The rule. [P1, P2]\n", encoding="utf-8")
    dry = await tools.edit_note_impl("rules.md", "- The rule, reworded. [P2]", find="- The rule. [P1, P2]",
                                     dry_run=True)
    lines = {line.split(" ", 2)[1]: line for line in dry.splitlines() if line.startswith("- P")}
    assert lines["P1"].endswith("— current cases: 2; before it: none; since: 2 slip (C1, C2)"), lines["P1"]
    assert lines["P2"].endswith("— current cases: 3; before it: 1 (C1); since: 1 slip, 1 good (C2, C3)"), lines["P2"]


async def test_cases_and_their_rules_import_and_export(sessionmaker, ctx, monkeypatch, tmp_path):
    import argparse

    from scripts import ledger_export, ledger_import

    for module in (ledger_import, ledger_export):
        monkeypatch.setattr(module, "async_session", sessionmaker)
        monkeypatch.setattr(module, "engine", _NoEngine())
    data = {"entries": [
        {"ref": "P41", "status": "adjusted", "title": "Answer first",
         "details": {"target": "t", "proposed_text": "x", "final_text": "y"}},
        {"ref": "C3", "status": "current", "title": "Answered with a fix", "rules": ["P41"],
         "details": {**CASE, "owner_words": "pas une demande", "sources": "examples #4"}},
    ]}
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    await ledger_import.run(argparse.Namespace(file=str(path), user=None, single_user=True, dry_run=False,
                                               skip_area_check=True))
    exported = json.loads(ledger_export.as_json(await ledger_export.collect(
        argparse.Namespace(user=None, single_user=True, history=False))))
    case = next(e for e in exported["entries"] if e["ref"] == "C3")
    assert case["rules"] == ["P41"] and case["details"]["owner_words"] == "pas une demande"
    assert (await add_case("After the import")).ref == "C4"
    markdown = ledger_export.as_markdown(await ledger_export.collect(
        argparse.Namespace(user=None, single_user=True, history=False)))
    assert "## Rule cases" in markdown and "- rules: P41" in markdown
    bad = {"entries": [{"ref": "Q1", "status": "current", "title": "q", "details": {"certainty": "tested"},
                        "rules": ["Q1"]}]}
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ledger_import.ImportError_, match="only a case has rules"):
        await ledger_import.run(argparse.Namespace(file=str(path), user=None, single_user=True, dry_run=True,
                                                   skip_area_check=True))


async def test_changing_rules_names_every_problem_and_refuses_a_ref_in_both_lists(ctx):
    await add_proposal("Rule one")
    await add_proposal("Rule two")
    c = await add_case("A case", rules=["P1"])
    bad = await tools.ledger_update_impl(ref=c.ref, expected_revision=1, reason="r",
                                         rules_add=["P2", "X1"], rules_remove=["Q", "P2", "P9"])
    assert bad.problems, bad.error
    messages = " ".join(p["message"] for p in bad.problems)
    assert "'X1' is not a ledger ref" in messages and "'Q' is not a ledger ref" in messages
    assert "P2 is named in both rules_add and rules_remove" in messages
    assert "is not tied to P2, P9" in messages
    assert (await tools.ledger_get_impl([c.ref])).entries[0].revision == 1


async def test_superseding_a_proposal_with_cases_says_where_they_are(ctx):
    await add_proposal("Old wording of the rule")
    await add_proposal("New wording of the rule")
    await add_case("A case", rules=["P1"])
    await add_case("A good case", rules=["P1"], outcome="good")
    moved = await tools.ledger_update_impl(ref="P1", expected_revision=1, reason="reworded", status="superseded",
                                           superseded_by="P2")
    assert moved.error is None, moved.error
    assert ("P1 has 2 current cases (C1, C2), so tie them to P2 too (ledger_update rules_add on each) if they test "
            "the same rule.") in moved.notes
    assert [r["ref"] for r in (await tools.ledger_get_impl(["C1"])).entries[0].rules] == ["P1"]
    plain = await tools.ledger_update_impl(ref="P2", expected_revision=1, reason="r", status="superseded",
                                           superseded_by="P1")
    assert code(plain) == "invalid_argument"  # P1 is closed: a superseded target is refused, as before


# ── Stored search words (migration 1005) ─────────────────────────────────────

async def _words(sessionmaker) -> dict[int, tuple[int, str]]:
    async with sessionmaker() as session:
        return {r.entry_id: (r.revision, r.configs) for r in (await session.execute(text(
            "SELECT entry_id, revision, configs FROM ledger_entry_words"))).all()}


async def _set_words(sessionmaker, statement: str) -> None:
    async with sessionmaker() as session:
        await session.execute(text(statement))
        await session.commit()


async def test_writes_store_their_words_at_the_new_revision(sessionmaker, ctx):
    added = await add_quirk("Stored words for a quirk")
    entry = await _entry(sessionmaker, added.ref)
    assert await _words(sessionmaker) == {entry.id: (1, ledger.words_configs())}
    await tools.ledger_update_impl(ref=added.ref, expected_revision=1, reason="r", body="Pelican sightings.")
    assert (await _words(sessionmaker))[entry.id] == (2, ledger.words_configs())
    found = await tools.ledger_search_impl(query="pelican", mode="words")
    assert [e.ref for e in found.by_words] == [added.ref]


async def test_a_current_stored_row_is_what_the_search_reads_and_an_outdated_one_is_not(sessionmaker, ctx):
    added = await add_quirk("Ordinary title")
    # Planted words, at the entry's revision: the search finds the entry by them.
    await _set_words(sessionmaker, "UPDATE ledger_entry_words SET words = to_tsvector('simple', 'zanzibar')")
    planted = await tools.ledger_search_impl(query="zanzibar", mode="words")
    assert [e.ref for e in planted.by_words] == [added.ref]
    # One revision behind: ignored, the entry's own words computed instead.
    await _set_words(sessionmaker, "UPDATE ledger_entry_words SET revision = revision - 1")
    assert not (await tools.ledger_search_impl(query="zanzibar", mode="words")).by_words
    ordinary = await tools.ledger_search_impl(query="ordinary", mode="words")
    assert [e.ref for e in ordinary.by_words] == [added.ref]


async def test_the_sweep_stores_missing_words_and_those_of_other_configs(sessionmaker, ctx, monkeypatch):
    await add_quirk("First pelican")
    second = await add_quirk("Second heron")
    await _set_words(sessionmaker, "DELETE FROM ledger_entry_words")
    # Without stored words the search is still right, only slower.
    found = await tools.ledger_search_impl(query="heron", mode="words")
    assert [e.ref for e in found.by_words] == [second.ref]
    await ledger_embed.sweep(None, indexer.EmbedBudget(), indexer.EmbedPassResult(), "", lambda: False)
    assert {configs for _rev, configs in (await _words(sessionmaker)).values()} == {ledger.words_configs()}
    assert len(await _words(sessionmaker)) == 2

    monkeypatch.setattr(settings, "fts_configs", ["simple", *settings.fts_configs])
    found = await tools.ledger_search_impl(query="heron", mode="words")
    assert [e.ref for e in found.by_words] == [second.ref]
    # Paused, the sweep leaves them; then it stores them under the new configs.
    await ledger_embed.sweep(None, indexer.EmbedBudget(), indexer.EmbedPassResult(), "", lambda: True)
    assert ledger.words_configs() not in {c for _r, c in (await _words(sessionmaker)).values()}
    await ledger_embed.sweep(None, indexer.EmbedBudget(), indexer.EmbedPassResult(), "", lambda: False)
    assert {c for _r, c in (await _words(sessionmaker)).values()} == {ledger.words_configs()}


async def test_stored_and_computed_words_rank_alike(sessionmaker, ctx):
    for title, body in (("Browser extension needed for Chrome", "browser chrome browser"),
                        ("Chrome crashes on voice", "a browser once"), ("Voice only", "nothing about it")):
        await add_quirk(title, body=body)

    async def ranks():
        async with sessionmaker() as session:
            rows = (await session.execute(ledger.words_hits(
                (LedgerEntry.id, LedgerEntry.ref), (), ledger.tsquery_for("browser chrome", any_word=True), 10,
            ))).all()
        return [(r.ref, r.rank) for r in rows]

    stored = await ranks()
    await _set_words(sessionmaker, "DELETE FROM ledger_entry_words")
    computed = await ranks()
    assert len(stored) == 2 and stored == computed


async def test_words_are_computed_on_the_spot_only_for_the_entries_lacking_stored_ones(sessionmaker, ctx):
    # PostgreSQL would otherwise test `doc @@ query` on every entry before dropping those with stored words,
    # and so compute every entry's words on every search and add.
    for title in ("Heron by the lake", "Pelican on the shore", "Heron again"):
        await add_quirk(title)

    async def plan() -> str:
        async with sessionmaker() as session:
            return await _harness.explain(session, ledger.words_hits(
                (LedgerEntry.id, LedgerEntry.ref), (), ledger.tsquery_for("heron"), 10), "ANALYZE, VERBOSE, COSTS OFF")

    def computed(text_: str) -> list[int]:
        """How many rows each plan node computing words handed on."""
        lines = text_.splitlines()
        return [int(re.search(r"rows=(\d+)", lines[i - 1])[1]) for i, line in enumerate(lines)
                if "to_tsvector" in line and line.strip().startswith("Output:") and "rows=" in lines[i - 1]
                and "Subquery Scan" not in lines[i - 1]]

    stored = await plan()
    assert not re.search(r"Filter:.*to_tsvector", stored), stored
    assert computed(stored) and set(computed(stored)) == {0}, stored
    await _set_words(sessionmaker, "DELETE FROM ledger_entry_words WHERE entry_id = "
                                   "(SELECT min(id) FROM ledger_entries)")
    one_missing = await plan()
    assert not re.search(r"Filter:.*to_tsvector", one_missing), one_missing
    assert set(computed(one_missing)) == {1}, one_missing


async def test_common_words_alone_make_no_entry_similar(ctx, monkeypatch):
    # Each config drops only its own language's stop words, so "the" matched every English entry through French.
    monkeypatch.setattr(settings, "fts_configs", ["simple", "french", "english"])
    await add_quirk("The lamp from the hall", body="It was there with the others.")
    heron = await add_quirk("Heron", body="Seen once.")
    added = await add_quirk("The heron from the lake")
    assert [s["ref"] for s in added.similar] == [heron.ref]
    added = await add_quirk("The pelican from the lagoon")
    assert added.similar is None
    found = await tools.ledger_search_impl(query="the zeppelin from the heron", mode="words")
    assert heron.ref in [e.ref for e in found.by_words] and "Q1" not in [e.ref for e in found.by_words]


async def test_a_title_of_common_words_only_still_finds_its_like(ctx, monkeypatch):
    monkeypatch.setattr(settings, "fts_configs", ["simple", "french", "english"])
    old = await add_quirk("What is this about")
    added = await add_quirk("What about this")
    assert [s["ref"] for s in added.similar] == [old.ref]


async def test_an_older_revision_never_overwrites_newer_stored_words(sessionmaker, ctx):
    added = await add_quirk("Kestrel")
    entry = await _entry(sessionmaker, added.ref)
    await tools.ledger_update_impl(ref=added.ref, expected_revision=1, reason="r", body="Owl.")
    # A sweep that read the entry before the update stores what it read: refused.
    await _set_words(sessionmaker, "UPDATE ledger_entry_words SET revision = 3")
    async with sessionmaker() as session:
        await ledger.store_words(session, [entry.id])
        await session.commit()
    assert (await _words(sessionmaker))[entry.id][0] == 3


async def test_an_add_whose_similar_read_fails_is_still_written_and_says_so(sessionmaker, ctx, monkeypatch):
    async def broken(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(ledger, "similar_entries", broken)
    result = await add_quirk("Written anyway", area="home")
    assert result.ref == "Q1" and result.similar is None
    assert any("could not be read" in n for n in result.notes)
    assert not any("No active entry shares words" in n for n in result.notes)
    assert (await _entry(sessionmaker, "Q1")).title == "Written anyway"


async def test_a_refused_search_sends_nothing_to_the_provider(ctx, monkeypatch):
    calls = []

    async def counted(text_, **_kw):
        calls.append(text_)
        return [0.0] * DIM

    monkeypatch.setattr(ledger_embed, "get_embedding", counted)
    result = await tools.ledger_search_impl(query="anything", area="no-such-area")
    assert code(result) == "invalid_argument"
    await asyncio.sleep(0)
    assert calls == []


# ── A new area's main note, on disk before the index has it (F50) ─────────────

async def test_a_main_note_the_index_lacks_is_read_from_disk(ctx):
    (ctx / "projects" / "New area").mkdir(parents=True)
    (ctx / "projects" / "New area" / "New area.md").write_text(
        "---\narea_tag: area/new-area\ndescription: Just made.\n---\nBody\n", encoding="utf-8")
    # Not indexed (the fixture's index holds two areas): the ledger and the task tools read it from disk.
    added = await add_quirk("Seen in a new area", area="new-area")
    assert (await tools.ledger_get_impl([added.ref])).entries[0].area == "area/new-area"
    (ctx / "t.md").write_text("Tasks\n", encoding="utf-8")
    created = await tools.create_task_impl("First step", path="t.md", areas=["New area"])
    assert created.error is None, created.error
    assert "#area/new-area" in created.text
    listed = await tools.fork_list_tasks_impl(area="new-area")
    assert listed.error is None and "tags include #area/new-area" in listed.query
    opened = await kelno_open_area.open_area_impl(area="new-area")
    assert opened.found and opened.main_note == "projects/New area/New area.md"

    # Still unknown: the refusal says the disk was read too, and the tool's way around a lagging index.
    refused = await tools.create_task_impl("Second step", path="t.md", areas=["newer-area"])
    assert "were read from disk too" in refused.error and "areas=[] and write #area/<slug>" in refused.error


async def test_a_topic_merged_again_still_leads_to_its_entries(ctx):
    for slug in ("relay", "bridge", "voice"):
        assert (await tools.ledger_topic_edit_impl("create", slug, "r", kind="system", description="d")).error is None
    q = await add_quirk("Relay drops", topics=["relay"])
    for slug, into in (("relay", "bridge"), ("bridge", "voice")):
        assert (await tools.ledger_topic_edit_impl("merge", slug, "same thing", into=into)).error is None
    by_first_name = await tools.ledger_search_impl(topics=["relay"])
    assert [e.ref for e in by_first_name.entries] == [q.ref]
    # The refusal names a topic the next call can use, not another merged one.
    refused = await tools.ledger_add_impl("quirk", "x", topics=["relay"], details={"certainty": "tested"})
    assert "relay (merged into voice)" in refused.error, refused.error


async def test_a_line_flagged_twice_keeps_both_reasons(ctx):
    """An agent resolving the line must see every reason to doubt it, not only the last."""
    a, b = await add_quirk("Alpha"), await add_quirk("Beta")
    made = await tools.ledger_digest_edit_impl("v", "r", [
        {"op": "create", "layout": "list", "title": "V", "description": "d"},
        {"op": "add", "text": "A line", "sources": [a.ref, b.ref]}])
    assert made.error is None, made.error
    await tools.ledger_update_impl(ref=a.ref, expected_revision=1, reason="alpha is false", append="No longer.")
    await tools.ledger_update_impl(ref=b.ref, expected_revision=1, reason="typo", title="Beta!")
    line = (await tools.ledger_digest_impl("v", with_ids=True)).lines[0]
    assert line["review_reason"] == f"{a.ref} changed: alpha is false; {b.ref} changed: typo"
    # At the cap, the newest reason is whole.
    long = "x" * (ledger.REASON_MAX - 20)
    for revision, reason in ((2, long), (3, "the newest")):
        await tools.ledger_update_impl(ref=b.ref, expected_revision=revision, reason=reason, title=f"Beta {revision}")
    line = (await tools.ledger_digest_impl("v", with_ids=True)).lines[0]
    assert len(line["review_reason"]) == ledger.REASON_MAX
    assert line["review_reason"].endswith(f"…; {b.ref} changed: the newest")


async def test_every_word_of_a_long_title_counts_towards_similar_entries(ctx):
    old = await add_quirk("Syncthing conflict files")
    long = "When the agent asks for the page with the old link and the user is away, a Syncthing conflict stays"
    added = await add_quirk(long)
    assert [s["ref"] for s in added.similar or ()] == [old.ref], added.notes


async def test_cited_by_quotes_the_citing_line_below_a_unicode_line_separator(sessionmaker, ctx):
    q = await add_quirk("Alpha")
    text_ = f"Pasted text\nAnother line\nThe citing line [{q.ref}]\n"
    (ctx / "n.md").write_text(text_, encoding="utf-8")
    async with sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO notes_metadata (user_id, file_path, title, tags, frontmatter, content_hash, content_tsvector) "
            "VALUES (NULL, 'n.md', 'n', '{}', '{}', 'h', to_tsvector('simple', :c))"), {"c": text_})
        await session.commit()
    changed = await tools.ledger_update_impl(ref=q.ref, expected_revision=1, reason="r", title="Alpha two")
    assert changed.cited_by["notes"] == [{"ref": "n.md:3", "text": f"The citing line [{q.ref}]"}]


async def test_a_long_history_is_read_whole_in_several_calls(ctx, monkeypatch):
    monkeypatch.setattr(tools.settings, "max_read_response_chars", 5_000)
    q = await add_quirk("Alpha")
    for revision in range(1, 7):
        changed = await tools.ledger_update_impl(ref=q.ref, expected_revision=revision, reason="r",
                                                 body=f"{revision} " + "x" * 1_000)
        assert changed.error is None, changed.error
    seen, before = [], None
    while True:
        got = await tools.ledger_get_impl([q.ref], history=True, history_before=before)
        page = [v["revision"] for v in got.entries[0].history]
        assert page and len(seen) < 6, "each call reaches further back"
        seen = page + seen
        if not got.notes:
            break
        assert f"history_before={page[0]}" in got.notes[0], got.notes
        before = page[0]
    assert seen == [1, 2, 3, 4, 5, 6]
    # One version larger than the cap still comes, so the reading never stalls.
    monkeypatch.setattr(tools.settings, "max_read_response_chars", 1_000)
    got = await tools.ledger_get_impl([q.ref], history=True)
    assert [v["revision"] for v in got.entries[0].history] == [6]


async def test_a_closed_entry_holding_every_word_is_named_when_no_active_one_does(ctx):
    """An agent looking for a duplicate must not read "no entry" when one is only closed."""
    closed = await add_quirk("Homepie brightness preset")
    await tools.ledger_update_impl(ref=closed.ref, expected_revision=1, reason="fixed", status="stale")
    near = await add_quirk("Brightness ignored below 5%")
    result = await tools.ledger_search_impl(query="Homepie brightness preset", mode="words")
    assert [e.ref for e in result.by_words] == [near.ref]
    assert any(f"{closed.ref} (stale)" in n for n in result.notes), result.notes
    # Also with nothing to list.
    alone = await tools.ledger_search_impl(query="Homepie preset", mode="words")
    assert not alone.by_words and any(f"{closed.ref} (stale)" in n for n in alone.notes), alone.notes


async def test_an_empty_row_takes_a_list_lines_lead_word_off_and_a_matrix_refuses_it(ctx):
    made = await tools.ledger_digest_edit_impl("v", "r", [
        {"op": "create", "layout": "list", "title": "V", "description": "d"},
        {"op": "add", "text": "A line", "row": "Lead"}])
    line = made.applied[1]["line"]
    done = await tools.ledger_digest_edit_impl("v", "r", [
        {"op": "replace", "line": line, "expected_revision": 1, "row": ""}])
    assert done.error is None, done.error
    assert "\n- A line (unsourced)" in (await tools.ledger_digest_impl("v")).markdown
    made = await tools.ledger_digest_edit_impl("m", "r", [
        {"op": "create", "layout": "matrix", "title": "M", "description": "d", "columns": ["A"]},
        {"op": "add", "text": "A cell", "row": "R", "column": "A"}])
    refused = await tools.ledger_digest_edit_impl("m", "r", [
        {"op": "replace", "line": made.applied[1]["line"], "expected_revision": 1, "row": ""}])
    assert code(refused) == "invalid_argument" and "row is required" in refused.error


async def test_a_removed_entrys_ref_is_not_reused_after_an_export_and_import(sessionmaker, ctx, monkeypatch, tmp_path):
    import argparse

    from scripts import ledger_export, ledger_import

    for module in (ledger_import, ledger_export):
        monkeypatch.setattr(module, "async_session", sessionmaker)
        monkeypatch.setattr(module, "engine", _NoEngine())
    await add_quirk("Kept")
    removed = await add_quirk("Removed by the owner")
    async with sessionmaker() as session:
        await session.execute(text("SET LOCAL ledger.allow_delete = 'on'"))
        await session.execute(text("DELETE FROM ledger_entries WHERE ref = :r"), {"r": removed.ref})
        await session.commit()
    path = tmp_path / "ledger.json"
    path.write_text(ledger_export.as_json(await ledger_export.collect(
        argparse.Namespace(user=None, single_user=True, history=False))), encoding="utf-8")
    await wipe(sessionmaker)
    args = argparse.Namespace(file=str(path), user=None, single_user=True, dry_run=False, skip_area_check=True)
    await ledger_import.run(args)
    assert (await add_quirk("After the import")).ref == "Q3"
    path.write_text(json.dumps({"counters": {"quirks": 3}}), encoding="utf-8")
    with pytest.raises(ledger_import.ImportError_, match="counters"):
        await ledger_import.run(args)


async def test_words_joined_by_a_slash_are_found_one_by_one(ctx):
    q = await add_quirk("ledger_add/ledger_update refuse a tab")
    for query in ("ledger_update", "ledger_add/ledger_update"):
        assert [e.ref for e in (await tools.ledger_search_impl(query=query, mode="words")).by_words] == [q.ref], query


async def test_reembed_leaves_no_ledger_vector_of_the_previous_configuration(sessionmaker, ctx, monkeypatch):
    from src.control_panel import routes
    from src.services.index_state import KEY_EMBEDDING_FINGERPRINT, embedding_fingerprint, get_state, set_state

    await add_quirk("An entry")
    await embed_all(sessionmaker)
    async with sessionmaker() as s:   # those vectors were built under another configuration
        await set_state(s, KEY_EMBEDDING_FINGERPRINT, '{"model":"previous"}'); await s.commit()
    monkeypatch.setattr(routes, "async_session", sessionmaker)
    monkeypatch.setattr(routes, "_spawn", lambda c: c.close())
    async with sessionmaker() as s:
        r = await routes.trigger_reembed(token=routes._reembed_serializer().dumps("x"), request=None, session=s, user=object())
    assert r.status_code == 303
    async with sessionmaker() as s:
        assert await get_state(s, KEY_EMBEDDING_FINGERPRINT) == embedding_fingerprint()
        trusted = (await s.execute(text("SELECT count(*) FROM ledger_entries WHERE embedded_hash = content_hash"))).scalar()
        vectors = (await s.execute(text("SELECT count(*) FROM ledger_embeddings"))).scalar()
    assert (trusted, vectors) == (0, 0)
