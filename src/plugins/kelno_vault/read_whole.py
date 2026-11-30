"""`read_notes` returns this vault's rule notes whole (`Plugin.read_whole`, ledger P465).

claude.ai chats read their start notes in one `read_notes` call, which splits the response cap between
the notes asked for. Common-rules came back cut at 13,477 of its 20,987 characters beside another long
rule note, and the chat never read the rest: it followed two thirds of its rules (ledger F261, C229).
So a rule note (the vault's `_/Rule files.md`, `rule_files`) is served whole, the call's other notes
giving up their share; when the rule notes alone pass the room, the cut one's notice says that the rule
was not read in full, before the core's lines on how to go on.
"""

from src.plugins.kelno_vault import rule_files

#: The line a cut rule note's notice opens with.
CUT_RULE_NOTE = ("This is a rule note (`{rules}` lists it), and it is cut, so you have read only part of the "
                 "rules it holds. Read the rest, from `next_offset` (read_note with that offset, or this note "
                 "alone), before following any of it.")


def read_whole(paths: tuple[str, ...], user_id) -> dict[str, str]:
    """Each of `paths` that is a rule note, with `CUT_RULE_NOTE`; raises when the list of rule files can't be read
    (the core logs it, and the read goes on sharing its room as usual)."""
    definition = rule_files.read(user_id)
    line = CUT_RULE_NOTE.format(rules=rule_files.RULE_FILES_PATH)
    out = {}
    for path in paths:
        note = path if path.casefold().endswith(".md") else f"{path}.md"
        if definition.is_rule_file(note):
            out[path] = line
    return out
