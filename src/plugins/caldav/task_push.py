"""The task push: the vault's dated tasks, one way, into a calendar of their own.

The vault decides. Every `CALDAV_TASKS_INTERVAL_SECONDS` a pass compares the
open tasks that carry a date (start, scheduled or due), less those tagged with
one of `CALDAV_TASKS_EXCLUDE_TAGS`, with the events in `CALDAV_TASKS_CALENDAR`,
and creates, rewrites and deletes events until the calendar shows exactly
those tasks. Nothing comes back: an event changed on a phone is set back, one
deleted there comes back, and ticking happens in the vault. See
docs/architecture/calendar.md, "The task push", and D-128.

Each task is one event on the day it is meant for (scheduled, else due, else
start), with a reminder at its start: a day's tasks take turns from
`CALDAV_TASKS_TIME`, `CALDAV_TASKS_SPACING_MINUTES` apart and
`CALDAV_TASKS_LENGTH_MINUTES` long, highest priority first, so each has its own
notification and is big enough to tap, with a gap between them.
An all-day event with a reminder after its start never fired on the owner's
phone (D-128). With `CALDAV_TASKS_TIME` empty, an all-day event without one. A
task whose day has passed is shown today, its own day in front of its title,
so an undone task keeps coming back rather than sinking into the past. A
repeating task is shown once, at its current occurrence: the vault writes each
next occurrence itself when it is ticked, so a repeat rule in the calendar
would be a second copy of the series.

No state is kept and nothing is written into notes: an event carries the key of
its task (`X-VAULT-TASK`), the task's 🆔 or, for a task with none, a hash of
its note and text, and each pass compares the two sides afresh. Only events
carrying that property are ever changed or deleted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from urllib.parse import unquote

import icalendar

from src.plugins.caldav import client, config, ical

logger = logging.getLogger(__name__)

#: The property that marks an event as the push's, holding its task's key.
KEY_PROPERTY = "X-VAULT-TASK"
#: The push's UIDs start with this; an event that lost its property to an app is still known by it.
UID_PREFIX = "vault-task-"
#: Titles longer than this are cut; the whole text is in the event's notes.
SUMMARY_MAX_CHARS = 200
#: A pass that would delete more than half the push's events (when it has at least this many)
#: waits for the same deletions on `MASS_DELETE_PASSES` passes in a row before doing them: a
#: half-read index or vault would otherwise empty the calendar, and fill the phone with
#: notifications when it comes back.
MASS_DELETE_FLOOR = 6
MASS_DELETE_PASSES = 3
#: How often a skip that goes on is logged again.
SKIP_RELOG_SECONDS = 3600
_clock = time.monotonic


@dataclasses.dataclass(frozen=True)
class SourceTask:
    """One open, dated task as the index holds it."""

    path: str
    line_number: int
    line: str
    task: object  # src.services.fork_tasks.format.Task


@dataclasses.dataclass(frozen=True)
class Wanted:
    """The event the vault wants for one task."""

    key: str
    summary: str
    day: dt.date
    description: str
    url: str | None
    categories: tuple[str, ...]
    #: Its turn among its day's tasks, from 0.
    slot: int = 0

    @property
    def uid(self) -> str:
        return f"{UID_PREFIX}{self.key}"


@dataclasses.dataclass
class PassReport:
    created: int = 0
    changed: int = 0
    deleted: int = 0
    held_deletes: int = 0
    failed: int = 0

    def changes(self) -> bool:
        return bool(self.created or self.changed or self.deleted or self.held_deletes or self.failed)


@dataclasses.dataclass
class PushState:
    """What one pass hands the next: the mass-delete guard's count, and what was logged and when."""

    held: frozenset[str] = frozenset()
    held_passes: int = 0
    last_skip: str | None = None
    #: When each task that could not be made into an event was last logged, by key.
    unrendered: dict[str, float] = dataclasses.field(default_factory=dict)
    skip_logged_at: float = 0.0


@dataclasses.dataclass
class PushStatus:
    """The last pass's outcome, for the calendar tools' note on the push's calendar: the calendar is hidden
    from agents and the push has no tool, so this is how a push that stands still reaches the owner."""

    ran_at: dt.datetime | None = None
    failed: int = 0
    skip: str | None = None
    skipped_since: dt.datetime | None = None

    def ran(self, failed: int) -> None:
        self.ran_at, self.failed, self.skip, self.skipped_since = _now(), failed, None, None

    def skipped(self, reason: str) -> None:
        if self.skip is None:
            self.skipped_since = _now()
        self.skip = reason


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


#: This process's push, if it runs.
STATUS = PushStatus()


def status_text() -> str:
    """One or two sentences on how the push is doing, for an agent to pass on when it is in trouble."""
    if STATUS.skip is not None:
        return (f"Its push has been skipped since {STATUS.skipped_since.isoformat()}: {STATUS.skip}. Tell the owner, "
                "since tasks ticked or added since then are not on their phone.")
    if STATUS.ran_at is None:
        return "Its push has not run yet since the server started."
    text = f"Its push last ran at {STATUS.ran_at.isoformat()}."
    if STATUS.failed:
        text += (f" {STATUS.failed} event{'s' if STATUS.failed > 1 else ''} could not be written then; tell the "
                 "owner if that stays so.")
    return text


class PushSkipped(Exception):
    """A pass that ran no request: the reason, logged when it changes."""


def event_time(cfg: config.CalDavSettings) -> dt.time | None:
    """`CALDAV_TASKS_TIME` as a time, or None for all-day events.

    Raises:
        ValueError: not `HH:MM`.
    """
    text = cfg.tasks_time.strip()
    if not text:
        return None
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", text):
        raise ValueError(f"CALDAV_TASKS_TIME must be a time of day as HH:MM (got {text!r})")
    return dt.time.fromisoformat(text)


# ── From a task to its event ─────────────────────────────────────────────

_WIKILINK = re.compile(r"!?\[\[([^\]|#^]*)(?:[#^][^\]|]*)?(?:\|([^\]]*))?\]\]")
_MDLINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
#: A tag as Obsidian reads one: not all digits, so "Buy #2 pencils" keeps its "#2".
#: C0 control characters and DEL: an XML answer cannot carry them, and a server strips them on write.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_HASHTAG = re.compile(r"(?:^|(?<=\s))#(?![0-9]+(?![^\s!@#$%^&*(),.?\":{}|<>]))[^\s!@#$%^&*(),.?\":{}|<>]+")


def _plain(description: str, global_filter: str) -> tuple[str, tuple[str, ...]]:
    """The task's text as a reader sees it, without tags, and its tags (without `#`)."""
    text = _WIKILINK.sub(lambda m: m.group(2) or m.group(1).rsplit("/", 1)[-1], _CONTROL.sub(" ", description))
    text = _MDLINK.sub(lambda m: m.group(1), text)
    tags = tuple(dict.fromkeys(t[1:] for t in _HASHTAG.findall(text) if t != global_filter))
    text = _HASHTAG.sub("", text)
    return " ".join(text.split()), tags


def _key(item: SourceTask, plain: str, day: dt.date) -> str:
    """The task's 🆔, else a hash of its note, text and day: stable while the line keeps its words and day,
    and apart for two lines of one note with the same words on different days."""
    task_id = getattr(item.task, "id", "")
    if task_id:
        return task_id
    digest = hashlib.sha256(f"{item.path}\n{plain}\n{day.isoformat()}".encode()).hexdigest()[:20]
    return f"h{digest}"


def _day(task) -> dt.date | None:
    """The day the task is meant for: scheduled, else due, else start."""
    for field in (task.scheduled, task.due, task.start):
        if field is not None and field.value is not None:
            return field.value
    return None


def wanted(items: list[SourceTask], today: dt.date, global_filter: str,
           url_for: Callable[[SourceTask], str | None]) -> dict[str, Wanted]:
    """The events the vault wants, by key; a key two tasks share goes to the first, by path and line."""
    out: dict[str, Wanted] = {}
    order: dict[str, tuple] = {}
    for item in sorted(items, key=lambda i: (i.path, i.line_number)):
        day = _day(item.task)
        if day is None:
            continue
        plain, tags = _plain(item.task.description, global_filter)
        key = _key(item, plain, day)
        if key in out:
            # The same words on the same day in one note, or a 🆔 written twice: one event shows both.
            logger.debug("caldav task push: a second task with the key %s is shown by the first one's event", key)
            continue
        title = plain or "(task)"
        if day < today:
            # Shown today with its own day in front, so an undone task keeps coming back.
            title = f"[{day.isoformat()}] {title}"
            day = today
        if len(title) > SUMMARY_MAX_CHARS:
            title = title[: SUMMARY_MAX_CHARS - 1] + "…"
        repeat = getattr(item.task, "recurrence", None)
        notes = [plain]
        if repeat:
            notes.append(f"Repeats: {repeat}")
        notes.append(f"In {item.path}")
        out[key] = Wanted(key=key, summary=title, day=day, description="\n".join(notes), url=url_for(item),
                          categories=tags)
        # Highest priority first; then the longest overdue; then as the vault lists them.
        order[key] = (getattr(item.task, "priority", "3"), _day(item.task), item.path, item.line_number)
    turns: dict[dt.date, int] = {}
    for key in sorted(out, key=lambda k: (out[k].day, order[k])):
        want = out[key]
        out[key] = dataclasses.replace(want, slot=turns.get(want.day, 0))
        turns[want.day] = out[key].slot + 1
    return out


def render(want: Wanted, at: dt.time | None, spacing: int, length: int, tz: dt.tzinfo, now: dt.datetime) -> str:
    """The event's iCalendar text: at `at` in `tz`, plus `spacing` minutes per earlier task that day, with a
    reminder at its start, `length` minutes long; else all-day without one. A turn past the day's end stays at
    its last slot."""
    calendar = icalendar.Calendar()
    calendar.add("prodid", "-//obsidian-mcp//task push//EN")
    calendar.add("version", "2.0")
    event = icalendar.Event()
    event.add("uid", want.uid)
    event.add("dtstamp", now.astimezone(dt.timezone.utc))
    event.add("summary", want.summary)
    if at is None:
        event.add("dtstart", want.day)
        event.add("dtend", want.day + dt.timedelta(days=1))
    else:
        minutes = min(at.hour * 60 + at.minute + want.slot * spacing, 24 * 60 - length)
        start = dt.datetime.combine(want.day, dt.time(minutes // 60, minutes % 60), tz)
        event.add("dtstart", start)
        event.add("dtend", start + dt.timedelta(minutes=length))
    event.add("transp", "TRANSPARENT")
    event.add("description", want.description)
    if want.url:
        event.add("url", want.url)
    if want.categories:
        event.add("categories", list(want.categories))
    event.add(KEY_PROPERTY, want.key)
    if at is not None:
        alarm = icalendar.Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", want.summary)
        alarm.add("trigger", dt.timedelta(0), parameters={"RELATED": "START"})
        event.add_component(alarm)
    calendar.add_component(event)
    return ical.serialize(calendar)


def _shape(event) -> tuple:
    """What the push writes and checks: the same tuple for an event as written and as read back."""
    def text(name):
        value = event.get(name)
        return None if value is None else str(value)

    start = event.get("dtstart")
    end = event.get("dtend")
    categories = event.get("categories")
    if categories is not None:
        lists = categories if isinstance(categories, list) else [categories]
        categories = tuple(str(c) for item in lists for c in item.cats)
    alarms = tuple(sorted(
        (str(a.get("action")), str(a.get("trigger").dt if a.get("trigger") is not None else None),
         str(a.get("trigger").params.get("RELATED", "START")) if a.get("trigger") is not None else None)
        for a in event.walk("VALARM")))
    # STATUS, LOCATION, CLASS and added or removed dates are not written by the push, but an app setting
    # one (a task "cancelled" on the phone) changes what the owner sees, so the event is set back.
    return (text("summary"), start.dt if start is not None else None, end.dt if end is not None else None,
            text("description"), text("url"), categories or None, text(KEY_PROPERTY), alarms,
            text("rrule"), text("transp"), text("status"), text("location"), text("class"),
            "EXDATE" in event, "RDATE" in event)


def _parsed_event(data: str):
    calendar = ical.parse_calendar(data)
    events = list(calendar.walk("VEVENT"))
    return events[0] if len(events) == 1 else None


def _push_key(data: str) -> str | None:
    """The task key of an object the push made, or None for anyone else's: by `X-VAULT-TASK`, else by UID."""
    for event in ical.parse_calendar(data).walk("VEVENT"):
        if event.get(KEY_PROPERTY) is not None:
            return str(event.get(KEY_PROPERTY))
        uid = str(event.get("uid") or "")
        if uid.startswith(UID_PREFIX) and len(uid) > len(UID_PREFIX):
            return uid[len(UID_PREFIX):]
    return None


# ── One pass ─────────────────────────────────────────────────────────────

async def run_pass(cfg: config.CalDavSettings, items: list[SourceTask], today: dt.date, global_filter: str,
                   url_for: Callable[[SourceTask], str | None], state: PushState,
                   now: dt.datetime | None = None, report: PassReport | None = None) -> PassReport:
    """Bring `CALDAV_TASKS_CALENDAR` in line with `items`, counting into `report`.

    Raises:
        client.CalDavError: the calendar cannot be listed or found (nothing was written), or the server
            stopped answering part-way (`report` holds what was done).
    """
    from src.plugins.caldav import tools

    now = now or dt.datetime.now(dt.timezone.utc)
    at = event_time(cfg)
    tz = config.zone(cfg)
    want = wanted(items, today, global_filter, url_for)
    report = report if report is not None else PassReport()
    async with client.Client(cfg) as dav:
        found = [c for c in await dav.calendars() if c.events]
        matches = tools._matching(found, cfg.tasks_calendar.strip())
        if len(matches) != 1:
            raise client.CalDavError(
                "calendar_not_configured",
                f"CALDAV_TASKS_CALENDAR {cfg.tasks_calendar!r} names {len(matches) or 'no'} event calendar"
                f"{'s' if len(matches) > 1 else ''} of this login, so the owner should set it to one calendar's "
                "name or id")
        calendar = matches[0]
        if calendar.writable is False:
            raise client.CalDavError("calendar_read_only",
                                     f"CALDAV_TASKS_CALENDAR {calendar.name!r} is read-only for this login")
        ours, extras = await asyncio.to_thread(_by_task, await dav.stored(calendar))
        for extra in extras:
            await _delete(dav, extra, report)

        gone = frozenset(set(ours) - set(want))
        if len(ours) >= MASS_DELETE_FLOOR and len(gone) * 2 > len(ours):
            state.held_passes = state.held_passes + 1 if gone == state.held else 1
            state.held = gone
            if state.held_passes < MASS_DELETE_PASSES:
                logger.warning("caldav task push: %d of the %d events would be deleted at once; waiting for the "
                               "same on %d passes in a row (%d so far)", len(gone), len(ours), MASS_DELETE_PASSES,
                               state.held_passes)
                report.held_deletes = len(gone)
                gone = frozenset()
        else:
            state.held, state.held_passes = frozenset(), 0

        for key in sorted(gone):
            await _delete(dav, ours[key], report)
        writes, unrendered = await asyncio.to_thread(_to_write, cfg, want, ours, at, tz, now)
        report.failed += len(unrendered)
        _log_unrendered(state, unrendered)
        for key, existing, name, text in writes:
            try:
                if existing is None:
                    await dav.put(client.object_href(calendar, name), text, create=True)
                    report.created += 1
                else:
                    await dav.put(existing.href, text, etag=existing.etag)
                    report.changed += 1
            except client.CalDavError as exc:
                if exc.code == "calendar_unavailable":
                    raise
                # A conflict (changed on a phone meanwhile) or an event refused: the next pass retries.
                logger.warning("caldav task push: writing the event for task %s failed (%s)", key, exc.code)
                report.failed += 1
    return report


# Reading and rendering events takes milliseconds each, and there is one of each per task: these two run in a
# thread, or every call the server is answering would wait for them.

def _key_from_name(href: str) -> str | None:
    """The task key in the object name the push gives its events, or None for any other name."""
    uid = unquote(href.rsplit("/", 1)[-1]).removesuffix(".ics")
    return uid.removeprefix(UID_PREFIX) or None if uid.startswith(UID_PREFIX) else None


def _by_task(stored: list[client.CalendarObject]) -> tuple[dict[str, client.CalendarObject],
                                                           list[client.CalendarObject]]:
    """The push's own events by task key, and the ones to delete because their task has two."""
    ours: dict[str, client.CalendarObject] = {}
    extras = []
    for obj in stored:
        try:
            key = _push_key(obj.data)
        except ical.EventError:
            # Its name still says whose it is. Left out, it would hold the name its task's new event needs,
            # and stay for good once the task is ticked.
            key = _key_from_name(obj.href)
        if key is None:
            continue   # not the push's: left alone
        if key in ours:
            # Two events for one task (a write retried after a lost answer, a copy an app made): the one
            # at the push's own name stays, so its UID is never left in the trash for a re-creation to meet.
            own = client.new_object_name(f"{UID_PREFIX}{key}")
            obj, extra = (obj, ours[key]) if obj.href.endswith("/" + own) else (ours[key], obj)
            extras.append(extra)
        ours[key] = obj
    return ours, extras


def _to_write(cfg: config.CalDavSettings, want: dict[str, Wanted], ours: dict[str, client.CalendarObject],
              at: dt.time | None, tz: dt.tzinfo, now: dt.datetime
              ) -> tuple[list[tuple[str, client.CalendarObject | None, str, str]], dict[str, Exception]]:
    """`(task key, its event if it has one, the event's object name, its text)` for each task whose event is
    missing or no longer says what it should, and the error of each task that could not be made into
    an event.

    All of them are prepared before the first is written, so a task or an event that breaks costs only itself.
    """
    out, failed = [], {}
    for key, item in sorted(want.items()):
        try:
            text = render(item, at, cfg.tasks_spacing_minutes, cfg.tasks_length_minutes, tz, now)
            shape = _shape(_parsed_event(text))
        except Exception as exc:  # noqa: BLE001 - logged and counted by the pass; the other tasks go on
            failed[key] = exc
            continue
        existing = ours.get(key)
        if existing is None or _stored_shape(existing) != shape:
            out.append((key, existing, client.new_object_name(item.uid), text))
    return out, failed


def _log_unrendered(state: PushState, failed: dict[str, Exception]) -> None:
    """Log each task that could not be made into an event once, then every hour while it lasts: it fails at
    every pass until someone changes the task."""
    clock = _clock() if failed else 0.0
    state.unrendered = {key: at for key, at in state.unrendered.items() if key in failed}
    for key, exc in failed.items():
        if key not in state.unrendered or clock - state.unrendered[key] >= SKIP_RELOG_SECONDS:
            state.unrendered[key] = clock
            logger.error("caldav task push: task %s could not be made into an event", key, exc_info=exc)


def _stored_shape(obj: client.CalendarObject) -> tuple | None:
    """What a stored event says, or None when it can't be read (an app wrote two starts, say): it is then
    rewritten."""
    try:
        event = _parsed_event(obj.data)
        return None if event is None else _shape(event)
    except Exception as exc:  # noqa: BLE001 - icalendar raises by property type; the rewrite repairs it
        logger.info("caldav task push: an event could not be read (%s) and is written again", type(exc).__name__)
        return None


async def _delete(dav: client.Client, obj: client.CalendarObject, report: PassReport) -> None:
    try:
        # For good, not into Nextcloud's trash bin: a ticked task would sit there a month, and its UID
        # there may refuse the event's re-creation when the task is unticked.
        await dav.delete(obj.href, etag=obj.etag, trash=False)
        report.deleted += 1
    except client.CalDavError as exc:
        if exc.code == "calendar_unavailable":
            raise
        if exc.code != "not_found":
            logger.warning("caldav task push: deleting an event failed (%s)", exc.code)
            report.failed += 1


# ── The vault's side ─────────────────────────────────────────────────────

async def vault_tasks(cfg: config.CalDavSettings) -> tuple[list[SourceTask], dt.date, str]:
    """The open, dated tasks the index holds, less the excluded tags; the owner's today; the global filter.

    Raises:
        PushSkipped: the indexer is not healthy, or the Tasks settings cannot be applied.
    """
    from sqlalchemy import select

    from src.database import async_session
    from src.mcp_server import tools as core
    from src.models.db import ForkNoteTask, NoteMetadata
    from src.services import indexer_health
    from src.services.fork_tasks import ops as task_ops
    from src.services.fork_tasks import query as tq

    trouble = indexer_health.index_trouble()
    if trouble is not None:
        raise PushSkipped(f"the task index may be incomplete: {trouble}")
    try:
        task_settings, registry, today = await core._task_context(None)
        gf = task_settings.global_filter
        lines = tq.query_lines(path=None, status="not_done", status_types=None, tags=None,
                               exclude_tags=cfg.tasks_exclude_tags, area_tag=None, due=None, scheduled=None,
                               starts=None, happens="has", priority=None, text=None)
        filters = tq.parse_global_query(task_settings.global_query, today, global_filter=gf)
        filters += [tq.parse_filter_line(line, today, global_filter=gf) for line in lines]
    except (task_ops.TaskOpError, tq.QueryError) as exc:
        raise PushSkipped(f"the tasks cannot be read as the Tasks plugin would ({exc})") from exc

    async with async_session() as session:
        rows = (await session.execute(
            select(NoteMetadata.file_path, ForkNoteTask.line_number, ForkNoteTask.line)
            .join(NoteMetadata, NoteMetadata.id == ForkNoteTask.note_id)
            .where(core._note_owner_predicate(None), ForkNoteTask.kind == "task")
        )).all()

    def evaluate() -> list[SourceTask]:
        out = []
        for row in rows:
            task = task_ops.parse_line(row.line, row.file_path, task_settings, registry)
            if task is None:
                continue
            entry = tq.Entry(row.file_path, row.line_number, task, row.line)
            if all(f.test(entry) for f in filters):
                out.append(SourceTask(row.file_path, row.line_number, row.line, task))
        return out

    try:
        return await asyncio.to_thread(evaluate), today, gf
    except task_ops.TaskOpError as exc:
        raise PushSkipped(f"the tasks cannot be read as the Tasks plugin would ({exc})") from exc


def _url_for(item: SourceTask) -> str | None:
    from src.services import open_note_url

    return open_note_url.open_task_url(item.path, item.line, getattr(item.task, "id", "") or None)


# ── The loop ─────────────────────────────────────────────────────────────


def _log_now(state: PushState, reason: str) -> bool:
    """Whether a pass that did not run is logged: when its reason changes, and again every hour while it lasts,
    since a skip that goes on leaves ticked tasks on the phone and a log line every pass would bury the rest."""
    clock = _clock()
    if reason != state.last_skip or clock - state.skip_logged_at >= SKIP_RELOG_SECONDS:
        state.last_skip, state.skip_logged_at = reason, clock
        return True
    return False

async def push_loop(cfg: config.CalDavSettings,
                    source: Callable[[config.CalDavSettings], Awaitable[tuple[list[SourceTask], dt.date, str]]]
                    = vault_tasks, *, passes: int | None = None) -> None:
    """Run a pass every `CALDAV_TASKS_INTERVAL_SECONDS`, until cancelled (or `passes` passes, for tests).

    A pass that cannot run is logged when its reason changes, and the next one tries again.
    """
    state = PushState()
    done = 0
    logger.info("caldav task push: on, into %r every %d s from %s, %d min apart, leaving out tasks tagged %s",
                cfg.tasks_calendar, cfg.tasks_interval_seconds, cfg.tasks_time or "no time (all-day)",
                cfg.tasks_spacing_minutes, ", ".join(cfg.tasks_exclude_tags) or "nothing")
    while passes is None or done < passes:
        done += 1
        report = PassReport()
        items: list[SourceTask] = []
        try:
            items, today, gf = await source(cfg)
            await run_pass(cfg, items, today, gf, _url_for, state, report=report)
            STATUS.ran(report.failed)
            if state.last_skip is not None:
                logger.info("caldav task push: running again")
                state.last_skip = None
            if report.changes():
                logger.info("caldav task push: %d tasks; %d events created, %d changed, %d deleted, %d deletions "
                            "held, %d failed", len(items), report.created, report.changed, report.deleted,
                            report.held_deletes, report.failed)
            else:
                logger.debug("caldav task push: %d tasks, calendar already in line", len(items))
        except (PushSkipped, client.CalDavError, ValueError) as exc:
            if report.changes():
                logger.info("caldav task push: stopped part-way; %d events created, %d changed, %d deleted, %d "
                            "failed", report.created, report.changed, report.deleted, report.failed)
            text = str(getattr(exc, "message", None) or exc)
            if _log_now(state, getattr(exc, "code", None) or str(exc)):
                logger.warning("caldav task push: pass skipped: %s", text)
            STATUS.skipped(text)
        except Exception as exc:  # noqa: BLE001 - a bug in one pass must not stop the push; logged whole
            if _log_now(state, f"error: {type(exc).__name__}"):
                logger.exception("caldav task push: the pass failed; the next one tries again")
            STATUS.skipped(f"the pass failed ({type(exc).__name__}), which the server's log shows")
        if passes is None or done < passes:
            await asyncio.sleep(cfg.tasks_interval_seconds)
