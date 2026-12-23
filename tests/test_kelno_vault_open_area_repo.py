"""open_area on a folder in a git repo: `repo_guide` carries coding-practices whole, an AI-managed repo also
gets the guide ai-managed-repos whole as `ai_managed_repos` (ledger P464, P471), and every repo gets the section
"Decision markers" of Vault conventions as `decision_markers` (ledger F444).

Offline: the vault is a tmp dir holding a PC snapshot (`_/agent-paths/<machine>.json`), the two guides and Vault
conventions; the functions under test read nothing else. That open_area's result carries the fields is checked
with the database in tests/integration/test_ledger_pg.py.
"""
import json

import pytest

from src.mcp_server import tools
from src.plugins.kelno_vault import agent_paths as ap
from src.plugins.kelno_vault import open_area as oa
from src.services import vault as vault_service

CODING = "---\ndescription: code work\n---\nCode rules.\n\n## Commits\n\n- Do not commit.\n"
MANAGED = "---\ndescription: AI-managed\n---\nOn top of coding-practices.\n\n- Commit without asking.\n"
MARKERS = "### Decision markers\n\n- A line ends with (owner) or (AI suggestion).\n"
CONVENTIONS = ("---\ndescription: conventions\n---\n## Conventions\n\n### Dates\n\n- ISO.\n\n" + MARKERS
               + "\n### AI edits\n\n- Stamped.\n\n## Changes\n\n- Logged.\n")
NONE = oa.RepoTexts()


def entry(folder, repo, *loads):
    """A snapshot folder entry: the user's CLAUDE.md, then `loads`; `repo` as the hook writes it (absent: ...)."""
    out = {"loads": [{"id": "file:C:/Users/me/.claude/CLAUDE.md", "arrives": "loaded at the start by Claude Code "
                                                                            "(user CLAUDE.md)", "exists": True}]
           + [{"id": f"file:{p}", "arrives": f"loaded at the start by Claude Code ({folder})", "exists": True}
              for p in loads],
           "session_start": []}
    if repo is not ...:
        out["repo"] = repo
    return out


def snapshot(machine="PC", made="2026-11-29T10:00:00+01:00", folders=None, files=None):
    return {"format": 2, "machine": machine, "made": made, "vault": "D:/vault", "home": "C:/Users/me",
            "folders": folders or {}, "hooks": [],
            "files": {pid: {"path": pid[5:], "text": text, "hash": "x"} for pid, text in (files or {}).items()}}


FOLDERS = {
    "D:/work/managed": entry("D:/work/managed", {"root": "D:/work/managed", "agents_md": []},
                             "D:/work/managed/CLAUDE.md", "D:/work/managed/docs/rules.md"),
    "D:/work/plain": entry("D:/work/plain", {"root": "D:/work/plain", "agents_md": ["file:D:/work/plain/AGENTS.md"]},
                           "D:/work/plain/CLAUDE.md", "D:/elsewhere/shared.md"),
    "D:/work/agents": entry("D:/work/agents", {"root": "D:/work/agents",
                                               "agents_md": ["file:D:/work/agents/AGENTS.md"]}),
    "D:/work/notes": entry("D:/work/notes", None),
    "D:/work/old": entry("D:/work/old", ...),
}
FILES = {
    "file:C:/Users/me/.claude/CLAUDE.md": "This repository is AI-managed.\n",   # the user's own: never counts
    "file:D:/work/managed/CLAUDE.md": "# Managed\n\n@docs/rules.md\n",
    "file:D:/work/managed/docs/rules.md": "Rules.\n\nThis repository is AI-managed. Not anyone else's agents.\n",
    "file:D:/work/plain/CLAUDE.md": "# Plain\n",
    "file:D:/work/plain/AGENTS.md": "Agents: be careful.\n",
    "file:D:/elsewhere/shared.md": "This repository is AI-managed.\n",   # imported from outside the repo
    "file:D:/work/agents/AGENTS.md": "This repository is AI-managed.\n",
}


def test_a_snapshot_tells_a_repo_its_root_and_whether_it_is_ai_managed():
    snap = ap.Snapshot.parse(json.dumps(snapshot(folders=FOLDERS, files=FILES)))
    managed = snap.repo("D:\\work\\managed\\.claude\\worktrees\\x")      # a folder below one the snapshot holds
    assert managed == ap.Repo("D:/work/managed", "D:/work/managed", "D:/work/managed/docs/rules.md")
    plain = snap.repo("d:/WORK/plain")
    assert plain.root == "D:/work/plain" and plain.ai_managed_in is None   # the line outside the repo doesn't count
    assert snap.repo("D:/work/agents").ai_managed_in == "D:/work/agents/AGENTS.md"   # AGENTS.md counts
    assert snap.repo("D:/work/notes") is None                              # in no git repo
    with pytest.raises(ap.RepoUnknown, match="predates"):
        snap.repo("D:/work/old")
    with pytest.raises(ap.RepoUnknown, match="holds neither"):
        snap.repo("E:/games")
    # A folder above it in no repo says nothing about it: a repo made under the home folder isn't "in no repo".
    with pytest.raises(ap.RepoUnknown, match="holds only D:/work/notes above it, which is in no git repo"):
        snap.repo("D:/work/notes/new-repo")


def test_a_clone_nested_in_a_repo_gets_its_own_answer(vault):
    """F556: the PC snapshot holds each repo nested in a held repo (a clone, a worktree), so a folder in it is in
    that repo, AI-managed or not, never in the outer one."""
    nested = {"D:/work/plain/tests": entry("D:/work/plain/tests", {"root": "D:/work/plain/tests", "agents_md": []},
                                           "D:/work/plain/CLAUDE.md", "D:/work/plain/tests/CLAUDE.md")}
    files = {"file:D:/work/plain/tests/CLAUDE.md": "This repository is AI-managed.\n"}
    snap = ap.Snapshot.parse(json.dumps(snapshot(folders=FOLDERS | nested, files=FILES | files)))
    assert snap.repo("D:/work/plain/tests/unit") == ap.Repo("D:/work/plain/tests", "D:/work/plain/tests",
                                                            "D:/work/plain/tests/CLAUDE.md")
    assert snap.repo("D:/work/plain/src").ai_managed_in is None        # the outer repo's own folders stay its own
    write_snapshot(vault, folders=FOLDERS | nested, files=snapshot(files=FILES | files)["files"])
    texts = oa._open_area_repo("D:\\work\\plain\\tests", None, [])
    assert "is in the git repo D:/work/plain/tests" in texts.repo_guide
    assert texts.ai_managed_repos and texts.decision_markers



@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    vault_service.clear_user_vault_cache()
    (tmp_path / "_" / "agent-paths").mkdir(parents=True)
    guides = tmp_path / "_" / "agent" / "guides"
    guides.mkdir(parents=True)
    (guides / "coding-practices.md").write_text(CODING, encoding="utf-8")
    (guides / "ai-managed-repos.md").write_text(MANAGED, encoding="utf-8")
    (tmp_path / "_" / "agent" / "Vault conventions.md").write_text(CONVENTIONS, encoding="utf-8")
    yield tmp_path
    vault_service.clear_user_vault_cache()


def write_snapshot(vault, **kw):
    data = snapshot(folders=FOLDERS, files=FILES) | kw
    (vault / "_" / "agent-paths" / f"{data['machine']}.json").write_text(json.dumps(data), encoding="utf-8")


def test_an_ai_managed_repo_gets_both_guides_whole(vault):
    write_snapshot(vault)
    notes = []
    coding, managed, markers = oa._open_area_repo("D:\\work\\managed", None, notes)
    lead, body = coding.split("\n\n", 1)
    assert "D:\\work\\managed is in the git repo D:/work/managed (as PC saw it)" in lead
    assert "_/agent/guides/coding-practices.md, read now" in lead
    assert body == "Code rules.\n\n## Commits\n\n- Do not commit.\n"            # whole, frontmatter left out
    lead, body = managed.split("\n\n", 1)
    assert "D:/work/managed/docs/rules.md" in lead and "commit or push only when the user asks" in lead
    assert body == "On top of coding-practices.\n\n- Commit without asking.\n"
    lead, body = markers.split("\n\n", 1)
    assert 'section "Decision markers" of the vault\'s _/agent/Vault conventions.md, read now' in lead
    assert "the line of ai-managed-repos on decision records" in lead                    # P656: what asks for them
    assert body == MARKERS                                       # the section alone, its heading included
    assert notes == []
    # Read at each call.
    (vault / "_" / "agent" / "guides" / "ai-managed-repos.md").write_text("Edited.\n", encoding="utf-8")
    assert oa._open_area_repo("D:\\work\\managed", None, [])[1].endswith("\n\nEdited.\n")


def test_a_plain_repo_gets_coding_practices_only_and_a_folder_in_no_repo_nothing(vault):
    write_snapshot(vault)
    notes = []
    coding, managed, markers = oa._open_area_repo("D:\\work\\plain", None, notes)
    # P656: no decision markers either, since only ai-managed-repos asks for decision records.
    assert coding.endswith("- Do not commit.\n") and managed is None and markers is None
    assert oa._open_area_repo("D:\\work\\notes", None, notes) == NONE
    assert notes == []


def test_when_no_snapshot_can_tell_a_note_says_what_to_check(vault):
    notes = []
    assert oa._open_area_repo("D:\\work\\managed", None, notes) == NONE
    assert "no PC has written a snapshot" in notes[0] and "read _/agent/guides/coding-practices.md" in notes[0]
    assert ('AI-managed.", _/agent/guides/ai-managed-repos.md and the section "Decision markers" of '
            '_/agent/Vault conventions.md too' in notes[0])
    write_snapshot(vault)
    notes = []
    oa._open_area_repo("D:\\work\\old", None, notes)
    assert "predates the record of git repos" in notes[0]
    notes = []
    oa._open_area_repo("E:\\games", None, notes)
    assert "no PC snapshot holds it" in notes[0]


def test_the_newest_snapshot_holding_the_folder_answers(vault):
    write_snapshot(vault)
    write_snapshot(vault, machine="LAPTOP", made="2026-11-30T10:00:00+01:00",
                   folders={"D:/work/managed": entry("D:/work/managed", None)})
    assert oa._open_area_repo("D:\\work\\managed", None, []) == NONE   # LAPTOP's is newer
    coding = oa._open_area_repo("D:\\work\\plain", None, []).repo_guide                 # only PC holds it
    assert "as PC saw it" in coding
    # A newer snapshot holding only a folder above it gives way to one holding the folder itself (a second PC).
    write_snapshot(vault, machine="LAPTOP", made="2026-11-30T10:00:00+01:00",
                   folders={"D:/work": entry("D:/work", None), "D:/work/managed": entry("D:/work/managed", None)})
    coding = oa._open_area_repo("D:\\work\\plain", None, []).repo_guide
    assert "as PC saw it" in coding
    # When only folders above it are held, by no repo, nothing can tell: a note, never a silent "no repo".
    notes = []
    assert oa._open_area_repo("D:\\work\\new-repo", None, notes) == NONE
    assert "Whether D:\\work\\new-repo is in a git repo is unknown" in notes[0] and "holds only D:/work" in notes[0]
    (vault / "_" / "agent-paths" / "BROKEN.json").write_text("{", encoding="utf-8")
    notes = []
    oa._open_area_repo("D:\\work\\plain", None, notes)
    assert any("BROKEN.json could not be read" in n for n in notes)


def test_a_missing_empty_or_long_guide_is_said(vault, monkeypatch):
    write_snapshot(vault)
    managed = vault / "_" / "agent" / "guides" / "ai-managed-repos.md"
    managed.unlink()
    notes = []
    coding, missing, _markers = oa._open_area_repo("D:\\work\\managed", None, notes)
    assert coding and missing is None
    assert "ai-managed-repos.md was not found" in notes[0] and "Outside dependencies" in notes[0]
    managed.write_text("---\ndescription: x\n---\n\n", encoding="utf-8")
    notes = []
    assert oa._open_area_repo("D:\\work\\managed", None, notes)[1] is None and "is empty" in notes[0]
    managed.write_text(MANAGED, encoding="utf-8")
    monkeypatch.setattr(oa, "OPEN_AREA_GUIDE_MAX_CHARS", 5)
    notes = []
    coding, managed_text, _markers = oa._open_area_repo("D:\\work\\managed", None, notes)
    assert coding.endswith("\n\nCode ") and managed_text.endswith("\n\nOn to")
    assert any("coding-practices.md is cut at 5 of" in n and 'read_note("_/agent/guides/coding-practices.md")' in n
               for n in notes)


def test_the_decision_markers_are_read_at_each_call_and_a_missing_section_is_said(vault):
    write_snapshot(vault)
    conventions = vault / "_" / "agent" / "Vault conventions.md"
    conventions.write_text(CONVENTIONS.replace("(owner)", "(owner approved)"), encoding="utf-8")
    served = oa._open_area_repo("D:\\work\\managed", None, []).decision_markers
    assert served.endswith("(owner approved) or (AI suggestion).\n")
    conventions.write_text(CONVENTIONS.replace("### Decision markers", "### Markers"), encoding="utf-8")
    notes = []
    texts = oa._open_area_repo("D:\\work\\managed", None, notes)
    assert texts.repo_guide and texts.ai_managed_repos and texts.decision_markers is None
    assert ('The section "Decision markers" of _/agent/Vault conventions.md was not found' in notes[0]
            and 'read_note("_/agent/Vault conventions.md", section="Decision markers")' in notes[0]
            and "Outside dependencies" in notes[0])
    conventions.unlink()
    notes = []
    assert oa._open_area_repo("D:\\work\\managed", None, notes).decision_markers is None
    assert "Decision markers" in notes[0] and "was not found" in notes[0]
