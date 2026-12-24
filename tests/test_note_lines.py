"""Where a note's frontmatter ends, as every rewrite of "the lines a write changes" reads it."""
import pytest

from src.services.note_lines import frontmatter_lines
from src.services.vault import parse_frontmatter_diagnose


@pytest.mark.parametrize("closer", ["---", "--- ", "---\t"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_frontmatter_ends_where_the_parser_ends_it(closer, eol):
    text = eol.join(["---", 'description: "Set <name>"', closer, "Body", ""])
    assert parse_frontmatter_diagnose(text)[2].valid
    assert frontmatter_lines(text.split("\n")) == 3


@pytest.mark.parametrize("text", ["--- \na: 1\n---\nBody", "---\na: 1\nBody", "Body\n---\n"])
def test_no_block_where_the_parser_sees_none(text):
    assert not parse_frontmatter_diagnose(text)[2].valid
    assert frontmatter_lines(text.split("\n")) == 0
