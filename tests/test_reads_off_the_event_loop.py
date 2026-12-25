"""`read_note` and `list_files` do their disk work in a worker thread, so a big
note or a slow disk doesn't stop every other call while they run.

`read_mail` needs no test here: its whole session, the HTML conversion
included, runs in `imap.run`'s thread.
"""

import threading

import pytest

from src.mcp_server import tools


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tools, "_log_usage", noop)
    (tmp_path / "Note.md").write_text("# One\nbody\n", encoding="utf-8")
    return tmp_path


def _threads_of(monkeypatch, *names):
    seen = {}
    for name in names:
        real = getattr(tools, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            seen[_name] = threading.current_thread()
            return _real(*args, **kwargs)

        monkeypatch.setattr(tools, name, spy)
    return seen


async def test_read_note_reads_and_builds_its_answer_in_a_thread(vault, monkeypatch):
    seen = _threads_of(monkeypatch, "read_file", "_note_result")
    result = await tools.read_note_impl("Note.md", section="One")
    assert result.content == "body\n"
    assert set(seen) == {"read_file", "_note_result"}
    assert threading.main_thread() not in seen.values()


async def test_list_files_walks_in_a_thread(vault, monkeypatch):
    seen = _threads_of(monkeypatch, "list_dir")
    assert "`Note.md`" in await tools.list_files_impl(recursive=True)
    assert seen["list_dir"] is not threading.main_thread()
    # A refusal raised in the thread is still the tool's refusal.
    assert "not_found" in await tools.list_files_impl("Nowhere")
