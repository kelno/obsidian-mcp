"""Every registered tool stays within its class's connection multiplier (#188 D2).

`pool_budget.CLASS_CONNECTIONS` lets the pool budget count one connection per
admitted non-write tool instead of two. That is only sound if no tool path
overlaps sessions. This test invokes **every** registered tool through
`_tracked` against real PostgreSQL, one at a time, and asserts its measured
checkout peak is at most `CLASS_CONNECTIONS[class]`.

The meter counts every checkout the call causes: the quota gate's, the body's
and the usage writer's. The writer runs after the body under its own permit,
so sequential checkouts never raise the peak; a tool whose sessions *overlap*
does. Two figures are checked: the per-task peak the design names, and the
engine-wide peak while the tool runs alone, which also catches a session a
tool opens from a sub-task.

A tool measuring above its multiplier is a stop-and-report, never a test edit:
raise the class multiplier in `pool_budget.py` in the same change.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import _harness
import src.database as database
from src.auth.session import current_principal, current_user_id, current_vault_root
from src.config import Settings, settings
from src import plugins
from src.mcp_server import auth, tools
from src.models.db import APIKey, NoteEmbedding, NoteLink, NoteMetadata, User
from src.services import concurrency, ledger_embed, quotas, rate_limits, transfer, vault_overlap
from src.services import embeddings as embeddings_service
from src.services.pool_budget import CLASS_CONNECTIONS, POOL_OVERFLOW, POOL_SIZE
from src.services.usage_stats import PRE_BODY_REFUSAL_BINDS, pre_body_refusal_sql

pytestmark = [_harness.requires_pgvector, pytest.mark.asyncio(loop_scope='module')]

DIM = 8
UNIT = [1.0] + [0.0] * (DIM - 1)


@dataclass
class Meter:
    active: int = 0
    peak: int = 0
    by_task: Counter = field(default_factory=Counter)
    task_peaks: Counter = field(default_factory=Counter)

    def checkout(self, connection, record, proxy):
        owner = asyncio.current_task()
        record.info['_188_owner'] = owner
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.by_task[owner] += 1
        self.task_peaks[owner] = max(self.task_peaks[owner], self.by_task[owner])

    def checkin(self, connection, record):
        self.active -= 1
        self.by_task[record.info.pop('_188_owner')] -= 1

    def reset(self):
        assert self.active == 0
        self.peak = 0
        self.by_task.clear()
        self.task_peaks.clear()


@pytest.fixture(scope='module')
def migrated_url():
    yield from _harness.throwaway_database('checkout_peaks_188', DIM)


@pytest_asyncio.fixture(scope='module', loop_scope='module')
async def engine(migrated_url):
    meter = Meter()
    eng = create_async_engine(migrated_url, pool_size=POOL_SIZE,
                              max_overflow=POOL_OVERFLOW, pool_timeout=3)
    event.listen(eng.sync_engine, 'checkout', meter.checkout)
    event.listen(eng.sync_engine, 'checkin', meter.checkin)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    yield SimpleNamespace(maker=maker, meter=meter)
    await eng.dispose()


@pytest_asyncio.fixture(loop_scope='module')
async def env(engine, monkeypatch, tmp_path):
    maker, meter = engine.maker, engine.meter
    root = tmp_path / 'vault'
    root.mkdir()
    (root / 'a.md').write_text('# A\n\nquartzite links to [[b]]\n')
    (root / 'b.md').write_text('---\nstatus: open\n---\n# B\n\nquartzite body\n')
    (root / 'lonely.md').write_text('# Lonely\n')
    (root / 'f.bin').write_bytes(b'\x00\x01binary')
    async with maker() as session:
        # The cascade reaches the agent ledger, whose triggers refuse TRUNCATE without the switch.
        await session.execute(text("SET LOCAL ledger.allow_delete = 'on'"))
        await session.execute(text(
            'TRUNCATE users, api_keys, quota_counters, usage_logs, notes_metadata, '
            'note_embeddings, note_links, transfer_tokens CASCADE'))
        user = User(username='peaks-fixture', password_hash='unused', is_active=True,
                    vault_path=str(root))
        session.add(user)
        await session.flush()
        key = APIKey(user_id=user.id, name='peaks', key_hash=auth.hash_key('omcp_peaks_188'),
                     key_prefix='omcp_peaks', permission='readwrite', is_active=True,
                     daily_request_limit=1000)
        session.add(key)
        await session.flush()
        ids = {}
        for path, tags in (('a.md', ['alpha']), ('b.md', ['beta']), ('lonely.md', [])):
            note = NoteMetadata(user_id=user.id, file_path=path,
                                title=path.removesuffix('.md'), tags=tags,
                                frontmatter={'status': 'open'}, content_hash=path)
            session.add(note)
            await session.flush()
            ids[path] = note.id
            session.add(NoteEmbedding(note_id=note.id, chunk_index=0,
                                      chunk_text=f'quartzite chunk of {path}',
                                      embedding=list(UNIT)))
        session.add(NoteLink(source_note_id=ids['a.md'], target_path='b',
                             target_note_id=ids['b.md'], link_text='b', kind='wikilink',
                             position=0))
        await session.execute(text(
            "UPDATE notes_metadata SET content_tsvector = to_tsvector('english', 'quartzite')"))
        await session.commit()
        uid, kid = user.id, key.id

    for module in (database, auth, tools, quotas):
        monkeypatch.setattr(module, 'async_session', maker)
    monkeypatch.setattr(embeddings_service, 'async_session', maker, raising=False)

    async def fake_embedding(_text, **_kw):
        return list(UNIT)
    monkeypatch.setattr(embeddings_service, 'get_embedding', fake_embedding)
    # The agent ledger: its query embedding is imported by name, and the
    # background embed queue is off so a worker's connection cannot count
    # against the tool that queued it (the sweep embeds; it is not a tool).
    monkeypatch.setattr(ledger_embed, 'get_embedding', fake_embedding)
    monkeypatch.setattr(ledger_embed, 'enqueue', lambda _entry_id: False)

    @asynccontextmanager
    async def fetched(*args, **kwargs):
        async def chunks():
            yield b'imported bytes'
        yield SimpleNamespace(chunks=chunks(), final_url='https://fixture.example/source',
                              content_type='text/plain; charset=utf-8')
    monkeypatch.setattr(transfer, 'fetch_url_guarded', fetched)
    monkeypatch.setattr(settings, '_public_origin_explicit', True)
    monkeypatch.setattr(settings, 'base_url', 'https://fixture.example')
    monkeypatch.setattr(settings, 'multi_user_mode', True)
    monkeypatch.setattr(settings, 'mcp_sandbox_mode', False)
    monkeypatch.setattr(settings, 'vault_path', str(root))
    monkeypatch.setattr(settings, 'vault_allow_named_staging_fallback', True)
    monkeypatch.setattr(tools, '_bucket_admission', lambda write: None)
    vault_overlap.publish_synthetic_snapshot()
    rate_limits.reset_state_for_tests()
    controller = concurrency.Controller(Settings(
        _env_file=None, secret_key='issue-188-test-secret-only-0123456789abcdef',
        mcp_concurrency_mode='enforce'))
    monkeypatch.setattr(concurrency, '_controller', controller)
    meter.reset()
    yield SimpleNamespace(maker=maker, meter=meter, uid=uid, kid=kid, root=root,
                          controller=controller)
    controller.shutdown(close_writers=True)
    rate_limits.reset_state_for_tests()
    assert meter.active == 0, 'a tool left a real database connection checked out'


@contextmanager
def identity(env):
    values = ((current_principal, ('api_key', env.kid)), (current_user_id, env.uid),
              (current_vault_root, (env.uid, env.root)),
              (auth.current_permission, 'readwrite'), (auth.current_api_key_id, env.kid),
              (auth.current_oauth_token_id, None), (auth.current_daily_request_limit, 1000))
    tokens = [(var, var.set(value)) for var, value in values]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


PEAKS_EVENT = 'patipa_shared_by_owner/peaks.ics'


@contextmanager
def _calendar(monkeypatch):
    """A stand-in calendar server and settings for the `caldav` plugin's tools, which use no database of their own.

    This module's fixture runs multi-user for the vault tools, a mode the calendar tools refuse; the
    refusal is waved here so their calls do real work.
    """
    from src.plugins.caldav import client as caldav_client, config as caldav_config
    from tests import _caldav_fake

    fake = _caldav_fake.nextcloud_like()
    fake.put_object('patipa_shared_by_owner', 'peaks.ics',
                    _caldav_fake.event_text('peaks-1', 'peaks', '20261118T100000', '20261118T110000'))
    cfg = caldav_config.CalDavSettings(_env_file=None, url=_caldav_fake.BASE + _caldav_fake.ROOT,
                                       username=_caldav_fake.USER, password=_caldav_fake.PASSWORD,
                                       timezone='Europe/Brussels')
    real_problems = caldav_config.problems
    monkeypatch.setattr(caldav_config, 'current', lambda: cfg)
    monkeypatch.setattr(caldav_config, 'problems', lambda c: [p for p in real_problems(c) if 'MULTI_USER_MODE' not in p])
    caldav_client.forget_server_state()
    try:
        with _caldav_fake.serving(fake):
            yield fake
    finally:
        caldav_client.forget_server_state()


PEAKS_OWNER = 'owner@proton.me'
# The stand-in's UIDVALIDITY of INBOX and Drafts, and the UIDs the fixture's two emails and the draft get.
PEAKS_EMAIL = f'{PEAKS_OWNER}/INBOX/1000/1'
PEAKS_EMAIL_2 = f'{PEAKS_OWNER}/INBOX/1000/2'
PEAKS_DRAFT = f'{PEAKS_OWNER}/Drafts/1003/3'


@contextmanager
def _mail(monkeypatch):
    """A stand-in mail server (IMAP and SMTP) and settings for the `mail` plugin's tools, which use no database of
    their own. Multi-user mode is waved as for the calendar tools (`_calendar`)."""
    import datetime as dt

    from src.plugins.mail import config as mail_config
    from tests import _imap_fake

    store = _imap_fake.Store()
    for subject in ('peaks one', 'peaks two'):
        store.add(PEAKS_OWNER, _imap_fake.Mail('INBOX', 'Shop <s@shop.example>', [PEAKS_OWNER], subject, 'quartzite',
                                               dt.datetime(2026, 11, 18, 10, tzinfo=dt.timezone.utc),
                                               attachments=[('a.txt', 'text/plain', b'peaks')]))
    real_problems = mail_config.problems
    with _imap_fake.serving(store) as (imap_port, smtp_port):
        cfg = mail_config.MailSettings(_env_file=None, imap_host='127.0.0.1', imap_port=imap_port,
                                       smtp_port=smtp_port, security='none', timeout_seconds=10,
                                       accounts=[{'login': PEAKS_OWNER,
                                                  'password': _imap_fake.PASSWORDS[PEAKS_OWNER]}])
        monkeypatch.setattr(mail_config, 'current', lambda: cfg)
        monkeypatch.setattr(mail_config, 'problems',
                            lambda c: [p for p in real_problems(c) if 'MULTI_USER_MODE' not in p])
        yield store


def _upload_id(text_):
    match = re.search(r'upload_id\W+([A-Za-z0-9_-]{22})', text_)
    return match.group(1) if match else 'A' * 22


# (registered tool name, impl, args) in an order where each call's fixture
# exists: create → edit → frontmatter → move → delete, and so on.
CALLS = [
    ('keyword_search', 'search_notes_impl', lambda s: (('quartzite',), {'limit': 5})),
    ('semantic_search', 'semantic_search_impl', lambda s: (('anything',), {'limit': 5})),
    ('read_note', 'read_note_impl', lambda s: (('a.md',), {})),
    ('read_notes', 'read_notes_impl', lambda s: ((['a.md'],), {})),
    ('list_notes', 'list_notes_impl', lambda s: ((), {})),
    ('get_tags', 'get_tags_impl', lambda s: ((), {})),
    ('get_recent', 'get_recent_impl', lambda s: ((), {})),
    ('get_vault_guide', 'get_vault_guide_impl', lambda s: ((), {})),
    ('get_backlinks', 'get_backlinks_impl', lambda s: (('b.md',), {})),
    ('get_links', 'get_links_impl', lambda s: (('a.md',), {})),
    ('get_neighborhood', 'get_neighborhood_impl', lambda s: (('a.md',), {})),
    ('find_related', 'find_related_impl', lambda s: (('a.md',), {})),
    ('find_orphans', 'find_orphans_impl', lambda s: ((), {})),
    ('upstream_list_tasks', 'list_tasks_impl', lambda s: ((), {})),  # #350, renamed in the fork
    ('get_changes', 'get_changes_impl', lambda s: (('ev:0',), {})),  # #351
    ('hybrid_search', 'hybrid_search_impl', lambda s: (('quartzite',), {'limit': 5})),  # #354
    ('create_note', 'create_note_impl', lambda s: (('new.md', 'first\n'), {})),
    # #428: the task tools, on the note `create_note` just wrote; each write
    # takes the id the previous call's response returned.
    ('add_task', 'add_task_impl', lambda s: (('new.md', 'water plants'), {})),
    ('complete_task', 'complete_task_impl', lambda s: (('new.md', _task_id(s['add_task'])), {})),
    ('update_task', 'update_task_impl',
     lambda s: (('new.md', _task_id(s['complete_task'])), {'priority': 'high'})),
    # #430: move the task just updated into `a.md` (two publications).
    ('upstream_move_task', 'move_task_impl',
     lambda s: (('new.md', _task_id(s['update_task']), 'a.md'), {})),
    ('task_agenda', 'task_agenda_impl', lambda s: ((), {})),
    ('edit_note', 'edit_note_impl', lambda s: (('new.md', 'second\n'), {})),
    ('set_frontmatter', 'set_frontmatter_impl',
     lambda s: (('new.md',), {'updates': {'status': 'done'}})),
    ('move_note', 'move_note_impl', lambda s: (('new.md', 'moved.md'), {})),
    ('delete_note', 'delete_note_impl', lambda s: (('moved.md',), {'permanent': True})),
    ('read_file', 'read_file_impl', lambda s: (('f.bin',), {})),
    ('write_file', 'write_file_impl',
     lambda s: (('g.bin', base64.b64encode(b'raw bytes').decode()), {})),
    ('list_files', 'list_files_impl', lambda s: ((), {})),
    ('move_file', 'move_file_impl', lambda s: (('g.bin', 'gdir/g2.bin'), {})),
    ('delete_file', 'delete_file_impl', lambda s: (('gdir/g2.bin',), {'permanent': True})),
    ('delete_folder', 'delete_folder_impl', lambda s: (('gdir',), {})),
    ('request_upload', 'request_upload_impl', lambda s: (('up.bin',), {})),
    ('check_upload', 'check_upload_impl', lambda s: ((_upload_id(s['request_upload']),), {})),
    ('request_download', 'request_download_impl', lambda s: (('f.bin',), {})),
    ('import_from_url', 'import_from_url_impl',
     lambda s: (('https://fixture.example/source', 'import.bin'), {})),
    ('fetch_page', 'fetch_page_impl', lambda s: (('https://fixture.example/source',), {})),
    # The task tools: create_task makes the inbox, and the next two act on
    # the line it wrote, whose bytes (and so whose hash) are known up front.
    ('list_tasks', 'fork_list_tasks_impl', lambda s: ((), {})),
    ('open_area', 'plugin:open_area', lambda s: ((), {'area': 'nowhere'})),
    # No starting points in this vault: a refusal, which still holds its admission and writes its row.
    ('agent_path', 'plugin:agent_path', lambda s: ((), {})),
    ('agent_path_reached_by', 'plugin:agent_path_reached_by', lambda s: ((), {'place': 'nowhere.md'})),
    # The `caldav` plugin's calendar tools, against the stand-in calendar server
    # (`_calendar`); the update and the delete act on the event it holds.
    ('list_calendars', 'plugin:list_calendars', lambda s: ((), {})),
    ('list_events', 'plugin:list_events', lambda s: ((), {'start': '2026-11-18', 'end': '2026-11-18'})),
    ('create_event', 'plugin:create_event', lambda s: (('peaks event', '2026-11-19T10:00'), {'calendar': 'Patipa'})),
    ('update_event', 'plugin:update_event', lambda s: ((PEAKS_EVENT,), {'summary': 'peaks, renamed'})),
    ('delete_event', 'plugin:delete_event', lambda s: ((PEAKS_EVENT,), {})),
    # The `mail` plugin's mail tools, against the stand-in mail server (`_mail`): the draft saved is the one
    # sent; the first email is moved, the second deleted.
    ('list_mail_folders', 'plugin:list_mail_folders', lambda s: ((), {})),
    ('list_mail', 'plugin:list_mail', lambda s: ((), {})),
    ('read_mail', 'plugin:read_mail', lambda s: ((PEAKS_EMAIL,), {})),
    ('read_mail_attachment', 'plugin:read_mail_attachment', lambda s: ((PEAKS_EMAIL, 1), {})),
    ('mark_mail', 'plugin:mark_mail', lambda s: (([PEAKS_EMAIL],), {'starred': True})),
    ('save_mail_draft', 'plugin:save_mail_draft', lambda s: (('peaks draft',), {'to': ['a@example.org']})),
    ('send_mail_draft', 'plugin:send_mail_draft', lambda s: ((PEAKS_DRAFT, 'send it'), {})),
    ('move_mail', 'plugin:move_mail', lambda s: (([PEAKS_EMAIL], 'Archive'), {})),
    ('delete_mail', 'plugin:delete_mail', lambda s: (([PEAKS_EMAIL_2],), {})),
    ('index_status', 'index_status_impl', lambda s: ((), {})),
    ('create_task', 'create_task_impl', lambda s: (('peaks task',), {'id': 'peaks-task'})),
    ('edit_task', 'edit_task_impl',
     lambda s: (('Tasks inbox.md', 1, '- [ ] peaks task 🆔 peaks-task', _hash('- [ ] peaks task 🆔 peaks-task\n')),
                {'due': '2026-11-01'})),
    ('set_task_status', 'set_task_status_impl',
     lambda s: (('Tasks inbox.md', 1, '- [ ] peaks task 🆔 peaks-task 📅 2026-11-01',
                 _hash('- [ ] peaks task 🆔 peaks-task 📅 2026-11-01\n')), {'status': 'done'})),
    # Within its note, to where it already is: the lookups run, nothing is written.
    ('move_task', 'fork_move_task_impl', lambda s: (('peaks-task', 'Tasks inbox.md'), {})),
    # The agent ledger: a topic, an entry under it, a change to the entry,
    # then a summary view citing it.
    ('ledger_topics', 'ledger_topics_impl', lambda s: ((), {})),
    ('ledger_topic_edit', 'ledger_topic_edit_impl', lambda s: (('create', 'peaks-topic', 'fixture'), {})),
    ('ledger_add', 'ledger_add_impl',
     lambda s: (('quirk', 'peaks quirk'), {'body': 'quartzite', 'topics': ['peaks-topic'],
                                           'details': {'certainty': 'tested'}})),
    ('ledger_search', 'ledger_search_impl', lambda s: ((), {'query': 'quartzite'})),
    ('ledger_get', 'ledger_get_impl', lambda s: ((['Q1'],), {})),
    ('ledger_update', 'ledger_update_impl',
     lambda s: ((), {'ref': 'Q1', 'expected_revision': 1, 'reason': 'fixture',
                     'title': 'peaks quirk, renamed'})),
    ('ledger_digest_edit', 'ledger_digest_edit_impl',
     lambda s: (('peaks-view', 'fixture', [{'op': 'create', 'title': 'Peaks', 'description': 'fixture'},
                                           {'op': 'add', 'text': 'quartzite', 'sources': ['Q1']}]), {})),
    ('ledger_digest', 'ledger_digest_impl', lambda s: (('peaks-view',), {})),
]


def _hash(text_: str) -> str:
    return 'sha256:' + hashlib.sha256(text_.encode('utf-8')).hexdigest()


def _impl(name: str):
    """A core tool's tracked body in `tools`, or a plugin tool as the server registers it (`plugin:<tool>`)."""
    if name.startswith("plugin:"):
        tool = name.removeprefix("plugin:")
        loaded = plugins.load(("kelno_vault", "caldav", "mail"))
        (tracked,) = [fn for spec, fn in tools.plugin_tool_impls(loaded) if spec.name == tool]
        return tracked
    return getattr(tools, name)
def _task_id(response: str) -> str:
    """The `id:` line of a task write's response (#428)."""
    match = re.search(r"^id: (\S+)$", response, re.M)
    assert match, response
    return match.group(1)


def test_the_call_table_covers_every_registered_tool():
    assert {name for name, _, _ in CALLS} == set(concurrency.TOOL_CLASSES)
    for name, impl, _ in CALLS:
        assert _impl(impl).__tracked_tool__ == name


async def test_every_registered_tool_stays_within_its_class_multiplier(env, monkeypatch):
    outputs, measured, over = {}, {}, []
    with identity(env), _calendar(monkeypatch), _mail(monkeypatch):
        for name, impl, args in CALLS:
            cls = concurrency.TOOL_CLASSES[name]
            positional, keywords = args(outputs)
            env.meter.reset()
            result = await _impl(impl)(*positional, **keywords)
            outputs[name] = result if isinstance(result, str) else str(getattr(result, 'error', result))
            assert env.controller.tools.active == 0
            task_peak = max(env.meter.task_peaks.values(), default=0)
            measured[name] = (cls, task_peak, env.meter.peak)
            if max(task_peak, env.meter.peak) > CLASS_CONNECTIONS[cls]:
                over.append(f'{name} (class {cls}): per-task peak {task_peak}, '
                            f'engine peak {env.meter.peak} > {CLASS_CONNECTIONS[cls]}')
    assert not over, 'stop and report (#188 D2): ' + '; '.join(over)

    # Every call ran its body: none of these rows is a pre-body refusal, so the
    # peaks above measured real tool work, not an early gate.
    async with env.maker() as session:
        rows = (await session.execute(text(
            'SELECT tool, ' + pre_body_refusal_sql() + ' AS refused FROM usage_logs ul'),
            dict(PRE_BODY_REFUSAL_BINDS))).all()
    by_tool = {}
    for row in rows:
        by_tool.setdefault(row.tool, []).append(row.refused)
    missing = set(concurrency.TOOL_CLASSES) - set(by_tool)
    assert not missing, f'no usage row for {sorted(missing)}'
    refused = sorted(t for t, flags in by_tool.items() if any(flags))
    assert not refused, f'pre-body refusals instead of real work: {refused}; {outputs}'
    # Every class was actually exercised with at least one real checkout.
    assert all(peak >= 1 for _, peak, _ in measured.values()), measured


async def test_hybrid_search_holds_no_connection_during_the_provider_call(env, monkeypatch):
    """#354 D2: the query is embedded before the transaction opens, so a slow
    provider holds no pooled connection; the call's peak stays one."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_embedding(_text, **_kw):
        started.set()
        await release.wait()
        return list(UNIT)

    monkeypatch.setattr(embeddings_service, 'get_embedding', slow_embedding)
    with identity(env):
        env.meter.reset()
        task = asyncio.create_task(tools.hybrid_search_impl('quartzite', limit=5))
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.sleep(0.5)  # the provider is "slow": nothing may be checked out
        assert env.meter.active == 0, 'a connection is held during the provider call'
        release.set()
        out = await asyncio.wait_for(task, 10)
    assert 'arms: both' in out, out
    assert max(env.meter.task_peaks.values(), default=0) <= 1
    assert env.meter.peak <= CLASS_CONNECTIONS['embedding'] == 1


@pytest.fixture
def slow_reranker(monkeypatch):
    """#367: a fake reranker that sleeps 1 s before answering, enabled."""
    from src.services import rerank
    from tests.fixtures.fake_reranker import FakeReranker

    server = FakeReranker().start()
    server.mode = 'sleep:1000'
    monkeypatch.setattr(settings, 'rerank_url', server.url)
    monkeypatch.setattr(settings, 'rerank_timeout_ms', 5000)
    monkeypatch.setattr(rerank, '_client', None)
    rerank._reset_state_for_tests()
    rerank._set_enabled()
    yield server
    rerank._reset_state_for_tests()
    server.stop()


@pytest.mark.parametrize('impl', ['semantic_search_impl', 'hybrid_search_impl'])
async def test_a_rerank_call_holds_no_connection_during_the_exchange(env, slow_reranker, impl):
    """#367 D11: the session closes before the rerank request is sent, so a
    reranker that takes a second holds no pooled connection; the per-tool
    peak stays one and the class is unchanged."""
    from src.services import rerank

    with identity(env):
        env.meter.reset()
        task = asyncio.create_task(getattr(tools, impl)('quartzite', limit=5, rerank=True))
        for _ in range(200):
            if slow_reranker.requests:
                break
            await asyncio.sleep(0.01)
        assert slow_reranker.requests, 'the rerank request was sent'
        for _ in range(5):   # sampled through the reranker's sleep
            assert env.meter.active == 0, 'a connection is held during the rerank exchange'
            await asyncio.sleep(0.15)
        out = await asyncio.wait_for(task, 10)
    await rerank.close_rerank_client()
    assert 'reranked: true (candidates: ' in out, out
    assert max(env.meter.task_peaks.values(), default=0) <= 1
    assert env.meter.peak <= CLASS_CONNECTIONS['embedding'] == 1
    assert concurrency.TOOL_CLASSES['semantic_search'] == 'embedding'
    assert concurrency.TOOL_CLASSES['hybrid_search'] == 'embedding'
