"""The Tasks inbox holds only tasks whose place nobody knows yet: the task tools keep area tasks out and remind agents to empty it.

In this vault, `Inbox/Tasks inbox.md` (the server's `TASKS_INBOX_PATH`) is where a task waits while nobody knows where
it goes, and whoever knows moves it; a finished one is moved if worth keeping, deleted otherwise (Vault conventions,
"Tasks", ledger P589). Agents write and tick there through the task tools without reading the inbox note, so the
tools' results carry the rule at that moment (owner, 2026-12-11, ledger F383):

- `check`: a task with an area never lands in the inbox. `create_task` with an area and no `path` keeps its own
  refusal (owner, 2026-11-25, P422); an area given to a task that is or would be in the inbox, by `create_task`
  naming the inbox, `edit_task` or `move_task`, is refused naming the area's main note.
- `note`: a task a task tool leaves in the inbox gets a reminder of what to do with it, by its state.

The texts are worded by those who keep the agent rules: P422's by the Arborist, the rest by the shaman (F383).
"""

from __future__ import annotations

from pathlib import PurePosixPath

from src import plugins

CODE = "task_area_without_path"

#: P422's refusal, worded by the Arborist; `{main}` is the area's main note.
MESSAGE = (
    "Refused: this task has an area but no path, so it would go to the Tasks inbox, which is for tasks whose "
    "place isn't known yet. Put it in that area, whose main note is `{main}` (path=\"{main}\", heading=\"Tasks\"), "
    "or in a note about it within the area. If you don't know where it goes, leave out the area."
)

#: Added to `create_task`'s `path` parameter (ledger P422).
PATH_TEXT = "Required with `areas`, because a task whose area is known goes in that area."

#: An area given to a task in the inbox (F383); `{area}` is the area's name, `{main}` its main note.
INBOX_AREA_CODE = "task_area_in_inbox"
INBOX_AREA_MESSAGE = (
    "Refused, nothing was written. A task with an area doesn't go in the Tasks inbox, which is for tasks whose "
    "place nobody knows yet. Its place is in {area}, for example under `## Tasks` of `{main}`."
)
#: The refusal's tail for `edit_task`, whose task is already in the inbox.
INBOX_AREA_EDIT_TAIL = " Move the task there (move_task), which also gives it the area's tag."

#: The reminders on a task left in the inbox (F383).
OPEN_NOTE = ("This task is in the Tasks inbox, where it waits until someone knows where it goes. If you know, move "
             "it there now (move_task).")
OPEN_AREA_NOTE = ("This task carries the tag of {area} but sits in the Tasks inbox. Move it into its area "
                  "(move_task), for example under `## Tasks` of `{main}`.")
FINISHED_NOTE = ("This task is finished, and a finished task doesn't stay in the Tasks inbox. Move it (move_task) if "
                 "it's worth keeping, and otherwise delete its line (edit_note, with `find` set to the line and empty "
                 "`content`).")
#: The same reminders when a recurring task is ticked in the inbox and its next occurrence written there, so each
#: says which of the two lines it is about.
TICKED_NOTE = ("The finished task doesn't stay in the Tasks inbox. Move it (move_task) if it's worth keeping, and "
               "otherwise delete its line (edit_note, with `find` set to the line and empty `content`).")
NEXT_NOTE = ("Its next occurrence is in the Tasks inbox, where it waits until someone knows where it goes. If you "
             "know, move it there now (move_task).")
NEXT_AREA_NOTE = ("Its next occurrence carries the tag of {area} but sits in the Tasks inbox. Move it into its area "
                  "(move_task), for example under `## Tasks` of `{main}`.")


def area_name(main_note: str) -> str:
    """An area's name, as the vault writes it: its main note's name."""
    return PurePosixPath(main_note).stem


def _first_known(areas: tuple[plugins.TaskArea, ...]) -> str | None:
    return next((a.main_note for a in areas if a.main_note), None)


async def check(place: plugins.TaskPlace) -> plugins.Refusal | None:
    """Refuse a task with an area where it would land in the inbox, naming the area's main note."""
    if place.tool == "create_task" and place.path is None:
        main = _first_known(place.areas)
        # No area, or none whose main note is known (an area is always resolved from its main note, so this is
        # only an area-less task): nothing to refuse.
        return plugins.Refusal(CODE, MESSAGE.format(main=main)) if main is not None else None
    if not place.in_inbox:
        return None
    main = _first_known(place.areas_added)
    if main is None:
        return None
    message = INBOX_AREA_MESSAGE.format(area=area_name(main), main=main)
    if place.tool == "edit_task":
        message += INBOX_AREA_EDIT_TAIL
    return plugins.Refusal(INBOX_AREA_CODE, message)


async def note(written: plugins.TaskWritten) -> str | None:
    """The reminder for a task left in the inbox, by its state: finished, open with an area, or open.

    A recurring task ticked there with its next occurrence gets the paired wording, naming each line.
    """
    if not written.in_inbox:
        return None
    if written.finished:
        return TICKED_NOTE if written.occurrence == "ticked" else FINISHED_NOTE
    main = _first_known(written.areas)
    following = written.occurrence == "next"
    if main is not None:
        return (NEXT_AREA_NOTE if following else OPEN_AREA_NOTE).format(area=area_name(main), main=main)
    return NEXT_NOTE if following else OPEN_NOTE
