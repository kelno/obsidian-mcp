"""open_area on a folder in a git repo: `repo_guide` names coding-practices, and an AI-managed repo also gets
that guide's "AI-managed repos" section as `ai_managed_repos` (ledger P464).

Offline: the vault is a tmp dir holding a PC snapshot (`_/agent-paths/<machine>.json`) and the guide; the
functions under test read nothing else. That open_area's result carries the two fields is checked with the
database in tests/integration/test_ledger_pg.py.
"""
import json

import pytest

from src.mcp_server import tools
from src.plugins.kelno_vault import agent_paths as ap
from src.plugins.kelno_vault import open_area as oa
from src.services import vault as vault_service

GUIDE = ("---\ndescription: code work\n---\nIntro.\n\n## Commits\n\n- Do not commit.\n\n"
         "## AI-managed repos\n\nServed by open_area.\n\n- Commit without asking.\n\n## After\n\nnot this\n")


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


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    vault_service.clear_user_vault_cache()
    (tmp_path / "_" / "agent-paths").mkdir(parents=True)
    (tmp_path / "_" / "agent" / "guides").mkdir(parents=True)
    (tmp_path / "_" / "agent" / "guides" / "coding-practices.md").write_text(GUIDE, encoding="utf-8")
    yield tmp_path
    vault_service.clear_user_vault_cache()


def write_snapshot(vault, **kw):
    data = snapshot(folders=FOLDERS, files=FILES) | kw
    (vault / "_" / "agent-paths" / f"{data['machine']}.json").write_text(json.dumps(data), encoding="utf-8")


def test_an_ai_managed_repo_gets_the_guide_and_its_section(vault):
    write_snapshot(vault)
    notes = []
    guide, section = oa._open_area_repo("D:\\work\\managed", None, notes)
    assert "D:\\work\\managed is in the git repo D:/work/managed (as PC saw it)" in guide
    assert "read the vault's note _/agent/guides/coding-practices.md" in guide
    assert "D:/work/managed/docs/rules.md" in guide and "in ai_managed_repos" in guide
    assert "commit or push only when the user asks" in guide
    assert section == "Served by open_area.\n\n- Commit without asking.\n"     # read now, frontmatter left out
    assert notes == []


def test_a_plain_repo_gets_the_guide_only_and_a_folder_in_no_repo_nothing(vault):
    write_snapshot(vault)
    notes = []
    guide, section = oa._open_area_repo("D:\\work\\plain", None, notes)
    assert "coding-practices.md" in guide and "AI-managed" not in guide and section is None
    assert oa._open_area_repo("D:\\work\\notes", None, notes) == (None, None)
    assert notes == []


def test_when_no_snapshot_can_tell_a_note_says_what_to_check(vault):
    notes = []
    assert oa._open_area_repo("D:\\work\\managed", None, notes) == (None, None)
    assert "no PC has written a snapshot" in notes[0] and "read _/agent/guides/coding-practices.md" in notes[0]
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
    assert oa._open_area_repo("D:\\work\\managed", None, []) == (None, None)   # LAPTOP's is newer
    guide, _ = oa._open_area_repo("D:\\work\\plain", None, [])                  # only PC holds it
    assert "as PC saw it" in guide
    (vault / "_" / "agent-paths" / "BROKEN.json").write_text("{", encoding="utf-8")
    notes = []
    oa._open_area_repo("D:\\work\\plain", None, notes)
    assert any("BROKEN.json could not be read" in n for n in notes)


def test_a_missing_or_long_section_is_said(vault, monkeypatch):
    write_snapshot(vault)
    path = vault / "_" / "agent" / "guides" / "coding-practices.md"
    path.write_text("## Commits\n\n- x\n", encoding="utf-8")
    notes = []
    guide, section = oa._open_area_repo("D:\\work\\managed", None, notes)
    assert section is None and "in ai_managed_repos" not in guide and "AI-managed repos\" section says" in guide
    assert "no \"## AI-managed repos\" section" in notes[0] and "Outside dependencies" in notes[0]
    path.write_text(GUIDE, encoding="utf-8")
    monkeypatch.setattr(oa, "OPEN_AREA_AI_MANAGED_MAX_CHARS", 5)
    notes = []
    assert oa._open_area_repo("D:\\work\\managed", None, notes)[1] == "Serve"
    assert "cut at 5 of" in notes[0] and 'section="AI-managed repos") has the rest' in notes[0]
