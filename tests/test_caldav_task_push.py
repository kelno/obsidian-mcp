"""The `caldav` plugin's task push, against the stand-in Nextcloud.

What matters most: the calendar ends up showing exactly the vault's dated
tasks, each as an event of its own, a day's tasks in turns from 9:00, with a reminder at its start; an event the
push did not make is never touched; an event changed or deleted on a phone is
set back; a half-read vault never empties the calendar in one pass; and a
pass that changes nothing writes nothing.
"""

import asyncio
import datetime as dt
import logging
import os
import re
import tempfile
import threading

os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("VAULT_PATH", "/tmp/test-vault")
os.chdir(tempfile.gettempdir())

import icalendar  # noqa: E402
import pytest  # noqa: E402

from src.plugins.caldav import client as caldav_client  # noqa: E402
from src.plugins.caldav import config as caldav_config  # noqa: E402
from src.plugins.caldav import ical  # noqa: E402
from src.plugins.caldav import task_push  # noqa: E402
from src.plugins.caldav import tools as caldav_tools  # noqa: E402
from src.services.fork_tasks import format as tf  # noqa: E402
from src.services.fork_tasks.settings import TasksSettings  # noqa: E402
from tests import _caldav_fake as fake_server  # noqa: E402
from tests._caldav_fake import BASE, PASSWORD, ROOT, USER, event_text  # noqa: E402

REGISTRY = tf.StatusRegistry.from_settings(TasksSettings.plugin_defaults())
TODAY = dt.date(2026, 12, 20)
NOW = dt.datetime(2026, 12, 20, 15, 0, tzinfo=dt.timezone.utc)
PUSH_CAL = "taches"


@pytest.fixture(autouse=True)
def settings_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("CALDAV_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CALDAV_URL", BASE + ROOT)
    monkeypatch.setenv("CALDAV_USERNAME", USER)
    monkeypatch.setenv("CALDAV_PASSWORD", PASSWORD)
    monkeypatch.setenv("CALDAV_TIMEZONE", "Europe/Brussels")
    monkeypatch.setenv("CALDAV_TASKS_CALENDAR", "Tâches")
    caldav_config.current.cache_clear()
    caldav_client.forget_server_state()
    monkeypatch.setattr(task_push, "STATUS", task_push.PushStatus())
    yield monkeypatch
    caldav_config.current.cache_clear()
    caldav_client.forget_server_state()


@pytest.fixture
def server():
    fake = fake_server.nextcloud_like()
    fake.add_calendar(PUSH_CAL, "Tâches", components=("VEVENT",))
    with fake_server.serving(fake):
        yield fake


def item(line: str, path: str = "Areas/Chez moi/Chez moi.md", number: int = 10) -> task_push.SourceTask:
    task = tf.parse_task_line(line, REGISTRY, global_filter="#task")
    assert task is not None, line
    return task_push.SourceTask(path, number, line, task)


def no_url(_item):
    return None


async def push(items, state=None, today=TODAY):
    cfg = caldav_config.CalDavSettings()
    return await task_push.run_pass(cfg, items, today, "#task", no_url, state or task_push.PushState(), now=NOW)


def events(fake) -> dict[str, icalendar.Event]:
    out = {}
    for _href, text in fake.objects_in(PUSH_CAL).items():
        event = icalendar.Calendar.from_ical(text).walk("VEVENT")[0]
        out[str(event.get("X-VAULT-TASK") or event.get("uid"))] = event
    return out


SHEETS = "- [ ] #task Changer les draps du lit #area/chez-moi 🆔 draps-lit 🔁 every 2 weeks ⏳ 2026-12-28 ^draps-lit"


# ── What an event holds ──────────────────────────────────────────────────


def test_a_task_becomes_an_event_at_nine_with_its_reminder_at_the_start(server):
    report = asyncio.run(push([item(SHEETS)]))
    assert report.created == 1
    event = events(server)["draps-lit"]
    assert str(event["summary"]) == "Changer les draps du lit"
    brussels = caldav_config.zone(caldav_config.CalDavSettings())
    assert event["dtstart"].dt == dt.datetime(2026, 12, 28, 9, 0, tzinfo=brussels)
    assert event["dtstart"].params["TZID"] == "Europe/Brussels"
    assert event["dtend"].dt - event["dtstart"].dt == dt.timedelta(minutes=25)
    assert str(event["uid"]) == "vault-task-draps-lit"
    assert "RRULE" not in event   # the vault writes each next occurrence itself
    assert "Repeats: every 2 weeks" in str(event["description"])
    assert "Chez moi.md" in str(event["description"])
    [alarm] = list(event.walk("VALARM"))
    assert alarm["trigger"].dt == dt.timedelta(0)
    assert alarm["trigger"].params.get("RELATED", "START") == "START"
    assert [str(c) for c in event["categories"].cats] == ["area/chez-moi"]


def test_the_day_is_scheduled_else_due_else_start(server):
    items = [
        item("- [ ] #task A 🆔 a 🛫 2026-12-21 ⏳ 2026-12-22 📅 2026-12-23", number=1),
        item("- [ ] #task B 🆔 b 🛫 2026-12-21 📅 2026-12-23", number=2),
        item("- [ ] #task C 🆔 c 🛫 2026-12-21", number=3),
    ]
    asyncio.run(push(items))
    got = {k: e["dtstart"].dt.date() for k, e in events(server).items()}
    assert got == {"a": dt.date(2026, 12, 22), "b": dt.date(2026, 12, 23), "c": dt.date(2026, 12, 21)}


def test_a_task_past_its_day_shows_today_with_its_own_day_in_front(server):
    asyncio.run(push([item("- [ ] #task Pay the road tax #needed 🆔 tax ⏳ 2026-12-18")]))
    event = events(server)["tax"]
    assert event["dtstart"].dt.date() == TODAY
    assert str(event["summary"]) == "[2026-12-18] Pay the road tax"


def test_links_read_as_their_text_and_a_long_title_is_cut(server):
    long = "x" * 300
    asyncio.run(push([
        item("- [ ] #task Send [[Areas/Aide sociale/Formulaire 225|the form]] and [[Notes/Other]] 🆔 f 📅 2026-12-23",
             number=1),
        item(f"- [ ] #task {long} 🆔 long 📅 2026-12-23", number=2),
    ]))
    got = events(server)
    assert str(got["f"]["summary"]) == "Send the form and Other"
    assert len(str(got["long"]["summary"])) == task_push.SUMMARY_MAX_CHARS
    assert long in str(got["long"]["description"])


def test_an_empty_time_gives_all_day_events_without_a_reminder(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_TIME", "")
    asyncio.run(push([item(SHEETS)]))
    event = events(server)["draps-lit"]
    assert event["dtstart"].dt == dt.date(2026, 12, 28)
    assert event["dtend"].dt == dt.date(2026, 12, 29)
    assert not list(event.walk("VALARM"))


@pytest.mark.parametrize("text", ["9h", "24:00", "9:00"])
def test_a_time_that_is_not_hh_mm_skips_the_pass(server, settings_env, text):
    settings_env.setenv("CALDAV_TASKS_TIME", text)
    with pytest.raises(ValueError, match="HH:MM"):
        asyncio.run(push([item(SHEETS)]))
    assert not server.objects_in(PUSH_CAL)


# ── Keeping the calendar in line ─────────────────────────────────────────


def test_a_second_pass_with_nothing_changed_writes_nothing(server):
    asyncio.run(push([item(SHEETS)]))
    writes = len([r for r in server.requests if r.method in ("PUT", "DELETE")])
    report = asyncio.run(push([item(SHEETS)]))
    assert not report.changes()
    assert len([r for r in server.requests if r.method in ("PUT", "DELETE")]) == writes


def test_reading_and_rendering_the_events_leaves_the_event_loop_free(server, monkeypatch):
    # On the loop, a pass over a hundred tasks held up every call the server was answering.
    loop_thread, seen = threading.get_ident(), set()
    for name in ("render", "_parsed_event", "_push_key"):
        real = getattr(task_push, name)

        def noted(*args, name=name, real=real, **kwargs):
            seen.add((name, threading.get_ident() == loop_thread))
            return real(*args, **kwargs)

        monkeypatch.setattr(task_push, name, noted)
    asyncio.run(push([item(SHEETS)]))
    asyncio.run(push([item(SHEETS)]))
    assert seen == {("render", False), ("_parsed_event", False), ("_push_key", False)}


OTHER = "- [ ] #task Arroser les plantes #area/chez-moi 🆔 arroser-plantes ⏳ 2026-12-28 ^arroser-plantes"


def test_a_stored_event_that_cannot_be_read_is_rewritten_and_costs_no_other(server):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    event = text[text.index("BEGIN:VEVENT"):]   # past the time zone, which has a DTSTART of its own
    start = next(line for line in event.splitlines() if line.startswith("DTSTART"))
    server.objects[href] = (server._etag(text + "x"), text.replace(start, f"{start}\r\n{start}"))
    report = asyncio.run(push([item(SHEETS), item(OTHER)]))
    assert (report.created, report.changed, report.failed) == (1, 1, 0)
    assert set(events(server)) == {"draps-lit", "arroser-plantes"}
    assert not asyncio.run(push([item(SHEETS), item(OTHER)])).changes()


UNREADABLE = {
    "bad trigger": lambda t: re.sub(r"TRIGGER[^\r\n]*", "TRIGGER:soon", t),
    "no end": lambda t: t.replace("END:VEVENT\r\n", ""),
    "cut short": lambda t: t[: t.index("BEGIN:VEVENT") + 40],
}


@pytest.mark.parametrize("broken", UNREADABLE.values(), ids=UNREADABLE)
def test_a_stored_event_whose_text_does_not_parse_is_known_by_its_name(server, broken):
    def spoil():
        [(href, text)] = server.objects_in(PUSH_CAL).items()
        text = broken(text)
        with pytest.raises(ical.EventError):
            task_push._push_key(text)
        server.objects[href] = (server._etag(text), text)

    asyncio.run(push([item(SHEETS)]))
    spoil()
    report = asyncio.run(push([item(SHEETS)]))
    assert (report.created, report.changed, report.failed) == (0, 1, 0)
    assert set(events(server)) == {"draps-lit"}
    spoil()
    assert asyncio.run(push([])).deleted == 1   # ticked meanwhile
    assert not server.objects_in(PUSH_CAL)


def test_an_unreadable_event_with_another_name_is_left_alone(server):
    asyncio.run(push([item(SHEETS)]))
    [href] = server.objects_in(PUSH_CAL)
    theirs = href.rsplit("/", 1)[0] + "/theirs.ics"
    server.objects[theirs] = (server._etag("hello"), "hello")
    asyncio.run(push([]))
    assert set(server.objects_in(PUSH_CAL)) == {theirs}


def test_a_task_that_cannot_be_rendered_is_logged_once_an_hour(server, monkeypatch, caplog):
    clock = iter([0.0, 300.0, task_push.SKIP_RELOG_SECONDS + 1.0])
    monkeypatch.setattr(task_push, "_clock", lambda: next(clock))
    monkeypatch.setattr(task_push, "render", lambda *args: 1 / 0)
    state = task_push.PushState()
    counts = []
    for _ in range(3):
        assert asyncio.run(push([item(SHEETS)], state)).failed == 1
        counts.append(caplog.text.count("draps-lit could not be made into an event"))
    assert counts == [1, 1, 2]


def test_a_task_that_cannot_be_rendered_costs_no_other(server, monkeypatch, caplog):
    real = task_push.render

    def render(want, *args):
        if want.key == "arroser-plantes":
            raise ValueError("no")
        return real(want, *args)

    monkeypatch.setattr(task_push, "render", render)
    report = asyncio.run(push([item(SHEETS), item(OTHER)]))
    assert (report.created, report.failed) == (1, 1) and set(events(server)) == {"draps-lit"}
    assert "arroser-plantes could not be made into an event" in caplog.text


def test_a_ticked_task_goes_and_its_next_occurrence_comes(server):
    asyncio.run(push([item(SHEETS)]))
    # Ticked with the task tools: the id moves to the next occurrence, two weeks on.
    asyncio.run(push([item(SHEETS.replace("2026-12-28", "2027-01-11"))]))
    assert events(server)["draps-lit"]["dtstart"].dt.date() == dt.date(2027, 1, 11)
    # Ticked in Obsidian: the done line keeps the id, and the next occurrence has none.
    asyncio.run(push([item("- [ ] #task Changer les draps du lit #area/chez-moi 🔁 every 2 weeks ⏳ 2027-01-25")]))
    got = events(server)
    assert list(got) != ["draps-lit"] and len(got) == 1
    assert next(iter(got.values()))["dtstart"].dt.date() == dt.date(2027, 1, 25)


def test_an_edited_task_rewrites_its_event(server):
    asyncio.run(push([item(SHEETS)]))
    report = asyncio.run(push([item(SHEETS.replace("Changer les draps du lit", "Changer les draps"))]))
    assert report.changed == 1
    assert str(events(server)["draps-lit"]["summary"]) == "Changer les draps"


def test_an_event_changed_on_the_phone_is_set_back(server):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    server.objects[href] = (server._etag(text + "x"), text.replace("Changer les draps du lit", "Moved on phone"))
    report = asyncio.run(push([item(SHEETS)]))
    assert report.changed == 1
    assert str(events(server)["draps-lit"]["summary"]) == "Changer les draps du lit"


def test_an_event_deleted_on_the_phone_comes_back(server):
    asyncio.run(push([item(SHEETS)]))
    server.objects.clear()
    report = asyncio.run(push([item(SHEETS)]))
    assert report.created == 1 and "draps-lit" in events(server)


def test_events_the_push_did_not_make_are_left_alone(server):
    server.put_object(PUSH_CAL, "mine.ics", event_text("mine", "The owner's own", "20261222"))
    asyncio.run(push([item(SHEETS)]))
    asyncio.run(push([]))
    assert "mine" in events(server)


def test_a_duplicate_event_for_one_task_is_removed(server):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    server.put_object(PUSH_CAL, "copy.ics", text)
    asyncio.run(push([item(SHEETS)]))
    assert len(server.objects_in(PUSH_CAL)) == 1


def test_a_conflict_on_one_event_is_left_for_the_next_pass(server):
    asyncio.run(push([item(SHEETS)]))
    server.conflict_next_write = True
    report = asyncio.run(push([item(SHEETS.replace("du lit", "du lit !"))]))
    assert report.failed == 1
    report = asyncio.run(push([item(SHEETS.replace("du lit", "du lit !"))]))
    assert report.changed == 1


# ── The mass-delete guard ────────────────────────────────────────────────


def many(n):
    return [item(f"- [ ] #task Task {i} 🆔 t{i} 📅 2026-12-23", number=i) for i in range(n)]


def test_most_events_disappearing_at_once_waits_for_the_same_on_three_passes(server):
    state = task_push.PushState()
    asyncio.run(push(many(8), state))
    for _ in range(task_push.MASS_DELETE_PASSES - 1):
        report = asyncio.run(push(many(1), state))
        assert report.held_deletes == 7 and report.deleted == 0
        assert len(events(server)) == 8
    report = asyncio.run(push(many(1), state))
    assert report.deleted == 7 and len(events(server)) == 1


def test_a_vault_read_whole_again_releases_the_hold(server):
    state = task_push.PushState()
    asyncio.run(push(many(8), state))
    asyncio.run(push([], state))
    report = asyncio.run(push(many(8), state))
    assert report.deleted == 0 and state.held_passes == 0 and len(events(server)) == 8


def test_a_few_deletions_go_at_once(server):
    state = task_push.PushState()
    asyncio.run(push(many(8), state))
    report = asyncio.run(push(many(6), state))
    assert report.deleted == 2


# ── Settings and failures ────────────────────────────────────────────────


def test_an_unknown_push_calendar_writes_nothing(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_CALENDAR", "Nope")
    with pytest.raises(caldav_client.CalDavError) as exc:
        asyncio.run(push([item(SHEETS)]))
    assert exc.value.code == "calendar_not_configured"
    assert not [r for r in server.requests if r.method in ("PUT", "DELETE")]


def test_a_read_only_push_calendar_is_refused(server):
    server.calendars[PUSH_CAL].writable = False
    with pytest.raises(caldav_client.CalDavError) as exc:
        asyncio.run(push([item(SHEETS)]))
    assert exc.value.code == "calendar_read_only"


def test_the_loop_logs_a_skipped_pass_once_and_goes_on(server, settings_env, monkeypatch, caplog):
    settings_env.setenv("CALDAV_TASKS_INTERVAL_SECONDS", "60")
    monkeypatch.setattr(task_push.asyncio, "sleep", _no_sleep)
    calls = []

    async def source(_cfg):
        calls.append(1)
        if len(calls) < 3:
            raise task_push.PushSkipped("the indexer has no healthy pass to read the tasks from")
        return [item(SHEETS)], TODAY, "#task"

    with caplog.at_level(logging.INFO, logger=task_push.__name__):
        asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), source, passes=3))
    skipped = [r for r in caplog.records if "pass skipped" in r.getMessage()]
    assert len(skipped) == 1
    assert "draps-lit" in events(server)
    assert PASSWORD not in caplog.text


def test_a_bug_in_a_pass_is_logged_and_the_loop_goes_on(server, monkeypatch, caplog):
    monkeypatch.setattr(task_push.asyncio, "sleep", _no_sleep)
    calls = []

    async def source(_cfg):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return [item(SHEETS)], TODAY, "#task"

    with caplog.at_level(logging.INFO, logger=task_push.__name__):
        asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), source, passes=2))
    assert any("the pass failed" in r.getMessage() for r in caplog.records)
    assert "draps-lit" in events(server)


async def _no_sleep(_seconds):
    return None


def test_startup_runs_the_push_only_when_its_calendar_is_set(settings_env, monkeypatch):
    started = []

    async def fake_loop(cfg, *a, **k):
        started.append(cfg.tasks_calendar)

    async def fake_warm(cfg):
        return None

    monkeypatch.setattr(task_push, "push_loop", fake_loop)
    monkeypatch.setattr(caldav_tools, "keep_warm", fake_warm)
    asyncio.run(caldav_tools.startup())
    assert started == ["Tâches"]
    settings_env.delenv("CALDAV_TASKS_CALENDAR")
    caldav_config.current.cache_clear()
    started.clear()
    asyncio.run(caldav_tools.startup())
    assert started == []


# ── Review findings (2026-12-20) ─────────────────────────────────────────


def test_tasks_without_an_id_with_the_same_words_on_two_days_get_two_events(server):
    asyncio.run(push([
        item("- [ ] #task Water the plants 📅 2026-12-21", number=1),
        item("- [ ] #task Water the plants 📅 2026-12-28", number=2),
    ]))
    assert sorted(e["dtstart"].dt.date() for e in events(server).values()) == [
        dt.date(2026, 12, 21), dt.date(2026, 12, 28)]


def test_an_event_that_lost_its_key_property_is_still_the_pushs(server):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    stripped = "\r\n".join(line for line in text.split("\r\n") if not line.startswith("X-VAULT-TASK"))
    server.objects[href] = (server._etag(stripped), stripped)
    report = asyncio.run(push([item(SHEETS)]))
    assert report.changed == 1 and report.failed == 0
    assert str(events(server)["draps-lit"]["X-VAULT-TASK"]) == "draps-lit"


@pytest.mark.parametrize("added", ["STATUS:CANCELLED", "LOCATION:Somewhere", "EXDATE:20261228T090000Z"])
def test_a_field_an_app_added_is_set_back(server, added):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    changed = text.replace("\r\nSUMMARY:", f"\r\n{added}\r\nSUMMARY:", 1)
    server.objects[href] = (server._etag(changed), changed)
    report = asyncio.run(push([item(SHEETS)]))
    assert report.changed == 1
    assert added.split(":")[0] not in events(server)["draps-lit"]


def test_a_task_list_of_the_same_name_is_not_the_push_calendar(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_CALENDAR", "Tasks")   # the fake's VTODO-only list
    with pytest.raises(caldav_client.CalDavError) as exc:
        asyncio.run(push([item(SHEETS)]))
    assert exc.value.code == "calendar_not_configured"


def test_a_number_after_a_hash_is_not_a_tag():
    assert task_push._plain("Buy #2 pencils #area/x", "#task") == ("Buy #2 pencils", ("area/x",))


def test_the_calendar_tools_leave_the_push_calendar_out(server):
    view = asyncio.run(_view())
    assert "Tâches" not in [c.name for c in view.calendars]
    assert any("Tâches" in n and "list_tasks" in n for n in view.notes)


async def _view():
    cfg = caldav_config.CalDavSettings()
    async with caldav_client.Client(cfg) as dav:
        return await caldav_tools._open_view(dav, cfg)


def test_a_pass_stopped_part_way_logs_what_it_did(server, monkeypatch, caplog):
    monkeypatch.setattr(task_push.asyncio, "sleep", _no_sleep)
    real_put = caldav_client.Client.put
    puts = []

    async def put(self, *a, **k):
        puts.append(1)
        if len(puts) > 1:
            raise caldav_client.CalDavError("calendar_unavailable", "gone")
        return await real_put(self, *a, **k)

    monkeypatch.setattr(caldav_client.Client, "put", put)

    async def source(_cfg):
        return many(3), TODAY, "#task"

    with caplog.at_level(logging.INFO, logger=task_push.__name__):
        asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), source, passes=1))
    assert any("stopped part-way; 1 events created" in r.getMessage() for r in caplog.records)


def test_a_skip_that_goes_on_is_logged_again_each_hour(server, monkeypatch, caplog):
    monkeypatch.setattr(task_push.asyncio, "sleep", _no_sleep)
    clock = iter([0.0, 10.0, task_push.SKIP_RELOG_SECONDS + 1.0])
    monkeypatch.setattr(task_push, "_clock", lambda: next(clock))

    async def source(_cfg):
        raise task_push.PushSkipped("the task index may be incomplete: the index has stalled")

    with caplog.at_level(logging.INFO, logger=task_push.__name__):
        asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), source, passes=3))
    assert len([r for r in caplog.records if "pass skipped" in r.getMessage()]) == 2


def test_startup_says_when_the_push_is_off(settings_env, monkeypatch, caplog):
    async def fake_warm(cfg):
        return None

    monkeypatch.setattr(caldav_tools, "keep_warm", fake_warm)
    settings_env.setenv("CALDAV_TASKS_TIME", "9h")
    caldav_config.current.cache_clear()
    with caplog.at_level(logging.INFO):
        asyncio.run(caldav_tools.startup())
    assert any("task push: off" in r.getMessage() and "HH:MM" in r.getMessage() for r in caplog.records)
    caplog.clear()
    settings_env.delenv("CALDAV_URL")
    caldav_config.current.cache_clear()
    with caplog.at_level(logging.INFO):
        assert caldav_tools.startup() is None
    assert any("task push: off" in r.getMessage() and "CALDAV_URL" in r.getMessage() for r in caplog.records)


# ── Second review (2026-12-20) ───────────────────────────────────────────


def test_control_characters_never_reach_the_event(server):
    asyncio.run(push([item("- [ ] #task ctrl\x07char\x1b and\x7f 🆔 n5 📅 2026-12-23")]))
    report = asyncio.run(push([item("- [ ] #task ctrl\x07char\x1b and\x7f 🆔 n5 📅 2026-12-23")]))
    assert not report.changes()
    assert str(events(server)["n5"]["summary"]) == "ctrl char and"


def test_the_pushs_own_deletes_skip_the_trash_bin(server):
    asyncio.run(push([item(SHEETS)]))
    asyncio.run(push([]))
    [delete] = [r for r in server.requests if r.method == "DELETE"]
    assert delete.headers.get("X-NC-CalDAV-No-Trashbin") == "1"


def test_of_two_events_for_one_task_the_one_at_the_pushs_name_stays(server):
    asyncio.run(push([item(SHEETS)]))
    [(href, text)] = server.objects_in(PUSH_CAL).items()
    server.put_object(PUSH_CAL, "aaa-copy.ics", text.replace("UID:vault-task-draps-lit", "UID:phone-copy-1"))
    asyncio.run(push([item(SHEETS)]))
    assert list(server.objects_in(PUSH_CAL)) == [href]


def test_a_bug_that_goes_on_is_logged_once_an_hour(server, monkeypatch, caplog):
    monkeypatch.setattr(task_push.asyncio, "sleep", _no_sleep)
    clock = iter([0.0, 10.0, 20.0])
    monkeypatch.setattr(task_push, "_clock", lambda: next(clock))

    async def source(_cfg):
        raise RuntimeError("boom")

    with caplog.at_level(logging.INFO, logger=task_push.__name__):
        asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), source, passes=3))
    assert len([r for r in caplog.records if "the pass failed" in r.getMessage()]) == 1
    assert "RuntimeError" in task_push.status_text() and "Tell the owner" in task_push.status_text()


def test_list_calendars_note_carries_the_pushs_state(server, monkeypatch):
    assert "has not run yet" in " ".join(asyncio.run(_view()).notes)
    asyncio.run(task_push.push_loop(caldav_config.CalDavSettings(), _sheets, passes=1))
    assert "last ran at" in " ".join(asyncio.run(_view()).notes)


async def _sheets(_cfg):
    return [item(SHEETS)], TODAY, "#task"


def test_naming_the_push_calendar_in_caldav_calendars_is_not_reported_missing(server, settings_env):
    settings_env.setenv("CALDAV_CALENDARS", "Patipa,Tâches")
    notes = " ".join(asyncio.run(_view()).notes)
    assert "not found" not in notes and "Left out" in notes


# ── A day's tasks in turns (owner, 2026-12-20) ───────────────────────────


def starts(fake) -> dict[str, dt.time]:
    return {k: e["dtstart"].dt.time() for k, e in events(fake).items()}


def test_a_days_tasks_take_turns_highest_priority_then_longest_overdue_first(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_TIME", "04:00")
    asyncio.run(push([
        item("- [ ] #task Plain 🆔 plain 📅 2026-12-20", number=1),
        item("- [ ] #task Urgent ⏫ 🆔 urgent 📅 2026-12-20", number=2),
        item("- [ ] #task Late 🆔 late 📅 2026-12-10", number=3),
        item("- [ ] #task Later 🆔 later 📅 2026-12-15", number=4),
        item("- [ ] #task Tomorrow 🆔 tomorrow 📅 2026-12-21", number=5),
    ]))
    assert starts(server) == {"urgent": dt.time(4, 0), "late": dt.time(4, 30), "later": dt.time(5, 0),
                              "plain": dt.time(5, 30), "tomorrow": dt.time(4, 0)}
    event = events(server)["late"]
    assert event["dtend"].dt - event["dtstart"].dt == dt.timedelta(minutes=25)


def test_turns_past_the_days_end_stay_on_its_last_slot(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_TIME", "23:00")
    asyncio.run(push(many(4)))
    assert sorted(starts(server).values()) == [dt.time(23, 0), dt.time(23, 30), dt.time(23, 35), dt.time(23, 35)]


def test_no_spacing_puts_a_days_tasks_together(server, settings_env):
    settings_env.setenv("CALDAV_TASKS_SPACING_MINUTES", "0")
    asyncio.run(push(many(3)))
    assert set(starts(server).values()) == {dt.time(9, 0)}
    event = next(iter(events(server).values()))
    assert event["dtend"].dt - event["dtstart"].dt == dt.timedelta(minutes=25)
