"""Which lines of a note are code, read with the quotes and list items they sit in (`src/services/code_lines.py`)."""
import time

import pytest

from src.services.code_lines import blank_code, code_lines, fenced_lines


def both(text):
    lines = text.split("\n")
    return fenced_lines(lines), code_lines(lines)


@pytest.mark.parametrize("text,expected", [
    ("a\n```\nx\n```\nb", {1, 2, 3}),
    ("- a\n\n    ```md\n    x\n    ```\n\nb", {2, 3, 4}),             # in an indented list item
    ("1. a\n\t```\n\tx\n\t```\n2. b", {1, 2, 3}),
    ("- ```md\n  x\n  ```\n- b", {0, 1, 2}),                           # on the item's own line
    ("> [!note]\n> ```\n> x\n> ```\n> b", {1, 2, 3}),                  # in a callout
    ("- a\n\t> ```\n\t> x\n\t> ```\n\t> b", {1, 2, 3}),                # in a callout in a list item
    ("````\n```\nx\n```\n````\nb", {0, 1, 2, 3, 4}),                   # shorter fences inside a longer one
    ("~~~\n```\n~~~\nb", {0, 1, 2}),
    ("```a``` and text\nb", set()),                                    # an inline span opens nothing
    ("```\r\nx\r\n```\r\nb", {0, 1, 2}),
    ("> ```\n> x\nb", {0, 1}),                                         # a quote's end ends its fence
    ("```\n1. a\n\n    ```bash\n    x\n    ```\n\nb\n```\nc", set(range(9))),  # a list with a fence of its own, as a sample
    ("---\na: |\n  ```\n---\nb", set()),                               # the frontmatter is never code
])
def test_a_fence_is_found_in_its_container(text, expected):
    assert both(text) == (expected, expected)


@pytest.mark.parametrize("text,fenced,code", [
    ("- ```\n  x\n\nb", {0, 1, 2}, {0, 1, 2, 3}),                      # left open in a list item
    ("> - ```\n> > x", {0}, {0, 1}),                                  # and in one inside a quote
    ("a\n\n    x\nb", set(), {2}),                                     # an indented code block
    ("a\n\n    ```\nb\nc", set(), {2, 3, 4}),                          # a fence marker shown as indented code
])
def test_where_a_reading_is_unsure_each_errs_on_its_callers_side(text, fenced, code):
    assert both(text) == (fenced, code)


@pytest.mark.parametrize("text,expected", [
    ("---\ntags:\n  - net\n---\nRun:\n\n    x\n", {6}),                # a YAML list item is no Markdown one
    ("> - a\n\n    x\n", {2}),                                         # the quote's list ends with the quote
    ("***\n    x\n", {1}),
    ("- a\n\n    text\n", set()),                                      # the item's own paragraph
    ("a\n    text\n", set()),                                          # a paragraph goes on
])
def test_indented_code_is_measured_from_the_list_item_holding_it(text, expected):
    assert code_lines(text.split("\n")) == expected


def test_blank_code_keeps_every_column_and_line():
    text = "---\na: 1\n---\nsee ``x ` y`` and `z\nz2` é\n\n    code\n"
    blanked = blank_code(text)
    assert len(blanked) == len(text) and blanked.count("\n") == text.count("\n")
    assert blanked.split() == ["see", "and", "é"]


@pytest.mark.parametrize("text", [
    "- " * 100_000, "> " * 100_000, "- a\n" * 50_000, ("`" * 9 + " x\n") * 30_000,
    " ".join("`" * n for n in range(1, 700)) * 2,
], ids=["nested-items", "nested-quotes", "items", "spans", "lone-runs"])
def test_time_stays_linear(text):
    began = time.monotonic()
    lines = text.split("\n")
    fenced_lines(lines), code_lines(lines), blank_code(text)
    assert time.monotonic() - began < 5
