"""The agent ledger's entries: refs, validation, add, update, get, search.

The ledger is **primary data** (D-109; docs/architecture/agent-ledger.md):
quirks, feedback, proposals and rule cases, which nothing in the vault can
rebuild. So every write here is one transaction that either lands whole or not at all, every
change keeps the previous version in `ledger_revisions` with a reason, and an
update names the revision it was based on and is refused if the entry moved
since. The database enforces the structure (per-kind fields, statuses, owner
checks on every link, no deletes, append-only history); this module enforces
what depends on the request: known areas and topics, the expected revision,
reasons, and the response bounds.

Summary views and topics live in `ledger_views.py`, vectors and the meaning
search in `ledger_embed.py`. The tool layer (`src/mcp_server/tools.py`, end)
only maps arguments and results.
"""

from __future__ import annotations

import hashlib
import json
import re
import time as _time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from functools import reduce
from zoneinfo import ZoneInfo

from sqlalchemy import ARRAY, Text, and_, case, cast, delete, func, insert, literal, or_, select, text, union_all, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.auth.session import current_actor
from src.config import settings
from src.models import db
from src.models.db import (
    LedgerCaseRule,
    LedgerDigest,
    LedgerDigestLine,
    LedgerDigestSource,
    LedgerEntry,
    LedgerEntryLink,
    LedgerEntryTopic,
    LedgerEntryWords,
    LedgerRefCounter,
    LedgerRevision,
    LedgerTopic,
    NoteMetadata,
)
from src.services import timing
from src.services.fork_tasks import area_lookup, ops as task_ops, query as task_query
from src.services.fts import websearch_text
from src.services.ledger_tasks import CASE_REFS_SHOWN, case_when

# ── Limits ───────────────────────────────────────────────────────────────────

TITLE_MAX = 150
BODY_MAX = 16000
REASON_MAX = 2000
AUTHOR_MAX = 100
#: `ledger_get` reads at most this many refs per call.
GET_MAX_REFS = 20
#: `ledger_update(refs=…, seen=true)` marks at most this many per call.
SEEN_MAX_REFS = 100
SEARCH_DEFAULT_LIMIT = 20
SEARCH_MAX_LIMIT = 100
#: Similar entries `ledger_add` returns, so a duplicate is caught at once.
SIMILAR_MAX = 5
#: A list or a related/topic argument holds at most this many items.
LIST_ARG_MAX = 20
#: Entries whose stored words the sweep computes per scope and index pass.
WORDS_SWEEP_BATCH = 200

#: Per-kind fields, the ones a kind must have, and their caps (characters).
KIND_FIELDS: dict[str, dict[str, int]] = {
    "quirk": {"certainty": 16, "certainty_note": 2000, "sources": 4000},
    "feedback": {"subtype": 32, "component": 300, "leads": 4000},
    "proposal": {
        "target": 500, "proposed_text": 16000, "final_text": 16000, "changes": 4000, "owner_reason": 4000,
    },
    "case": {
        "outcome": 16, "expected": 4000, "expected_by": 8, "owner_words": 4000, "agent_did": 4000,
        "sources": 4000,
    },
}
#: Changes to what an entry says, as `update` names them in its `changed` list. A seen, topic, area,
#: related, origin, observed_on or case-rule change only files or links the entry: what cites it holds
#: as it did, so it flags no summary-view line (ledger F17) and lists no dependants.
CONTENT_CHANGES = frozenset(("title", "body", "status", "handled_account", "superseded_by",
                             *(f for fs in KIND_FIELDS.values() for f in fs)))


def is_content_change(change: str) -> bool:
    """Whether one of `update`'s `changed` items (`body (appended)`, `topic +x`) changes what the entry says."""
    return change.split(" ", 1)[0] in CONTENT_CHANGES


REQUIRED_FIELDS = {
    "quirk": ("certainty",), "feedback": ("subtype",), "proposal": ("target", "proposed_text"),
    "case": ("outcome", "expected", "expected_by"),
}
ENUM_FIELDS = {
    "certainty": db.LEDGER_CERTAINTIES, "subtype": db.LEDGER_FEEDBACK_SUBTYPES,
    "outcome": db.LEDGER_CASE_OUTCOMES, "expected_by": db.LEDGER_CASE_EXPECTED_BY,
}

#: Statuses a search with `status="active"` (the default) returns. A proposal's
#: outcome is its record, so every outcome stays active; what leaves the
#: default searches is a closed lifecycle: stale, handled, dismissed,
#: retired (a case whose expected behaviour the owner changed), superseded,
#: retracted.
ACTIVE_STATUSES = ("current", "to_triage", "open", "accepted", "adjusted", "rejected", "withdrawn")
CLOSED_STATUSES = ("stale", "handled", "dismissed", "retired", "superseded", "retracted")
ALL_STATUSES = ACTIVE_STATUSES + CLOSED_STATUSES
#: Statuses `ledger_add` may set; the closing ones need an update with a reason.
ADD_STATUSES = {
    "quirk": ("current", "stale"),
    "feedback": ("open", "to_triage"),
    "proposal": ("accepted", "adjusted", "rejected", "withdrawn"),
    "case": ("current",),
}
#: A proposal's cases `ledger_get` lists; past it, `cases_total` says how many.
GET_CASES_MAX = 50

_REF = re.compile(r"\s*([QqFfPpCc])0*([0-9]{1,6})\s*\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_LETTER_KIND = {letter: kind for kind, letter in db.LEDGER_KIND_LETTERS.items()}


class LedgerError(Exception):
    """A refusal: nothing was written. `code` is a declared refusal code.

    `allowed` lists the valid values (with descriptions) when the caller named
    an unknown one, so the next call can be right; `current_revision` is set
    for `stale_revision`.
    """

    def __init__(self, code: str, message: str, *, allowed: list | None = None,
                 current_revision: int | None = None, problems: list[dict] | None = None):
        super().__init__(message)
        self.code = code
        self.allowed = allowed
        self.current_revision = current_revision
        #: When a call had more than one problem: each one, as
        #: `{field, code, message, allowed?}`, so one refusal names them all.
        self.problems = problems


def invalid(message: str, **kw) -> LedgerError:
    return LedgerError("invalid_argument", message, **kw)


_NOTHING_WRITTEN = re.compile(r"\s*Nothing was written\.\s*\Z")


class Problems:
    """The refusals one write call collects, so a single answer names them all.

    Tonight's lesson (ledger F34): an agent refused for its title, then for a
    missing field, then for a wrong value learns one rule per call. Every
    check that does not depend on another failing runs; `raise_if_any` then
    refuses once. One problem is refused exactly as before; several become
    one `invalid_argument` (or their shared code) with a `problems` list.
    """

    def __init__(self) -> None:
        self.items: list[tuple[str, LedgerError]] = []

    @contextmanager
    def check(self, field_name: str):
        try:
            yield
        except LedgerError as exc:
            self.add(field_name, exc)

    def add(self, field_name: str, exc: LedgerError) -> None:
        if exc.problems:
            for p in exc.problems:
                inner = LedgerError(p["code"], p["message"], allowed=p.get("allowed"))
                self.items.append((p["field"], inner))
        else:
            # A nested collector's single problem keeps its own, finer field.
            self.items.append((getattr(exc, "field", None) or field_name, exc))

    def failed(self, *field_names: str) -> bool:
        return any(name in field_names for name, _ in self.items)

    def raise_if_any(self) -> None:
        if not self.items:
            return
        if len(self.items) == 1:
            name, exc = self.items[0]
            exc.field = name
            raise exc
        listed = []
        for name, exc in self.items:
            entry = {"field": name, "code": exc.code, "message": _NOTHING_WRITTEN.sub("", str(exc))}
            if exc.allowed:
                entry["allowed"] = exc.allowed
            listed.append(entry)
        codes = {p["code"] for p in listed}
        code = codes.pop() if len(codes) == 1 else "invalid_argument"
        message = (f"{len(listed)} problems, so nothing was written. "
                   + " ".join(f"({i}) {p['field']}: {p['message']}" for i, p in enumerate(listed, 1))
                   + " Each is also in `problems`, with the allowed values where there is a list.")
        raise LedgerError(code, message, problems=listed)


# ── Small pure helpers ───────────────────────────────────────────────────────

def owner_key(uid: int | None) -> int:
    """The `owner_key` value for a caller: user ids start at 1, single-user mode is 0."""
    return 0 if uid is None else int(uid)


def parse_ref(raw: str) -> tuple[str, int]:
    """`(kind, number)` for `Q14`, `q014`, `F3`; `LedgerError` otherwise."""
    match = _REF.match(raw or "") if isinstance(raw, str) else None
    if match is None:
        raise invalid(f"{raw!r} is not a ledger ref, which is a letter Q, F, P or C and a number, such as Q14 or F3.")
    return _LETTER_KIND[match.group(1).upper()], int(match.group(2))


def new_ref(kind: str, number: int) -> str:
    return f"{db.LEDGER_KIND_LETTERS[kind]}{number}"


def today() -> date:
    """The owner's local date (`TASKS_TIMEZONE`), as the task tools use it."""
    return task_ops.owner_today(settings.tasks_timezone)


def parse_day(raw: str, name: str) -> date:
    value = (raw or "").strip()
    if value == "today":
        return today()
    if not _DATE.match(value):
        raise invalid(f"{name} must be YYYY-MM-DD or 'today' (got {raw!r}).")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid(f"{name} {raw!r} is not a real calendar date.") from None


def day_start_utc(day: date) -> datetime:
    """Midnight of `day` in the owner's zone, as a UTC instant."""
    zone = ZoneInfo(settings.tasks_timezone)
    return datetime.combine(day, time(0), zone).astimezone(timezone.utc)


def clean_title(raw: str) -> str:
    title = (raw or "").strip()
    if not title:
        raise invalid("title is required, as one line saying what the entry is about.")
    if "\n" in title or "\r" in title:
        raise invalid("title must be one line, so put the detail in body.")
    if len(title) > TITLE_MAX:
        raise invalid(f"title is {len(title)} characters, but it may be at most {TITLE_MAX}. Put the detail in body.")
    return title


def check_body(body: str) -> str:
    if len(body) > BODY_MAX:
        raise LedgerError("size_limit", f"body is {len(body)} characters, but it may be at most {BODY_MAX}. "
                          "Nothing was written.")
    return body


def clean_reason(raw: str | None) -> str:
    reason = (raw or "").strip()
    if not reason:
        raise invalid("reason is required, saying why this change is made.")
    if len(reason) > REASON_MAX:
        raise invalid(f"reason is {len(reason)} characters, but it may be at most {REASON_MAX}.")
    return reason


def clean_author(raw: str | None) -> str | None:
    if raw is None:
        return None
    author = raw.strip()
    if not author:
        return None
    if len(author) > AUTHOR_MAX or "\n" in author:
        raise invalid(f"author is your own name, one line of at most {AUTHOR_MAX} characters.")
    return author


def bounded_list(values, name: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise invalid(f"{name} must be a list of strings.")
    if len(values) > LIST_ARG_MAX:
        raise invalid(f"{name} holds {len(values)} items, but it may hold at most {LIST_ARG_MAX}.")
    return values


def created_by() -> str:
    """The calling credential's label (`api_key:<name>`, `oauth:<client>`), set by the server."""
    actor = current_actor.get()
    if actor is None:
        return "server"
    kind, label, _ref = actor
    return f"{kind}:{label or '?'}"[:255]


def embed_text(entry) -> str:
    """The text an entry is searched and embedded by: its title, body and own fields."""
    parts = [entry.title, entry.body]
    for name in ("component", "leads", "certainty_note", "target", "proposed_text", "final_text", "changes",
                 "expected", "owner_words", "agent_did"):
        value = getattr(entry, name, None)
        if value:
            parts.append(value)
    return "\n\n".join(p for p in parts if p)


def content_hash(text_: str) -> str:
    return hashlib.sha256(text_.encode("utf-8")).hexdigest()


def _owner(model, uid: int | None):
    return model.owner_key == owner_key(uid)


# ── Areas and topics (validation) ────────────────────────────────────────────

async def area_index(session: AsyncSession, uid: int | None) -> task_query.AreaIndex:
    """Every `area_tag` the caller's indexed notes declare, with descriptions."""
    owner = NoteMetadata.user_id.is_(None) if uid is None else NoteMetadata.user_id == uid
    rows = (await session.execute(
        select(NoteMetadata.file_path, NoteMetadata.frontmatter).where(
            owner, NoteMetadata.frontmatter.has_key("area_tag")
        )
    )).all()
    return task_query.AreaIndex.from_rows([(r.file_path, r.frontmatter) for r in rows])


def areas_allowed(index: task_query.AreaIndex) -> list[dict]:
    return [{"name": tag, "description": desc, "main_note": path} for tag, path, desc in index.described()]


async def resolve_area(session: AsyncSession, uid: int | None, name: str) -> str:
    """`area/<slug>` for a slug, tag or main note name; refused with the list otherwise.

    A main note the index doesn't have yet is read from disk (`area_lookup`, ledger F50).
    """
    index = await area_index(session, uid)
    try:
        return await area_lookup.lookup(
            index, name, uid, workaround="leave the area out meanwhile and set it with ledger_update once it is indexed")
    except task_query.QueryError as exc:
        raise invalid(f"{exc}. Nothing was written.", allowed=areas_allowed(index)) from None


async def topics_allowed(session: AsyncSession, uid: int | None) -> list[dict]:
    rows = (await session.execute(
        select(LedgerTopic.slug, LedgerTopic.kind, LedgerTopic.description)
        .where(_owner(LedgerTopic, uid), LedgerTopic.status == "active")
        .order_by(LedgerTopic.slug)
    )).all()
    return [{"name": r.slug, "kind": r.kind, "description": r.description} for r in rows]


async def merge_targets(session: AsyncSession, uid: int | None) -> dict[str, tuple[int, str]]:
    """`{slug: (id, slug) of the active topic it leads to}`, itself for an active one.

    A merge's target may be merged later, so the pointers are followed to the
    end; they never loop, since a merge takes an active target.
    """
    rows = {r.id: r for r in (await session.execute(
        select(LedgerTopic.id, LedgerTopic.slug, LedgerTopic.merged_into).where(_owner(LedgerTopic, uid)))).all()}
    out = {}
    for row in rows.values():
        end = row
        while end.merged_into is not None:
            end = rows[end.merged_into]
        out[row.slug] = (end.id, end.slug)
    return out


async def resolve_topics(session: AsyncSession, uid: int | None, slugs: list[str]) -> dict[str, int]:
    """`{slug: id}` for active topics; refuses unknown or merged ones with the list.

    The rows are share-locked for the rest of the transaction: a merge takes
    them for update, so a merge and a write naming the topic run one after the
    other, and a write that waited reads the merged status and is refused
    instead of linking an entry to a topic no search reaches any more.
    """
    wanted = [s.strip().lower() for s in slugs]
    if not wanted:
        return {}
    rows = (await session.execute(
        select(LedgerTopic.id, LedgerTopic.slug, LedgerTopic.status, LedgerTopic.merged_into)
        .where(_owner(LedgerTopic, uid), LedgerTopic.slug.in_(wanted))
        .order_by(LedgerTopic.id).with_for_update(read=True)
    )).all()
    found = {r.slug: r for r in rows}
    merged = [r for r in rows if r.status == "merged"]
    if merged:
        targets = await merge_targets(session, uid)
        names = ", ".join(f"{r.slug} (merged into {targets[r.slug][1]})" for r in merged)
        raise invalid(f"topic {names} was merged, so use the topic it was merged into. Nothing was written.",
                      allowed=await topics_allowed(session, uid))
    unknown = [s for s in wanted if s not in found]
    if unknown:
        raise invalid(
            f"these topics are unknown: {', '.join(unknown)}. Use one of the listed topics, or create one first "
            "with ledger_topic_edit. Nothing was written.",
            allowed=await topics_allowed(session, uid),
        )
    return {slug: found[slug].id for slug in wanted}


_ONLY_CASES_TAKE_RULES = "only a case takes rules."


async def resolve_rules(session: AsyncSession, uid: int | None, refs: list[str]) -> dict[int, str]:
    """`{proposal id: ref}` for the rules a case names: each an existing proposal of the caller's.

    A rule is named by the proposal ref it carries (`P41`). Every ref that is
    not one is refused together (`Problems`). The rows are key-share-locked,
    the lock the link's foreign key takes anyway: an update of the proposal
    (FOR NO KEY UPDATE) never waits on it.
    """
    problems = Problems()
    parsed: list[tuple[str, int]] = []
    for raw in refs:
        with problems.check("rules"):
            kind, number = parse_ref(raw)
            if kind != "proposal":
                raise invalid(f"{raw.strip()} is a {kind}, not a proposal, but a case is tied to a rule through the "
                              "proposal ref the rule carries ([P41]).")
            parsed.append((raw.strip(), number))
    found: dict[int, str] = {}
    if parsed:
        rows = (await session.execute(
            select(LedgerEntry.id, LedgerEntry.number, LedgerEntry.ref)
            .where(_owner(LedgerEntry, uid), LedgerEntry.kind == "proposal",
                   LedgerEntry.number.in_(sorted({n for _r, n in parsed})))
            .order_by(LedgerEntry.id).with_for_update(read=True, key_share=True)
        )).all()
        by_number = {r.number: r for r in rows}
        missing = [raw for raw, n in parsed if n not in by_number]
        if missing:
            problems.add("rules", LedgerError(
                "not_found", f"proposal{'s' if len(missing) > 1 else ''} {', '.join(missing)} not found. A case's "
                "rules must be existing proposals (ledger_search kinds=[\"proposal\"]). Nothing was written."))
        found = {by_number[n].id: by_number[n].ref for _r, n in parsed if n in by_number}
    problems.raise_if_any()
    return found


def validate_details(kind: str, details: dict | None, *, for_add: bool) -> dict:
    """The kind's own fields from `details`; unknown keys and bad values refused.

    On update a `None` value clears an optional field.
    """
    if details is None:
        details = {}
    if not isinstance(details, dict):
        raise invalid("details must be an object of the kind's own fields.")
    allowed = KIND_FIELDS[kind]
    problems = Problems()
    unknown = sorted(set(details) - set(allowed))
    if unknown:
        problems.add("details", invalid(
            f"{', '.join(unknown)} is not a field of a {kind}. A {kind}'s fields are {', '.join(allowed)} "
            f"(required: {', '.join(REQUIRED_FIELDS[kind])}). Nothing was written.",
            allowed=[{"name": k} for k in allowed],
        ))
    out = {}
    for name, value in details.items():
        if name not in allowed:
            continue
        with problems.check(f"details.{name}"):
            if value is None:
                if name in REQUIRED_FIELDS[kind]:
                    raise invalid(f"{name} is required for a {kind} and cannot be cleared.")
                out[name] = None
                continue
            if not isinstance(value, str):
                raise invalid(f"details.{name} must be text.")
            value = value.strip()
            if name in ENUM_FIELDS:
                if value not in ENUM_FIELDS[name]:
                    raise invalid(f"details.{name} must be one of {', '.join(ENUM_FIELDS[name])} (got {value!r}).",
                                  allowed=[{"name": v} for v in ENUM_FIELDS[name]])
            elif not value:
                raise invalid(f"details.{name} is empty, so leave it out instead.")
            if len(value) > allowed[name]:
                raise invalid(f"details.{name} is {len(value)} characters, but it may be at most {allowed[name]}.")
            out[name] = value
    if for_add:
        for name in REQUIRED_FIELDS[kind]:
            if name not in details:
                values = ENUM_FIELDS.get(name)
                problems.add(f"details.{name}", invalid(
                    f"a {kind} needs details.{name}"
                    + (f", set to one of {', '.join(values)}." if values else ".") + " Nothing was written.",
                    allowed=[{"name": v} for v in values] if values else None))
    problems.raise_if_any()
    return out


# ── Reading rows ─────────────────────────────────────────────────────────────

async def find_entries(session: AsyncSession, uid: int | None, refs: list[str], *, lock: bool | str = False):
    """`({ref_as_given: entry}, [not found])` for the caller's entries."""
    parsed = [(raw, *parse_ref(raw)) for raw in refs]
    if not parsed:
        return {}, []
    stmt = select(LedgerEntry).where(
        _owner(LedgerEntry, uid),
        or_(*[and_(LedgerEntry.kind == kind, LedgerEntry.number == number) for _r, kind, number in parsed]),
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True)
    elif lock:
        # FOR NO KEY UPDATE: it does not conflict with the KEY SHARE lock every
        # foreign-key insert takes on the row it cites, so citing an entry
        # (a view line's source, a related link) never deadlocks with
        # updating it.
        stmt = stmt.with_for_update(key_share=True)
    rows = (await session.execute(stmt)).scalars().all()
    by_key = {(e.kind, e.number): e for e in rows}
    found, missing = {}, []
    for raw, kind, number in parsed:
        entry = by_key.get((kind, number))
        if entry is None:
            missing.append(raw)
        else:
            found[raw] = entry
    return found, missing


async def entry_topics(session: AsyncSession, entry_ids: list[int]) -> dict[int, list[str]]:
    rows = (await session.execute(
        select(LedgerEntryTopic.entry_id, LedgerTopic.slug)
        .join(LedgerTopic, LedgerTopic.id == LedgerEntryTopic.topic_id)
        .where(LedgerEntryTopic.entry_id.in_(entry_ids))
        .order_by(LedgerTopic.slug)
    )).all()
    out: dict[int, list[str]] = {i: [] for i in entry_ids}
    for r in rows:
        out[r.entry_id].append(r.slug)
    return out


async def entry_related(session: AsyncSession, entry_ids: list[int]) -> dict[int, list[dict]]:
    """See-also entries per entry, both directions (a link is stored once), by ref:
    `{entry id: [{ref, kind, title, status}]}`.

    Each comes with its title and status so a reader of `ledger_get` can tell
    which related entries matter without opening each one (owner, 2026-11-21, F152).
    """
    a = select(LedgerEntryLink.entry_id.label("me"), LedgerEntryLink.related_id.label("other")).where(
        LedgerEntryLink.entry_id.in_(entry_ids))
    b = select(LedgerEntryLink.related_id.label("me"), LedgerEntryLink.entry_id.label("other")).where(
        LedgerEntryLink.related_id.in_(entry_ids))
    pairs = (await session.execute(a.union_all(b))).all()
    others = {p.other for p in pairs}
    rows = {r.id: r for r in (await session.execute(
        select(LedgerEntry.id, LedgerEntry.ref, LedgerEntry.kind, LedgerEntry.title, LedgerEntry.status)
        .where(LedgerEntry.id.in_(others))
    )).all()} if others else {}
    out: dict[int, list[dict]] = {i: [] for i in entry_ids}
    for p in pairs:
        r = rows[p.other]
        out[p.me].append({"ref": r.ref, "kind": r.kind, "title": r.title, "status": r.status})
    for listed in out.values():
        listed.sort(key=lambda item: _ref_sort_key(item["ref"]))
    return out


def _ref_sort_key(ref: str):
    kind, number = parse_ref(ref)
    return (db.LEDGER_KINDS.index(kind), number)


async def case_rules(session: AsyncSession, case_ids: list[int]) -> dict[int, list[dict]]:
    """The rules (proposals) each case is tied to: `{case id: [{id, ref, title, status, when}]}`, by number.

    `when` is `before` or `since` the proposal's `observed_on` (`case_when`).
    """
    out: dict[int, list[dict]] = {i: [] for i in case_ids}
    if not case_ids:
        return out
    case_ = aliased(LedgerEntry)
    rows = (await session.execute(
        select(LedgerCaseRule.case_id, LedgerEntry.id, LedgerEntry.ref, LedgerEntry.title, LedgerEntry.status,
               LedgerEntry.observed_on, case_.observed_on.label("case_day"))
        .join(LedgerEntry, LedgerEntry.id == LedgerCaseRule.rule_id)
        .join(case_, case_.id == LedgerCaseRule.case_id)
        .where(LedgerCaseRule.case_id.in_(case_ids))
        .order_by(LedgerEntry.number)
    )).all()
    for r in rows:
        out[r.case_id].append({"id": r.id, "ref": r.ref, "title": r.title, "status": r.status,
                               "when": case_when(r.case_day, r.observed_on)})
    return out


async def rule_cases(session: AsyncSession, rule_ids: list[int]) -> dict[int, list[dict]]:
    """The cases tied to each rule (proposal): `{rule id: [{ref, title, outcome, status, when}]}`,
    current ones first, then by number. `when` is `before` or `since` the proposal's `observed_on`
    (`case_when`)."""
    out: dict[int, list[dict]] = {i: [] for i in rule_ids}
    if not rule_ids:
        return out
    rule = aliased(LedgerEntry)
    rows = (await session.execute(
        select(LedgerCaseRule.rule_id, LedgerEntry.ref, LedgerEntry.title, LedgerEntry.outcome, LedgerEntry.status,
               LedgerEntry.observed_on, rule.observed_on.label("rule_day"))
        .join(LedgerEntry, LedgerEntry.id == LedgerCaseRule.case_id)
        .join(rule, rule.id == LedgerCaseRule.rule_id)
        .where(LedgerCaseRule.rule_id.in_(rule_ids))
        .order_by(case((LedgerEntry.status == "current", 0), else_=1), LedgerEntry.number)
    )).all()
    for r in rows:
        out[r.rule_id].append({"ref": r.ref, "title": r.title, "outcome": r.outcome, "status": r.status,
                               "when": case_when(r.observed_on, r.rule_day)})
    return out


def snapshot(entry: LedgerEntry, topics: list[str], related: list[str], superseded_ref: str | None,
             rules: list[str] | None = None) -> dict:
    """The entry as it is, for the history: every field an update can change."""
    out = {
        "title": entry.title, "body": entry.body, "status": entry.status, "origin": entry.origin,
        "area": entry.area_tag, "observed_on": entry.observed_on.isoformat(), "author": entry.author,
        "topics": topics, "related": related,
    }
    if entry.kind == "case":
        out["rules"] = rules or []
    if entry.kind == "feedback":
        out["seen"] = entry.seen
    for name in KIND_FIELDS[entry.kind]:
        out[name] = getattr(entry, name)
    if superseded_ref is not None:
        out["superseded_by"] = superseded_ref
    if entry.handled_account is not None:
        out["handled_account"] = entry.handled_account
        out["handled_at"] = entry.handled_at.isoformat() if entry.handled_at else None
    return out


async def superseding_refs(session: AsyncSession, ids: list[int]) -> dict[int, str]:
    ids = [i for i in ids if i is not None]
    if not ids:
        return {}
    return dict((await session.execute(select(LedgerEntry.id, LedgerEntry.ref).where(LedgerEntry.id.in_(ids)))).all())


# ── Summary-view flags (shared with ledger_views) ────────────────────────────

@dataclass
class Flagged:
    line_id: int
    digest: str
    text: str
    reason: str


def _joined_reasons(earlier: str | None, reason: str) -> str:
    """Every reason a line is under review for, newest last: `resolve` answers all of them at once.
    Past `REASON_MAX`, the earlier ones are cut."""
    if not earlier:
        return reason
    room = REASON_MAX - len(reason) - 2
    if len(earlier) > room:
        earlier = earlier[:max(0, room - 1)] + "…"
    return f"{earlier}; {reason}"[-REASON_MAX:]


async def flag_lines(session: AsyncSession, uid: int | None, line_ids: list[int], reason: str,
                     who: str, author: str | None) -> list[Flagged]:
    """Mark live lines for review, each with a history row; returns what was flagged."""
    if not line_ids:
        return []
    reason = reason[:REASON_MAX]
    lines = (await session.execute(
        select(LedgerDigestLine, LedgerDigest.slug)
        .join(LedgerDigest, LedgerDigest.id == LedgerDigestLine.digest_id)
        .where(_owner(LedgerDigestLine, uid), LedgerDigestLine.id.in_(line_ids),
               LedgerDigestLine.removed_at.is_(None))
        .order_by(LedgerDigestLine.id)
        .with_for_update(of=LedgerDigestLine, key_share=True)
    )).all()
    out = []
    for line, slug in lines:
        session.add(LedgerRevision(
            user_id=line.user_id, line_id=line.id, revision=line.revision, action="flag", reason=reason,
            before=line_snapshot(line, None), created_by=who, author=author,
        ))
        line.review_reason = _joined_reasons(line.review_reason, reason)
        line.needs_review = True
        line.revision += 1
        line.updated_at = func.now()
        out.append(Flagged(line.id, slug, line.text, reason))
    return out


def line_snapshot(line: LedgerDigestLine, sources: list[str] | None) -> dict:
    out = {"row": line.row_label, "column": line.column_label, "position": line.position, "text": line.text,
           "needs_review": line.needs_review, "review_reason": line.review_reason,
           "removed": line.removed_at is not None}
    if sources is not None:
        out["sources"] = sources
    return out


async def lines_citing(session: AsyncSession, entry_ids: list[int]) -> list[int]:
    rows = (await session.execute(
        select(LedgerDigestSource.line_id).distinct()
        .join(LedgerDigestLine, LedgerDigestLine.id == LedgerDigestSource.line_id)
        .where(LedgerDigestSource.entry_id.in_(entry_ids), LedgerDigestLine.removed_at.is_(None))
    )).scalars().all()
    return list(rows)


async def check_challenges(session: AsyncSession, uid: int | None, raw) -> list[int]:
    """Line ids an entry says it contradicts; each must be a live line of the caller's."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in raw):
        raise invalid("challenges must be a list of summary-view line ids (ledger_digest with with_ids=true).")
    if len(raw) > LIST_ARG_MAX:
        raise invalid(f"challenges holds {len(raw)} lines, but it may hold at most {LIST_ARG_MAX}.")
    ids = sorted(set(raw))
    live = set((await session.execute(
        select(LedgerDigestLine.id).where(_owner(LedgerDigestLine, uid), LedgerDigestLine.id.in_(ids),
                                          LedgerDigestLine.removed_at.is_(None))
    )).scalars().all())
    unknown = [i for i in ids if i not in live]
    if unknown:
        raise LedgerError("not_found", f"summary-view line(s) {unknown} do not exist or were removed. Nothing was written.")
    return ids


# ── View-due hints ───────────────────────────────────────────────────────────

async def view_hints(session: AsyncSession, uid: int | None, topic_ids: list[int] | None = None) -> list[dict]:
    """Topics whose current quirks are numerous and mostly cited by no view line."""
    threshold = int(settings.ledger_view_hint_min_quirks)
    cited = (
        select(LedgerDigestSource.entry_id)
        .join(LedgerDigestLine, LedgerDigestLine.id == LedgerDigestSource.line_id)
        .where(LedgerDigestLine.removed_at.is_(None))
    )
    is_cited = LedgerEntry.id.in_(cited)
    stmt = (
        select(LedgerTopic.slug, func.count().label("n"),
               func.count().filter(~is_cited).label("uncited"))
        .select_from(LedgerEntryTopic)
        .join(LedgerTopic, LedgerTopic.id == LedgerEntryTopic.topic_id)
        .join(LedgerEntry, LedgerEntry.id == LedgerEntryTopic.entry_id)
        .where(_owner(LedgerTopic, uid), LedgerEntry.kind == "quirk", LedgerEntry.status == "current")
        .group_by(LedgerTopic.slug)
    )
    if topic_ids is not None:
        if not topic_ids:
            return []
        stmt = stmt.where(LedgerTopic.id.in_(topic_ids))
    rows = (await session.execute(stmt)).all()
    return [
        {"topic": r.slug, "current_quirks": r.n, "not_in_any_view": r.uncited,
         "hint": (f"Topic {r.slug} holds {r.n} current quirks and {r.uncited} of them are in no summary "
                  "view, so extend a view that covers it, or create one (ledger_digest_edit), and tell the owner.")}
        for r in rows if r.n >= threshold and r.uncited * 2 > r.n
    ]


# ── Keyword matching ─────────────────────────────────────────────────────────

def search_document():
    """The words an entry is found by: its ref, title, body and own fields.

    Slashes are read as spaces, here and in `tsquery_for`: PostgreSQL takes
    `ledger_add/ledger_update` for one path, which neither name would find.
    A change to this text changes `WORDS_FORM`.

    The one expression for them: `store_words` stores it per entry, and
    `words_hits` computes it on the spot for an entry without a current
    stored row, so both give the same vector and the same rank.
    """
    doc = func.replace(func.concat_ws(" ", LedgerEntry.ref, *text_columns()), "/", " ")
    parts = [func.to_tsvector(literal(cfg).cast(text_regconfig()), doc) for cfg in settings.fts_configs]
    return reduce(lambda a, b: a.op("||")(b), parts)


#: Which text `search_document` reads, part of a stored row's key, so that rows of another form are
#: computed again rather than read.
WORDS_FORM = "slash-split"


def words_configs() -> str:
    """The form and the `FTS_CONFIGS` a stored row's words are computed under, in order.

    In order, not sorted: `||` shifts the right vector's positions, which
    `ts_rank_cd` reads, so another order can give other ranks.
    """
    return f"{WORDS_FORM}:{','.join(settings.fts_configs)}"


def _current_words():
    """Join condition: the entry's stored words are current.

    The history trigger (migration 1002) makes every change to an entry's
    content raise its revision, so a row computed at the entry's revision
    under the running `FTS_CONFIGS` holds exactly what `search_document()`
    would compute now.
    """
    return and_(LedgerEntryWords.entry_id == LedgerEntry.id, LedgerEntryWords.revision == LedgerEntry.revision,
                LedgerEntryWords.configs == literal(words_configs(), Text))


async def store_words(session: AsyncSession, entry_ids) -> None:
    """Compute and store the words of `entry_ids`, as this transaction sees them.

    Called by the writers after their flush, so a search sees an entry's new
    words as soon as the write commits, and by the sweep. A row never goes
    back to an older revision: the sweep may have read an entry just before
    a writer changed it.
    """
    ids = sorted(set(entry_ids))
    if not ids:
        return
    stmt = pg_insert(LedgerEntryWords).from_select(
        ["entry_id", "revision", "configs", "words"],
        select(LedgerEntry.id, LedgerEntry.revision, literal(words_configs(), Text), search_document())
        .where(LedgerEntry.id.in_(ids)).order_by(LedgerEntry.id),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[LedgerEntryWords.entry_id],
        set_={"revision": stmt.excluded.revision, "configs": stmt.excluded.configs, "words": stmt.excluded.words},
        where=LedgerEntryWords.revision <= stmt.excluded.revision,
    )
    await session.execute(stmt)


async def store_missing_words(session: AsyncSession, uid: int | None) -> int:
    """Store the words of up to `WORDS_SWEEP_BATCH` of `uid`'s entries that lack current ones.

    Entries imported, written before migration 1005 or by hand, or last
    stored under other `FTS_CONFIGS`, are searched correctly meanwhile, only
    slower. Returns how many it stored; the caller commits.
    """
    ids = (await session.execute(
        select(LedgerEntry.id).outerjoin(LedgerEntryWords, _current_words())
        .where(LedgerEntry.owner_key == owner_key(uid), LedgerEntryWords.entry_id.is_(None))
        .order_by(LedgerEntry.id).limit(WORDS_SWEEP_BATCH)
    )).scalars().all()
    await store_words(session, ids)
    return len(ids)


def words_hits(columns, clauses, tsquery, limit: int):
    """The statement for the entries matching `tsquery`, best first: `columns` plus `rank`.

    Entries with current stored words are found through their GIN index, so
    the cost follows the matches rather than the ledger's size; the others
    (none, once the sweep has passed) get their words computed on the spot.
    `columns` must include `LedgerEntry.id`, the tie-break.

    `OFFSET 0` keeps PostgreSQL from testing `doc @@ tsquery` before the join
    that drops the entries with stored words. Without it, one entry lacking
    them had every entry's words computed on every search.
    """
    stored = (
        select(*columns, func.ts_rank_cd(LedgerEntryWords.words, tsquery).label("rank"))
        .join(LedgerEntryWords, _current_words())
        .where(*clauses, LedgerEntryWords.words.op("@@")(tsquery))
    )
    lacking = (
        select(*columns, search_document().label("doc"))
        .outerjoin(LedgerEntryWords, _current_words())
        .where(*clauses, LedgerEntryWords.entry_id.is_(None))
        .offset(0).subquery()
    )
    computed = (
        select(*(c for c in lacking.c if c.key != "doc"), func.ts_rank_cd(lacking.c.doc, tsquery).label("rank"))
        .where(lacking.c.doc.op("@@")(tsquery))
    )
    hits = union_all(stored, computed).subquery()
    return select(hits).order_by(hits.c.rank.desc(), hits.c.id).limit(limit)


#: An entry's text fields: what it says, and so what it can cite.
TEXT_FIELDS = ("title", "body", "component", "leads", "certainty_note", "sources", "target", "proposed_text",
               "final_text", "changes", "owner_reason", "handled_account", "expected", "owner_words", "agent_did")


def text_columns():
    return [getattr(LedgerEntry, name) for name in TEXT_FIELDS]


def entry_texts(entry) -> list[str]:
    """Each of an entry's text fields, for finding the refs it cites."""
    return [v for v in (getattr(entry, name, None) for name in TEXT_FIELDS) if v]


def text_regconfig():
    from sqlalchemy.dialects.postgresql import REGCONFIG

    return REGCONFIG()


async def telling_words(session: AsyncSession, query: str) -> str:
    """`query` without the words any configured FTS config calls a stop word ("the", "from"), for `any_word`.

    Each config drops only its own language's, so with several of them "the"
    still matched nearly every entry, and each match has to be ranked. The
    query as it is when nothing else is left.
    """
    words = _any_words(query)
    if not words:
        return query
    word = func.unnest(cast(words, ARRAY(Text))).column_valued("word")
    told = [func.length(func.to_tsvector(literal(cfg).cast(text_regconfig()), word)) > 0
            for cfg in settings.fts_configs]
    kept = set((await session.execute(select(word).where(*told))).scalars())
    return " ".join(w for w in words if w in kept) or query


def words_left_out(query: str, asked: str) -> list[str]:
    """The words `telling_words` dropped from `query` to give `asked`: a word common in one configured language
    may be the telling one in another (French "son"), so the caller is told."""
    kept = set(_any_words(asked))
    return [w for w in _any_words(query) if w not in kept]


def _any_words(query: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\w{3,}", query.replace("/", " ").lower())))


def tsquery_for(query: str, *, any_word: bool = False):
    """The query as a tsquery under every configured FTS config (OR-ed), read as `search_document` is."""
    query = query.replace("/", " ")
    if any_word:
        query = " or ".join(_any_words(query)) or query
    parts = [func.websearch_to_tsquery(literal(cfg).cast(text_regconfig()), websearch_text(query))
             for cfg in settings.fts_configs]
    return reduce(lambda a, b: a.op("||")(b), parts)


# ── Filters ──────────────────────────────────────────────────────────────────

@dataclass
class Filters:
    kinds: list[str] = field(default_factory=list)
    area: str | None = None
    #: With `area`: the active topics belonging to that area, `{id: slug}`.
    #: An entry filed under another area that carries one of them is found
    #: by the area too (an entry has one area, but its topics can tie it to
    #: others).
    area_topics: dict[int, str] = field(default_factory=dict)
    no_area: bool = False
    topic_ids: list[int] = field(default_factory=list)
    statuses: tuple[str, ...] = ACTIVE_STATUSES
    origin: str | None = None
    unseen: bool = False
    since: date | None = None
    #: The `tasks` filter: only feedback with these numbers (see ledger_tasks).
    feedback_numbers: tuple[int, ...] | None = None
    #: The `rule` filter: only the cases tied to this proposal (its id).
    rule_id: int | None = None

    def where(self, uid: int | None) -> list:
        clauses = [_owner(LedgerEntry, uid), LedgerEntry.status.in_(self.statuses)]
        if self.kinds:
            clauses.append(LedgerEntry.kind.in_(self.kinds))
        if self.area is not None:
            by_area = LedgerEntry.area_tag == self.area
            if self.area_topics:
                by_area = or_(by_area, LedgerEntry.id.in_(select(LedgerEntryTopic.entry_id).where(
                    LedgerEntryTopic.topic_id.in_(sorted(self.area_topics)))))
            clauses.append(by_area)
        if self.no_area:
            clauses.append(LedgerEntry.area_tag.is_(None))
        for topic_id in self.topic_ids:
            clauses.append(LedgerEntry.id.in_(
                select(LedgerEntryTopic.entry_id).where(LedgerEntryTopic.topic_id == topic_id)))
        if self.origin is not None:
            clauses.append(LedgerEntry.origin == self.origin)
        if self.unseen:
            clauses.append(and_(LedgerEntry.kind == "feedback", LedgerEntry.seen.is_(False)))
        if self.since is not None:
            clauses.append(LedgerEntry.updated_at >= day_start_utc(self.since))
        if self.feedback_numbers is not None:
            clauses.append(and_(LedgerEntry.kind == "feedback", LedgerEntry.number.in_(self.feedback_numbers)))
        if self.rule_id is not None:
            clauses.append(LedgerEntry.id.in_(
                select(LedgerCaseRule.case_id).where(LedgerCaseRule.rule_id == self.rule_id)))
        return clauses


def parse_statuses(status) -> tuple[str, ...]:
    if status is None or status == "active":
        return ACTIVE_STATUSES
    if status == "closed":
        return CLOSED_STATUSES
    if status == "any":
        return ALL_STATUSES
    values = [status] if isinstance(status, str) else status
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise invalid("status must be active, closed, any, a status, or a list of statuses.")
    unknown = [v for v in values if v not in ALL_STATUSES]
    if unknown:
        raise invalid(
            f"status {', '.join(unknown)} is unknown. A status is active (default), closed, any, or any of "
            f"{', '.join(ALL_STATUSES)}.",
            allowed=[{"name": s} for s in ("active", "closed", "any", *ALL_STATUSES)],
        )
    return tuple(values)


async def build_filters(session: AsyncSession, uid: int | None, *, kinds=None, area=None, topics=None,
                        status=None, origin=None, unseen=False, since=None, rule=None) -> Filters:
    f = Filters(statuses=parse_statuses(status), unseen=bool(unseen))
    for kind in bounded_list(kinds, "kinds"):
        if kind not in db.LEDGER_KINDS:
            raise invalid(f"kind {kind!r} is unknown, since the kinds are {', '.join(db.LEDGER_KINDS)}.")
        f.kinds.append(kind)
    if area is not None:
        if area.strip().lower() == "none":
            f.no_area = True
        else:
            f.area = await resolve_area(session, uid, area)
            f.area_topics = dict((await session.execute(
                select(LedgerTopic.id, LedgerTopic.slug).where(
                    _owner(LedgerTopic, uid), LedgerTopic.area_tag == f.area, LedgerTopic.status == "active")
            )).all())
    topics = bounded_list(topics, "topics")
    if topics:
        # A filter may name a merged topic: its entries moved to the target.
        known = await merge_targets(session, uid)
        unknown = [t for t in topics if t.strip().lower() not in known]
        if unknown:
            raise invalid(f"these topics are unknown: {', '.join(unknown)}.", allowed=await topics_allowed(session, uid))
        f.topic_ids = sorted({known[t.strip().lower()][0] for t in topics})
    if origin is not None:
        if origin not in db.LEDGER_ORIGINS:
            raise invalid("origin must be agent or owner.")
        f.origin = origin
    if since is not None:
        f.since = parse_day(since, "since")
    if rule is not None:
        kind, number = parse_ref(rule)
        if kind != "proposal":
            raise invalid(f"rule is a proposal ref such as P41, the ref a rule carries (got {rule!r}).")
        f.rule_id = (await session.execute(select(LedgerEntry.id).where(
            _owner(LedgerEntry, uid), LedgerEntry.kind == "proposal", LedgerEntry.number == number))).scalar()
        if f.rule_id is None:
            raise LedgerError("not_found", f"proposal {rule.strip()} was not found.")
    return f


async def via_topics(session: AsyncSession, filters: Filters, rows) -> dict[int, str]:
    """`{entry id: topic slugs}` for rows an area filter found through a topic, not their own area."""
    ids = [r.id for r in rows if filters.area is not None and r.area_tag != filters.area]
    if not ids or not filters.area_topics:
        return {}
    out: dict[int, list[str]] = {}
    for entry_id, topic_id in (await session.execute(
        select(LedgerEntryTopic.entry_id, LedgerEntryTopic.topic_id).where(
            LedgerEntryTopic.entry_id.in_(ids), LedgerEntryTopic.topic_id.in_(sorted(filters.area_topics)))
    )).all():
        out.setdefault(entry_id, []).append(filters.area_topics[topic_id])
    return {k: ", ".join(sorted(v)) for k, v in out.items()}


# ── Add ──────────────────────────────────────────────────────────────────────

@dataclass
class AddOutcome:
    entry: LedgerEntry
    topics: list[str]
    related: list[str]
    #: None when they could not be read (the entry is written regardless).
    similar: list[dict] | None
    flagged: list[Flagged]
    hints: list[dict]
    notes: list[str]
    #: Set when the entry got no area or no topics: `names()`, for the nudge.
    names: dict | None = None
    #: A case: the refs of the rules (proposals) it was tied to.
    rules: list[str] = field(default_factory=list)


async def _next_number(session: AsyncSession, uid: int | None, kind: str) -> int:
    """The kind's next number for this owner, from its counter row (locked).

    A missing counter starts from the highest number in use, so entries
    imported without one are never collided with.
    """
    highest = select(func.coalesce(func.max(LedgerEntry.number), 0)).where(
        _owner(LedgerEntry, uid), LedgerEntry.kind == kind).scalar_subquery()
    stmt = pg_insert(LedgerRefCounter).values(user_id=uid, kind=kind, last_number=highest + 1)
    stmt = stmt.on_conflict_do_update(
        index_elements=["owner_key", "kind"],
        set_={"last_number": func.greatest(LedgerRefCounter.last_number, highest) + 1},
    ).returning(LedgerRefCounter.last_number)
    return int((await session.execute(stmt)).scalar_one())


async def add_entry(
    session: AsyncSession, uid: int | None, *, kind: str, title: str, body: str = "", area: str | None = None,
    topics=None, details=None, related=None, origin: str = "agent", observed_on: str | None = None,
    seen: bool | None = None, status: str | None = None, author: str | None = None, challenges=None,
    rules=None,
) -> AddOutcome:
    # Every independent check runs and one refusal names every problem
    # (`Problems`); a check that depends on a failed one is skipped.
    started = _time.perf_counter()
    problems = Problems()
    with problems.check("kind"):
        if kind not in db.LEDGER_KINDS:
            raise invalid(f"kind must be one of {', '.join(db.LEDGER_KINDS)} (got {kind!r}).",
                          allowed=[{"name": k} for k in db.LEDGER_KINDS])
    with problems.check("title"):
        title = clean_title(title)
    with problems.check("body"):
        body = check_body(body or "")
    with problems.check("author"):
        author = clean_author(author)
    with problems.check("origin"):
        if origin not in db.LEDGER_ORIGINS:
            raise invalid("origin must be agent or owner.", allowed=[{"name": o} for o in db.LEDGER_ORIGINS])
    kind_ok = not problems.failed("kind")
    fields: dict = {}
    if kind_ok:
        with problems.check("details"):
            fields = validate_details(kind, details, for_add=True)
    notes: list[str] = []

    area_tag = None
    with problems.check("area"):
        area_tag = await resolve_area(session, uid, area) if area else None
    if kind_ok and not problems.failed("area", "origin"):
        with problems.check("status"):
            if status is None:
                status = {"quirk": "current", "case": "current",
                          "feedback": "open" if area_tag else "to_triage"}.get(kind)
                if status is None:
                    raise invalid("a proposal needs a status, which is its outcome: accepted, adjusted, rejected or withdrawn.",
                                  allowed=[{"name": s} for s in ADD_STATUSES["proposal"]])
            if status not in ADD_STATUSES[kind]:
                raise invalid(
                    f"a new {kind} can be {', '.join(ADD_STATUSES[kind])} (got {status!r}). Closing an entry is an "
                    "update with a reason.", allowed=[{"name": s} for s in ADD_STATUSES[kind]])
            if kind == "feedback":
                if status == "open" and area_tag is None:
                    raise invalid("open feedback needs an area, since feedback with no area is to_triage.")
                if status == "to_triage" and area_tag is not None:
                    raise invalid("feedback with an area is open, not to_triage.")
        with problems.check("seen"):
            if kind == "feedback":
                if seen is None:
                    seen = origin == "owner"
                if origin == "owner" and not seen:
                    raise invalid("feedback from the owner is seen from the start (seen cannot be false).")
            elif seen is not None:
                raise invalid("only feedback has seen.")
        if not problems.failed("status", "details"):
            with problems.check("details.final_text"):
                if status in ("accepted", "adjusted") and not fields.get("final_text"):
                    raise invalid(f"an {status} proposal needs details.final_text, the version that went in.")

    topic_ids: dict[str, int] = {}
    with problems.check("topics"):
        topic_ids = await resolve_topics(session, uid, bounded_list(topics, "topics"))
    related_entries: dict = {}
    with problems.check("related"):
        related_entries, missing = await find_entries(session, uid, bounded_list(related, "related"))
        if missing:
            raise LedgerError("not_found", f"related entr{'y' if len(missing) == 1 else 'ies'} "
                              f"{', '.join(missing)} not found. Nothing was written.")
    rule_ids: dict[int, str] = {}
    with problems.check("rules"):
        listed = bounded_list(rules, "rules")
        if listed and kind_ok and kind != "case":
            raise invalid(_ONLY_CASES_TAKE_RULES)
        if listed and kind_ok:
            rule_ids = await resolve_rules(session, uid, listed)
    challenged: list[int] = []
    with problems.check("challenges"):
        challenged = await check_challenges(session, uid, challenges)
    day = None
    with problems.check("observed_on"):
        day = parse_day(observed_on, "observed_on") if observed_on else today()
    problems.raise_if_any()

    number = await _next_number(session, uid, kind)
    entry = LedgerEntry(
        user_id=uid, kind=kind, number=number, ref=new_ref(kind, number), status=status, origin=origin,
        title=title, body=body, area_tag=area_tag, seen=seen if kind == "feedback" else None,
        observed_on=day, created_by=created_by(), author=author, revision=1, content_hash="", **fields,
    )
    entry.content_hash = content_hash(embed_text(entry))
    session.add(entry)
    await session.flush()

    for topic_id in sorted(set(topic_ids.values())):
        session.add(LedgerEntryTopic(user_id=uid, entry_id=entry.id, topic_id=topic_id))
    for other in {e.id: e for e in related_entries.values()}.values():
        if other.id != entry.id:
            low, high = sorted((entry.id, other.id))
            session.add(LedgerEntryLink(user_id=uid, entry_id=low, related_id=high))
    for rule_id in sorted(rule_ids):
        session.add(LedgerCaseRule(user_id=uid, case_id=entry.id, rule_id=rule_id))
    flagged = await flag_lines(
        session, uid, challenged, f"{entry.ref} says it contradicts this line: {title}", entry.created_by, author)
    await session.flush()
    await store_words(session, [entry.id])
    await session.commit()
    timing.add_ms("write_ms", _time.perf_counter() - started)
    started = _time.perf_counter()
    # Read after the commit, so the write's locks (the kind's ref counter
    # above all) are not held while they run: they only inform the answer,
    # and a failure among them must not be answered as "nothing written".
    similar, hints, vocabulary = None, [], None
    try:
        similar = await similar_entries(session, uid, entry)
        hints = await view_hints(session, uid, sorted(set(topic_ids.values()))) if kind == "quirk" else []
        vocabulary = await names(session, uid) if area_tag is None or not topic_ids else None
    except Exception as exc:  # noqa: BLE001 - the entry is written; the note says what is missing
        # No rollback: it would expire `entry`, which the answer reads. The
        # caller's session closes, ending the failed read.
        notes.append(f"{entry.ref} was written, but what comes with the answer (similar entries, view hints, "
                     f"area and topic names) could not be read ({type(exc).__name__}), so search for duplicates "
                     "with ledger_search, and ledger_topics lists the names.")
    timing.add_ms("similar_ms", _time.perf_counter() - started)
    return AddOutcome(
        entry=entry, topics=sorted(topic_ids), related=sorted({e.ref for e in related_entries.values()},
                                                              key=_ref_sort_key),
        similar=similar, flagged=flagged, hints=hints, notes=notes, names=vocabulary,
        rules=sorted(rule_ids.values(), key=_ref_sort_key),
    )


async def similar_entries(session: AsyncSession, uid: int | None, entry: LedgerEntry) -> list[dict]:
    """Up to five active entries sharing words with `entry`'s title, best first.

    Words only: a new entry has no vector yet, and the write never waits for
    one. Not a refusal: a fuzzy score must not block logging.
    """
    rows = (await session.execute(words_hits(
        (LedgerEntry.id, LedgerEntry.ref, LedgerEntry.kind, LedgerEntry.status, LedgerEntry.title,
         LedgerEntry.area_tag, LedgerEntry.outcome),
        (_owner(LedgerEntry, uid), LedgerEntry.id != entry.id, LedgerEntry.status.in_(ACTIVE_STATUSES)),
        tsquery_for(await telling_words(session, entry.title), any_word=True), SIMILAR_MAX,
    ))).all()
    topics = await entry_topics(session, [r.id for r in rows]) if rows else {}
    out = []
    for r in rows:
        item = {"ref": r.ref, "kind": r.kind, "status": r.status, "title": r.title}
        if r.outcome:
            item["outcome"] = r.outcome
        if r.area_tag:
            item["area"] = r.area_tag
        if topics.get(r.id):
            item["topics"] = topics[r.id]
        out.append(item)
    return out


async def names(session: AsyncSession, uid: int | None) -> dict[str, str]:
    """The area and topic names an entry can carry, one comma-separated line each.

    Put where agents already are (`ledger_search`, a `ledger_add` that set
    none) so an entry gets them without a separate `ledger_topics` call
    (ledger F34): names only, descriptions stay in `ledger_topics` and the
    guide. Areas without their `area/` prefix, which every tool accepts.
    """
    index = await area_index(session, uid)
    areas = [tag.removeprefix(task_query.AREA_PREFIX) for tag, _path, _desc in index.described()]
    topics = [t["name"] for t in await topics_allowed(session, uid)]
    return {"areas": ", ".join(areas) or "none declared", "topics": ", ".join(topics) or "none yet"}


# ── Rule cases: what a superseded rule leaves behind ────────────────────────
#
# A case write no longer says a rule "may not be holding" or that a slip with
# no rule repeats another (owner's decision, 2026-11-16): logging time was the
# wrong place, and two slips can come from one conversation. Which rules keep
# slipping is looked at in the monthly review, from `ledger_search` and
# `ledger_get`, and a rule's cases since it was adopted show where it is
# reworded (the note writers' proposal lines).

def _canonical(ref: str) -> str:
    """`P41` for a stored ref such as `P041` (imported refs keep their zeros)."""
    return f"{ref[0].upper()}{int(ref[1:])}"


def _capped_refs(refs: list[str]) -> str:
    """The first `CASE_REFS_SHOWN` refs, then `+N` for the rest."""
    shown = ", ".join(map(_canonical, refs[:CASE_REFS_SHOWN]))
    return shown + (f", +{len(refs) - CASE_REFS_SHOWN}" if len(refs) > CASE_REFS_SHOWN else "")


async def superseded_rule_note(session: AsyncSession, entry: LedgerEntry) -> str | None:
    """For a proposal just superseded: its current cases stay on it, where agents no longer look.

    A note naming them and the proposal that holds the rule now, so the agent
    can tie the ones that test the same rule to it. Nothing is moved.
    """
    if entry.kind != "proposal" or entry.status != "superseded" or entry.superseded_by is None:
        return None
    cases = [c["ref"] for c in (await rule_cases(session, [entry.id]))[entry.id] if c["status"] == "current"]
    if not cases:
        return None
    target = (await superseding_refs(session, [entry.superseded_by])).get(entry.superseded_by, "?")
    return (f"{_canonical(entry.ref)} has {len(cases)} current case{'s' if len(cases) != 1 else ''} "
            f"({_capped_refs(cases)}), so tie them to {_canonical(target)} too (ledger_update rules_add on each) if "
            "they test the same rule.")


# ── Update ───────────────────────────────────────────────────────────────────

_UNSET = object()


@dataclass
class UpdateOutcome:
    entry: LedgerEntry
    changed: list[str]
    flagged: list[Flagged]
    notes: list[str]


def _append_paragraph(body: str, text_: str) -> str:
    addition = text_.strip()
    if not addition:
        raise invalid("append is empty.")
    stamp = today().isoformat()
    return (body.rstrip() + "\n\n" if body.strip() else "") + f"{stamp}: {addition}"


async def update_entry(session: AsyncSession, uid: int | None, **kw) -> UpdateOutcome:
    """Change one entry; see `_update_entry`.

    Autoflush is off for the whole change, so the entry reaches the database
    in one UPDATE with its revision already bumped: the history trigger
    (migration 1002) refuses at commit any change to an entry that did not go
    up exactly one revision with the old version kept.
    """
    with session.no_autoflush:
        return await _update_entry(session, uid, **kw)


async def _update_entry(
    session: AsyncSession, uid: int | None, *, ref: str, expected_revision: int | None, reason: str | None,
    title=None, body=None, append=None, status=None, area=None, topics_add=None, topics_remove=None,
    details=None, superseded_by=None, handled_account=None, related=None, author=None, challenges=None,
    seen=None, observed_on=None, origin=None, rules_add=None, rules_remove=None,
) -> UpdateOutcome:
    problems = Problems()
    with problems.check("expected_revision"):
        if expected_revision is None:
            raise invalid("expected_revision is required, set to the revision you read (ledger_get or ledger_search).")
    with problems.check("reason"):
        reason = clean_reason(reason)
    with problems.check("author"):
        author = clean_author(author)
    found, missing = await find_entries(session, uid, [ref], lock=True)
    if missing:
        raise LedgerError("not_found", f"entry {ref} was not found. Nothing was written.")
    entry = found[ref]
    if expected_revision is not None and entry.revision != expected_revision:
        raise LedgerError(
            "stale_revision",
            f"{entry.ref} is at revision {entry.revision}, not {expected_revision}, because it changed since you read "
            "it. Read it again (ledger_get, history=true shows what changed), then decide. Nothing was written.",
            current_revision=entry.revision,
        )
    # From here every independent check runs and one refusal names every
    # problem (`Problems`). The entry may be half-changed when one fails;
    # nothing is flushed (autoflush is off) and the caller's session closes
    # without a commit, so none of it lands.
    with problems.check("body"):
        if body is not None and append is not None:
            raise invalid("give body (replace it) or append (add a dated paragraph), not both.")

    ids = [entry.id]
    topics_before = (await entry_topics(session, ids))[entry.id]
    related_before = [r["ref"] for r in (await entry_related(session, ids))[entry.id]]
    sup = await superseding_refs(session, [entry.superseded_by])
    rules_before = {r["id"]: r["ref"] for r in (await case_rules(session, ids))[entry.id]}
    before = snapshot(entry, topics_before, related_before, sup.get(entry.superseded_by),
                      sorted(rules_before.values(), key=_ref_sort_key))
    changed: list[str] = []
    notes: list[str] = []

    if title is not None:
        with problems.check("title"):
            new = clean_title(title)
            if new != entry.title:
                entry.title = new
                changed.append("title")
    if body is not None and append is None:
        with problems.check("body"):
            new = check_body(body)
            if new != entry.body:
                entry.body = new
                changed.append("body")
    if append is not None and body is None:
        with problems.check("append"):
            entry.body = check_body(_append_paragraph(entry.body, append))
            changed.append("body (appended)")
    if observed_on is not None:
        with problems.check("observed_on"):
            day = parse_day(observed_on, "observed_on")
            if day != entry.observed_on:
                entry.observed_on = day
                changed.append("observed_on")
    if origin is not None:
        with problems.check("origin"):
            if origin not in db.LEDGER_ORIGINS:
                raise invalid("origin must be agent or owner.", allowed=[{"name": o} for o in db.LEDGER_ORIGINS])
            if origin != entry.origin:
                entry.origin = origin
                changed.append("origin")
                if entry.kind == "feedback" and origin == "owner":
                    entry.seen = True
    if details is not None:
        with problems.check("details"):
            for name, value in validate_details(entry.kind, details, for_add=False).items():
                if getattr(entry, name) != value:
                    setattr(entry, name, value)
                    changed.append(name)
    if area is not None:
        with problems.check("area"):
            new_area = None if area.strip() in ("", "none") else await resolve_area(session, uid, area)
            if new_area != entry.area_tag:
                entry.area_tag = new_area
                changed.append("area")
                if entry.kind == "feedback" and status is None:
                    if new_area and entry.status == "to_triage":
                        entry.status = "open"
                        changed.append("status")
                        notes.append(f"{entry.ref} now has an area, so it moved from to_triage to open.")
                    elif new_area is None and entry.status == "open":
                        entry.status = "to_triage"
                        changed.append("status")
                        notes.append(f"{entry.ref} has no area any more, so it moved from open to to_triage.")
    if seen is not None:
        with problems.check("seen"):
            if entry.kind != "feedback":
                raise invalid("only feedback has seen.")
            if entry.seen != bool(seen):
                if entry.origin == "owner" and not seen:
                    raise invalid("feedback from the owner is always seen.")
                entry.seen = bool(seen)
                changed.append("seen")

    # The status rules read the area, the origin and the details: skipped when one of those failed.
    if not problems.failed("area", "origin") and not any(n.startswith("details") for n, _ in problems.items):
        with problems.check("status"):
            if superseded_by is not None and status not in (None, "superseded"):
                raise invalid("superseded_by goes with status superseded.")
            if status is not None:
                await _apply_status(session, uid, entry, status, superseded_by, handled_account, changed)
            elif handled_account is not None:
                if entry.status != "handled":
                    raise invalid("handled_account goes with status handled.")
                new = handled_account.strip()
                if not new or len(new) > BODY_MAX:
                    raise invalid(f"handled_account must be 1 to {BODY_MAX} characters.")
                if new != entry.handled_account:
                    entry.handled_account = new
                    changed.append("handled_account")
            elif superseded_by is not None:
                await _apply_status(session, uid, entry, "superseded", superseded_by, None, changed)
        if not problems.failed("status"):
            with problems.check("details.final_text"):
                if entry.kind == "proposal" and entry.status in ("accepted", "adjusted") and not entry.final_text:
                    raise invalid(f"an {entry.status} proposal needs details.final_text, the version that went in.")

    if topics_add or topics_remove:
        with problems.check("topics_add"):
            add_ids = await resolve_topics(session, uid, bounded_list(topics_add, "topics_add"))
            for slug, topic_id in add_ids.items():
                if slug not in topics_before:
                    await session.execute(pg_insert(LedgerEntryTopic).values(
                        user_id=entry.user_id, entry_id=entry.id, topic_id=topic_id).on_conflict_do_nothing())
                    changed.append(f"topic +{slug}")
        with problems.check("topics_remove"):
            remove = [t.strip().lower() for t in bounded_list(topics_remove, "topics_remove")]
            not_on = [t for t in remove if t not in topics_before]
            if not_on:
                raise invalid(f"{entry.ref} has no topic {', '.join(not_on)} to remove (it has "
                              f"{', '.join(topics_before) or 'none'}).")
            if remove:
                remove_ids = list((await resolve_topics(session, uid, remove)).values())
                await session.execute(delete(LedgerEntryTopic).where(
                    LedgerEntryTopic.entry_id == entry.id, LedgerEntryTopic.topic_id.in_(remove_ids)))
                changed.extend(f"topic -{slug}" for slug in remove)
    if related is not None:
        with problems.check("related"):
            others, missing = await find_entries(session, uid, bounded_list(related, "related"))
            if missing:
                raise LedgerError("not_found", f"related entr{'y' if len(missing) == 1 else 'ies'} "
                                  f"{', '.join(missing)} not found. Nothing was written.")
            for other in {e.id: e for e in others.values()}.values():
                if other.id == entry.id or other.ref in related_before:
                    continue
                low, high = sorted((entry.id, other.id))
                await session.execute(pg_insert(LedgerEntryLink).values(
                    user_id=entry.user_id, entry_id=low, related_id=high).on_conflict_do_nothing())
                changed.append(f"related +{other.ref}")
    if rules_add or rules_remove:
        with problems.check("rules_add" if rules_add else "rules_remove"):
            if entry.kind != "case":
                raise invalid(_ONLY_CASES_TAKE_RULES)
            await _change_rules(session, uid, entry, rules_before, bounded_list(rules_add, "rules_add"),
                                bounded_list(rules_remove, "rules_remove"), changed)

    challenged: list[int] = []
    with problems.check("challenges"):
        challenged = await check_challenges(session, uid, challenges)
    problems.raise_if_any()
    if not changed and not challenged:
        # No rollback here: it would expire `entry` before the message reads
        # it. The caller's session closes, which rolls everything back.
        raise invalid(f"nothing to change, because every value given is what {entry.ref} already holds. "
                      "Nothing was written.")

    who = created_by()
    flagged: list[Flagged] = []
    if changed:
        session.add(LedgerRevision(
            user_id=entry.user_id, entry_id=entry.id, revision=entry.revision, action="update",
            reason=reason, before=before, created_by=who, author=author,
        ))
        if author is not None:
            entry.author = author
        entry.revision += 1
        entry.updated_at = func.now()
        entry.content_hash = content_hash(embed_text(entry))
        if any(is_content_change(c) for c in changed):
            citing = await lines_citing(session, [entry.id])
            flagged = await flag_lines(session, uid, citing, f"{entry.ref} changed: {reason}", who, author)
    flagged += await flag_lines(
        session, uid, [i for i in challenged if i not in {f.line_id for f in flagged}],
        f"{entry.ref} says it contradicts this line: {reason}", who, author)
    if changed:
        # The entry's UPDATE first (its one flush, revision already bumped),
        # so its words are computed from what this change wrote.
        await session.flush()
        await store_words(session, [entry.id])
    await session.commit()
    await session.refresh(entry)
    return UpdateOutcome(entry=entry, changed=changed, flagged=flagged, notes=notes)


async def _change_rules(session, uid, entry: LedgerEntry, before: dict[int, str], add: list[str],
                        remove: list[str], changed: list[str]) -> None:
    """Tie a case to more rules or fewer; each change goes in `changed` (`rule +P41`, `rule -P41`).

    Every problem in either list is collected (`Problems`) before anything is
    written: a malformed ref, a rule the case is not tied to, a ref named in
    both lists.
    """
    problems = Problems()

    def parsed(raws: list[str], field_name: str) -> dict[tuple[str, int], str]:
        out = {}
        for raw in raws:
            with problems.check(field_name):
                out[parse_ref(raw)] = raw.strip()
        return out

    adding, removing = parsed(add, "rules_add"), parsed(remove, "rules_remove")
    both = [removing[key] for key in removing if key in adding]
    if both:
        problems.add("rules_remove", invalid(
            f"{', '.join(both)} {'is' if len(both) == 1 else 'are'} named in both rules_add and rules_remove, "
            "so say which you mean."))
    numbers = {parse_ref(ref)[1] for ref in before.values()}
    not_on = [raw for (kind, number), raw in removing.items() if kind != "proposal" or number not in numbers]
    if not_on:
        problems.add("rules_remove", invalid(
            f"{entry.ref} is not tied to {', '.join(not_on)} (it is tied to "
            f"{', '.join(sorted(before.values(), key=_ref_sort_key)) or 'none'})."))
    rules: dict[int, str] = {}
    with problems.check("rules_add"):
        rules = await resolve_rules(session, uid, [raw for raw in adding.values()])
    problems.raise_if_any()
    for rule_id, ref in rules.items():
        if rule_id in before:
            continue
        await session.execute(pg_insert(LedgerCaseRule).values(
            user_id=entry.user_id, case_id=entry.id, rule_id=rule_id).on_conflict_do_nothing())
        changed.append(f"rule +{ref}")
    wanted = {number for kind, number in removing}
    ids = [rule_id for rule_id, ref in before.items() if parse_ref(ref)[1] in wanted]
    if ids:
        await session.execute(delete(LedgerCaseRule).where(
            LedgerCaseRule.case_id == entry.id, LedgerCaseRule.rule_id.in_(ids)))
        changed.extend(f"rule -{before[i]}" for i in sorted(ids, key=lambda i: _ref_sort_key(before[i])))


async def _apply_status(session, uid, entry: LedgerEntry, status: str, superseded_by, handled_account,
                        changed: list[str]) -> None:
    allowed = db.LEDGER_KIND_STATUSES[entry.kind] + db.LEDGER_CLOSING_STATUSES
    if status not in allowed:
        raise invalid(f"a {entry.kind} can be {', '.join(allowed)} (got {status!r}).",
                      allowed=[{"name": s} for s in allowed])
    if status in db.LEDGER_CLOSING_STATUSES and entry.status not in db.LEDGER_CLOSING_STATUSES:
        pointing = (await session.execute(select(LedgerEntry.ref).where(
            LedgerEntry.superseded_by == entry.id).order_by(LedgerEntry.id))).scalars().all()
        if pointing:
            raise invalid(
                f"{', '.join(pointing)} {'is' if len(pointing) == 1 else 'are'} superseded by {entry.ref}, so "
                f"closing {entry.ref} would leave that content in no active entry. Point "
                f"{'it' if len(pointing) == 1 else 'them'} to the entry that holds it first. Nothing was written.")
    if status == "to_triage" and entry.area_tag is not None:
        raise invalid("feedback with an area is open, not to_triage, so clear the area (area=\"\") first.")
    if status == "open" and entry.kind == "feedback" and entry.area_tag is None:
        raise invalid("open feedback needs an area, so give area as well.")
    if status == "superseded":
        if superseded_by is None:
            raise invalid("status superseded needs superseded_by, the ref of the entry that holds the content.")
        # Share-locked, so the target cannot be closed while this points to it.
        others, missing = await find_entries(session, uid, [superseded_by], lock="share")
        if missing:
            raise LedgerError("not_found", f"entry {superseded_by} was not found. Nothing was written.")
        other = others[superseded_by]
        if other.id == entry.id:
            raise invalid("an entry cannot be superseded by itself.")
        if other.status in db.LEDGER_CLOSING_STATUSES:
            raise invalid(
                f"{other.ref} is itself {other.status}, so it cannot hold {entry.ref}'s content. Point to the "
                "entry that does (a chain or a loop of superseded entries would leave the content in none). "
                "Nothing was written.")
        if other.id != entry.superseded_by:
            entry.superseded_by = other.id
            changed.append("superseded_by")
    elif superseded_by is not None:
        raise invalid("superseded_by goes with status superseded.")
    else:
        entry.superseded_by = None
    if status == "handled":
        account = (handled_account or "").strip() or (entry.handled_account if entry.status == "handled" else "")
        if not account:
            raise invalid("status handled needs handled_account, saying what was done about it, or why nothing is "
                          "left to do.")
        if len(account) > BODY_MAX:
            raise invalid(f"handled_account is {len(account)} characters, but it may be at most {BODY_MAX}.")
        if account != entry.handled_account:
            if entry.status == "handled":
                changed.append("handled_account")
            entry.handled_account = account
        if entry.status != "handled":
            entry.handled_at = func.now()
    else:
        if handled_account is not None:
            raise invalid("handled_account goes with status handled.")
        entry.handled_account = None
        entry.handled_at = None
    if status != entry.status:
        entry.status = status
        changed.append("status")


async def mark_seen(session: AsyncSession, uid: int | None, refs: list[str]) -> dict:
    """Mark feedback someone has in hand; no revision, no reason, nothing overwritten."""
    if not refs:
        raise invalid("refs is empty.")
    if len(refs) > SEEN_MAX_REFS:
        raise invalid(f"refs holds {len(refs)} entries, but it may hold at most {SEEN_MAX_REFS} per call.")
    found, missing = await find_entries(session, uid, refs)
    marked, already, not_feedback = [], [], []
    ids = []
    for entry in {e.id: e for e in found.values()}.values():
        if entry.kind != "feedback":
            not_feedback.append(entry.ref)
        elif entry.seen:
            already.append(entry.ref)
        else:
            marked.append(entry.ref)
            ids.append(entry.id)
    if ids:
        await session.execute(update(LedgerEntry).where(LedgerEntry.id.in_(ids), LedgerEntry.seen.is_(False))
                              .values(seen=True))
    await session.commit()
    return {"marked": sorted(marked, key=_ref_sort_key), "already_seen": sorted(already, key=_ref_sort_key),
            "not_feedback": sorted(not_feedback, key=_ref_sort_key), "not_found": missing}


# ── Get ──────────────────────────────────────────────────────────────────────

async def history(session: AsyncSession, entry_ids: list[int]) -> dict[int, list[dict]]:
    rows = (await session.execute(
        select(LedgerRevision).where(LedgerRevision.entry_id.in_(entry_ids)).order_by(LedgerRevision.id)
    )).scalars().all()
    out: dict[int, list[dict]] = {i: [] for i in entry_ids}
    for r in rows:
        out[r.entry_id].append({
            "revision": r.revision, "action": r.action, "reason": r.reason, "at": r.created_at.isoformat(),
            "by": r.created_by, "author": r.author, "before": r.before,
        })
    return out


async def lines_for_entries(session: AsyncSession, entry_ids: list[int]) -> dict[int, list[dict]]:
    rows = (await session.execute(
        select(LedgerDigestSource.entry_id, LedgerDigestLine.id, LedgerDigestLine.text,
               LedgerDigestLine.row_label, LedgerDigestLine.column_label, LedgerDigestLine.needs_review,
               LedgerDigest.slug)
        .join(LedgerDigestLine, LedgerDigestLine.id == LedgerDigestSource.line_id)
        .join(LedgerDigest, LedgerDigest.id == LedgerDigestLine.digest_id)
        .where(LedgerDigestSource.entry_id.in_(entry_ids), LedgerDigestLine.removed_at.is_(None))
        .order_by(LedgerDigest.slug, LedgerDigestLine.position)
    )).all()
    out: dict[int, list[dict]] = {i: [] for i in entry_ids}
    for r in rows:
        out[r.entry_id].append({"view": r.slug, "line": r.id, "row": r.row_label, "column": r.column_label,
                                "text": r.text, "needs_review": r.needs_review})
    return out


def entry_fields(entry: LedgerEntry) -> dict:
    """The kind's own fields that are set."""
    return {name: getattr(entry, name) for name in KIND_FIELDS[entry.kind] if getattr(entry, name) is not None}


def json_size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))
