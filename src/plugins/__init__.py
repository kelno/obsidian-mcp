"""Plugins: behaviour that follows one vault's own conventions, kept out of the core.

The core serves any Obsidian vault as it is (CLAUDE.fork.md, "The core serves any
vault"). What only one vault wants (its folder layout, its naming or linking
rules) lives in a plugin: a module under `src/plugins/<name>/` exposing one
`plugin` object, a `Plugin`. A deployment loads plugins by naming them in the
`PLUGINS` setting, in the order they run; with none named, the server is the
plain core.

A plugin fills only the hooks it needs:

- `check(write)`: may refuse a note write, returning a `Refusal`; nothing is
  then written. Every plugin's check sees the caller's own text, before any
  rewrite, so a refusal always names what the agent sent.
- `rewrite(write)`: returns a `Rewrite`, the text to write and an optional
  block for the tool's result. Rewrites run in plugin order, each on the
  previous one's output. A rewrite that only reports returns the text as given.
- `check_name(name)`: may refuse the name of a new note (`create_note`,
  `write_file` on a new `.md`) or a move's destination (`move_note`), or add
  a block to the result; runs before the write hooks.
- `check_task(place)`: may refuse where a task writer is about to leave a
  task (`create_task`, `edit_task`, `move_task`).
- `task_note(written)`: a line for a task tool's `notes` about the task its
  result names.
- `tools`: whole tools (`PluginTool`), registered by the core and wrapped in
  `_tracked` like its own, so they pass the same gates.
- `tool_text` and `guide_text`: what the plugin adds to tool descriptions and
  to `get_vault_guide`, so a deployment without it never describes what it
  does.
- `startup()`: called once as the server starts serving; it may return a
  coroutine, which runs as a background task (warming a connection, say). It
  never delays or fails the start: an error is logged and the server goes on
  without it, and the task is cancelled at shutdown.

`check` and `rewrite` run for `create_note`, `edit_note` (dry runs included)
and `write_file` on a `.md`, on a write that changes the note; not for the task
writers or `move_note`. docs/architecture/plugins.md says exactly when.

A plugin bug never fails a write: a hook that raises, or a rewrite that
removes or alters a non-blank line the caller kept from the old note, or
changes the frontmatter block, is set aside; the write goes ahead without it,
the result says so (`plugin_error:`) and the server logs it. A name in
`PLUGINS` that does not load stops the server at startup instead: running
without a vault's guards by accident is worse than not starting.

See docs/architecture/plugins.md.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
import inspect
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field

from src.config import settings
from src.services import note_lines, refusals

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NoteWrite:
    """One note write, as a plugin sees it. Read-only.

    Attributes:
        tool: the tool writing (`create_note`, `edit_note`, `write_file`).
        path: the note's vault-relative path, as it will be written.
        old: the note's text before the write; None for a new note.
        new: the text about to be written (for a rewrite, after the earlier
            plugins' rewrites).
        dry_run: True when nothing will be written (`edit_note(dry_run=True)`).
        user_id: the caller's user id; None in single-user mode.
        allow_html: the caller's `allow_html` (`create_note`, `edit_note`): true when the text's HTML is
            meant as written, so a plugin that escapes HTML-like text leaves it alone; False for `write_file`.
    """

    tool: str
    path: str
    old: str | None
    new: str
    dry_run: bool
    user_id: int | None
    allow_html: bool = False


@dataclass(frozen=True)
class Refusal:
    """A plugin's refusal of a write: a refusal code (`MCP-REFUSAL`) and the message for the agent.

    The code must be listed in `src/services/refusals.py`'s `BODY_CODES`, the
    catalogue every refusal is checked against; a refusal with an unlisted
    code is treated as a plugin error and the write goes ahead.
    """

    code: str
    message: str


#: A rewrite's block for the tool's result: called with the number of lines
#: the core's later steps (the agent-edit stamp) added above the body, and
#: whether this is a dry run; returns the text to append ("" or None for none).
ReportRender = Callable[[int, bool], str]


@dataclass(frozen=True)
class Rewrite:
    """A plugin's rewrite: the text to write, and its block for the result."""

    text: str
    report: ReportRender | None = None


@dataclass(frozen=True)
class NoteName:
    """A note about to get its name, as a plugin sees it. Read-only.

    Attributes:
        tool: `create_note`, `write_file` (a new `.md`) or `move_note`.
        path: the note's vault-relative path, `.md` included.
        from_path: `move_note`'s source path; None when the note is new.
        user_id: the caller's user id; None in single-user mode.
    """

    tool: str
    path: str
    from_path: str | None
    user_id: int | None


@dataclass(frozen=True)
class TaskArea:
    """An area a new task carries: its tag (`area/<slug>`) and its main note's vault path."""

    tag: str
    main_note: str | None


@dataclass(frozen=True)
class TaskPlace:
    """Where a task writer is about to leave a task, given to `check_task`.

    `tool` is `create_task`, `edit_task` or `move_task`. `path` is the note the
    task will be in: for `create_task` the note the caller named, None when it
    named none (the tool then writes to the tasks inbox); for `edit_task` the
    task's own note; for `move_task` the destination. `areas` are the areas
    the task will carry, from the `areas` argument, the note's folder or tags
    in its description (never the inbox's folder when `create_task` names no
    path). `in_inbox` says the task will be in the tasks inbox
    (`TASKS_INBOX_PATH`), and `areas_added` which of `areas` it gains there
    with this call: all of them for a new task or one moved in from another
    note, the new ones for an edit.
    """

    tool: str
    path: str | None
    areas: tuple[TaskArea, ...]
    user_id: int | None
    in_inbox: bool = False
    areas_added: tuple[TaskArea, ...] = ()


@dataclass(frozen=True)
class TaskWritten:
    """A task a task tool's result names, after the call, given to `task_note`.

    Attributes:
        tool: `create_task`, `edit_task`, `set_task_status` or `move_task`.
        path: the note the task is in now.
        in_inbox: True when that note is the tasks inbox (`TASKS_INBOX_PATH`).
        task_id: its 🆔, "" when it has none.
        finished: its status type is DONE, CANCELLED or NON_TASK.
        areas: the areas its tags name (`TaskArea`, the main note None when
            no note declares the tag).
        user_id: the caller's user id; None in single-user mode.
        occurrence: "" for a task the result names alone; when
            `set_task_status` ticks a recurring task and writes its next
            occurrence, "ticked" for the ticked line and "next" for the new
            one, so a note can say which line it is about.
    """

    tool: str
    path: str
    in_inbox: bool
    task_id: str
    finished: bool
    areas: tuple[TaskArea, ...]
    user_id: int | None
    occurrence: str = ""


@dataclass(frozen=True)
class NameCheck:
    """A plugin's answer on a note's name: a refusal (nothing written), or a block for the result."""

    refusal: Refusal | None = None
    note: str = ""


@dataclass(frozen=True)
class PluginTool:
    """A whole tool a plugin adds. The core registers it, wrapped in `_tracked` like every core tool.

    Attributes:
        name: the tool's name. It must have an admission class in
            `src/services/concurrency.py`'s `TOOL_CLASSES` (part of the
            admission epoch, so the core lists every tool a plugin may add).
        fn: the tool itself: an async function whose signature (with its
            `Annotated` descriptions) and docstring are what agents see. Its
            module must not use `from __future__ import annotations`: the
            server reads the annotations through the core's wrapper.
        title: the name clients show for it (`tools/list`), distinct from every other tool's,
            as every core tool has one (#343); checked when the plugin loads.
        logged_args: the arguments its usage row records.
        annotations: its MCP tool annotations, with all four hints set (read-only,
            destructive, idempotent, open-world): an absent hint reads as the worst case.
        refusal_result: maps a pre-body refusal's message onto the tool's
            result type, for a tool returning a structured result.
        write_class: True for a tool that writes (the write rate bucket).
        result_type: its structured result type, whose `_body_outcome`
            decides the usage outcome.
        meta: the `_meta` its `tools/list` entry carries, for what a client
            reads there (Claude Code: `anthropic/maxResultSizeChars`, the
            result size past which it saves the result to a file).
    """

    name: str
    fn: Callable[..., Awaitable[object]]
    title: str = ""
    logged_args: tuple[str, ...] = ()
    annotations: object = None
    refusal_result: Callable[[str], object] | None = None
    write_class: bool = False
    result_type: type | None = None
    meta: dict | None = None


@dataclass(frozen=True)
class Plugin:
    """What a plugin module exposes as `plugin`. Every hook is optional.

    Attributes:
        name: the plugin's name, which is its module's name under `src/plugins/`.
        check: refuses a write (`Refusal`) or lets it through (None).
        rewrite: returns the text to write and its result block.
        check_name: refuses a new note's name or a move's destination
            (`NameCheck.refusal`), or adds a block to the result
            (`NameCheck.note`); None when it has nothing to say.
        check_task: refuses where a task writer is about to leave a task
            (`TaskPlace`), or lets it through (None).
        task_note: given a task a task tool's result names (`TaskWritten`),
            returns a line for the result's `notes`, or None.
        tools: whole tools the plugin adds (`PluginTool`).
        tool_text: tool name → paragraphs the plugin adds to that tool's
            description, where its docstring has the `TOOL_TEXT_MARKER` line;
            `<tool>:<parameter>` → a line added to that parameter's
            description, where the docstring has a `{plugin_text:<parameter>}`
            line.
            One paragraph per line, unwrapped.
        guide_text: sections appended to `get_vault_guide`, each starting
            with a `## … (this server)` heading.
        startup: called once as the server starts serving (not in sandbox
            mode); returns None, or a coroutine that runs as a background
            task until it ends or the server shuts down (`start_background`).
            It must return at once: its work goes in the coroutine.
        read_whole: given the paths a `read_notes` call names and the user
            id, the paths it must return whole rather than cut to a share of
            the response cap, each with the line its notice opens with when
            the room for them still runs out (`read_whole` below). Called off
            the event loop, so it may read the vault.
    """

    name: str
    check: Callable[[NoteWrite], Awaitable[Refusal | None]] | None = None
    rewrite: Callable[[NoteWrite], Awaitable[Rewrite]] | None = None
    check_name: Callable[[NoteName], Awaitable[NameCheck | None]] | None = None
    check_task: Callable[[TaskPlace], Awaitable[Refusal | None]] | None = None
    task_note: Callable[[TaskWritten], Awaitable[str | None]] | None = None
    tools: tuple[PluginTool, ...] = ()
    tool_text: Mapping[str, str] = field(default_factory=dict)
    guide_text: str = ""
    startup: Callable[[], Coroutine[object, object, object] | None] | None = None
    read_whole: Callable[[tuple[str, ...], int | None], Mapping[str, str]] | None = None


class PluginLoadError(RuntimeError):
    """A name in `PLUGINS` that names no loadable plugin."""


#: The line, in a tool's docstring, where the plugins' `tool_text` for that
#: tool goes; removed when no plugin has any.
TOOL_TEXT_MARKER = "{plugin_text}"


def describe(tool_name: str, doc: str) -> str:
    """`doc` with the loaded plugins' `tool_text` for `tool_name` in place of its marker line.

    Called while `src/mcp_server/server.py` is imported. A `PLUGINS` name that
    does not load gives the tool no plugin text here rather than crashing the
    import: the lifespan's `_load_plugins` then refuses to start with a clear
    CRITICAL line, before anything is served.

    Raises:
        ValueError: `doc` has no marker line, or more than one.
    """
    try:
        loaded = active()
    except PluginLoadError:
        loaded = ()   # the lifespan refuses to start on it (see above)
    lines = _parameter_text(tool_name, doc.split("\n"), loaded)
    at = [i for i, line in enumerate(lines) if line.strip() == TOOL_TEXT_MARKER]
    if len(at) != 1:
        raise ValueError(f"{tool_name}'s docstring must hold the line {TOOL_TEXT_MARKER} exactly once")
    i = at[0]
    indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    paragraphs = [p.strip() for plugin in loaded if (p := plugin.tool_text.get(tool_name, "")).strip()]
    if not paragraphs:
        # The marker and the blank line after it go, so no double blank remains.
        end = i + 2 if i + 1 < len(lines) and not lines[i + 1].strip() else i + 1
        return "\n".join(lines[:i] + lines[end:])
    text = "\n\n".join("\n".join(indent + line if line.strip() else "" for line in p.split("\n")) for p in paragraphs)
    return "\n".join(lines[:i] + [text] + lines[i + 1:])


def _parameter_text(tool_name: str, lines: list[str], loaded) -> list[str]:
    """`lines` with each `{plugin_text:<parameter>}` line replaced by the plugins' text for that parameter, or removed.

    The text is `tool_text["<tool>:<parameter>"]`, one line per plugin that has
    one, at the marker's indentation: a continuation of the parameter's
    description.
    """
    out = []
    for line in lines:
        stripped = line.strip()
        if not (stripped.startswith("{plugin_text:") and stripped.endswith("}")):
            out.append(line)
            continue
        key = f"{tool_name}:{stripped[len('{plugin_text:'):-1]}"
        indent = line[: len(line) - len(line.lstrip())]
        out.extend(indent + t.strip() for plugin in loaded if (t := plugin.tool_text.get(key, "")).strip())
    return out


def tool_text(tool_name: str) -> Callable[[Callable], Callable]:
    """A decorator, under `@mcp.tool()`, putting the plugins' text into the tool's description."""

    def apply(fn: Callable) -> Callable:
        fn.__doc__ = describe(tool_name, fn.__doc__ or "")
        return fn

    return apply


def guide_text() -> str:
    """The loaded plugins' sections for `get_vault_guide`, in plugin order."""
    return "".join("\n\n" + p.guide_text.strip() for p in active() if p.guide_text.strip())


def load(names: tuple[str, ...]) -> tuple[Plugin, ...]:
    """The plugins `names` names, in that order.

    Raises:
        PluginLoadError: a name that is repeated, has no module under
            `src/plugins/`, fails to import, or whose module exposes no
            `plugin` of type `Plugin` named like the module.
    """
    loaded: list[Plugin] = []
    for name in names:
        if any(p.name == name for p in loaded):
            raise PluginLoadError(f"PLUGINS names {name!r} twice")
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except Exception as e:  # noqa: BLE001 - any import failure (a SyntaxError too) is the same refusal to start
            raise PluginLoadError(f"PLUGINS names {name!r}, which could not be imported from src/plugins/: "
                                  f"{type(e).__name__}: {e}") from e
        plugin = getattr(module, "plugin", None)
        if not isinstance(plugin, Plugin):
            raise PluginLoadError(f"src/plugins/{name} exposes no `plugin` of type Plugin")
        if plugin.name != name:
            raise PluginLoadError(f"src/plugins/{name}'s plugin is named {plugin.name!r}; it must be named like its module")
        from src.services.concurrency import TOOL_CLASSES

        for tool in plugin.tools:
            if not isinstance(tool, PluginTool) or tool.name not in TOOL_CLASSES:
                raise PluginLoadError(f"src/plugins/{name} adds a tool {getattr(tool, 'name', tool)!r} that is not a "
                                      "PluginTool with an admission class in concurrency.TOOL_CLASSES")
            if not tool.title.strip():
                raise PluginLoadError(f"src/plugins/{name} adds the tool {tool.name!r} without a title")
            if any(tool.name == other.name for p in loaded for other in p.tools):
                raise PluginLoadError(f"two plugins add a tool named {tool.name!r}")
        loaded.append(plugin)
    return tuple(loaded)


@functools.cache
def active() -> tuple[Plugin, ...]:
    """The plugins this deployment loads (`PLUGINS`), loaded once per process.

    Raises:
        PluginLoadError: see `load`. The lifespan calls this first, so a bad
            name stops the server before it serves.
    """
    return load(tuple(settings.plugins))


def _background_done(name: str, task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("plugin %s: its startup task failed", name, exc_info=exc)


def start_background() -> list[asyncio.Task]:
    """Each loaded plugin's `startup`, in plugin order; the coroutines it returns, started as tasks.

    Never raises and never waits on a plugin: a `startup` that raises or returns something
    other than None or a coroutine is logged at ERROR and skipped, and a task that fails
    later is logged at ERROR when it ends. The server serves either way.
    """
    tasks: list[asyncio.Task] = []
    for plugin in active():
        if plugin.startup is None:
            continue
        try:
            work = plugin.startup()
        except Exception:  # noqa: BLE001 - a plugin bug must not stop the server; logged
            logger.exception("plugin %s: startup failed; the server starts without it", plugin.name)
            continue
        if work is None:
            continue
        if not inspect.iscoroutine(work):
            logger.error("plugin %s: startup returned %r, not None or a coroutine; ignored", plugin.name, type(work))
            continue
        task = asyncio.create_task(work, name=f"plugin-{plugin.name}-startup")
        task.add_done_callback(functools.partial(_background_done, plugin.name))
        tasks.append(task)
    return tasks


async def stop_background(tasks: list[asyncio.Task], timeout: float = 5.0) -> None:
    """Cancel the plugins' startup tasks and give them `timeout` seconds to finish (to close what they opened)."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)


def read_whole(paths: tuple[str, ...], user_id: int | None) -> dict[str, str]:
    """The paths of a `read_notes` call that the loaded plugins want whole, each with its notice line.

    The first plugin to name a path gives its line; a path the call didn't name is ignored. A
    hook that raises or returns something other than a mapping of strings is logged at ERROR and
    set aside: the read then shares its room as it would without plugins, and a note it cuts
    still says so in its own notice, so nothing is cut silently.
    """
    out: dict[str, str] = {}
    asked = set(paths)
    for plugin in active():
        if plugin.read_whole is None:
            continue
        try:
            got = plugin.read_whole(paths, user_id)
            if not isinstance(got, Mapping) or not all(isinstance(k, str) and isinstance(v, str)
                                                       for k, v in got.items()):
                raise TypeError(f"returned {type(got).__name__}, not a mapping of path to notice line")
        except Exception:  # noqa: BLE001 - a plugin bug must not fail a read; logged
            logger.exception("plugin %s: read_whole failed; read_notes shares its room without it", plugin.name)
            continue
        for path, line in got.items():
            if path in asked:
                out.setdefault(path, line)
    return out


def _error_line(plugin: Plugin, step: str, why: str, what: str = "write") -> str:
    return (f"\n\nplugin_error: the server's `{plugin.name}` plugin {why} in its {step} step, so this {what} went "
            "ahead without it. There is nothing for you to fix, because it is logged for the server's maintainer.")


def _usable_refusal(refusal: object) -> bool:
    return (isinstance(refusal, Refusal) and isinstance(refusal.code, str) and isinstance(refusal.message, str)
            and refusal.code in refusals.BODY_CODES)


async def check_name(tool: str, path: str, from_path: str | None, user_id: int | None) -> tuple[Refusal | None, str]:
    """`(the first plugin refusal of the name, or None; the plugins' blocks for the result)`.

    For `create_note` and `write_file` on a new `.md` (`from_path` None) and
    `move_note`'s destination. Fail-open like the write hooks: a hook that
    raises or returns something unusable is set aside with a `plugin_error:`
    line in the blocks, and the call goes ahead.
    """
    what = "move" if from_path is not None else "write"
    blocks: list[str] = []
    for plugin in active():
        if plugin.check_name is None:
            continue
        try:
            result = await plugin.check_name(NoteName(tool, path, from_path, user_id))
        except Exception:  # noqa: BLE001 - a plugin bug must not fail the call; logged and reported
            logger.exception("plugin %s: name check failed on %s (%s)", plugin.name, path, tool)
            blocks.append(_error_line(plugin, "name check", "failed", what))
            continue
        if result is None:
            continue
        if not (isinstance(result, NameCheck) and isinstance(result.note, str)
                and (result.refusal is None or _usable_refusal(result.refusal))):
            logger.error("plugin %s: name check returned %r on %s, not a NameCheck with a usable refusal",
                         plugin.name, result, path)
            blocks.append(_error_line(plugin, "name check", "returned something unusable", what))
            continue
        if result.refusal is not None:
            return result.refusal, ""
        blocks.append(result.note)
    return None, "".join(blocks)


async def check_task(place: TaskPlace) -> tuple[Refusal | None, str]:
    """`(the first plugin refusal of where the task goes, or None; plugin_error lines for the result)`.

    Called by `create_task`, `edit_task` and `move_task` once the task's
    place and areas are known, before anything is written. Fail-open like the
    other hooks: a hook that raises or returns something unusable is set aside
    with a `plugin_error:` line, and the call goes ahead.
    """
    errors: list[str] = []
    for plugin in active():
        if plugin.check_task is None:
            continue
        try:
            refusal = await plugin.check_task(place)
        except Exception:  # noqa: BLE001 - a plugin bug must not fail the call; logged and reported
            logger.exception("plugin %s: task check failed (%s)", plugin.name, place.tool)
            errors.append(_error_line(plugin, "task check", "failed"))
            continue
        if refusal is None:
            continue
        if not _usable_refusal(refusal):
            logger.error("plugin %s: task check returned %r, not a Refusal with a code listed in "
                         "refusals.BODY_CODES", plugin.name, refusal)
            errors.append(_error_line(plugin, "task check", "returned something unusable"))
            continue
        return refusal, ""
    return None, "".join(errors)


def has_task_note() -> bool:
    """True when a loaded plugin has a `task_note` hook, so the task tools gather what it is given."""
    return any(plugin.task_note is not None for plugin in active())


async def task_notes(written: TaskWritten) -> list[str]:
    """The loaded plugins' lines for a task tool's `notes` about `written`, in plugin order.

    Called after the call's write (or its answer that nothing changed). A hook
    that raises or returns something other than a string or None is set aside
    with a `plugin_error:` line in its place, and logged: the write already
    happened.
    """
    notes: list[str] = []
    for plugin in active():
        if plugin.task_note is None:
            continue
        try:
            note = await plugin.task_note(written)
        except Exception:  # noqa: BLE001 - a plugin bug must not fail the call; logged and reported
            logger.exception("plugin %s: task note failed (%s on %s)", plugin.name, written.tool, written.path)
            notes.append(_error_line(plugin, "task note", "failed").strip())
            continue
        if note is None:
            continue
        if not isinstance(note, str):
            logger.error("plugin %s: task note returned %r, not a string", plugin.name, note)
            notes.append(_error_line(plugin, "task note", "returned something unusable").strip())
            continue
        if note.strip():
            notes.append(note.strip())
    return notes


def _lines(text: str) -> list[str]:
    """`text`'s lines, without their endings: CRLF, LF and lone-CR notes alike."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _out_of_scope(old: str | None, before: str, after: str) -> bool:
    """Whether a rewrite of `before` into `after` removed or altered a kept line, or touched the frontmatter.

    Which lines the caller kept is decided as `note_lines` decides it for the
    core's own rewrites; whether the rewrite kept them is exact (only the line
    ending may differ), so a rewrite that re-indents or trims a kept line is
    caught. The frontmatter span is the larger of the two texts', so adding a
    block counts as touching it.
    """
    before_lines, after_lines = _lines(before), _lines(after)
    head = max(note_lines.frontmatter_lines(before_lines), note_lines.frontmatter_lines(after_lines))
    if after_lines[:head] != before_lines[:head]:
        return True
    old_lf = None if old is None else "\n".join(_lines(old))
    changed = note_lines.changed_lines(old_lf, "\n".join(before_lines))
    kept = Counter(line for i, line in enumerate(before_lines) if i not in changed and line.strip())
    have = Counter(after_lines)
    return any(have[line] < count for line, count in kept.items())


@dataclass
class NoteWriteRun:
    """The plugins' part in one note write: `check`, then `rewrite`, then `render` into the result.

    Built by the writer once it knows the old and new text; carries the
    plugins' result blocks and errors from one step to the next.
    """

    tool: str
    path: str
    old: str | None
    dry_run: bool
    user_id: int | None
    allow_html: bool = False
    _reports: list[ReportRender] = field(default_factory=list)
    _errors: list[str] = field(default_factory=list)

    def _write(self, new: str) -> NoteWrite:
        return NoteWrite(self.tool, self.path, self.old, new, self.dry_run, self.user_id, self.allow_html)

    async def check(self, new: str) -> Refusal | None:
        """The first plugin refusal of `new`, in plugin order, or None."""
        for plugin in active():
            if plugin.check is None:
                continue
            try:
                refusal = await plugin.check(self._write(new))
            except Exception:  # noqa: BLE001 - a plugin bug must not fail the write; logged and reported
                logger.exception("plugin %s: check failed on %s (%s)", plugin.name, self.path, self.tool)
                self._errors.append(_error_line(plugin, "check", "failed"))
                continue
            if refusal is None:
                continue
            if not _usable_refusal(refusal):
                logger.error("plugin %s: check returned %r on %s, not a Refusal with a code listed in "
                             "refusals.BODY_CODES", plugin.name, refusal, self.path)
                self._errors.append(_error_line(plugin, "check", "returned something unusable"))
                continue
            return refusal
        return None

    async def rewrite(self, new: str) -> str:
        """`new` after every plugin's rewrite, in plugin order."""
        for plugin in active():
            if plugin.rewrite is None:
                continue
            try:
                result = await plugin.rewrite(self._write(new))
            except Exception:  # noqa: BLE001 - a plugin bug must not fail the write; logged and reported
                logger.exception("plugin %s: rewrite failed on %s (%s)", plugin.name, self.path, self.tool)
                self._errors.append(_error_line(plugin, "rewrite", "failed"))
                continue
            if not isinstance(result, Rewrite) or not isinstance(result.text, str):
                logger.error("plugin %s: rewrite returned %r on %s, not a Rewrite", plugin.name, type(result), self.path)
                self._errors.append(_error_line(plugin, "rewrite", "returned something unusable"))
                continue
            if result.text != new and _out_of_scope(self.old, new, result.text):
                logger.error("plugin %s: rewrite on %s changed lines the caller kept, or the frontmatter; "
                             "set aside", plugin.name, self.path)
                self._errors.append(_error_line(plugin, "rewrite", "tried to change text the write did not touch"))
                continue
            new = result.text
            if result.report is not None:
                self._reports.append(result.report)
        return new

    def render(self, *, shift: int = 0, dry_run: bool = False) -> str:
        """The plugins' blocks for the result, then their errors."""
        out = []
        for plugin_report in self._reports:
            try:
                block = plugin_report(shift, dry_run)
                if block is None:
                    block = ""   # nothing to say
                elif not isinstance(block, str):
                    logger.error("plugin report on %s (%s) returned %r, not a str", self.path, self.tool, type(block))
                    block = None
            except Exception:  # noqa: BLE001 - a plugin bug must not fail the write; logged and reported
                logger.exception("plugin report failed on %s (%s)", self.path, self.tool)
                block = None
            out.append(block if block is not None else (
                "\n\nplugin_error: a server plugin's report on this write failed, but the write itself is "
                "as described above. There is nothing for you to fix, because it is logged for the server's maintainer."))
        return "".join(out) + "".join(self._errors)
