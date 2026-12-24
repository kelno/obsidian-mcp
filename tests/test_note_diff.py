"""What `edit_note(dry_run=True)` shows an agent before it writes."""

from src.mcp_server.tools import _note_diff


def test_headers_and_a_last_line_without_a_break_stand_on_their_own_lines():
    assert _note_diff("n.md", "# A\nold", "# A\nnew").split("\n") == [
        "--- n.md", "+++ n.md", "@@ -1,2 +1,2 @@", " # A",
        "-old", "\\ No newline at end of file", "+new", "\\ No newline at end of file", "",
    ]


def test_a_line_separator_inside_a_line_does_not_split_it():
    assert "-a\u2028b\n+a\u2028c\n" in _note_diff("n.md", "a\u2028b\n", "a\u2028c\n")


def test_no_change_is_no_diff():
    assert _note_diff("n.md", "a\n", "a\n") == ""
