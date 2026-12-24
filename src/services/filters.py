"""Shared SQL filter helper for NoteMetadata queries.

This is the single supported way to apply `folder`, `tags`, and `frontmatter`
filters to a `select` over `NoteMetadata`. Inlining the equivalents in callers
risks divergence (escape rules, containment semantics).
"""

import re
import unicodedata

from sqlalchemy import Select, String, cast, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased

from src.models.db import NoteMetadata
from src.services import private_folders


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def folder_prefix_clause(folder: str):
    """The `folder` predicate: a prefix match on `notes_metadata.file_path`,
    with the LIKE wildcards (`%`, `_`, `\\`) escaped. Shared by
    `apply_note_filters` and `list_tasks` (#350), so both read a folder the
    same way: `/`, `.` and a leading `/` or `./` all start at the vault's root,
    since the tools show the root as `/` and `list_files` takes `.`."""
    escaped = _escape_like(re.sub(r"^(?:\.?/+)+|^\.$", "", folder))
    return NoteMetadata.file_path.like(f"{escaped}%", escape="\\")


def _owned_by(notes, user_id: int | None):
    return notes.user_id.is_(None) if user_id is None else notes.user_id == user_id


def tag_clause(tag: str, user_id: int | None):
    """Notes carrying `tag` as Obsidian matches it: in any case, and nested tags
    with their parent (`projet` finds `#Projet/maison`). A leading `#`, as
    `get_tags` prints a tag, is dropped.

    The owner's stored tags that match are looked up once, then the notes are
    found by overlap with them, which keeps the GIN index on `tags` in use.
    """
    wanted = func.lower(unicodedata.normalize("NFC", tag.strip().removeprefix("#").rstrip("/")))
    others = aliased(NoteMetadata)
    stored = select(func.unnest(others.tags).label("tag")).where(_owned_by(others, user_id)).subquery()
    spelled = func.lower(stored.c.tag)
    matching = select(stored.c.tag).distinct().where(
        or_(spelled == wanted, func.starts_with(spelled, wanted.op("||")("/")))
    )
    return NoteMetadata.tags.overlap(cast(func.array(matching.scalar_subquery()), ARRAY(String)))


def apply_note_filters(
    stmt: Select,
    *,
    folder: str | None = None,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    user_id: int | None = None,
    private: str | None = None,
) -> Select:
    """Append optional `folder`, `tags`, `frontmatter`, `user_id` predicates
    to a select over NoteMetadata.

    - `folder`: prefix match on `file_path`. LIKE wildcards (`%`, `_`, `\\`) are escaped.
    - `tags`: every one of them (`tag_clause`).
    - `frontmatter`: JSONB containment (`notes_metadata.frontmatter @> :json`). Strict types.
    - `user_id`: **always** scoped, by a total mapping — `None` appends
      `notes_metadata.user_id IS NULL` and an `int` appends
      `notes_metadata.user_id = :uid`. `None` is a scoping value, not the
      absence of one.

    `folder`, `tags` and `frontmatter` are optional: a None or empty argument
    means "no filter" and the predicate is not appended. `user_id` is not one
    of those — see below.
    """
    # The owner predicate is total, and that is the whole of #127's read-path
    # fix. `None` used to append nothing, while every write path maps `None` to
    # `user_id IS NULL`; on a database that holds rows owned by named users —
    # which `MULTI_USER_MODE` being off does not prevent, because the flag can
    # be turned off after users exist — an ownerless credential read *every*
    # tenant's paths, titles, tags, frontmatter and chunk excerpts. The NULL
    # slice is exactly what such a credential owns, so that is what it reads.
    # A single-user deployment is unaffected: every row there is NULL-owned.
    #
    # A consequence the vector paths depend on: there is now no such thing as
    # an unfiltered query through this helper, so a zero-row approximate scan
    # is always ambiguous and always re-runs exact (see `semantic_search`).
    if folder:
        stmt = stmt.where(folder_prefix_clause(folder))
    for tag in tags or ():
        stmt = stmt.where(tag_clause(tag, user_id))
    if frontmatter:
        stmt = stmt.where(NoteMetadata.frontmatter.contains(frontmatter))
    # `private`: "exclude" leaves out notes under a private folder, "only"
    # keeps just those (`src/services/private_folders.py`); None, or no
    # private folders configured, filters nothing.
    if private is not None and private_folders.enabled():
        under_private = private_folders.sql_predicate(NoteMetadata.file_path)
        if private == "exclude":
            stmt = stmt.where(~under_private)
        elif private == "only":
            stmt = stmt.where(under_private)
        else:
            raise ValueError(f"private must be 'exclude' or 'only', not {private!r}")
    return stmt.where(_owned_by(NoteMetadata, user_id))
