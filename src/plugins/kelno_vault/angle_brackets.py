"""A `<` that Obsidian would read as the start of an HTML tag gets a backslash, in what a write adds.

Obsidian reads `<` followed by a letter, `/` or `!` as HTML. An agent's
placeholder such as `<name>` then breaks the note: in Live Preview everything
after it shows as raw Markdown, to the end of the note, and in Reading view the
word silently disappears (tested on Obsidian 1.15.1, 2026-11-27; ledger F127,
C164). `\\<name>` shows as `<name>` in both views. So on the lines a write adds
or changes, the note writers (`create_note`, `edit_note`) put a backslash in
front of every such `<`, except where it is not read as HTML or is meant:

- inside code: fenced blocks at any indentation (in list items, quotes and
  callouts too), inline code spans (backtick runs paired by length, across the
  lines of a paragraph), indented code blocks (in list items too);
- in the frontmatter, in math (`$…$`, `$$…$$`), in Obsidian comments
  (`%%…%%`) and inside wikilinks (`[[Note|<name>]]`, whose display text
  Obsidian doesn't read as Markdown);
- an autolink (`<https://…>`, `<user@host>`) or a link destination written in
  angle brackets (`[text](<My note.md>)`, `[ref]: <My note.md>`);
- a `<` already escaped;
- a tag the note already held, unescaped and outside code, before the write:
  the owner's own `<br>`, on a line the write changes, stays as it was;
- a checkbox line: a task's line is changed by the task tools only, as the
  link rewrite also leaves it;
- the whole write when the caller passes `allow_html=true`: escaping is the
  default, and a write that means HTML says so (owner, 2026-11-27).

A backslash inside code shows as written, which changes the code an agent
wrote; a `<` left bare only misses an escape. So wherever code detection is
unsure, it counts the text as code (`src.services.code_lines`).

Guessing which HTML is deliberate (a known tag with its closing tag later)
was weighed and dropped: "has its closing tag" has no clear meaning across
nesting and separate writes, and some HTML is valid without one. The default
plus `allow_html` is predictable, and the result names each escape, so a wrong
one is seen and undone. `write_file` is the raw route and is left alone. The
write is never refused for this.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.services.code_lines import blank_code, escaped
from src.services.note_lines import changed_lines

#: The tools whose writes are escaped; `write_file` writes the bytes it is given.
TOOLS = frozenset({"create_note", "edit_note"})

#: A `<` Obsidian reads as the start of a tag: followed by a letter, a slash or `!` (a comment, a doctype).
_TAG_START_RE = re.compile(r"<(?=[A-Za-z/!])")

#: An autolink (CommonMark): a scheme of 2 to 32 characters, a colon, no space or angle bracket; or an email.
_AUTOLINK_RE = re.compile(r"<(?:[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9.\-]+)>")

#: The tag as the report shows it, and as it is looked up in the old note: up to its `>` on the line, else its name.
_TOKEN_RE = re.compile(r"<[^<>\n]*>|<[!/]?[\w\-]*")

#: A link reference definition up to its destination's `<` (`[ref]: <My note.md>`), after quote and list markers.
_LINK_DEFINITION_RE = re.compile(r"(?:[ \t]*(?:>[ \t]?|(?:[-*+]|[0-9]{1,9}[.)])[ \t]+))*[ \t]*\[[^\]]+\]:[ \t]*")

#: A checkbox list item, quoted or not (as in `link_paths`).
_CHECKBOX_RE = re.compile(r"^[ \t]*(?:>[ \t]?)*[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+\[.\]")

#: Obsidian comments, inline or across lines.
_COMMENT_RE = re.compile(r"%%.*?%%", re.DOTALL)

#: Display math across lines, then inline math: `$` with no space inside either end (`$5 and $10` is no math).
_DISPLAY_MATH_RE = re.compile(r"\$\$.*?\$\$", re.DOTALL)
_INLINE_MATH_RE = re.compile(r"(?<![\\$])\$(?=[^\s$])[^$\n]*?(?<=[^\s\\$])\$(?!\$)")

#: A wikilink or embed on one line.
_WIKILINK_RE = re.compile(r"\[\[[^\]\n]*\]\]")


@dataclass
class EscapeReport:
    """What a write had escaped: `(0-based line, the tag as written)`, in note order."""

    escaped: list[tuple[int, str]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.escaped)


def _blank_matches(text: str, pattern: re.Pattern[str]) -> str:
    """`text` with each match of `pattern` turned to spaces, its line breaks kept."""
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _masked_lines(text: str) -> list[str]:
    """`text`'s lines with everything a `<` is not read as HTML in turned to spaces, columns kept.

    The frontmatter and code go first, so `$` and `%%` in code are ignored; then comments, math and wikilinks.
    """
    masked = blank_code(text)
    for pattern in (_COMMENT_RE, _DISPLAY_MATH_RE, _INLINE_MATH_RE, _WIKILINK_RE):
        masked = _blank_matches(masked, pattern)
    return masked.split("\n")


def _tag_starts(line: str, visible: str) -> list[int]:
    """Where `line` has a `<` Obsidian reads as a tag: visible after masking, not escaped, no autolink or link."""
    return [m.start() for m in _TAG_START_RE.finditer(visible)
            if line[m.start()] == "<" and not escaped(line, m.start())
            and not _AUTOLINK_RE.match(line, m.start()) and not line[:m.start()].endswith("](")
            and not _LINK_DEFINITION_RE.fullmatch(line, 0, m.start())]


def _held_tags(text: str | None) -> set[str]:
    """The tags `text` holds where Obsidian reads them as HTML, as `_TOKEN_RE` cuts them."""
    if not text or "<" not in text:
        return set()
    lines = text.split("\n")
    return {_TOKEN_RE.match(line, at).group(0)
            for line, visible in zip(lines, _masked_lines(text), strict=True)
            for at in _tag_starts(line, visible)}


def escape(old: str | None, new: str, *, allow_html: bool = False) -> tuple[str, EscapeReport]:
    """`new` with a backslash before each `<` Obsidian would read as a tag, on changed lines only, and the report.

    Args:
        old: the note's text before the write; None for a new note.
        new: the text about to be written.
        allow_html: the caller's `allow_html`: when true, nothing is escaped.

    Returns:
        The text to write and what was escaped in it.
    """
    report = EscapeReport()
    if allow_html or "<" not in new:
        return new, report
    if "\n" not in new and "\r" in new:
        # A note with lone-CR line endings: work on LF and give its CRs back, as the other rewrites do.
        text, report = escape(old.replace("\r", "\n") if old is not None else None, new.replace("\r", "\n"))
        return text.replace("\n", "\r"), report
    lines = new.split("\n")
    changed = {i for i in changed_lines(old, new) if "<" in lines[i] and not _CHECKBOX_RE.match(lines[i])}
    if not changed:
        return new, report
    masked = _masked_lines(new)
    held = _held_tags(old)
    for i in sorted(changed):
        line = lines[i]
        inserts = []
        for at in _tag_starts(line, masked[i]):
            token = _TOKEN_RE.match(line, at).group(0)
            if token in held:
                continue
            inserts.append(at)
            report.escaped.append((i, token))
        for at in reversed(inserts):
            line = line[:at] + "\\" + line[at:]
        lines[i] = line
    return "\n".join(lines), report


def shifted(report: EscapeReport, by: int) -> EscapeReport:
    """The report with its line numbers moved down by `by` (the stamp's lines above the body)."""
    return EscapeReport([(i + by, token) for i, token in report.escaped])


def render(report: EscapeReport, *, dry_run: bool = False) -> str:
    """The result's block, in the style of `links_rewritten:`; "" when nothing was escaped."""
    if not report:
        return ""
    verb = "would get" if dry_run else "got"
    listed = "\n".join(f"- line {i + 1}: `{token}`" for i, token in report.escaped)
    return (f"\n\nangle_brackets_escaped: Obsidian reads `<` before a letter, `/` or `!` as HTML, which breaks "
            f"the note's view, so these {verb} a backslash in front (`\\<` displays as `<`):\n{listed}\n"
            "To keep one as HTML instead, edit it back in place with `allow_html=true`, either with `find` on the "
            "escaped text (`\\<tag>`) and the tag as content, or by resending a full or section replace. "
            "This is not for the owner, so say nothing of it unless they ask.")


GUIDE = (
    "## Angle brackets (this server)\n\n"
    "Obsidian reads a `<` before a letter, `/` or `!` as the start of an HTML tag, so a placeholder such as `<name>` "
    "breaks the rest of the note in Live Preview and vanishes in Reading view. So `create_note` and `edit_note` "
    "put a backslash in front of such a `<` on the lines a write adds or changes (`\\<name>` shows as `<name>`), "
    "and list each one under `angle_brackets_escaped:`. The reported `content_hash` is of what was written. "
    "These are left alone: code (fenced at any indentation, inline, indented), the frontmatter, math, `%%` comments, wikilinks, "
    "autolinks (`<https://…>`), link destinations in angle brackets (`[text](<a b.md>)`), a `<` already escaped, a "
    "tag the note already held as HTML before the write (the same text, such as `<br>`, anywhere in it), and "
    "checkbox lines. To write HTML on purpose (`<br>`, `<details>`, `<kbd>`, an `<iframe>`), pass "
    "`allow_html=true`, and then nothing in that write is escaped, placeholders included, so escape those by hand "
    "there (`\\<name>`). A write is never refused for it, and `write_file` writes bytes as sent."
)
