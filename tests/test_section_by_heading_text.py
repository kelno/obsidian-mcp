"""A section answers to its heading as it is written, on reads and on writes.

An agent names a section by the heading it sees in the note or in an outline;
"not found" beside a list that holds that very heading sends it nowhere.
"""
import pytest

import src.mcp_server.tools as tools
from src.config import settings
from src.services.embeddings import _note_sections
from src.services.vault import extract_section_parts, outline_sections, replace_section


@pytest.mark.parametrize("heading", [
    "The `foo` helper", "`settings.json`", "`a` and `b`", "Entrée/Sortie", "`src/a.py`", "A / B",
])
def test_a_heading_is_found_as_written_for_reading_and_writing(heading):
    note = f"# Before\nx\n## {heading}  \nbody\n## After\ny\n"
    assert extract_section_parts(note, heading) == ((f"## {heading}  ", "body\n"), None)
    assert replace_section(note, heading, "new\n") == (note.replace("body\n", "new\n"), None)


def test_a_slash_heading_is_found_under_its_parent():
    note = "# One\n## In/Out\n1\n# Two\n## In/Out\n2\n"
    assert extract_section_parts(note, "Two/In/Out")[0][1] == "2\n"
    assert "ambiguous (2 matches)" in extract_section_parts(note, "In/Out")[1]


def test_a_path_keeps_naming_the_child_when_a_heading_reads_the_same():
    note = "# A\n## B\nchild\n# A/B\nwhole\n"
    assert extract_section_parts(note, "A/B")[0][1] == "child\n"


def test_a_heading_inside_a_fence_is_still_no_heading():
    assert outline_sections("```\n# `x`\n```\n# Real `y`\n")[0]["text"] == "Real `y`"


async def test_the_outline_shows_code_in_headings(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "vault_path", str(tmp_path), raising=False)

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(tools, "_log_usage", noop)
    (tmp_path / "n.md").write_text("# `settings.json`\nx\n# `hooks.json`\n" + "y" * 400, encoding="utf-8")
    result = await tools.read_note_impl("n.md", limit=300)
    assert [entry.text for entry in result.outline.entries] == ["`settings.json`", "`hooks.json`"]


def test_the_embedded_heading_path_is_unchanged():
    """Another text would call for `CHUNKING_VERSION`, so for every note's vectors again."""
    assert _note_sections("# The `foo` helper\nx\n")[1][2] == ("The       helper",)
