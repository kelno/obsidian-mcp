"""How text cites agent-ledger entries (`[F12]`, `[Q14, P3]`, a bare Q14 in
ledger text), and the task links built on it.

Pure parsing and state rules; the database side is in
`tests/integration/test_ledger_pg.py`.
"""
import re
from types import SimpleNamespace

import pytest

from src.services import ledger_citations as lc
from src.services import ledger_tasks as lt


def refs(items):
    return [str(r) for r in items]


@pytest.mark.parametrize("text,cited", [
    ("Fix it [F37] #area/x", ["F37"]),
    ("[F037] and [F37]", ["F37"]),                       # leading zeros don't matter
    ("[Q14] then [P35, P48]", ["Q14", "P35", "P48"]),
    ("[ P35 ,F2,\tQ1 ]", ["P35", "F2", "Q1"]),           # any kinds mixed, ASCII spaces
    ("(see [Q14]).", ["Q14"]),
    ("x [F12]: y", ["F12"]),                             # a colon mid-line is prose
    ("[f12] [F12x] [F] [F1234567]", []),                 # capitals, whole refs, 1-6 digits
    ("[F12, see]", []),                                  # a bracket holds refs only
    ("[F12](https://x) [F12][r] [r][F12] ![F12]", []),   # Markdown links and images
    ("[F12]: https://x", []),                            # a reference definition
    ("   [F12]: https://x", []),
    ("[[F12]] [[Note|F12]] [^F12]", []),                 # wikilinks, footnotes
    ("convert `ledger F12` to `[F12]`", []),             # inline code: an example, not a citation
    ("``a `[F1]` b`` and [F2]", ["F2"]),
    ("```\n[Q14]\n```\n[F1]", ["F1"]),                   # fenced code
    ("~~~md\n[Q14]\n~~~", []),
    ("- [ ] #task do it [F3] #area/x", ["F3"]),          # a checkbox is not a ref
    ("[P35][P48] and [Q1]", ["P35", "P48", "Q1"]),      # ref brackets side by side
    ("- [x][Q14] done", ["Q14"]),
    ("see [[Some note]][F12]", ["F12"]),                 # a wikilink beside it is no link label
    ("[F12][[Some note|x]]", ["F12"]),
    ("[F0000012]", ["F12"]),
    ("an escaped \\[F12]", []),
    ("- item\n    ```\n    [Q14]\n    ```\n", []),       # an indented fence in a list
    ("```\n```python\n[Q14]\n```\n[F1]", ["F1"]),      # a fence with an info string does not close
    ("- ```bash\n  make\n  [Q14]\n  ```\n- Rule. [F1]", ["F1"]),       # a fence on a list item's own line
    ("1. ```\n   [Q14]\n   ```\n2. Rule. [F1]", ["F1"]),
    ("- ```\n  never closed\n\nRule. [F1]", ["F1"]),                 # which ends with the item
    ("> [!tip]\n> ```\n> [Q14]\n> ```\n> [F1]", ["F1"]),           # a fence in a callout
    ("```make test``` runs it.\n\nRule. [F1]", ["F1"]),             # inline code at a line's start
    ("ledger F12", []),
    ("", []),
])
def test_bracketed(text, cited):
    assert refs(lc.bracketed(text)) == cited


@pytest.mark.parametrize("text,loose", [
    ("see F12 later", ["F12"]),
    ("[F12] and F13, Q4 and P1.", ["F13", "Q4", "P1"]),
    ("[P35, P48]", []),                                  # inside a bracket: cited, not bare
    ("ledger F12", ["F12"]),
    ("#F12 tag, path/F12, f12, F12x, [^F12], AF12", []),
    ("F05", ["F5"]),
    ("`F12` in code", []),
])
def test_bare(text, loose):
    assert refs(lc.bare(text)) == loose


def test_ledger_text_counts_bare_and_bracketed_refs_in_order():
    text = "F58 said untested (Q14); see [P35, F58] and `Q99`."
    assert refs(lc.in_ledger_text(text)) == ["F58", "Q14", "P35"]


def test_lines_citing_counts_bracketed_refs_only():
    text = "intro Q14\n- rule [P41]\n`[Q14]`\nsee [Q014, P2]\n"
    assert lc.lines_citing(text, lc.Ref("Q", 14)) == [4]
    assert lc.lines_citing(text, lc.Ref("P", 41)) == [2]


def test_line_numbers_follow_newlines_only():
    # Python's splitlines would also split on these; Obsidian does not.
    text = "```\na\u2028b\x0cc\x85d\n```\n[Q14]\nx\u2028[P1]\n"
    assert lc.lines_citing(text, lc.Ref("Q", 14)) == [4]
    assert lc.lines_citing(text, lc.Ref("P", 1)) == [5]


@pytest.mark.parametrize("text", ["[F12]", "[ \tQ1, P2]", "x [P35, P48] y", "[Q014]"])
def test_the_sql_prefilter_keeps_every_cited_line(text):
    # PostgreSQL's POSIX regex reads this pattern as Python does.
    assert lc.bracketed(text) and re.search(lc.SQL_BRACKET_PREFILTER, text)


@pytest.mark.parametrize("text", ["Q14", "[Q14]", "Q014.", "x Q14"])
def test_the_sql_ref_pattern_keeps_every_citing_text(text):
    assert re.search(lc.sql_ref_pattern(lc.Ref("Q", 14)), text)
    assert not re.search(lc.sql_ref_pattern(lc.Ref("Q", 14)), "Q140")


@pytest.mark.parametrize("types,state", [
    ([], None),
    (["NON_TASK"], None),
    (["TODO"], "open"),
    (["IN_PROGRESS", "DONE"], "open"),
    (["ON_HOLD"], "open"),
    (["DONE"], "done"),
    (["DONE", "CANCELLED"], "done"),
    (["CANCELLED", "CANCELLED"], "cancelled"),
    (["CANCELLED", "NON_TASK"], "cancelled"),
])
def test_task_state(types, state):
    assert lt.task_state(types) == state


def test_link_groups_tasks_by_cited_ref_of_any_kind_and_skips_non_tasks():
    rows = [
        SimpleNamespace(file_path="a.md", line_number=3, line="- [x] one [F1, Q2]"),
        SimpleNamespace(file_path="b.md", line_number=1, line="- [ ] two [F01]"),
        SimpleNamespace(file_path="c.md", line_number=2, line="- [ ] not a task for the plugin [F1]"),
        SimpleNamespace(file_path="d.md", line_number=4, line="- [ ] mentions F1 only"),
    ]
    status = {"x": "DONE", " ": "TODO"}

    def parse(line, path):
        if path == "c.md":
            return None
        return SimpleNamespace(status=SimpleNamespace(type=status[line[3]]))

    links = lt.link(rows, parse)
    assert {r: [t.ref for t in ts] for r, ts in links.items()} == {"F1": ["a.md:3", "b.md:1"], "Q2": ["a.md:3"]}
    assert lt.states(links) == {"F1": "open", "Q2": "done"}
    assert links["Q2"][0].as_dict() == {"ref": "a.md:3", "status": "DONE", "text": rows[0].line}


def test_canonical_drops_leading_zeros():
    assert lt.canonical("Q014") == "Q14" and lt.canonical("F3") == "F3"



# ── A note write: refs on the lines it changes, refs it adds ─────────────────

def test_changed_line_refs_reads_removed_and_rewritten_lines_only():
    old = "intro\n- Rule one gets forgotten. [P54, P80]\n- Rule two. [P3]\n```\n[Q9]\n```\n"
    new = "intro\n- Rule two. [P3]\n- Rule one is kept in a note. [P54, F12]\n```\n[Q9]\n```\n"
    changed, added = lc.changed_line_refs(old, new)
    assert refs(changed) == ["P54", "P80"]          # rule two only moved; the fenced line is an example
    assert refs(added) == ["F12"]                   # P54 was already cited


def test_changed_line_refs_names_a_rule_rewritten_below_a_code_example():
    old = "- ```bash\n  make\n  ```\n- A rule. [P41]\n"
    changed, added = lc.changed_line_refs(old, old.replace("A rule.", "Another rule."))
    assert (refs(changed), refs(added)) == (["P41"], [])


def test_changed_line_refs_for_a_create_and_a_delete():
    assert lc.changed_line_refs(None, "a [Q1]\n") == ([], [lc.Ref("Q", 1)])
    assert lc.changed_line_refs("a [Q1]\n", None) == ([lc.Ref("Q", 1)], [])
    assert lc.changed_line_refs("same [Q1]\r\n", "same [Q1]\n") == ([], [])   # a line ending is not a change



def test_changed_line_refs_reads_lone_cr_lines_and_fences_the_edit_opens():
    assert lc.changed_line_refs("a [P1]\rb [P2]\r", "a [P1]\rb [P2]\rc\r") == ([], [])
    # The edit opened a fence above a rule line: its refs are gone, so it changed.
    assert lc.changed_line_refs("r [P1]\n", "```\nr [P1]\n") == ([lc.Ref("P", 1)], [])


def test_a_line_of_thousands_of_brackets_parses_in_linear_time():
    import time

    start = time.monotonic()
    changed, _added = lc.changed_line_refs("[P1]" * 50000, "x")
    assert changed == [lc.Ref("P", 1)]
    assert time.monotonic() - start < 5          # was about 52 s for 20,000 before the fix



# ── A rule edit with no proposal ref ─────────────────────────────────────────

def test_rule_lines_unlogged():
    old = "- Rule one. [P35]\n- Rule two.\n"
    # Reworded with no new ref: listed.
    assert lc.rule_lines_unlogged(old, "- Rule one, reworded. [P35]\n- Rule two.\n") == [
        (1, "- Rule one, reworded. [P35]")]
    # A new proposal ref beside the old one: carries its proposal.
    assert lc.rule_lines_unlogged(old, "- Rule one, reworded. [P35, P95]\n- Rule two.\n") == []
    # A line only removed, or only moved: nothing to say.
    assert lc.rule_lines_unlogged(old, "- Rule two.\n") == []
    assert lc.rule_lines_unlogged(old, "- Rule two.\n- Rule one. [P35]\n") == []
    # A ref moved from a removed line is not a new one.
    assert lc.rule_lines_unlogged(old, "- Rule one merged with two. [P35]\n") == [
        (1, "- Rule one merged with two. [P35]")]
    # Frontmatter lines and blank lines don't count; a ref in code is not a citation.
    assert lc.rule_lines_unlogged("---\na: 1\n---\nx\n", "---\na: 2\n---\nx\n\n", skip_leading=3) == []
    assert lc.rule_lines_unlogged(None, "- New rule `[P95]`\n") == [(1, "- New rule `[P95]`")]
    # Line endings alone are no change.
    assert lc.rule_lines_unlogged("a\r\nb\r\n", "a\nb\n") == []
    # Dropping a wrong citation, and nothing else, is no rule change.
    assert lc.rule_lines_unlogged("- Rule one. [P35]\n", "- Rule one.\n") == []


def test_rule_lines_unlogged_reads_refs_on_fenced_lines():
    """F78: rules written as `//` comment lines in a fenced hooks block carry their refs there."""
    old = "Hooks:\n\n```jsonc\n// Refuse direct edits. [P105]\n\"env\": {}\n```\n"
    # A `//` line gaining a new ref.
    new = "Hooks:\n\n```jsonc\n// Refuse direct edits. [P105]\n// Read the guide first. [P253]\n\"env\": {}\n```\n"
    assert lc.rule_lines_unlogged(old, new) == []
    # A ref added inside an existing bracket.
    new = "Hooks:\n\n```jsonc\n// Refuse direct edits, and say why. [P105, P127]\n\"env\": {}\n```\n"
    assert lc.rule_lines_unlogged(old, new) == []
    # A fenced line reworded with no new ref is still a rule change.
    new = "Hooks:\n\n```jsonc\n// Refuse direct edits, and say why. [P105]\n\"env\": {}\n```\n"
    assert lc.rule_lines_unlogged(old, new) == [(4, "// Refuse direct edits, and say why. [P105]")]
    # A ref in inline code on a fenced line stays an example.
    new = "Hooks:\n\n```jsonc\n// Refuse direct edits, see `[P253]`. [P105]\n\"env\": {}\n```\n"
    assert lc.rule_lines_unlogged(old, new) == [(4, "// Refuse direct edits, see `[P253]`. [P105]")]
    # Every other reader still takes a fenced ref as an example.
    assert lc.bracketed(new) == []


# ── Rule cases (C) are cited like every other kind ───────────────────────────

@pytest.mark.parametrize("text,cited", [
    ("- rule [P41] tested by [C3]", ["P41", "C3"]),
    ("[C3, P41]", ["C3", "P41"]),
    ("[C007]", ["C7"]),
    ("- [C] not a checkbox ref, [c3] not a ref, [C3x] [C] [C1234567]", []),
    ("[C3](https://x) [C3][r] ![C3] [[C3]] [^C3]", []),
    ("`[C3]` in code", []),
    ("- [x][C3] done", ["C3"]),
])
def test_cases_are_cited_in_brackets(text, cited):
    assert refs(lc.bracketed(text)) == cited


def test_a_bare_case_ref_counts_in_ledger_text_only_as_a_whole_word():
    assert refs(lc.bare("see C3 and C04, not #C5, a/C6, C7x, AC8")) == ["C3", "C4"]
    assert refs(lc.in_ledger_text("C3 repeats [C4]")) == ["C3", "C4"]


@pytest.mark.parametrize("text", ["[C3]", "x [ C12, P1] y"])
def test_the_sql_prefilter_keeps_a_line_citing_a_case(text):
    assert lc.bracketed(text) and re.search(lc.SQL_BRACKET_PREFILTER, text)


def test_a_case_ref_is_a_case():
    rows = [SimpleNamespace(file_path="a.md", line_number=1, line="- [ ] look at [C2]")]
    links = lt.link(rows, lambda line, path: SimpleNamespace(status=SimpleNamespace(type="TODO")))
    assert list(links) == ["C2"]
    assert lt._KIND_OF["C"] == "case"


def test_a_state_carries_a_proposals_cases_and_a_cases_outcome():
    day = lambda value: "2026-11-15"  # noqa: E731
    proposal = SimpleNamespace(ref="P041", kind="proposal", title="t", status="adjusted", updated_at=None, id=1)
    cases = {"total": 3, "outcomes": {"slip": 2, "good": 1}, "refs": ["C3", "C7", "C12"]}
    assert lt.entry_state(proposal, day, cases) == {
        "ref": "P41", "kind": "proposal", "title": "t", "status": "adjusted", "updated": "2026-11-15",
        "cases": cases}
    assert "cases" not in lt.entry_state(proposal, day)
    case = SimpleNamespace(ref="C3", kind="case", title="t", status="current", outcome="slip", updated_at=None)
    assert lt.entry_state(case, day)["outcome"] == "slip"


# ── Before or since the rule (owner's decision, 2026-11-15) ──────────────────

def test_a_case_is_since_a_rule_only_after_the_proposals_day():
    from datetime import date
    adopted = date(2026, 11, 10)
    assert lt.case_when(date(2026, 11, 11), adopted) == "since"
    assert lt.case_when(date(2026, 11, 9), adopted) == "before"
    # Only dates are kept: the same day counts as before.
    assert lt.case_when(adopted, adopted) == "before"


def test_a_case_between_two_proposals_of_a_reworded_rule_is_since_the_old_and_before_the_new():
    from datetime import date
    old, new, case_day = date(2026, 1, 1), date(2026, 6, 1), date(2026, 3, 1)
    assert lt.case_when(case_day, old) == "since"
    assert lt.case_when(case_day, new) == "before"


def test_current_cases_splits_each_proposals_cases_before_and_since():
    from datetime import date

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    old = SimpleNamespace(id=1, kind="proposal", observed_on=date(2026, 1, 1))
    new = SimpleNamespace(id=2, kind="proposal", observed_on=date(2026, 6, 1))
    row = lambda rule_id, ref, outcome, day: SimpleNamespace(  # noqa: E731
        rule_id=rule_id, ref=ref, outcome=outcome, observed_on=day)
    rows = [row(1, "C1", "good", date(2025, 12, 1)), row(1, "C2", "slip", date(2026, 1, 1)),
            row(1, "C3", "slip", date(2026, 3, 1)),
            row(2, "C3", "slip", date(2026, 3, 1)), row(2, "C4", "slip", date(2026, 7, 1))]

    class _Session:
        async def execute(self, _stmt):
            return _Rows(rows)

    import asyncio
    out = asyncio.run(lt.current_cases(_Session(), [old, new]))
    assert out[1] == {"total": 3, "outcomes": {"good": 1, "slip": 2}, "refs": ["C1", "C2", "C3"],
                      "before": {"total": 2, "outcomes": {"good": 1, "slip": 1}, "refs": ["C1", "C2"]},
                      "since": {"total": 1, "outcomes": {"slip": 1}, "refs": ["C3"]}}
    assert out[2]["before"] == {"total": 1, "outcomes": {"slip": 1}, "refs": ["C3"]}
    assert out[2]["since"] == {"total": 1, "outcomes": {"slip": 1}, "refs": ["C4"]}
