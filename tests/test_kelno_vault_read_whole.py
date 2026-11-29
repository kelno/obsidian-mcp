"""kelno_vault's `read_whole`: the rule notes `_/Rule files.md` lists come whole in `read_notes` (ledger P465).

Offline: a tmp vault with the list of rule files; `read_notes` runs with the plugin loaded.
"""
import pytest

from src import plugins
from src.mcp_server import tools
from src.plugins import kelno_vault
from src.plugins.kelno_vault import read_whole as rw
from src.services import vault as vault_service


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(tools.settings, "multi_user_mode", False)
    vault_service.clear_user_vault_cache()

    async def no_log(*a, **k):
        return None

    monkeypatch.setattr(tools, "_log_usage", no_log)
    (tmp_path / "_" / "agent").mkdir(parents=True)
    (tmp_path / "_" / "Rule files.md").write_text(
        "Rules.\n\n```rule-files\n_/agent/*\nCLAUDE.md\n## For agents\n```\n", encoding="utf-8")
    yield tmp_path
    vault_service.clear_user_vault_cache()


def test_rule_notes_are_marked_and_others_not(vault):
    marked = rw.read_whole(("_/agent/Common-rules.md", "_/agent/Areas", "Notes/x.md", "claude.md"), None)
    assert set(marked) == {"_/agent/Common-rules.md", "_/agent/Areas", "claude.md"}
    assert "_/Rule files.md" in marked["claude.md"] and "read only part of the rules" in marked["claude.md"]


def test_without_the_list_it_raises_so_the_core_logs_it(vault):
    (vault / "_" / "Rule files.md").unlink()
    with pytest.raises(FileNotFoundError):
        rw.read_whole(("_/agent/Common-rules.md",), None)


@pytest.mark.asyncio
async def test_common_rules_read_beside_a_long_note_comes_whole(vault, monkeypatch):
    """F261's case: Common-rules (21k) read with two other long notes was cut to about 13k."""
    monkeypatch.setattr(plugins, "active", lambda: (kelno_vault.plugin,))
    monkeypatch.setattr(tools.settings, "max_read_response_chars", 40_000)
    (vault / "_" / "agent" / "Common-rules.md").write_text("c" * 20_987, encoding="utf-8")
    (vault / "Notes").mkdir()
    (vault / "Notes" / "Long.md").write_text("n" * 30_000, encoding="utf-8")
    (vault / "Notes" / "Other.md").write_text("o" * 30_000, encoding="utf-8")
    rules, long_, other = (await tools.read_notes_impl(
        ["_/agent/Common-rules.md", "Notes/Long.md", "Notes/Other.md"])).notes
    assert rules.truncated is False and len(rules.content) == 20_987
    assert long_.truncated and other.truncated and len(long_.content) + len(other.content) <= 40_000 - 20_987
