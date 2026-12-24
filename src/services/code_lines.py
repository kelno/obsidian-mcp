"""Which lines and characters of a note are code, read with the containers they sit in.

The shared fence scan (`links.scan_fences`) is flat: it sees a fence only up to three spaces in, never inside a quote
or on a list item's own line. This reads quotes, callouts and list items as well, line by line, not as a full Markdown
parser. Two questions, for two kinds of caller, each erring on its caller's safe side:

- `code_lines` and `blank_code`: for a caller that must not touch code (a rewrite, whose mark inside code changes what
  someone wrote). Where the reading is unsure, the text counts as code. Indented code blocks count.
- `fenced_lines`: for a caller that must not lose text (headings, tasks, citations). Only what CommonMark reads as a
  fenced block counts, so an unclosed fence in a list item or a quote ends with it.

Lines are given split by the caller, so the numbers match its own. The frontmatter is never code. Linear in the text's
length. Standard library only, so the agent path engine can load it outside the server.
"""

from __future__ import annotations

import bisect
import re

from src.services.note_lines import frontmatter_lines

#: Quote markers at a line's start (`>`, `> >`), with the one space each may take; plain indentation stays.
_QUOTE_RE = re.compile(r"^(?: {0,3}>[ \t]?)*")

#: Quote markers after any indentation, as in a quote or callout inside a list item (`\t> ~~~`); plain
#: indentation with no marker after it stays. Code is looked for under both readings (`code_lines`).
_NESTED_QUOTE_RE = re.compile(r"^(?:[ \t]*>[ \t]?)*")

#: A line that may start a block of its own, after quote markers: a list item with content, a heading, a table row.
_BLOCK_START_RE = re.compile(
    r"(?P<indent>[ \t]*)(?:(?P<bullet>[-*+])[ \t]+\S|(?P<number>[0-9]{1,9})[.)][ \t]+\S|(?P<heading>#{1,6})(?:[ \t]|$)|\|)")

#: A list item after its quote markers: indentation, marker, then the spaces before its content (or nothing).
_LIST_ITEM_RE = re.compile(r"(?P<indent>[ \t]*)(?P<marker>[-*+]|[0-9]{1,9}[.)])(?P<gap>[ \t]+|$)")

#: A fence opener or closer at any indentation, after quote markers: three or more backticks or tildes.
_FENCE_RE = re.compile(r"[ \t]*(?P<run>`{3,}|~{3,})(?P<rest>.*)$")

#: An ATX heading: indented code may follow one directly, as it may a blank line.
_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")

#: A thematic break (`***`, `- - -`) or a setext underline of dashes: indented code may follow one directly too.
_RULE_RE = re.compile(r"^ {0,3}([-*_])[ \t]*(?:\1[ \t]*){2,}$")


def code_lines(lines: list[str]) -> set[int]:
    """The 0-based numbers of the lines in fenced or indented code blocks, fence lines included, erring towards code.

    Quote markers after indentation (a quote or callout in a list item, which
    Obsidian indents with a tab) are either that or indented code (`    > x`
    after a blank line), so the lines are read both ways and a line is code
    when either reading says so.
    """
    lines = _without_frontmatter(lines)
    return _read(lines, _QUOTE_RE, fenced_only=False) | _read(lines, _NESTED_QUOTE_RE, fenced_only=False)


def fenced_lines(lines: list[str]) -> set[int]:
    """The 0-based numbers of the lines in fenced code blocks, fence lines included, erring towards text."""
    if not any("```" in line or "~~~" in line for line in lines):
        return set()                 # most notes; the path tools ask this of every rule note
    return _read(_without_frontmatter(lines), _NESTED_QUOTE_RE, fenced_only=True)


def blank_code(text: str) -> str:
    """`text` with its frontmatter, code blocks and inline code spans turned to spaces, line breaks and columns kept.

    Errs towards code, as `code_lines`. The blocks go first, so a backtick inside them pairs with nothing.
    """
    lines = text.split("\n")
    hidden = code_lines(lines) | set(range(frontmatter_lines(lines)))
    return _blank_all_code_spans("\n".join(" " * len(line) if i in hidden else line for i, line in enumerate(lines)))


def _without_frontmatter(lines: list[str]) -> list[str]:
    """`lines` with the frontmatter's emptied: its YAML lists and block scalars open no list item and no code."""
    head = frontmatter_lines(lines)
    return [""] * head + lines[head:]


def _width(text: str) -> int:
    """The columns `text`'s leading whitespace takes, a tab counting to the next multiple of four."""
    width = 0
    for c in text:
        if c == " ":
            width += 1
        elif c == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def _read(lines: list[str], quote_re: re.Pattern[str], *, fenced_only: bool) -> set[int]:
    """The code lines of `lines`, each measured after the quote markers `quote_re` takes off.

    A fence opens at any indentation (a fence in a list item sits four or more
    columns in) and runs to a closing run of its kind at least as long, at the
    opener's quote depth, or to the end of the note: a quoted closer inside an
    unquoted fence is the code's own text, as when showing code in a callout.
    An indented code block is a line four columns past the content of the list
    item it sits in (or past the margin outside a list), after a blank line, a
    heading, a rule, a fence or another such line: a paragraph line can't
    start one. With `fenced_only`, indented code isn't reported, a fence
    marker that far in opens or closes nothing (a sample of a list with its own
    fence, shown in a code block, doesn't end the block), and a fence ends where
    its list item or quote does, closed or not.
    """
    out: set[int] = set()
    fence: str | None = None
    fence_depth = fence_margin = fence_width = 0   # the open fence's quote markers, its item's content column, its own
    open_lists: dict[int, list[int]] = {}   # by quote depth: the open items' content columns, innermost last
    open_to_code = True              # whether an indented line here would start or continue code
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r")
        quote = quote_re.match(line).group(0)
        if fenced_only and _width(line) >= (open_lists.get(0) or [0])[-1] + 4:
            quote = ""                                   # too far in to be a quote where it stands
        rest = line[len(quote):]
        depth = quote.count(">")
        blank = not rest.strip()
        width = _width(rest)
        if fence is not None and depth < fence_depth and (fenced_only or not blank):
            fence = None                                 # the quote holding the fence has ended, and the fence with it
        if (fence is not None and fenced_only and not blank
                and _width(_after_quotes(line, fence_depth)) < fence_margin):
            fence, open_to_code = None, True             # so has the list item holding it
        if fence is not None:
            out.add(i)
            m = _FENCE_RE.match(rest)
            if (m and depth == fence_depth and m.group("run")[0] == fence[0] and len(m.group("run")) >= len(fence)
                    and not m.group("rest").strip() and not (
                        width >= fence_margin + 4 and (fenced_only or width > fence_width))):
                fence, open_to_code = None, True
            continue
        if blank:
            for deeper in [d for d in open_lists if d > depth]:
                del open_lists[deeper]                   # a quote ends at a blank line without its marker
            open_to_code = True
            continue
        lists = open_lists.setdefault(depth, [])
        fence_here = _opens_fence(rest, 0)
        while lists and width < lists[-1] and (open_to_code or fence_here):
            lists.pop()                                  # after a blank line, less indented: that item has ended
        margin = lists[-1] if lists else 0
        if fence_here and not (fenced_only and width >= margin + 4):
            fence, fence_depth, fence_margin = _FENCE_RE.match(rest).group("run"), depth, margin
            fence_width = width
            out.add(i)
            continue
        if open_to_code and width >= margin + 4:
            if not fenced_only:
                out.add(i)
            continue
        rule = bool(_RULE_RE.match(rest))
        block_end = rule or bool(_HEADING_RE.match(rest))
        if block_end:
            while lists and width < lists[-1]:
                lists.pop()                              # at the margin it ends the list, blank line or not
        item = None if rule else _LIST_ITEM_RE.match(rest)
        if item:
            while lists and width < lists[-1]:
                lists.pop()
        column = 0
        indented_code = False
        while item:
            # An item's content may itself open an item (`- - x`) or a fence (`- ```bash`).
            marker_end = column + _width(item.group("indent")) + len(item.group("marker"))
            content = marker_end
            for c in item.group("gap"):
                content += 1 if c == " " else 4 - content % 4
            if item.end() == len(rest):
                content = marker_end + 1                 # nothing follows the marker: the content's column is one past it
            if content - marker_end > 4:
                # Content five or more columns past the marker is indented code in the item, from its first line;
                # the item's content column is then one past the marker.
                lists.append(marker_end + 1)
                indented_code = True
                if not fenced_only:
                    out.add(i)
                break
            lists.append(content)
            column = content
            if _opens_fence(rest, item.end()):
                fence, fence_depth, fence_margin = _FENCE_RE.match(rest, item.end()).group("run"), depth, lists[-1]
                fence_width = content
                out.add(i)
                break
            item = _LIST_ITEM_RE.match(rest, item.end()) if item.group("gap") else None
        open_to_code = indented_code or block_end
    return out


def _after_quotes(line: str, count: int) -> str:
    """`line` past its first `count` quote markers, each with the one space it may take."""
    at = 0
    for _ in range(count):
        at = line.index(">", at) + 1
        at += line[at:at + 1] in (" ", "\t")
    return line[at:]


def _opens_fence(rest: str, at: int) -> bool:
    """Whether `rest` opens a fence at `at`: a backtick fence's info string may hold no backtick (that is a span)."""
    m = _FENCE_RE.match(rest, at)
    return bool(m) and not (m.group("run")[0] == "`" and "`" in m.group("rest"))


def _blank_all_code_spans(text: str) -> str:
    """`text` with its inline code spans blanked, a character counting as code when either of two readings says so.

    A span may run across the lines of a paragraph but not past a blank line,
    nor into a line that always starts a block of its own (`_block_starts`).
    Whether it may cross into a table row, a line of another quote depth or a
    list item that may be paragraph text depends on lazy continuation and
    context that a line-based reading can't settle; a lone backtick paired too
    far leaves the next real span's content bare, so both readings are taken
    there. Taking both readings everywhere would hide every later line of a
    list holding one lone backtick (third review, 2026-11-27).
    """
    blank_lines = {m.start() for m in re.finditer(r"\n[ \t\r]*(?=\n|$)", text)}
    hard, unsure = _block_starts(text)
    certain_ends = sorted(blank_lines | hard)
    by_certain = _blank_code_spans(text, certain_ends)
    if not unsure - blank_lines - hard:
        return by_certain
    by_block = _blank_code_spans(text, sorted(blank_lines | hard | unsure))
    if by_certain == by_block:
        return by_certain
    return "".join(a if a == b else " " for a, b in zip(by_certain, by_block, strict=True))


def _block_starts(text: str) -> tuple[set[int], set[int]]:
    """The offsets of the lines after the first that start a block: those that surely do, and those that may.

    Sure, as CommonMark has it: a heading (and the line after it) and a bullet
    item with content, each indented less than four columns or inside a list,
    and a numbered item inside a list or numbered 1 (only those interrupt a
    paragraph). Maybe: a table row and the line after it, a change of quote
    depth (a lazy continuation keeps the paragraph), any other list item or heading.
    """
    sure: set[int] = set()
    maybe: set[int] = set()
    offset = 0
    depth = None
    in_list = False                  # whether a list item came since the last blank line
    after_heading = after_row = False
    for line in text.split("\n"):
        quote = _QUOTE_RE.match(line).group(0)
        start = _BLOCK_START_RE.match(line, len(quote))
        if not line[len(quote):].strip():
            in_list = after_heading = after_row = False
        elif depth is not None:
            if after_heading or (start and _surely_starts(start, in_list)):
                sure.add(offset)
            elif start or after_row or quote.count(">") != depth:
                maybe.add(offset)
        if start and (start.group("bullet") or start.group("number")):
            in_list = True
        after_heading = bool(start and start.group("heading"))
        after_row = bool(start) and not (start.group("heading") or start.group("bullet") or start.group("number"))
        depth = quote.count(">")
        offset += len(line) + 1
    return sure, maybe


def _surely_starts(start: re.Match[str], in_list: bool) -> bool:
    """Whether a `_BLOCK_START_RE` match surely starts a block, even right after a paragraph line."""
    shallow = _width(start.group("indent")) < 4
    if start.group("heading") or start.group("bullet"):
        return shallow or in_list
    if start.group("number"):
        return in_list or (shallow and int(start.group("number")) == 1)
    return False                     # a table row: only one if a table is there


def _blank_code_spans(text: str, ends: list[int]) -> str:
    """`text` with its inline code spans blanked: a backtick run closes at the next run of the same length.

    A span stops at the next offset of `ends` (sorted). A run with no partner is plain text.
    """
    runs = [(m.start(), m.end()) for m in re.finditer(r"`+", text)]
    by_length: dict[int, list[int]] = {}      # run length → the runs of that length, so a lone run costs no scan
    for j, (start, end) in enumerate(runs):
        by_length.setdefault(end - start, []).append(j)
    chars = list(text)
    i = 0
    while i < len(runs):
        start, end = runs[i]
        if escaped(text, start):
            # A backslash escapes the run's first backtick only; the rest of the run may still open a span.
            if end - start == 1:
                i += 1
                continue
            start += 1
        k = bisect.bisect_right(ends, start)
        paragraph_end = ends[k] if k < len(ends) else len(text)
        same = by_length.get(end - start, [])
        at = bisect.bisect_right(same, i)
        partner = same[at] if at < len(same) and runs[same[at]][0] < paragraph_end else None
        if partner is None:
            i += 1
            continue
        for at in range(start, runs[partner][1]):
            if chars[at] != "\n":
                chars[at] = " "
        i = partner + 1
    return "".join(chars)


def escaped(line: str, at: int) -> bool:
    """Whether the character at `at` follows an odd run of backslashes."""
    run = 0
    while at - run - 1 >= 0 and line[at - run - 1] == "\\":
        run += 1
    return run % 2 == 1
