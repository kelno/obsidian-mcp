"""Changing some keys of a note's frontmatter while every other line stays as written.

`set_frontmatter` used to dump the whole parsed mapping back. YAML 1.1, which
PyYAML reads, sees numbers and booleans where a person wrote text, so setting
one key rewrote the others: `phone: 0470123456` became `81831726` (octal),
`start: 12:30` became `750` (base 60), `answer: no` became `false`,
`2026-12-19T20:24:52` lost its `T`, and comments went. Only the named keys'
own lines may change, as with the agent-edit stamp (`ai_edit_stamp`).
"""

from __future__ import annotations

import re

import yaml

from src.services.vault import FrontmatterDiagnosis, parse_frontmatter_diagnose

_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


class _Dumper(yaml.SafeDumper):
    """Quotes a text that YAML 1.2, which Obsidian reads, takes for a number and PyYAML's 1.1 doesn't:
    `12e45`, as a short commit hash can be, or `089`."""


_Dumper.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?\Z|0o[0-7]+\Z"),
    list("-+.0123456789"),
)


class NotEditable(Exception):
    """The block's layout does not let the named keys be changed on their own."""


def same_value(current, proposed, _seen: set | None = None) -> bool:
    """Type-sensitive structural equality for one frontmatter value.

    `set_frontmatter` writes only when something actually changed, and the
    comparison that decides it cannot be plain `==`: in Python `True == 1` and
    `False == 0`, so setting `draft: true` over a stored `draft: 1` would look
    like a no-op and leave the note carrying the integer. YAML round-trips
    these as visibly different documents (`true` vs `1`), so an agent reading
    the note back would see the value it did not ask for and a success report
    that said nothing happened.

    Concrete types must match exactly at every level; containers are compared
    element-wise so a nested `1` never satisfies a nested `True`.

    Floats go through `float.hex()`, which is where `==` fails a second time:
    `-0.0 == 0.0` is True while `yaml.safe_dump` writes them as `-0.0` and
    `0.0`, so a caller correcting the sign of a zero would be told nothing
    changed and the note would keep the sign it had. `.hex()` is exact for
    every finite float and returns `'inf'` / `'-inf'` / `'nan'` for the
    non-finite ones — which makes two NaNs compare *equal* here, deliberately:
    YAML round-trips both to `.nan`, so "changing" one to the other would
    rewrite the note to the bytes it already holds.

    Mappings are compared in **order** as well as by content. `safe_dump` runs
    with `sort_keys=False`, so key order is part of the note's bytes: a
    reordered mapping that compared equal would be reported as no change while
    the order the caller asked for was silently dropped.

    `_seen` carries the container pairs already being compared, so a note whose
    YAML uses a recursive alias (`a: &A [*A]` — valid YAML that `safe_load`
    accepts and returns as a self-referencing list) is answered instead of
    raising `RecursionError`. A revisited pair is treated as equal, which is
    sound because `all()` short-circuits: a pair that already finished
    comparing UNequal has propagated that out before anything can revisit it.
    """
    if _seen is None:
        _seen = set()
    if type(current) is not type(proposed):
        return False
    if isinstance(current, float):
        return current.hex() == proposed.hex()
    if isinstance(current, (dict, list, tuple)):
        pair = (id(current), id(proposed))
        if pair in _seen:
            return True
        _seen.add(pair)
    if isinstance(current, dict):
        if len(current) != len(proposed):
            return False
        return all(
            same_value(ck, pk, _seen) and same_value(cv, pv, _seen)
            for (ck, cv), (pk, pv) in zip(current.items(), proposed.items())
        )
    if isinstance(current, (list, tuple)):
        if len(current) != len(proposed):
            return False
        return all(same_value(a, b, _seen) for a, b in zip(current, proposed))
    return current == proposed


def apply(raw: str, diagnosis: FrontmatterDiagnosis, target: dict, changed: set, eol: str) -> str:
    """The note `raw` with its frontmatter meaning `target`.

    `changed` names the keys of `target` whose value is new; a key the block
    holds and `target` does not is removed. Every other key keeps its lines,
    comments included, and the body is untouched. `eol` ends the lines of a
    block this creates; an existing block keeps its own ending.

    Raises `NotEditable` when the result would not read as exactly `target`:
    a block written as one flow mapping (`{a: 1}`), or a removed value holding
    an anchor another key uses.
    """
    body = raw[len(diagnosis.block):]
    if not target:
        _refuse_merged_keys(_spans_if_any(diagnosis), target, changed)
        return body
    if not diagnosis.valid or not diagnosis.yaml_text.strip():
        first = _LINE_BREAK_RE.search(diagnosis.block)
        nl = first.group(0) if first else eol
        return f"---{nl}{_dump(target, nl)}---{nl}{body}"

    nl = _LINE_BREAK_RE.search(diagnosis.block).group(0)
    start = len("---" + nl)
    text = diagnosis.yaml_text
    candidate = (
        diagnosis.block[:start] + _edit(text, target, changed, nl)
        + diagnosis.block[start + len(text):] + body
    )
    got, got_body, got_diagnosis = parse_frontmatter_diagnose(candidate)
    if (
        not got_diagnosis.valid or got_body != body or got.keys() != target.keys()
        or not all(_same_as_written(got[k], v) for k, v in target.items())
    ):
        raise NotEditable("its keys are not laid out so that one can change without the others")
    return candidate


def keys_as_written(diagnosis: FrontmatterDiagnosis) -> dict[str, object]:
    """The parsed key of each top-level key YAML 1.1 doesn't read as its own text: `on` gives True, `2026` a number.

    A caller names the key it sees in the note, so without this `on` would be
    added a second time beside the `on:` already there.
    """
    return {source: key for key, _, source, _ in _spans_if_any(diagnosis) if not isinstance(key, str)}


def _spans_if_any(diagnosis: FrontmatterDiagnosis) -> list[tuple[object, int, str, yaml.Node]]:
    """`_key_spans` of a block, or none where it holds no key per line."""
    if not diagnosis.valid or not diagnosis.yaml_text.strip():
        return []
    try:
        return _key_spans(diagnosis.yaml_text)[0]
    except NotEditable:
        return []


def _refuse_merged_keys(spans: list[tuple[object, int, str, yaml.Node]], target: dict, changed: set) -> None:
    """`true:` and `on:` are one key to YAML 1.1 and two to Obsidian: changing one would drop the other."""
    spellings: dict = {}
    for key, _, source, _ in spans:
        if spellings.setdefault(key, source).strip("'\"") != source.strip("'\"") and (
                key in changed or key not in target):
            raise NotEditable(f"`{spellings[key]}` and `{source}` are the same key to YAML")


def _same_as_written(got, wanted) -> bool:
    """A tuple a caller passes is dumped, and read back, as a list."""
    return same_value(got, list(wanted) if isinstance(wanted, tuple) else wanted)


def _dump(mapping: dict, nl: str, indent: str = "") -> str:
    text = yaml.dump(mapping, Dumper=_Dumper, default_flow_style=False, sort_keys=False, allow_unicode=True)
    return "".join(f"{indent}{line}{nl}" if line else nl for line in text.split("\n")[:-1])


def _edit(text: str, target: dict, changed: set, nl: str) -> str:
    spans, indent = _key_spans(text)
    _refuse_merged_keys(spans, target, changed)
    out = [text[:spans[0][1]]]
    placed = set()
    for i, (key, start, source, value) in enumerate(spans):
        segment = text[start:spans[i + 1][1] if i + 1 < len(spans) else len(text)]
        if key in target and key not in changed:
            out.append(segment)
            continue
        if key in target and key not in placed:
            # Under the key as the note spells it: `on:` parses as True and would be dumped as `true:`.
            out.append(indent + source + _dump({"k": target[key]}, nl, indent)[len(indent) + 1:])
            placed.add(key)
        out.append(_trailing(segment, _value_end(value) - start))
    out += [_dump({k: v}, nl, indent) for k, v in target.items() if k in changed and k not in placed]
    return "".join(out)


def _key_spans(text: str) -> tuple[list[tuple[object, int, str, yaml.Node]], str]:
    """`(key, offset of its first line, key as written, value node)` for each top-level key, and their indentation."""
    loader = yaml.SafeLoader(text)
    try:
        node = loader.get_single_node()
        if not isinstance(node, yaml.MappingNode) or node.flow_style or not node.value:
            raise NotEditable("it is not written with one key per line")
        spans = []
        for key_node, value_node in node.value:
            at = key_node.start_mark.index
            line = max(text.rfind("\n", 0, at), text.rfind("\r", 0, at)) + 1
            source = text[at:key_node.end_mark.index]
            spans.append((loader.construct_object(key_node, deep=True), line, source, value_node))
    except yaml.YAMLError as exc:
        raise NotEditable(f"its keys cannot be told apart ({exc})") from exc
    finally:
        loader.dispose()
    first = text[spans[0][1]:]
    return spans, first[:len(first) - len(first.lstrip(" "))]


def _value_end(node: yaml.Node) -> int:
    """The offset where a value's last scalar ends. A block collection's own end mark is past the comments below it."""
    seen = set()
    while isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value and id(node) not in seen:
        seen.add(id(node))
        last = node.value[-1]
        node = last[1] if isinstance(last, tuple) else last
    return node.end_mark.index


def _trailing(segment: str, value_end: int) -> str:
    """The blank and comment lines below a value, which stay when it is replaced or removed.

    A `#` line before `value_end` is the value's own text, as in a block
    scalar (`|`) or a quoted value over several lines.
    """
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", segment)
    keep, at = len(lines), len(segment)
    while keep > 1:
        line = lines[keep - 1]
        at -= len(line)
        if line.strip() and (at < value_end or not line.lstrip().startswith("#")):
            break
        keep -= 1
    return "".join(lines[keep:])
