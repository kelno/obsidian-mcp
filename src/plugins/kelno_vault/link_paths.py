"""Bare-name wikilinks written through the note tools get the note's full path.

The vault's rule: a wikilink names its note by full vault path, with a
display name (`[[Areas/Areas|Areas]]`), never a bare name (`[[Areas]]`): a
bare name resolves to whichever note of that name Obsidian picks, and an old
note with the same name has taken links that way. So the note writers
(`edit_note`, `create_note`, `write_file` on a `.md`) rewrite, on the lines a
write adds or changes only:

- a wikilink or note embed whose target is a bare name (no `/`) naming
  exactly one note (case-insensitively, as Obsidian matches): the target
  becomes the note's path without `.md`, anchors (`#Heading`, `#^block`) and
  display text kept; a link with no display text gets the one Obsidian showed
  (`Areas`, or `Areas > Heading`), so it reads the same. An embed gets no
  display text (on an embed it would mean something else);
- nothing else. A bare name naming several notes, none, or one whose path a
  link can't hold (a folder `C#`), is flagged (the second
  may be a note still to create, or one too new for the index), and so
  is a full path naming no note, indexed or on disk;
  an embed of a file that is not a note (`![[photo.png]]`) is left alone. The
  link's own path in code formatting right after it (`` [[X/X|X]] (`X/X.md`) ``)
  is flagged, never changed.

Code (spans, and fenced or indented blocks, in list items and callouts too:
`src.services.code_lines`), the frontmatter and checkbox lines (a task's line is the task tools' to change) are skipped.
Lines are compared as the task check compares them: line endings and
surrounding spaces don't make a line new.
In a table the pipe before the display text is escaped (`\\|`), and only
there: elsewhere `\\|` breaks the link in Obsidian, so a rewritten link gets
the pipe its line calls for, whichever it was written with. A line is a table
row only inside a table block (`_table_rows`), never for a stray pipe: the display pipe of another link on an
ordinary line once made a rewrite escape this one, and the broken link came
back on every edit of the line. A link the rewrite would
give back unchanged (a note at the vault root, whose full path is its name)
is not reported. Lines the write leaves as they were are never touched.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from src.services.code_lines import blank_code
from src.services.note_lines import changed_lines

#: A wikilink or embed: the move rewrite's grammar, target first.
_WIKILINK_RE = re.compile(
    r"(?P<embed>!)?\[\[(?P<target>[^\[\]\|#\n]++)"
    r"(?:#(?P<anchor>[^\[\]\|\n]*+))?"
    r"(?:\|(?P<alias>[^\[\]\n]*+))?\]\]"
)
#: Right after a link: optional spaces and an opening bracket or a colon or dash, then a code span.
_PATH_AFTER_RE = re.compile(r"[ \t]*(?:[(:—–-][ \t]*)?`(?P<code>[^`\n]+)`")
#: What a link's target can't hold: Obsidian reads it as a heading, a block, the display text or the link's end.
_NO_LINK_RE = re.compile(r"[#^|\[\]]")
#: Rewrites and flags listed per write; past it, a count.
MAX_LISTED = 30


@dataclass
class LinkReport:
    rewritten: list[tuple[int, str, str]] = field(default_factory=list)   # (line, old, new)
    ambiguous: list[tuple[int, str, list[str]]] = field(default_factory=list)  # (line, link, candidate paths)
    unresolved: list[tuple[int, str]] = field(default_factory=list)       # a full path to no note, on disk either
    unknown_names: list[tuple[int, str]] = field(default_factory=list)    # a bare name no indexed note has
    path_after: list[tuple[int, str]] = field(default_factory=list)       # (line, code span repeating the link's path)
    left: list[tuple[int, str, str]] = field(default_factory=list)        # (line, link, why it was left)

    def __bool__(self) -> bool:
        return bool(self.rewritten or self.ambiguous or self.unresolved or self.unknown_names or self.path_after
                    or self.left)


class NoteIndex:
    """The vault's notes, by path and by name, matched without regard to case.

    Lower-cased as JavaScript's `toLowerCase` does (Python's `lower`, not
    `casefold`, which would also match `Strasse` to `Straße`). Two paths
    differing only by case are both kept, so a name they share is ambiguous.
    """

    def __init__(self, paths):
        notes = sorted({p for p in paths if p.lower().endswith(".md")})
        self.paths = {p.lower() for p in notes}
        self.by_name: dict[str, list[str]] = {}
        for p in notes:
            self.by_name.setdefault(os.path.splitext(os.path.basename(p))[0].lower(), []).append(p)

    def named(self, name: str) -> list[str]:
        return sorted(self.by_name.get(name.lower(), []))

    def ending_in(self, target: str) -> list[str]:
        """The notes whose path ends in the partial path `target`, which Obsidian resolves to one of them."""
        end = "/" + _without_md(target).lower() + ".md"
        return [p for p in self.named(_without_md(os.path.basename(target))) if p.lower().endswith(end)]

    def has_path(self, target: str) -> bool:
        t = target.lower()
        return (t if t.endswith(".md") else t + ".md") in self.paths


_QUOTE_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]?)+")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")


#: A table's delimiter row (`| --- | :-: |`, leading and trailing pipes optional); the pipe makes it not a rule.
_DELIMITER_ROW_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")


#: A line that starts a list item or a heading, which ends a table without a blank line.
_BLOCK_START_RE = re.compile(r"^[ \t]*(?:[-*+]|[0-9]{1,9}[.)]|#{1,6})[ \t]")


def _table_rows(masked_lines: list[str]) -> set[int]:
    """The lines that are rows of a table, header and delimiter included, as Obsidian renders one.

    A table, as in GitHub-flavoured Markdown, is a header line with a pipe of
    its own, then a delimiter row, then every line, pipes or not, up to a
    blank one, a list item, a heading or a change of quote depth. A pipe on any other line (prose,
    inline math, a link's display pipe) makes no table, and only a row gets
    `\\|`. `masked_lines` have their code blanked; every link's span is
    blanked too, so a link's display pipe never counts as the row's.
    """
    def split(line: str) -> tuple[int, str, bool]:
        """Quote depth, the body with links blanked, and whether the body is blank (before the blanking)."""
        prefix = _QUOTE_PREFIX_RE.match(line)
        depth = prefix.group().count(">") if prefix else 0
        body = (line[prefix.end():] if prefix else line).rstrip("\r")
        return depth, _WIKILINK_RE.sub(lambda m: " " * len(m.group()), body), not body.strip()

    parts = [split(line) for line in masked_lines]
    rows: set[int] = set()
    i = 1
    while i < len(parts):
        depth, delimiter, _blank = parts[i]
        head_depth, head, _blank = parts[i - 1]
        if (i - 1 not in rows and depth == head_depth and "|" in delimiter and _DELIMITER_ROW_RE.match(delimiter)
                and _UNESCAPED_PIPE_RE.search(head)):
            rows.update((i - 1, i))
            i += 1
            while (i < len(parts) and parts[i][0] == depth and not parts[i][2]
                   and not _BLOCK_START_RE.match(parts[i][1])):
                rows.add(i)
                i += 1
        i += 1
    return rows


def _is_note_target(name: str, index: NoteIndex) -> bool:
    """Whether a bare target means a note: no extension, `.md`, or a note's own name with a dot in it."""
    _base, ext = os.path.splitext(name)
    return not ext or ext.lower() == ".md" or bool(index.named(name))


def _without_md(path: str) -> str:
    return path[:-3] if path.lower().endswith(".md") else path


def _repeats_path(code: str, target: str, index: NoteIndex) -> bool:
    """Whether a code span says again the path the link holds, whole or from a folder down.

    Any other path (`/srv/data` after a server's note) is the author's own information, never to be called a repeat.
    """
    if "/" not in code and not code.lower().endswith(".md"):
        return False
    named = [] if "/" in target else index.named(_without_md(target))
    held = "/" + _without_md(named[0] if len(named) == 1 else target).lower()
    return held.endswith("/" + _without_md(code.strip()).lower())


def needs_check(old: str | None, new: str) -> bool:
    """Whether any line the write adds or changes holds `[[` (else no note list is needed)."""
    if "[[" not in new:
        return False
    lines = new.split("\n")
    return any("[[" in lines[i] for i in changed_lines(old, new))


#: A checkbox list item, quoted or not: a task's line is changed by the task tools only.
_CHECKBOX_RE = re.compile(r"^[ \t]*(?:>[ \t]?)*[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+\[.\]")


def rewrite(old: str | None, new: str, index: NoteIndex,
            on_disk: Callable[[str], bool] | None = None) -> tuple[str, LinkReport]:
    """`new` with its bare-name links given full paths, on changed lines only, and the report.

    Checkbox lines are never rewritten: a task's line is changed by the task
    tools only, and the task check compares lines the same way.

    `index` comes from the search index, which lags the disk by minutes, so a
    note created moments ago is missing from it (ledger F86), and one moved
    in Obsidian is still at its old place. `on_disk` takes a full path and
    says whether its note is on disk: asked for a full path the index doesn't
    have, and for the path a bare name is about to get.
    """
    report = LinkReport()
    if "[[" not in new:
        return new, report
    lines = new.split("\n")
    changed = changed_lines(old, new)
    masked_lines = blank_code(new).split("\n")
    table_rows = _table_rows(masked_lines)
    for i in sorted(changed):
        line, masked = lines[i], masked_lines[i]
        if "[[" not in masked or _CHECKBOX_RE.match(line):
            continue
        pipe = "\\|" if i in table_rows else "|"
        pieces, last = [], 0
        for m in _WIKILINK_RE.finditer(masked):
            start, end = m.span()
            raw = line[start:end]
            if raw != masked[start:end]:
                continue                              # code inside or across the link: not touched
            target = m.group("target")
            anchor, alias = m.group("anchor"), m.group("alias")
            # `[[X\|Y]]`: the escaped pipe's backslash is not part of the target.
            if alias is not None and anchor is not None and anchor.endswith("\\"):
                anchor = anchor[:-1]
            elif alias is not None and target.endswith("\\"):
                target = target[:-1]
            name = target.strip()
            embed = bool(m.group("embed"))
            after = _PATH_AFTER_RE.match(line, end)
            if after and _repeats_path(after.group("code"), name, index):
                report.path_after.append((i + 1, f"`{after.group('code')}`"))
            if "/" in name:
                if (_is_note_target(os.path.basename(name), index) and not index.has_path(name)
                        and not (on_disk and on_disk(name))):
                    longer = index.ending_in(name)
                    if longer:
                        report.left.append((i + 1, raw, f"holds only the end of a note's path ({', '.join(longer[:5])}"
                                                        + (", …" if len(longer) > 5 else "") + "), so write the full path"))
                    else:
                        report.unresolved.append((i + 1, raw))
                continue
            if not _is_note_target(name, index):
                continue                              # an attachment: `![[photo.png]]`
            candidates = index.named(_without_md(name))
            if len(candidates) != 1:
                if candidates:
                    report.ambiguous.append((i + 1, raw, candidates))
                else:
                    report.unknown_names.append((i + 1, raw))
                continue
            path = candidates[0][:-3]
            if on_disk and not on_disk(candidates[0]):
                report.left.append((i + 1, raw, f"was last seen at `{path}`, which is no longer on disk (moved, renamed or "
                                                "deleted in the last minutes), so find the note and write its full path"))
                continue
            if _NO_LINK_RE.search(path):
                report.left.append((i + 1, raw, f"is `{path}`, whose full path no link can hold, because a `#`, `^`, `|`, "
                                                "`[` or `]` in it ends or splits the link. The bare name works"))
                continue
            link = ("!" if embed else "") + "[[" + path + (f"#{anchor}" if anchor is not None else "")
            if alias is not None:
                link += pipe + alias
            elif not embed:
                # The text Obsidian showed: the name as written, then each anchor part.
                shown = name + "".join(f" > {part}" for part in (anchor or "").split("#") if part)
                link += pipe + shown
            link += "]]"
            if link == raw:
                continue                              # already right: a root note, its pipe as the row wants
            pieces.append(line[last:start] + link)
            last = end
            report.rewritten.append((i + 1, raw, link))
        if pieces:
            lines[i] = "".join(pieces) + line[last:]
    return "\n".join(lines), report


def shifted(report: LinkReport, by: int) -> LinkReport:
    """The report with its line numbers moved by `by` (lines the agent-edit stamp added above)."""
    if not by:
        return report
    return LinkReport(
        rewritten=[(n + by, a, b) for n, a, b in report.rewritten],
        ambiguous=[(n + by, a, c) for n, a, c in report.ambiguous],
        unresolved=[(n + by, a) for n, a in report.unresolved],
        unknown_names=[(n + by, a) for n, a in report.unknown_names],
        path_after=[(n + by, a) for n, a in report.path_after],
        left=[(n + by, a, why) for n, a, why in report.left],
    )


def render(report: LinkReport, *, dry_run: bool = False) -> str:
    """The result's blocks, in the style of the ledger-ref blocks; "" when there is nothing."""
    parts = []

    def listed(items, fmt):
        out = [fmt(item) for item in items[:MAX_LISTED]]
        if len(items) > MAX_LISTED:
            out.append(f"- and {len(items) - MAX_LISTED} more")
        return "\n".join(out)

    if report.rewritten:
        verb = "would get" if dry_run else "got"
        parts.append(
            f"links_rewritten: these bare-name links {verb} the note's full path, as the vault's link rule asks "
            "(they show the same text in Obsidian):\n"
            + listed(report.rewritten, lambda r: f"- line {r[0]}: {r[1]} → {r[2]}"))
    flags = ([("ambiguous", r) for r in report.ambiguous] + [("unresolved", r) for r in report.unresolved]
             + [("unknown_name", r) for r in report.unknown_names] + [("path_after", r) for r in report.path_after]
             + [("left", r) for r in report.left])
    if flags:
        def flag(item):
            kind, r = item
            if kind == "ambiguous":
                return (f"- line {r[0]}: {r[1]} names several notes ({', '.join(r[2][:5])}"
                        + (", …" if len(r[2]) > 5 else "") + "), so write the full path of the one you mean.")
            if kind == "unresolved":
                return f"- line {r[0]}: {r[1]} names no note (fine if it is a note still to create)."
            if kind == "unknown_name":
                # Only the index is searched for a bare name, and it lags the disk by minutes.
                return (f"- line {r[0]}: {r[1]} names no indexed note (fine if it is a note still to create, but a "
                        "note made in the last few minutes may not be indexed yet, so write its full path).")
            if kind == "left":
                return f"- line {r[0]}: {r[1]} {r[2]}."
            return (f"- line {r[0]}: {r[1]}, in code formatting after a link, repeats the path the link already "
                    "holds, so drop it.")
        parts.append("links_flagged: these were left as written, so check each:\n" + listed(flags, flag))
    return ("\n\n" + "\n\n".join(parts)) if parts else ""
