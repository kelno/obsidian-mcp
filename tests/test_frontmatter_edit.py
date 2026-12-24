"""`set_frontmatter` changes the named keys' own lines and nothing else in the block."""

import asyncio

import pytest

import src.mcp_server.tools as tools
from src.mcp_server.auth import current_permission
from src.services import vault as vault_service
from src.services import vault_fs


@pytest.fixture
def vault(monkeypatch, tmp_path):
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(vault_service.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(tools, "_log_usage", noop)
    vault_fs.reset_filesystem_probe_cache()
    token = current_permission.set("readwrite")
    yield tmp_path
    current_permission.reset(token)
    vault_fs.reset_filesystem_probe_cache()


def change(vault, before: str, **kwargs) -> tuple[str, str]:
    note = vault / "n.md"
    note.write_bytes(before.encode())
    result = str(asyncio.run(tools.set_frontmatter_impl("n.md", **kwargs)))
    return note.read_bytes().decode(), result


HAND_WRITTEN = """\
# who to call
phone: 0470123456
start: 12:30   # after lunch
answer: no
code: 1_000
version: 1.10
created: 2026-12-19T20:24:52+01:00
title: "Hello: world"
tags: [a, b]
empty:
text: |
  line one
  # still text

  line two
"""


@pytest.mark.parametrize("nl", ["\n", "\r\n", "\r"])
def test_the_other_keys_keep_what_was_written(vault, nl):
    """Dumped back from their parsed values, the phone number became 81831726 and 12:30 became 750."""
    before = f"---\n{HAND_WRITTEN}status: draft\n---\nbody\n".replace("\n", nl)
    after, result = change(vault, before, updates={"status": "done"})
    assert after == before.replace("draft", "done"), result


def test_a_new_key_goes_last_and_a_removed_one_takes_only_its_lines(vault):
    after, _ = change(vault, f"---\n{HAND_WRITTEN}---\nbody\n", updates={"new": ["x", 1]}, remove=["text", "answer"])
    kept = HAND_WRITTEN[:HAND_WRITTEN.index("text:")].replace("answer: no\n", "")
    assert after == f"---\n{kept}new:\n- x\n- 1\n---\nbody\n"


@pytest.mark.parametrize("old", ["a", "|\n  one\n  # two", "[x,\n  y]", "\n  - x\n  - y", "\n- x\n- y", "\n  k: v", '"q"', ""])
def test_a_changed_value_is_replaced_whole_and_the_comment_below_it_stays(vault, old):
    before = f"---\nfirst: 1\nkey: {old}\n# about the last one\n\nlast: 012\n---\nbody\n"
    after, result = change(vault, before, updates={"key": {"n": 2}})
    assert after == "---\nfirst: 1\nkey:\n  n: 2\n# about the last one\n\nlast: 012\n---\nbody\n", result


def test_an_indented_block_and_a_quoted_or_doubled_key(vault):
    after, _ = change(vault, '---\n  "a": 1\n  b: 2\n  "a": 3\n---\nx', updates={"a": 4, "c": 5})
    assert after == "---\n  \"a\": 4\n  b: 2\n  c: 5\n---\nx"


def test_a_block_without_one_key_per_line_is_refused(vault):
    for before in ("---\n{a: 1, b: 012}\n---\nx\n", "---\na: &one [1]\nb: *one\n---\nx\n"):
        after, result = change(vault, before, updates={"a": 2})
        assert after == before
        assert "content_unsafe" in result and "edit_note(find=" in result


def test_two_keys_yaml_takes_for_one_are_never_merged(vault):
    before = "---\ntrue: 1\non: 2\nb: 3\n---\nx"
    for kwargs in ({"updates": {"true": "q"}}, {"remove": ["on"]}):
        after, result = change(vault, before, **kwargs)
        assert after == before and "content_unsafe" in result
    after, _ = change(vault, before, updates={"b": 4})
    assert after == before.replace("b: 3", "b: 4")
    only_two = "---\ntrue: 1\non: 2\n---\nx"
    after, result = change(vault, only_two, remove=["on"])
    assert after == only_two and "content_unsafe" in result


def test_a_block_added_to_a_crlf_note_has_its_line_endings(vault):
    after, _ = change(vault, "one\r\ntwo\r\n", updates={"a": 1})
    assert after == "---\r\na: 1\r\n---\r\none\r\ntwo\r\n"


@pytest.mark.parametrize("old", [
    '"x\n  # y"',
    "\n  k: |\n    # H1\n    # H2",
    "\n  - |\n    x\n    # text",
])
def test_nothing_of_the_old_value_stays_behind_as_a_comment(vault, old):
    after, _ = change(vault, f"---\na: {old}\n  # about a\nb: 012\n---\nx", updates={"a": "k"})
    assert after == "---\na: k\n  # about a\nb: 012\n---\nx"


@pytest.mark.parametrize("key", ["on", "no", "2026", "2026-01-01", "0x1F"])
def test_a_key_yaml_reads_as_something_else_is_changed_where_it_stands(vault, key):
    """`on` was added a second time, quoted, beside the `on:` already there."""
    after, result = change(vault, f"---\n{key}: a\nb: 1\n---\nx", updates={key: "z"})
    assert after == f"---\n{key}: z\nb: 1\n---\nx" and f"set: {key}" in result
    after, result = change(vault, f"---\n{key}: a\nb: 1\n---\nx", remove=[key])
    assert after == "---\nb: 1\n---\nx" and f"removed: {key}" in result


@pytest.mark.parametrize("value", ["12e45", "1e5", "089", "0o17"])
def test_a_text_yaml_1_2_reads_as_a_number_is_quoted(value):
    """A short commit hash can look like this. PyYAML reads YAML 1.1, Obsidian 1.2."""
    from src.services import frontmatter_edit

    assert f"'{value}'" in frontmatter_edit._dump({"ver": value}, "\n")
