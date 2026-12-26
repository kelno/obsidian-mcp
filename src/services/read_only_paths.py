"""Paths of the vault this server reads but never writes (`READ_ONLY_PATHS`).

Some of a vault's files run as programs, such as scripts another program
starts or a plugin's templates, so whoever can write them can run code where
the vault is synced. An agent working from text it read somewhere is one of
those writers. This is the one definition of what no tool may write.

An entry is a vault-relative path, a folder (everything under it, itself
included) or a file. An entry starting with `!` exempts exactly one file under
a listed folder. A listed path matches whatever its case, since a synced
device may not tell `Scripts` from `scripts`; an exemption must match exactly.

Two gates ask it, and every tool that writes passes one of them:
`vault.open_mutable`, and for the tools that walk the path themselves,
`tools._writable_vault_context`. The upload routes ask again at the upload.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path, PurePosixPath

from src.config import settings


class ReadOnlyPath(ValueError):
    """A write to a path `READ_ONLY_PATHS` covers. A `ValueError`, like the
    path guard's other refusals, so every tool answers it as one."""


def _parts(path: str) -> list[str]:
    return [p for p in PurePosixPath(unicodedata.normalize("NFC", path)).parts if p != "."]


def _folded(path: str) -> list[str]:
    return [unicodedata.normalize("NFC", p.casefold()) for p in _parts(path)]


def protecting_entry(rel: str) -> str | None:
    """The `READ_ONLY_PATHS` entry that forbids writing `rel`, or None."""
    entries = settings.read_only_paths
    if not entries:
        return None
    parts = _folded(rel)
    covering = next(
        (e for e in entries if not e.startswith("!") and parts[: len(wanted := _folded(e))] == wanted), None
    )
    if covering is None or any(e.startswith("!") and _parts(e[1:]) == _parts(rel) for e in entries):
        return None
    return covering


def unprotected(root: Path) -> list[str]:
    """What the setting names in this vault without protecting it, one phrase
    each: a path that isn't there (misspelt, or renamed since), and one that
    goes through a link, whose files stay writable under their real path."""
    root = root.resolve()
    gaps = []
    for entry in settings.read_only_paths:
        path = root / entry.removeprefix("!")
        if not path.exists():
            gaps.append(f"{entry} isn't in the vault")
        elif path.resolve() != path and not entry.startswith("!"):
            gaps.append(f"{entry} goes through a link, so list the real path instead")
    return gaps


def require_writable(rel: str) -> None:
    """Raise `ReadOnlyPath` when no tool may write `rel`."""
    entry = protecting_entry(rel)
    if entry is not None:
        raise ReadOnlyPath(
            f"{rel} is read-only through this server, whose READ_ONLY_PATHS setting protects {entry}. "
            "Nothing was written. Only someone with direct access to the vault's files, such as the user or "
            "an agent on a computer that holds them, can change it, so tell the user what you wanted to change."
        )
