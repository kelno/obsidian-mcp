"""`open_area`'s structured result.

Fields come in the order an agent needs them: which area, what it is for and
whether it is worked as a code project, its rules for agents, the vault's conventions for working on any area, its main note (its `## Under way`),
where else it lives, the map of its folder, then its ledger entries and its open tasks, and last
the two lines saying what to do with all of it.
"""

from __future__ import annotations

from pydantic import Field, PrivateAttr

from src.mcp_server.ledger_result import EntrySummary
from src.mcp_server.read_result import _OmitNone
from src.services.tool_outcomes import BodyOutcome


class AreaTask(_OmitNone):
    #: The task's 🆔: the name to change it by (`edit_task(id=…)`) or cite it elsewhere.
    id: str | None = None
    #: `path:line`, 1-based: where it is now, which moves when lines above it do.
    ref: str
    #: With `OPEN_NOTE_URL` set: the link that opens the task in Obsidian, on
    #: its own line when the line ends with a block id (`^…`), else the note.
    open_url: str | None = None
    #: The task line as written; left out for a note in a private folder.
    text: str | None = None
    #: The Tasks plugin's status type: TODO, IN_PROGRESS, ON_HOLD, …
    status: str
    #: True when the task carries `#next`.
    next: bool | None = None
    due: str | None = None
    scheduled: str | None = None


class OpenAreaResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    #: False when `folder` is listed under no area: ask the owner which area it belongs to.
    found: bool | None = None
    #: `area/<slug>`, as in `ledger_search` and `list_tasks(area=…)`.
    area: str | None = None
    #: The tag tasks carry: `#area/<slug>`.
    tag: str | None = None
    #: The area's name in the list of areas.
    name: str | None = None
    #: The main note's `description` frontmatter: what the area is for.
    description: str | None = None
    #: True when the main note's frontmatter sets `code_project: true`; absent otherwise.
    code_project: bool | None = Field(
        default=None,
        description="true when this area is worked as a code project (see `_/agent/guides/coding-practices.md`)")
    main_note: str | None = None
    #: The http(s) link that opens the main note in the Obsidian app, when the
    #: server sets `OPEN_NOTE_URL`: give it to the owner when pointing them to the note.
    main_note_open_url: str | None = None
    #: True when the main note is under the archive folder: the area is finished.
    archived: bool | None = None
    #: `folder=`: the listed folder it matched (it, or a folder above it).
    matched_folder: str | None = None
    #: The rules for working in this area: the body of the main note's
    #: `## For agents` section (as the vault's list of rule files names it),
    #: kept out of `main_note_text`. Absent when the area has none.
    for_agents: str | None = None
    #: The vault's conventions for working on any area: the note
    #: `_/agent/Working on an area.md` (`OPEN_AREA_CONVENTIONS_NOTE`), read at each call.
    area_conventions: str | None = None
    #: `folder=` in a git repo, as the PC's snapshot saw it: the line saying to
    #: follow coding-practices, then that guide whole, read at each call. Absent otherwise.
    repo_guide: str | None = None
    #: The repo's agent rules say "This repository is AI-managed.": a line saying so,
    #: then the guide `_/agent/guides/ai-managed-repos.md` whole, read at each call. Absent otherwise.
    ai_managed_repos: str | None = None
    #: `folder=` in an AI-managed repo: a line saying what it is, then the section "Decision markers" of the vault's
    #: `_/agent/Vault conventions.md`, heading included, read at each call. Absent otherwise.
    decision_markers: str | None = None
    #: The main note's text without its frontmatter, its `## For agents`
    #: section (`for_agents`) and its `## Tasks` section (the open tasks are
    #: below, from every note).
    main_note_text: str | None = None
    #: Set when `main_note_text` was cut: the full length, in characters.
    main_note_chars: int | None = None
    #: Folders outside the vault that belong to the area (repos, working directories).
    related_folders: list[str] | None = None
    #: The map of the area's folder, from the index: one line per note in it
    #: (not the main note) with its `description`, then one per subfolder with
    #: its note count and its folder note's description; capped, then lines
    #: for the rest, the notes without a description, and how to list a subfolder.
    map: list[str] | None = None
    #: Active ledger entries, as `ledger_search(area=…)` lists them, newest change first.
    entries: list[EntrySummary] | None = None
    #: More active entries exist than are listed.
    entries_truncated: bool | None = None
    #: Open tasks (not done or cancelled) carrying the area's tag, in any note:
    #: `#next` first, then by urgency.
    tasks: list[AreaTask] | None = None
    #: How many open tasks there are in all, when more than are listed.
    tasks_total: int | None = None
    #: What to do with the above, for work and for a status question.
    instructions: list[str] | None = None
    notes: list[str] | None = None
