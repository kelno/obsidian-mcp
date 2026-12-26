"""`READ_ONLY_PATHS`: the paths no tool may write (fork, D-130).

The point of the setting is that every way in is closed, so the table below
holds every write tool, and a new one fails the first test until it is added.
"""

import ast
import base64
import json
import logging
from pathlib import Path

import pytest

from src import main
from src.config import Settings, settings
from src.mcp_server import tools
from src.mcp_server.auth import current_permission
from src.mcp_server.tool_permissions import WRITE_REQUIRED_TOOLS
from src.services import read_only_paths, vault_fs
from src.services import vault as vault_service

ROOT = Path(__file__).resolve().parent.parent

#: Write tools that change the ledger, never a file of the vault.
LEDGER_TOOLS = {"ledger_add", "ledger_update", "ledger_digest_edit", "ledger_topic_edit"}

LINE = "- [ ] #task Water the plants 🆔 abc123"
BODY = f"# Heading\n\n{LINE}\n"
CONTENT = base64.b64encode(b"print('hello')").decode()


@pytest.fixture
def protected(monkeypatch):
    monkeypatch.setattr(settings, "read_only_paths", ["_/hooks", "_/templates", "Solo.md", "!_/hooks/Hooks.md"])


# ── the definition ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("path, entry", [
    ("_/hooks/run.py", "_/hooks"),
    ("_/hooks/deep/er/run.py", "_/hooks"),
    ("_/hooks", "_/hooks"),                       # the folder itself, for delete_folder
    ("_/Hooks/RUN.py", "_/hooks"),                # any case: a synced device may not tell them apart
    ("_/./hooks//run.py", "_/hooks"),
    ("_/templates/daily.md", "_/templates"),
    ("Solo.md", "Solo.md"),
    ("_/hooks/Hooks.md", None),                   # the exempted file
    ("_/hooks/hooks.md", "_/hooks"),              # an exemption matches exactly
    ("_/hooks/Hooks.md/run.py", "_/hooks"),       # and covers one file, never a folder of that name
    ("_/hooks-old/run.py", None),
    ("hooks/run.py", None),
    ("_/other.md", None),
])
def test_what_an_entry_covers(protected, path, entry):
    assert read_only_paths.protecting_entry(path) == entry


def test_accents_match_whatever_their_form(monkeypatch):
    monkeypatch.setattr(settings, "read_only_paths", ["Modèles"])
    assert read_only_paths.protecting_entry("Modèles/a.md") == "Modèles"


def test_nothing_is_read_only_without_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "read_only_paths", [])
    assert read_only_paths.protecting_entry("_/hooks/run.py") is None


# ── the setting ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value, parsed", [
    ('["_/hooks/", "!_/hooks/Hooks.md"]', ["_/hooks", "!_/hooks/Hooks.md"]),
    ("_/hooks, _/templates", ["_/hooks", "_/templates"]),
    ("", []),
])
def test_the_setting_is_a_list_of_paths(value, parsed):
    assert Settings(read_only_paths=value).read_only_paths == parsed


@pytest.mark.parametrize("value", [
    ["/_/hooks"], ["_/hooks/*"], ["_/../hooks"], ["./hooks"], ["_\\hooks"], ["/"], ["!"], [""],
    ["!_/hooks/Hooks.md"], ["_/hooks", "!_/templates/a.md"],
    '"_/hooks"', "'_/hooks'", "_/hooks;_/templates", "_/hooks # the scripts", '{"a": "_/hooks"}', [None],
])
def test_an_entry_that_would_protect_nothing_stops_the_server(value):
    with pytest.raises(ValueError, match="READ_ONLY_PATHS"):
        Settings(read_only_paths=value)


def test_startup_says_what_is_protected_and_warns_of_what_is_not(protected, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_mode", False)
    (tmp_path / "_/hooks").mkdir(parents=True)
    (tmp_path / "real.md").touch()
    (tmp_path / "Solo.md").symlink_to(tmp_path / "real.md")
    log = logging.getLogger("src.main")
    log.addHandler(caplog.handler)
    monkeypatch.setattr(log, "propagate", False)
    try:
        main._log_read_only_paths()
    finally:
        log.removeHandler(caplog.handler)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "READ_ONLY_PATHS: _/templates isn't in the vault",
        "READ_ONLY_PATHS: Solo.md goes through a link, so list the real path instead",
        "READ_ONLY_PATHS: !_/hooks/Hooks.md isn't in the vault",
    ]


# ── every write tool ─────────────────────────────────────────────────────────


@pytest.fixture
def vault(monkeypatch, tmp_path, protected):
    for name, value in (("vault_path", str(tmp_path)), ("multi_user_mode", False),
                        ("write_precondition_required", False), ("base_url", "https://vault.example.com"),
                        ("mcp_hostname", "vault.example.com"), ("_public_origin_explicit", True)):
        monkeypatch.setattr(settings, name, value)
    vault_service.clear_user_vault_cache()
    vault_fs.reset_filesystem_probe_cache()

    async def noop(*_args, **_kwargs):
        return None

    async def defaults(_uid):
        from src.services import task_settings
        return task_settings.defaults()

    async def holder(_uid, _task_id, *_args):
        return ["_/hooks/note.md"]

    async def no_areas(_uid):
        return tools._tq.AreaIndex.from_rows([])

    monkeypatch.setattr(tools, "_log_usage", noop)
    monkeypatch.setattr(tools, "_area_index", no_areas)
    monkeypatch.setattr(tools, "_effective_task_settings", defaults)
    monkeypatch.setattr(tools, "_task_paths_with_id", holder)
    (tmp_path / "_/hooks/empty").mkdir(parents=True)
    for rel, body in (("_/hooks/note.md", BODY), ("_/hooks/run.py", "original"), ("_/hooks/Hooks.md", BODY),
                      ("free.md", "# Heading\n"), ("free.py", "free")):
        (tmp_path / rel).write_text(body, encoding="utf-8")
    token = current_permission.set("readwrite")
    yield tmp_path
    current_permission.reset(token)
    vault_fs.reset_filesystem_probe_cache()


NOTE, SCRIPT = "_/hooks/note.md", "_/hooks/run.py"
BY_LINE = {"path": NOTE, "line": 3, "expected_line": LINE,
           "expected_hash": vault_service.content_hash_for_bytes(BODY.encode())}

ATTEMPTS = {
    "create_note": [lambda: tools.create_note_impl("_/hooks/new.md", "x")],
    "edit_note": [
        lambda: tools.edit_note_impl(NOTE, "x"),
        lambda: tools.edit_note_impl(NOTE, "x", append=True),
        lambda: tools.edit_note_impl(NOTE, "x", dry_run=True),
    ],
    "move_note": [
        lambda: tools.move_note_impl(NOTE, "out.md"),
        lambda: tools.move_note_impl("free.md", "_/hooks/in.md"),
        lambda: tools.move_note_impl("free.md", "_/hooks/in.md", rewrite_links=True),
    ],
    "delete_note": [lambda: tools.delete_note_impl(NOTE), lambda: tools.delete_note_impl(NOTE, permanent=True)],
    "set_frontmatter": [lambda: tools.set_frontmatter_impl(NOTE, updates={"a": "b"})],
    "write_file": [
        lambda: tools.write_file_impl(SCRIPT, CONTENT, overwrite=True),
        lambda: tools.write_file_impl("_/hooks/json.py", CONTENT),
        lambda: tools.write_file_impl("_/HOOKS/run.py", CONTENT),
    ],
    "delete_file": [
        lambda: tools.delete_file_impl(SCRIPT),
        lambda: tools.delete_file_impl(SCRIPT, permanent=True),
        lambda: tools.delete_file_impl(
            SCRIPT, expected_hash=vault_service.content_hash_for_bytes(b"original")),
    ],
    "import_from_url": [
        lambda: tools.import_from_url_impl("https://example.com/run.py", SCRIPT, overwrite=True)],
    "request_upload": [lambda: tools.request_upload_impl(SCRIPT, overwrite=True)],
    "move_file": [
        lambda: tools.move_file_impl(SCRIPT, "out.py"),
        lambda: tools.move_file_impl("free.py", "_/hooks/in.py"),
    ],
    "delete_folder": [lambda: tools.delete_folder_impl("_/hooks/empty")],
    "complete_task": [lambda: tools.complete_task_impl(NOTE, "0123456789ab")],
    "update_task": [lambda: tools.update_task_impl(NOTE, "0123456789ab", due="today")],
    "add_task": [lambda: tools.add_task_impl(NOTE, "x")],
    "upstream_move_task": [
        lambda: tools.move_task_impl(NOTE, "0123456789ab", "free.md"),
        lambda: tools.move_task_impl("free.md", "0123456789ab", NOTE),
    ],
    "create_task": [lambda: tools.create_task_impl("x", path=NOTE)],
    "edit_task": [
        lambda: tools.edit_task_impl(**BY_LINE, priority="high"),
        lambda: tools.edit_task_impl(id="abc123", priority="high"),
    ],
    "set_task_status": [
        lambda: tools.set_task_status_impl(**BY_LINE, status="done"),
        lambda: tools.set_task_status_impl(id="abc123", status="done"),
    ],
    "move_task": [
        lambda: tools.fork_move_task_impl("abc123", "free.md"),
        lambda: tools.fork_move_task_impl("abc123", NOTE),
    ],
}


def _snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def _said(result) -> str:
    return result if isinstance(result, str) else json.dumps(result.model_dump(mode="json"), ensure_ascii=False)


def test_every_write_tool_is_tried():
    assert set(ATTEMPTS) == WRITE_REQUIRED_TOOLS - LEDGER_TOOLS


@pytest.mark.parametrize("tool, n", [(tool, n) for tool, calls in ATTEMPTS.items() for n in range(len(calls))])
async def test_every_write_tool_is_refused_and_says_why(vault, tool, n):
    before = _snapshot(vault)
    said = _said(await ATTEMPTS[tool][n]())
    assert "read-only through this server" in said and "tell the user" in said, said
    assert "read_only_path" in said and "validation_failed" not in said, said
    assert _snapshot(vault) == before


async def test_a_folder_linked_into_a_protected_one_is_no_way_in(vault):
    (vault / "alias").symlink_to(vault / "_/hooks")
    said = await tools.write_file_impl("alias/run.py", CONTENT, overwrite=True)
    assert "read-only through this server" in said, said
    await tools.delete_file_impl("alias/run.py", permanent=True)
    assert (vault / SCRIPT).read_text() == "original"


async def test_a_protected_name_that_is_a_link_is_refused_too(vault):
    (vault / "elsewhere").mkdir()
    (vault / "_/templates").symlink_to(vault / "elsewhere")
    said = await tools.create_note_impl("_/templates/new.md", "x")
    assert "read-only through this server" in said, said
    assert list((vault / "elsewhere").iterdir()) == []


async def test_reading_and_the_exempted_note_still_work(vault):
    assert (await tools.read_note_impl(NOTE)).error is None
    said = await tools.edit_note_impl("_/hooks/Hooks.md", "More.", append=True)
    assert "Updated note" in said, said
    assert (vault / "_/hooks/Hooks.md").read_text(encoding="utf-8").rstrip().endswith("More.")


def test_a_link_taken_over_in_a_read_only_note_goes_to_the_user(protected):
    said = tools._links_taken_note("New.md", [("_/hooks/note.md", "Old/New.md"), ("free.md", "Old/New.md")])
    assert said.endswith(". _/hooks/note.md: read-only through this server, so tell the user about those links instead")


#: The functions outside `vault.py` and `vault_fs.py` that change the vault through `vault_fs` itself,
#: past `open_mutable`. One added here must refuse a read-only path first.
WALK_THE_PATH_THEMSELVES = {
    ("src/mcp_server/tools.py", "delete_file_impl"),       # _writable_vault_context
    ("src/services/transfer.py", "_publish_into_current_parent"),  # behind _mint_preflight, and _write_path_ok at the upload
    ("src/services/transfer.py", "_stream_locked"),
}
MUTATORS = {"publish", "remove", "remove_at", "soft_delete", "soft_delete_at", "rename_noreplace"}


def test_no_other_code_writes_past_the_gate():
    """Plugins, routes and background jobs too, which the table of tools above doesn't hold."""
    found = set()
    for path in (ROOT / "src").rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel in ("src/services/vault.py", "src/services/vault_fs.py"):
            continue
        for top in ast.parse(path.read_text(encoding="utf-8")).body:
            for call in (n for n in ast.walk(top) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                on_vault_fs = getattr(call.func.value, "id", None) == "vault_fs"
                creates = call.func.attr in ("open_parent", "open_dir_beneath") and any(
                    k.arg == "create" and getattr(k.value, "value", True) for k in call.keywords)
                if on_vault_fs and (call.func.attr in MUTATORS or creates):
                    found.add((rel, getattr(top, "name", "module")))
    assert found == WALK_THE_PATH_THEMSELVES
