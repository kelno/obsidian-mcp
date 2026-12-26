import asyncio
import base64
import binascii
import bisect
import copy
import dataclasses
import enum
import errno
import hashlib
import inspect
import json
import logging
import math
import mimetypes
import os
import posixpath
import random
import re
import stat
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from urllib.parse import quote, unquote, urlsplit

import pydantic_core
import yaml
from mcp.server.fastmcp import Image
from pydantic import BaseModel
from sqlalchemy import text

from src.auth.session import (
    ACTOR_LABEL_MAX as _ACTOR_LABEL_MAX,
    ACTOR_REF_MAX as _ACTOR_REF_MAX,
    actor_columns,
    current_principal,
    current_user_id,
)
from src.config import (
    FETCH_PAGE_DEFAULT_CHARS,
    MAX_CHUNKS_PER_NOTE,
    MAX_IMPORT_URL_CHARS,
    MAX_LINKS_PER_NOTE,
    MAX_MOVE_REWRITE_BYTES,
    MAX_NOTE_BYTES,
    MAX_SEARCH_QUERY_CHARS,
    TASK_SIMILAR_SCAN_MAX,
    TASK_TEXT_MAX_CHARS,
    max_move_rewrite_sources,
    settings,
)
from src.database import async_session
from src.mcp_server.auth import (
    current_api_key_id,
    current_daily_request_limit,
    current_oauth_token_id,
    current_permission,
    current_transport_queue_ms,
)
from src.mcp_server.fetch_result import UNTRUSTED_NOTICE, FetchPageResult
from src.mcp_server import task_render, tool_permissions
from src.mcp_server.read_result import (
    READ_NOTES_MAX_PATHS,
    ReadNoteResult,
    ReadNotesResult,
    apply_metadata_budget,
    build_outline,
    frontmatter_view,
    screen_unrenderable,
)
from src.models.db import UsageLog
from src.services import concurrency, rate_limits, refusals, security_events, timing
from src.services.tool_outcomes import BodyOutcome, body_refusal as _body_refusal
from src.services.embeddings import (
    rechunk_pending_count,
    section_of,
    semantic_search,
    transition_line,
)
from src.services import hybrid as hybrid_service
from src.services import rerank as rerank_service
from src.services import search_confidence
from src.services.embeddings import semantic_candidates
from src.services.filters import apply_note_filters
from src.services.quotas import admit as _admit_quota, quota_refusal_message
from src.services.fts import aliases_text, rehead_tsvector_sql, tags_text, title_text
from src.services.search import full_text_search
from src.services.usage_params import render_usage_params
from src.services.usage_stats import OVER_QUOTA_PARAM
from src import plugins as _plugins
from src.services import ai_edit_stamp, page_text, private_folders, read_only_paths, transfer, vault_fs
from src.services import index_status as _index_status
from src.services import open_note_url as _open_note_url
from src.services import ledger_view as _ledger_view
from src.services import note_description
from src.services import change_feed, transfer, vault_fs
from src.services import (
    task_dates,
    task_index,
    task_line,
    task_query,
    task_recurrence,
    task_rule,
    task_write,
)
from src.services import task_settings as task_settings_service
from src.services import tasks as tasks_service
from src.services.note_hash import canonical_note_hash
from src.services.conflict_copies import is_conflict_copy
from src.services.vault import (
    MAX_PATH_CHARS,
    VAULT_ROOT_NOT_READY_ERROR,
    VAULT_ROOT_OVERLAP_ERROR,
    VAULT_ROOT_UNEXAMINABLE_ERROR,
    UnconfirmedPublication,
    VaultAnchorUnavailable,
    VaultAssignmentChanged,
    VaultConfirmationUnavailable,
    VaultRootMismatch,
    VaultRootNotReady,
    VaultRootOverlap,
    VaultRootUnexaminable,
    _vault_root,
    classify_bytes,
    confirmed_publication,
    content_hash_for_bytes,
    extract_section_parts,
    is_canonical_content_hash,
    is_encodable,
    is_hidden_path,
    list_dir,
    move_file_no_clobber,
    open_mutable,
    outline_sections,
    read_bytes,
    read_bytes_at,
    read_file,
    remove_empty_folder_at,
    soft_delete_target,
    unlink_at,
    validate_visible_path,
    write_bytes_at,
    write_file_at,
)

logger = logging.getLogger(__name__)

#: The tool whose call is in flight on this task, or `None` outside one.
#:
#: `_tracked` owns the lifecycle — set at the top of the wrapper, reset in the
#: same `finally` that clears the timing holder — so a helper reached from deep
#: inside a tool body can name the tool without every caller growing a
#: parameter. That is what lets `_require_write` record its refusal at the one
#: definition all nine gated call sites reach (#192): a per-caller `tool=` is
#: eight chances to forget one and a tenth tool that silently has none.
#:
#: Deliberately *not* the timing holder: `_tracked` merges that holder into
#: `usage_logs.params` verbatim, so a tool name parked there would become a
#: `params` key, and the reserved-key rule in
#: `docs/architecture/usage-attribution.md` exists to keep that surface
#: enumerated. A `ContextVar` is per-task, and each MCP tool call runs in its
#: own task, so concurrent calls cannot see each other's name.
_current_tool_name: ContextVar[str | None] = ContextVar(
    "_current_tool_name", default=None
)


def _security_subject() -> str:
    """The suppression subject for a tool-surface record.

    The resolved user when the credential named one, otherwise `-`. Never the
    client address: `_tracked` runs below `ProxyHeadersMiddleware` and nothing
    binds the request there (residual R8), so these records identify the
    *credential*, not the peer.
    """
    return security_events.subject_for(user_id=current_user_id.get())


_VAULT_GUIDE_PRIMER = (Path(__file__).parent / "vault_guide_primer.md").read_text(
    encoding="utf-8"
)

# The primer's one line naming where the vault's conventions come from.
_PRIMER_SOURCE = "`CLAUDE.md` at the vault root"


def _primer_for(note: str) -> str:
    """The primer, its source line naming the note the guide actually serves."""
    if note == "CLAUDE.md":
        return _VAULT_GUIDE_PRIMER
    return _VAULT_GUIDE_PRIMER.replace(_PRIMER_SOURCE, f"`{note}` in the vault", 1)


def _no_guide_note_message(note: str) -> str:
    """What the guide says in place of the vault's conventions when the note
    `VAULT_GUIDE_NOTE` names is missing: how to start one. For the default,
    a root `CLAUDE.md`, the text is upstream's, word for word."""
    at_root = "/" not in note
    return (
        "# Vault-Specific Conventions\n"
        "\n"
        f"No `{note}` found {'at the vault root' if at_root else 'in the vault'}. To teach the agent about your\n"
        "folder structure, file-naming conventions, tag taxonomy, required\n"
        f"frontmatter fields, or task-management syntax, create a `{note}`\n"
        f"file {'at the root of your vault' if at_root else 'in your vault'}. The agent will pick it up automatically\n"
        "on the next call.\n"
        "\n"
        + _GUIDE_NOTE_SUGGESTED_SECTIONS
    )


_GUIDE_NOTE_SUGGESTED_SECTIONS = (
    "Suggested sections:\n"
    "\n"
    "- **Folder structure** — what lives where, and where new notes belong.\n"
    "- **Naming conventions** — how filenames are formatted.\n"
    "- **Frontmatter** — required and conventional YAML fields.\n"
    "- **Tag taxonomy** — top-level tags and their meaning.\n"
    "- **Task syntax** — any GTD/Dataview/checklist conventions in use.\n"
)


def _actor_columns() -> dict:
    """The denormalised actor for this request's `usage_logs` row, or `{}`.

    A thin delegation to `src.auth.session.actor_columns`, which lives beside
    the ContextVar it reads because the transfer mint records the same triple
    on `transfer_tokens` (issue #92). One reader is the point: the columns are
    identically typed on both tables, and a second copy of the mapping is how
    the mint and the tool-call log start truncating differently. The widths are
    re-exported above under their old names so nothing that reads
    `tools._ACTOR_LABEL_MAX` has to learn where they moved.
    """
    return actor_columns()


# PostgreSQL SQLSTATE for foreign_key_violation — the only insert failure
# `_log_usage` can recover from, and the only one it tries to.
_FK_VIOLATION_SQLSTATE = "23503"

# `usage_logs.user_id`'s constraint, from migration 009. The violated FK is
# resolved by name so that a dangling *credential* does not also cost the row
# its owner: the panel scopes a non-admin's usage page by `user_id`, so
# clearing it needlessly would hide the row from the one person entitled to
# see it.
_USER_FK_CONSTRAINT = "fk_usage_logs_user_id"


# The failure arrives wrapped twice. SQLAlchemy raises `IntegrityError`, whose
# `.orig` is the *dialect's* DBAPI-shaped `IntegrityError`, whose `__cause__` is
# asyncpg's own `ForeignKeyViolationError`. Measured on the deployed stack:
# `sqlstate` is present on the middle layer, `constraint_name` only on the
# innermost one. Both are walked rather than assumed, because which layer
# carries what is a driver detail we do not control.
_FK_CONSTRAINT_IN_MESSAGE = re.compile(r'foreign key constraint "([^"]+)"')


def _error_chain(exc: Exception):
    seen = []
    node = getattr(exc, "orig", None)
    while node is not None and node not in seen:
        seen.append(node)
        node = getattr(node, "__cause__", None)
    return seen


def _is_fk_violation(exc: Exception) -> bool:
    for node in _error_chain(exc):
        if getattr(node, "sqlstate", None) == _FK_VIOLATION_SQLSTATE:
            return True
        if getattr(node, "pgcode", None) == _FK_VIOLATION_SQLSTATE:
            return True
        # asyncpg raises `ForeignKeyViolationError`. A driver that carries no
        # SQLSTATE at all is still recognisable by class name.
        if "ForeignKeyViolation" in type(node).__name__:
            return True
    return False


def _fk_constraint_name(exc: Exception) -> str | None:
    chain = _error_chain(exc)
    for node in chain:
        name = getattr(node, "constraint_name", None)
        if name:
            return name
    # Last resort: the layers still carry the message, which names it.
    for node in (*chain, exc):
        match = _FK_CONSTRAINT_IN_MESSAGE.search(str(node))
        if match:
            return match.group(1)
    return None


def _violated_user_fk(exc: Exception) -> bool:
    """Was `usage_logs.user_id` the FK that failed?

    Unresolvable — no constraint name anywhere in the chain — counts as yes.
    Clearing a column that did not have to be cleared costs the row its
    per-user scoping; *not* clearing the one that did costs the row entirely.
    """
    name = _fk_constraint_name(exc)
    if not name:
        return True
    return name == _USER_FK_CONSTRAINT or "user_id" in name


async def _insert_usage(values: dict) -> None:
    """Insert one `usage_logs` row in its own, asynchronously committed
    transaction.

    `SET LOCAL synchronous_commit = off` is the transaction's first statement
    (performance-2026-09 D2), for the initial insert and the FK-cleared retry
    alike, since both come through here. The commit is still visible to every
    other session when it returns, so `write_usage_row`'s `True` keeps meaning
    "committed and visible"; only durability across a PostgreSQL server or
    host crash is weakened, by at most ~600 ms (L2). `SET LOCAL` ends with the
    transaction, so the pooled connection does not carry it further.
    """
    async with async_session() as session:
        try:
            await session.execute(text("SET LOCAL synchronous_commit = off"))
            session.add(UsageLog(**values))
            await session.commit()
        except Exception:
            # Discard the failed transaction before the session goes back to
            # the pool. `async_session()`'s exit would do it too; doing it here
            # keeps the retry in `_log_usage` independent of that detail.
            await session.rollback()
            raise


async def _log_usage(
    tool: str, params: dict, duration_ms: int, response_size: int
) -> bool:
    """Write one `usage_logs` row for the request in flight.

    The values are read from the request-scoped context variables here and
    nowhere else; `write_usage_row` below owns the insert and its recovery, so
    a caller that already *holds* the attribution — the refusal coalescer's
    deferred flush, which by definition has no request context left — can land
    a row through exactly the same path.
    """
    return await write_usage_row(
        dict(
            key_id=current_api_key_id.get(),
            oauth_token_id=current_oauth_token_id.get(),
            user_id=current_user_id.get(),
            tool=tool,
            params=_with_provenance(params),
            duration_ms=duration_ms,
            response_size=response_size,
            **_actor_columns(),
        )
    )


class UsageWriteOutcome(enum.Enum):
    """How one usage write ended (#310, design D5).

    `unstorable` is the one a retry cannot fix: the terminal insert attempt was
    refused for its *data* — SQLSTATE class 22, 54000, or a bare
    `UnicodeEncodeError` — by the indexer's own poison classification. Every
    other failure (writer permit refused, connection lost, a serialisation
    error with no SQLSTATE) is `failed`, and a coalesced caller requeues it.
    """

    LANDED = "landed"
    FAILED = "failed"
    UNSTORABLE = "unstorable"


async def write_usage_row(values: dict) -> bool:
    """Bound every usage write, including initial insert and dangling-FK retry.

    Acquire before opening any session; refusal is a failed audit, never a
    failed completed tool. Coalesced callers requeue their unconfirmed weight
    — they call `write_usage_row_outcome`, which tells them whether a failure
    was the data (#310). This is that function collapsed to "did it land".
    """
    return await write_usage_row_outcome(values) is UsageWriteOutcome.LANDED


async def write_usage_row_outcome(values: dict) -> UsageWriteOutcome:
    """`write_usage_row` without the collapse to a boolean (#310, D5)."""
    controller = concurrency.get_controller()
    admission = await controller.writer()
    if not admission.admitted:
        if admission.pressure is not None and admission.pressure.scope != "shutdown":
            # Enforce only: queue mode admits with an overrun instead (D7).
            _count_concurrency("writer_refused")
        try:
            security_events.emit(
                "usage_log_failed",
                subject=security_events.subject_for(user_id=values.get("user_id")),
                tool=values.get("tool"),
                reason="concurrency_capacity",
            )
        except Exception:
            pass
        return UsageWriteOutcome.FAILED
    try:
        if admission.overrun is not None:
            # Queue mode: enforce would have refused this writer. The row is
            # written all the same; the overrun is counted and annotated.
            _count_concurrency("writer_overrun")
        # The writer observation rides on this same actual row, merged through
        # the same stage-ordered function as every other stage (D4). Never a
        # second row to observe logging, and never a replaced actual error.
        if admission.shadow is not None:
            values = _merge_observation(
                values, "concurrency_shadow", admission.pressure,
                lambda obs: concurrency.shadow_metadata(
                    obs, configured_wait_ms=controller.configured_wait_ms()))
        elif controller.mode == "queue" and admission.observation is not None:
            values = _merge_observation(
                values, "concurrency_queue", admission.observation,
                concurrency.queue_metadata)
        return await _write_usage_row_admitted(values)
    finally:
        admission.lease.release()


def _merge_observation(values: dict, key: str, observation, build) -> dict:
    params = dict(values.get("params") or {})
    previous = (params.get(key) or {}).get("observations", ())
    params[key] = build((*previous, observation))
    return dict(values, params=params)


def _count_concurrency(metric: str) -> None:
    """One durable-counter increment (#188 D8); bookkeeping never fails a call."""
    try:
        concurrency.counters().record(metric)
    except Exception:  # noqa: BLE001
        pass


def _with_provenance(params: dict) -> dict:
    """`params.concurrency = {v, mode, epoch}` on a row `_tracked` writes (D8).

    Unconditional whenever the mode is not `off`: an unpressured row is marked
    too, so the readiness evaluator can tell a v2 row from a legacy one and
    one mode or epoch from another.
    """
    try:
        if concurrency.get_controller().mode == "off":
            return params
        return {**params, "concurrency": concurrency.provenance()}
    except Exception:  # noqa: BLE001 - never fail a row over its provenance
        return params


async def _write_usage_row_admitted(values: dict) -> "UsageWriteOutcome":
    """Insert one prepared `usage_logs` row, and do not lose it to a dangling
    credential.

    A tool call can outlive its own credential: an operator revokes and deletes
    a key, or deletes an OAuth client, while a slow call is still running. The
    insert then names a row that no longer exists, PostgreSQL raises
    `foreign_key_violation`, and a blanket `except` drops the whole audit line
    — precisely the call an operator investigating that credential most wants
    to see, and precisely the one whose durable attribution `actor_*` already
    carries (issue #77). Denormalising the label is pointless if the row it
    rides on is the thing that gets discarded.

    So an FK violation is retried **once**, with the credential FKs cleared and
    the actor columns kept. That is the same end state the panel's own key
    delete produces (`UPDATE usage_logs SET key_id = NULL`, then the delete),
    so it is a shape the reader already handles. `user_id` is dropped only when
    it is the constraint that failed — see `_violated_user_fk`.

    The broad `except` stays as the last resort: usage logging must never fail
    a tool call that has already done its work.

    **It returns whether the row landed** (#193). Swallowing every failure is
    right for the success path — a call that has already written to disk must
    not be failed by its own bookkeeping — but it left the one caller that has
    to *report* the audit unable to know: `_tracked`'s exception handler says
    `tool_usage_log_failed` when this answers `False`, so an operator reading
    the log can tell "the tool failed and here is the row" from "the tool failed
    and the row is missing". Every existing caller ignores the value and is
    unchanged.

    **`params` is rendered first, exactly once** (#310, design D2). Every row
    the MCP side writes passes through here — the success tail, the
    body-exception row, every pre-body refusal and every coalesced
    `rate_limited` / `slot_timeout` row — after every telemetry and
    observation merge, so `render_usage_params` sees what is about to be
    inserted and the FK-cleared retry below is built from the rendered values.
    An absent `params` key stays absent and `None` stays `None`. Since #310 the
    answer is three-valued: a terminal failure the indexer's poison
    classification calls *data* (class 22, 54000) is `UNSTORABLE`, which a
    coalesced caller drops instead of requeueing; everything else is `FAILED`.
    """
    if values.get("params") is not None:
        values = dict(values, params=render_usage_params(values["params"]))
    tool = values.get("tool")
    subject = security_events.subject_for(user_id=values.get("user_id"))
    try:
        await _insert_usage(values)
        return UsageWriteOutcome.LANDED
    except Exception as e:
        if not _is_fk_violation(e):
            # `error_type` and not the exception's text: a failed insert's
            # message quotes the statement *and its bound parameters*, which
            # here are `usage_logs.params` — truncated note content and vault
            # paths. The allow-list has no field one could ride in, and a
            # traceback would have carried the lot (design D2, D18).
            security_events.emit(
                "usage_log_failed",
                subject=subject,
                tool=tool,
                reason="initial",
                error_type=type(e).__name__,
            )
            return _failure_outcome(e)
        retry = dict(values, key_id=None, oauth_token_id=None)
        if _violated_user_fk(e):
            retry["user_id"] = None
        security_events.emit(
            "usage_log_credential_gone",
            subject=subject,
            tool=tool,
            cleared_user_id=retry["user_id"] is None,
        )

    try:
        await _insert_usage(retry)
        return UsageWriteOutcome.LANDED
    except Exception as e:
        security_events.emit(
            "usage_log_failed",
            subject=subject,
            tool=tool,
            reason="after_clearing_fks",
            error_type=type(e).__name__,
        )
        return _failure_outcome(e)


def _failure_outcome(exc: BaseException) -> "UsageWriteOutcome":
    """`UNSTORABLE` for a data-class failure, else `FAILED` (#310, D5).

    The classification is the indexer's `poison_sqlstate`, reused rather than
    reimplemented: it walks `orig` and `__cause__` (never `__context__`),
    lets the first SQLSTATE decide, and never calls a connection or interface
    failure poison. Imported here because `indexer` imports half the server.
    Any failure to classify is `FAILED` — the conservative answer, which keeps
    today's requeue.
    """
    try:
        from src.services.indexer import poison_sqlstate  # local: avoids a cycle

        if poison_sqlstate(exc) is not None:
            return UsageWriteOutcome.UNSTORABLE
    except Exception:  # noqa: BLE001
        pass
    return UsageWriteOutcome.FAILED


# Truncate long top-level string params (e.g. note content). Counted in code
# points, before rendering, so the cut cannot split a surrogate pair or an
# escape; `render_usage_params` can then grow a rendered string to at most
# 6 × _MAX_PARAM_LEN + 1 stored characters (every code point a lone
# surrogate, `\udXXX`) — #310, design D4.
_MAX_PARAM_LEN = 200
_MAX_QUERY_RESULTS = 500
_MAX_SEMANTIC_RESULTS = 50


def _clamp_limit(limit: int, maximum: int = _MAX_QUERY_RESULTS) -> int:
    """Keep authenticated callers from creating unbounded DB/response work."""
    return max(1, min(limit, maximum))


async def _page_and_total(session, stmt, limit: int) -> tuple[list, int]:
    """The first `limit` rows of `stmt`, and how many it has in all.

    One row more than asked for tells whether the page is the whole set, so
    only a cut one pays for the count.
    """
    from sqlalchemy import func, select

    rows = (await session.execute(stmt.limit(limit + 1))).all()
    if len(rows) <= limit:
        return rows, len(rows)
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    return rows[:limit], int(total)


def _found(shown: int, total: int, what: str, *, instead: str = "") -> str:
    """A listing's header, which never gives a cut page's size as the total."""
    if shown == total:
        return f"Found {total} {what}:\n"
    if shown < _MAX_QUERY_RESULTS:
        advice = f"raise `limit`, at most {_MAX_QUERY_RESULTS}" + (instead and f", or {instead}")
    else:
        advice = "`limit` goes no higher" + (instead and f", so {instead}")
    return f"Showing the first {shown} of {total:,} {what} ({advice}):\n"


def _truncate_params(params: dict) -> dict:
    out = {}
    for name, value in params.items():
        try:
            out[name] = _cut_param(value, [_MAX_PARAM_ITEMS])
        except _ParamTooLarge:
            out[name] = f"<{type(value).__name__} of {len(value)} items, too large to log>"
    return out


#: Items a list or dict argument may hold, at every depth together, and still be logged as it is.
_MAX_PARAM_ITEMS = 200


class _ParamTooLarge(Exception):
    pass


def _cut_param(value, left: list[int]):
    """`value` with every string in it cut to `_MAX_PARAM_LEN`; `left` counts down the items still allowed, which
    bounds the depth too."""
    if isinstance(value, str):
        return value[:_MAX_PARAM_LEN] + "…" if len(value) > _MAX_PARAM_LEN else value
    if not isinstance(value, (dict, list)):
        return value
    left[0] -= len(value) + 1
    if left[0] < 0:
        raise _ParamTooLarge
    if isinstance(value, dict):
        return {_cut_param(k, left): _cut_param(v, left) for k, v in value.items()}
    return [_cut_param(v, left) for v in value]


#: The prose, unchanged since #66. Every `in` / `startswith` assertion written
#: against it still holds, because the sentinel line below is **appended**.
_NO_VAULT_PROSE = (
    "Error: no vault is assigned to this account, so no vault tool can run. "
    "Ask an administrator to assign a vault path to your user in the control "
    "panel."
)

#: What the caller actually receives: the prose plus the one machine-readable
#: line every refusal raised inside `_tracked` now ends with. **No
#: `retry_after_seconds`** — an unassigned vault is a fact about the account
#: that no amount of waiting changes, and a number there would invite a loop
#: that cannot end.
_NO_VAULT_MESSAGE = refusals.render(
    _NO_VAULT_PROSE, refusals.Refusal(code=refusals.NO_VAULT_ASSIGNED)
)

# Marker written into `usage_logs.params` for a call refused by the gate. It
# carries no new information — the user id and tool name are already columns.
_NO_VAULT_MARKER = "no_vault_assigned"

# The three vault-root **quarantine** markers (#199), one per reason the
# admission gate can refuse for once a quarantine snapshot is in play. All
# three are *pre-body* — the gate writes them before any tool body runs — so
# all three are enumerated by `src/services/usage_stats.py`'s pre-body refusal
# predicate alongside `_NO_VAULT_MARKER` and `_UNENCODABLE_ARG_MARKER`. A
# marker the predicate does not enumerate is wrong in both directions at once:
# its `duration_ms` is folded into the tool's latency percentiles as though the
# body had executed, and the refusal itself is never counted.
#
# Three values and not one, because each says what the other two do not, and an
# operator acts differently on each:
#
# * `vault_root_overlap` — this account's configured root collides with another
#   active account's (same directory, or one nested inside the other). The fix
#   is an **assignment or a mount corrected**, and there is a second account
#   involved. Reusing `_NO_VAULT_MARKER` here would tell an operator that an
#   administrator unassigned a user whose users page plainly shows one.
_VAULT_ROOT_OVERLAP_MARKER = "vault_root_overlap"

# * `vault_root_unexaminable` — this account's root could not be opened, so no
#   overlap could be ruled out. The fix is a **mount restored**, and no second
#   account exists. Recording it as an overlap would send an operator looking
#   for a peer that was never observed.
_VAULT_ROOT_UNEXAMINABLE_MARKER = "vault_root_unexaminable"

# * `vault_root_not_ready` — no snapshot has been published in this process
#   yet. Nothing about *this* account is wrong: it is the startup window or a
#   detector that is failing. The lifespan publishes synchronously before the
#   app serves, so a burst of this value in the usage log is the signal that
#   detection is not completing — a fact neither of the other two markers can
#   carry.
_VAULT_ROOT_NOT_READY_MARKER = "vault_root_not_ready"

# Marker for a *publication* refused because the assignment changed while the
# call was in flight (#88). Deliberately distinct from `_NO_VAULT_MARKER`: the
# admission gate's refusal means "this credential never had a vault this call",
# and this one means "it had one, and an administrator moved it underneath a
# call that was already running". An operator reading `/admin/usage` after a
# reassignment has to be able to tell those apart.
# Marker for a call refused because one of its arguments carries an unpaired
# surrogate (#149). Distinct from every vault marker on purpose: it says the
# credential was fine and the *request* was not, which is the difference between
# an operator investigating a permission problem and one investigating a client
# that is emitting bad JSON escapes.
_UNENCODABLE_ARG_MARKER = "argument_not_encodable"

_VAULT_REASSIGNED_MARKER = "vault_assignment_changed"

# Marker for a publication stopped because the assignment could not be **read**
# (#88). A third distinct value on purpose: `_NO_VAULT_MARKER` says the
# credential had no vault this call, `_VAULT_REASSIGNED_MARKER` says an
# administrator moved it, and this one says the server could not tell — a
# database outage. Recording an outage under the reassignment marker would put
# an administrator's name on an infrastructure incident in the audit trail.
_CONFIRMATION_UNAVAILABLE_MARKER = "vault_confirmation_unavailable"

# Marker for a publication stopped because the **bound root itself** could not
# be resolved at publish time (`VaultAnchorUnavailable`). It used to be logged
# under `_NO_VAULT_MARKER`, and that was a classification error with a
# consequence: `_NO_VAULT_MARKER` is a *pre-body* marker — the admission gate
# writes it before any tool body runs, and `src/services/usage_stats.py`
# enumerates it as one of the exact values meaning "this row's body never
# executed". This branch is the opposite. It is reached from inside a mutating
# tool that has already resolved a root, read the note, computed the write and
# reached its publication step, so the row is one of the most expensive the
# server logs. Filed under the pre-body marker it was silently dropped from
# every latency percentile — the #88 race is the reachable path, and the one
# view built to find slow write paths would have hidden precisely it.
#
# Distinct from `_CONFIRMATION_UNAVAILABLE_MARKER` too: that one says the
# *assignment query* failed (a database outage), this one says the anchor for
# an assignment we could read could not be named.
_ANCHOR_LOST_AT_PUBLISH_MARKER = "vault_anchor_lost_at_publish"

# Markers for `find_related`'s two operational failures (#161). Both are
# **post-body**: the body ran, resolved the vault, and queried the database —
# so, like every other post-body marker, they must never be added to
# `src/services/usage_stats.py`'s pre-body refusal predicate, which would drop
# these calls out of the latency percentiles.
#
# They exist because those two branches used to return a plain string with no
# marker at all, which made them indistinguishable *in the log* from a search
# that ran and found nothing. `/admin/search-analytics` reads
# `result_count == 0` as "the vault was asked for something it does not hold" —
# the signature question the page exists to answer — and a source note that is
# missing or not yet embedded is not that. It is a call that never got as far
# as looking, and counting it as a zero-result would put the operator's own
# typos and the indexer's backlog into the list of gaps in the vault's memory.
#
# Two values and not one, for the reason the classification rule gives: they
# are different facts with different fixes. `related_source_not_found` means
# the caller named a note that does not exist (or is not theirs);
# `related_source_not_embedded` means the note exists and has no vectors, a
# fact about the indexer rather than the vault: either the embed pass has not
# reached it (which resolves itself), or the pass certified it with none, by
# an exclude pattern or for having no text to embed (which does not). The
# message tells those apart; the marker does not need to.
_RELATED_SOURCE_NOT_FOUND_MARKER = "related_source_not_found"
_RELATED_SOURCE_NOT_EMBEDDED_MARKER = "related_source_not_embedded"


def _not_embedded_message(path: str, file_path: str, stale: bool) -> str:
    """`find_related`'s answer for a source with no vectors, by why it has none.

    Only a *stale* source (`embedded_content_hash IS DISTINCT FROM
    content_hash`) is waiting for the embed pass. A certification-current
    source with no vectors was certified that way on purpose — matched by
    `EMBEDDING_EXCLUDE_PATTERNS`, or chunked to nothing — and will stay so, so
    "try again in a few minutes" sent agents into retries and lag reports for
    notes that will never have vectors. The pattern test is the
    embed pass's own (`fnmatch` over `file_path`, the current settings); the
    exclusion sweep keeps certified rows in line with the current patterns,
    so a current, non-matching row with no vectors is a zero-chunk note.
    """
    if stale:
        return (
            f"`{path}` has not been embedded yet — "
            "the indexer is still catching up. Try again in a few minutes."
        )
    neighbours = (
        "For its neighbours, use get_links, get_backlinks or get_neighborhood."
    )
    if _index_status.embedding_excluded(file_path):
        return (
            f"`{path}` is excluded from search by meaning by the server's "
            "settings (EMBEDDING_EXCLUDE_PATTERNS), so it has no embeddings and "
            "will not get any. keyword_search still finds it. " + neighbours
        )
    return (
        f"`{path}` has no embeddings, because the indexer processed its current "
        "content and found no text to embed. " + neighbours
    )


# ── The vector tools' declared degradations (#200, #202) ────────────────────
#
# Both vector paths used to render the stored `chunk_text` with no
# `embedded_content_hash` predicate, so during a provider outage an agent was
# handed **superseded note text** as a current result with nothing marking it.
# Every other field on that row — path, title, tags — had been refreshed by the
# scan; only the chunk text was out of date, and only the chunk text is
# quotable as the note's content.
#
# The render is `get_links_impl`'s idiom, and the three properties are the same
# three: the count is on the header **always, including zero** (an absent token
# is not evidence of absence — a caller cannot otherwise tell "nothing here is
# stale" from a build that does not report staleness); the per-row marker is
# rendered only when it is *true* (`stale: false` on fifteen of fifteen rows is
# noise, not information, and the header count is the always-present signal);
# and a trailing bold block states the consequence in words rather than leaving
# the caller to infer it from a flag.
_STALE_PREVIEW_NOTICE = (
    "(preview withheld — this note changed after it was embedded, so the "
    "stored excerpt is superseded text. Call `read_note` for the current "
    "content.)"
)


def _degradation_suffix(stale: bool, truncated: bool) -> str:
    """The per-row markers, in `get_links`'s `— key: true` shape.

    Only the true ones are rendered. A row can carry both: a capped note whose
    head was embedded before its last edit is stale *and* truncated, and those
    are independent facts with different remedies — `read_note` repairs the
    first for this call, and nothing repairs the second short of the note
    getting shorter.
    """
    parts = []
    if stale:
        parts.append(" — stale: true")
    if truncated:
        parts.append(" — embedding_truncated: true")
    return "".join(parts)


# ── The section locator and the one-line preview (#355, design D6) ────────

#: A joined heading path longer than this keeps its innermost components.
_LOCATOR_PATH_MAX_CHARS = 160


def _section_locator(section: dict | None) -> str:
    """` · § "Parent/Child" (#7)`, ` · § (top of note)`, or `""`.

    The path is one JSON string literal (`change_feed.quote`: C0/C1 controls,
    DEL, U+2028/U+2029 escaped), so note text cannot close the quote and the
    `(#N)` after it is server-authored. Over 160 characters, outer components
    are dropped behind `…/` so the innermost heading is kept. `None` — a stale
    row or a pre-034 row — renders nothing, i.e. exactly the pre-#355 line.
    """
    if not section:
        return ""
    ordinal = int(section.get("ordinal") or 0)
    if ordinal <= 0:
        return " · § (top of note)"
    parts = [str(p) for p in section.get("path") or []]
    joined = "/".join(parts)
    if len(joined) > _LOCATOR_PATH_MAX_CHARS:
        kept = parts[:]
        while len(kept) > 1 and len("…/" + "/".join(kept)) > _LOCATOR_PATH_MAX_CHARS:
            kept.pop(0)
        joined = "…/" + "/".join(kept)
        if len(joined) > _LOCATOR_PATH_MAX_CHARS:
            joined = joined[: _LOCATOR_PATH_MAX_CHARS - 1] + "…"
    return f" · § {change_feed.quote(joined)} (#{ordinal})"


_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")


def _preview_line(text: str, limit: int = 200) -> str:
    """A stored chunk as one preview line, from the **uncut** text (D6).

    1. every maximal run of `str.isspace()` characters (CR, LF, tab, U+2028,
       U+2029 included) becomes one space;
    2. leading and trailing spaces are trimmed;
    3. the remaining C0 controls, DEL and C1 controls are escaped as `\\uXXXX`;
    4. the result is cut at `limit` characters.

    Not `_one_line`, which escapes nothing. The caller appends its ellipsis.
    """
    spaced = "".join(" " if ch.isspace() else ch for ch in (text or ""))
    collapsed = re.sub(" +", " ", spaced).strip(" ")
    escaped = _CONTROL_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", collapsed)
    return escaped[:limit]


def _header_scalar(value: str) -> str:
    """A caller- or note-supplied string echoed inside a result header, as
    one escaped line (#355, Codex impl r1 M1): the inside of one JSON string
    literal (`change_feed.quote` — newlines, C0/C1, DEL, U+2028/U+2029 and
    `"` escaped), without its outer quotes. So a multiline query cannot push
    the `index_transition:` line off the line after the header, or forge one
    above it. The argument caps already bound its length."""
    return change_feed.quote(value)[1:-1]


def _with_transition(lines: list[str], pending: int) -> list[str]:
    """`lines` with the `index_transition:` line directly after the header
    (the first line), or unchanged at zero (#355, D4)."""
    line = transition_line(pending)
    if line is None:
        return lines
    header = lines[0]
    if header.endswith("\n"):
        return [header[:-1], line + "\n", *lines[1:]]
    return [header, line, *lines[1:]]


def _stale_source_line(path: str) -> str:
    """`find_related`'s one extra fact, which no per-row marker can express.

    The query vector is the mean of the *source's* stored chunk vectors, so a
    stale source means every neighbour answers a question about content that
    note no longer has. Distinct from `related_source_not_embedded`, which
    keeps its own message: a source with no vectors at all is a different fact
    with a different fix, and collapsing them would send a caller to the wrong
    remedy.
    """
    # Worded so it reads correctly on **both** return paths, because it is
    # emitted on both: "these neighbours were computed from…" is nonsense above
    # an empty list, and the empty list is where this line does the most work.
    return (
        f"**`{_header_scalar(path)}` changed after it was embedded**, so this search ran "
        "against the vector of its previous content and answers a superseded "
        "question. The next embed pass repairs this on its own."
    )


def _degradation_footer(stale_count: int, truncated_count: int) -> list[str]:
    """The trailing block, one paragraph per degradation that occurred.

    Says what was withheld and what is still trustworthy, because the row
    itself is not being retracted: a stale note is still *found*, still ranked
    and still named, and its path and title were refreshed by the scan. That is
    the whole trade — a silently wrong answer becomes a visibly degraded one
    whose remedy is one call away.
    """
    out: list[str] = []
    if stale_count == 1:
        out.append(
            "\n**One of these notes changed after it was embedded.** Its "
            "preview is withheld and its ranking reflects its previous "
            "content; its path and title are current. Read it with `read_note`."
        )
    elif stale_count:
        out.append(
            f"\n**{stale_count} of these notes changed after they were "
            "embedded.** Their previews are withheld and their ranking "
            "reflects their previous content; their paths and titles are "
            "current. Read them with `read_note`."
        )
    if truncated_count == 1:
        out.append(
            "\n**One of these notes was embedded only up to the first "
            f"{MAX_CHUNKS_PER_NOTE} chunks.** A match against it is a match "
            "against its head — its tail is not reachable by semantic search "
            "at all, though `keyword_search` still covers the whole note."
        )
    elif truncated_count:
        out.append(
            f"\n**{truncated_count} of these notes were embedded only up to "
            f"the first {MAX_CHUNKS_PER_NOTE} chunks.** A match against one of "
            "them is a match against its head — its tail is not reachable by "
            "semantic search at all, though `keyword_search` still covers the "
            "whole note."
        )
    return out

# The write gate's marker (#192). `_require_write` records it at its single
# definition, so all nine gated call sites inherit it without being touched —
# `create_note`, `edit_note`, `move_note`, `delete_note`, `set_frontmatter`,
# `write_file`, `delete_file`, and `request_upload` / `import_from_url` through
# `_mint_preflight(need_write=True)`. `request_download` asks for
# `need_write=False` and is deliberately unmarked.
#
# **Post-body**, by the classification rule above, and deliberately so (design
# D6): `_require_write` is called from *inside* a tool body that has already
# passed the vault gate, the argument screen and the quota gate — and has
# already spent its quota slot. So it must never be added to
# `src/services/usage_stats.py`'s pre-body refusal predicate. The accepted cost
# is stated where it can be seen: a read-only credential probing `create_note`
# contributes near-zero rows to that tool's percentiles (residual R5). Moving
# the gate up into `_tracked` would fix that and change quota accounting and
# refusal ordering for nine tools, which is a different change.
#
# Before this marker existed the row was shaped *exactly* like a successful
# write, so `/admin/usage` showed a read-only credential apparently writing.
_PERMISSION_DENIED_MARKER = "permission_denied"

# The marker for a tool body that raised (#193). Also **post-body** by
# definition — the body is what raised — so it too stays out of the pre-body
# predicate: a tool that fails after eight seconds of I/O is the slowest path
# there is, and the one view built to find slow paths must see it.
#
# It wins over any post-body marker the body recorded before it raised: a
# `find_related` that recorded `related_source_not_found` and *then* raised is
# logged as `tool_exception`, because the exception is the outcome. It travels
# with the reserved `params` key `error_type` (the exception's class name),
# which no reader casts — see docs/architecture/usage-attribution.md.
_TOOL_EXCEPTION_MARKER = "tool_exception"

# The quota gate's marker (#162), and the one marker on this list that is not a
# `params.error` string: it is the JSON **boolean** `over_quota: true`.
#
# It is *imported* from `src/services/usage_stats.py` rather than declared here
# and mirrored, which is the opposite of what `_NO_VAULT_MARKER` and
# `_UNENCODABLE_ARG_MARKER` do — and deliberately. Those two are mirrored
# because the import can only run one way without closing a cycle, and this is
# the direction it runs: the quota gate imports the reader's constant, so the
# writer and every consumer of the pre-body refusal predicate cannot disagree
# about the key's name at all. `usage_stats` enumerated it ahead of this gate
# shipping precisely so the two would land as one contract.
#
# **Pre-body**, by the classification rule above: the increment happens after
# credential resolution and argument screening and *before* the tool body, so a
# refused call did no work and belongs out of the latency percentiles. The
# value must stay a real JSON boolean — `/admin/performance` casts it with an
# unguarded `(params->>'over_quota')::boolean`, and a row carrying the string
# `"yes"` there takes the page down with a 500 for every user until it ages out
# (see docs/architecture/usage-attribution.md, "the casts are unguarded").
_OVER_QUOTA_MARKER = OVER_QUOTA_PARAM

# ── The rate controls' three markers (#188, #194) ───────────────────────────
#
# Split by what an operator asks, which is the classification rule applied
# rather than three names for one event: "is one agent too fast?", "did a
# caller send something too big?" and "did the provider refuse what we sent?"
# are answerable from the marker alone, without parsing a scope string.

# **Pre-body.** Either token bucket; `rate_limit_scope` says which. The buckets
# are the *first* gates in the decorator, so a row carrying this marker did
# nothing at all — no vault resolution, no argument walk, no quota statement,
# no body — and it belongs out of the latency percentiles, which is what the
# pre-body predicate in `src/services/usage_stats.py` is for.
_RATE_LIMITED_MARKER = "rate_limited"

# **Pre-body.** The declarative argument length cap, refused beside the
# unencodable-argument screen and therefore before the embedding call, the
# `tsquery` parse and the quota statement.
_ARGUMENT_TOO_LONG_MARKER = "argument_too_long"

# **Post-body, and deliberately not in the pre-body predicate.** The embedding
# provider rejected the input against *its own* token limit, which can only be
# learned by asking it: the body ran, resolved a vault and made a network round
# trip before this branch could be reached. Enumerating it as a refusal would
# drop the slowest kind of call there is out of the percentiles — the same
# classification error `vault_anchor_lost_at_publish` exists to record.
#
# The caller-facing *code* for this branch is `argument_too_long`, so the agent
# sees one actionable failure mode for "the query was too large" whichever
# limit applied. The marker and the code answering different questions is
# permitted, and here it is deliberate.
_PROVIDER_INPUT_REJECTED_MARKER = "provider_input_rejected"

# `params` keys the rate controls add. Neither is one of the three reserved
# keys the unguarded casts on `/admin/performance` read (`embed_ms`, `db_ms`,
# `over_quota`).
#
# `rate_limit_scope` is a **string** and no reader casts it — it exists so a
# write-bucket refusal is never attributed to the general one.
_RATE_LIMIT_SCOPE_PARAM = "rate_limit_scope"
# `suppressed` is an **integer** and is read with a *guarded* cast: a row
# stands for `1 + suppressed` refusals, so a reader that summed rows would
# undercount every coalesced window.
_SUPPRESSED_PARAM = rate_limits.SUPPRESSED_PARAM

#: Which setting an over-long argument names in its refusal. Keyed by argument
#: name rather than by the cap's value, because two caps may one day share a
#: number and an operator needs the name of the thing they would change.
_CHAR_CAP_SETTING_NAMES = {"query": "MAX_SEARCH_QUERY_CHARS"}


class _TrashUnusable(Exception):
    """The trash probe failed for a reason that is not `UnsupportedFilesystem`.

    The probe runs inside the confirmed publish step (it creates `.trash`, so a
    refused delete must not reach it), and that step is a synchronous callback
    which can only report by raising. This type carries the message the tool
    used to return directly, so the wording an operator sees is unchanged.
    """


async def _confirmed_publication(uid: int | None, publish):
    """Confirm the vault assignment and publish, in one uninterrupted step.

    The one entry point every mutating tool uses for *each* publishing
    operation it performs (#88). `publish` is a **synchronous** callable taking
    the `RootConfirmation` and performing exactly that one publication with it;
    `vault.confirmed_publication` awaits the confirming read and then calls it
    before returning control to the event loop, so no caller-visible `await`
    can sit between the confirmation and the write. Returns
    `(None, publish's result)` when the assignment is unchanged, or
    `(the tool-error string, None)` when it changed.

    The refusal is recorded through the request-scoped params holder `_tracked`
    already merges, so it reaches `usage_logs.params` as one `error` field and
    nothing else. `_tracked` remains the only thing that calls `begin()` /
    `clear()`.

    **Only the confirming read's own failures are caught here.** Whatever
    `publish` raises propagates untouched to the tool's own handlers — that is
    what makes "a refused confirmation" and "a failed write" distinguishable by
    type rather than by string matching, and it is why
    `VaultAnchorUnavailable` is a named subclass rather than a bare
    `RuntimeError` (which a publish body may legitimately raise).

    **A confirmation outage is deliberately left to propagate.** Before the
    first publication of a call it is fail-closed either way — nothing is
    confirmed, so nothing publishes — and the two alternatives are worse:
    swallowing it would report a write that did not happen as an ordinary
    refusal, and recording it under the reassignment marker would put a claim
    in the audit trail that no administrator made. The one caller with
    something partial to report catches it explicitly (`move_note`, after the
    move has already stood). Single-user mode issues no query at all, so a
    database blip cannot reach a single-user note write through this path.
    """
    try:
        return None, await confirmed_publication(uid, publish)
    except VaultAssignmentChanged as exc:
        return _body_refusal(str(exc), _VAULT_REASSIGNED_MARKER), None
    except VaultAnchorUnavailable as exc:
        # The bound root itself could not be resolved — a cold cache, or an
        # ownerless credential in multi-user mode. The admission gate refuses
        # both before the body runs, so this is rare; the #88 race reaches it
        # when the assignment is torn out underneath a call that had already
        # passed admission. A mutation whose anchor cannot be named must not
        # publish either.
        #
        # **Its own marker, not the admission gate's.** This row's body ran —
        # it resolved a root, read the note and computed the write before
        # arriving here — and `_NO_VAULT_MARKER` is enumerated by
        # `src/services/usage_stats.py` as a value meaning "the body never
        # started". Sharing it made the most expensive refusal in the server
        # invisible to the latency view.
        return _body_refusal(str(exc), _ANCHOR_LOST_AT_PUBLISH_MARKER), None


# ── Change-feed events for confirmed publications (#351, design D3) ─────────


def _content_event(kind: str, rel: str, data: bytes | None) -> "change_feed.Event":
    """A `created` / `modified` event for bytes this call published, with the
    canonical note hash (the one the index pass will store). Bytes that are
    not UTF-8 carry no hash and `reason=not_indexable`."""
    h = canonical_note_hash(data) if data is not None else None
    return change_feed.Event(
        kind, path=rel, content_hash=h,
        reason=None if h is not None or data is None else change_feed.REASON_NOT_INDEXABLE,
    )


async def _record_note_events(uid: int | None, events) -> None:
    """Record a file-only tool's events after its confirmed publication.

    Only ever called after the publication returned, never between
    `_confirmed_publication`'s confirming read and the write, and never on a
    refusal, a dry run or an uncertain publication. Swallows everything: the
    tool's text, `BodyOutcome` and usage classification are identical whether
    this succeeds, times out on the feed lock or fails (the next pass records
    the change as `human/sync`). The root binding is the root `_tracked`
    resolved for this call (the request's own snapshot).
    """
    try:
        root = _vault_root(uid)
    except Exception:  # noqa: BLE001 - nothing to bind to; the pass rediscovers
        return
    await change_feed.record_tool_events(
        list(events), root=root, session_factory=async_session, user_id=uid
    )


#: `replaced=` for a call that replaced an incumbent whose bytes it never read
#: (an unguarded `write_file` overwrite, an over-cap incumbent): the gate
#: assumes such bytes may have held a task (#432, design D2).
_UNKNOWN_BYTES = object()


def _gate_may_hold_tasks(replaced, published) -> bool:
    """D2, both sides in one pass (run off the loop by the caller)."""
    if published is not None and tasks_service.may_hold_tasks(published):
        return True
    if replaced is _UNKNOWN_BYTES:
        return True
    return replaced is not None and tasks_service.may_hold_tasks(replaced)


async def _refresh_after_write(uid: int | None, target, *, replaced, published) -> None:
    """A generic writer's best-effort task refresh (#432, design D1–D5).

    Called after the confirmed publication **and after its change-feed
    event**, inside the tool's `with target:` block, at most once per call.
    `published` is the bytes published, or `task_index.ABSENT` after a
    confirmed delete (the absence form, never gated). `replaced` is the
    incumbent's bytes when the call read them, `_UNKNOWN_BYTES` when an
    incumbent stood that it did not read, or None when there was none.

    **Silent and never raises** (an `Exception`): the tool's response,
    outcome and event are identical whatever happens here. Only the usage
    row learns of it, through `task_refresh`, and only when a refresh was
    attempted. A refresh that cannot run leaves the rows to the next pass.
    With `TASK_REFRESH_ON_WRITE` off (fork), none is attempted.
    """
    if not settings.task_refresh_on_write:
        return  # the deployment leaves upstream's rows to the next pass (fork)
    try:
        if published is not task_index.ABSENT:
            if (
                replaced is not None
                and replaced is not _UNKNOWN_BYTES
                and bytes(replaced) == bytes(published)
            ):
                return
            try:
                go = await asyncio.to_thread(_gate_may_hold_tasks, replaced, published)
            except Exception:  # noqa: BLE001 - a gate fault costs a refresh
                go = True
            if not go:
                return
        refresh = await _refresh_task_rows(uid, target, published)
        timing.record("task_refresh", refresh.usage)
    except Exception:  # noqa: BLE001 - the write and its event stand regardless
        # `refresh_note_tasks` never raises and logs its own lag; nothing else
        # here can fail but `timing.record`. The next pass converges.
        pass


#: Exception type -> `(caller-facing message, usage_logs marker, event reason)`
#: for the three quarantine refusals `_vault_root` can raise.
#:
#: **The message is taken from this table, not from the exception instance.**
#: `str(exc)` would be the same string today, and the day somebody raises one
#: of these with a path or a peer's name in it — debugging, a richer operator
#: log — that string would go straight out to the tenant's agent. Reading the
#: wording from a fixed table makes "the refusal names no other user, no other
#: vault path and no note path" a property of this module rather than a
#: property of every future `raise` site.
#: **The prose is unchanged and the sentinel line is appended**, like every
#: other pre-body refusal. Each carries its own `code` rather than folding onto
#: `no_vault_assigned`, for the reason the markers are three and not one: an
#: agent that can tell "this account has no vault" from "the server will not
#: serve the vault it has" can say something useful to its operator. None
#: carries a `retry_after_seconds` — no interval this module could name is
#: honest for a misconfigured mount or an unpublished snapshot, and a wrong one
#: would be a retry loop nobody scheduled.
_QUARANTINE_REFUSALS: dict[type, tuple[str, str, str]] = {
    VaultRootOverlap: (
        refusals.render(
            VAULT_ROOT_OVERLAP_ERROR,
            refusals.Refusal(code=refusals.VAULT_ROOT_OVERLAP),
        ),
        _VAULT_ROOT_OVERLAP_MARKER,
        "overlap",
    ),
    VaultRootUnexaminable: (
        refusals.render(
            VAULT_ROOT_UNEXAMINABLE_ERROR,
            refusals.Refusal(code=refusals.VAULT_ROOT_UNEXAMINABLE),
        ),
        _VAULT_ROOT_UNEXAMINABLE_MARKER,
        "root_unexaminable",
    ),
    VaultRootNotReady: (
        refusals.render(
            VAULT_ROOT_NOT_READY_ERROR,
            refusals.Refusal(code=refusals.VAULT_ROOT_NOT_READY),
        ),
        _VAULT_ROOT_NOT_READY_MARKER,
        "snapshot_not_ready",
    ),
}


class _MarkedRefusal(str):
    """A pre-body refusal message that carries its own `usage_logs` marker.

    A `str` subclass on purpose. Every existing consumer of a refusal treats it
    as the message it is — `refusal_result` maps it onto a structured tool's
    shape, `_log_usage` measures it as the response, the caller reads it — and
    a subclass keeps all of that unchanged, including the tests that
    monkeypatch `_vault_admission_error` with a plain string. What it adds is
    the one thing `_tracked` cannot otherwise know: **which** pre-body marker
    this refusal is. Before the quarantine reasons there was one refusal here
    and the decorator could hard-code `_NO_VAULT_MARKER`; there are four now,
    and deriving the marker from the message text would tie the audit
    vocabulary to prose that gets reworded.

    A refusal that arrives without a marker (a plain `str`) is the
    no-assignment one, which is what `_tracked`'s `getattr` default says.
    """

    __slots__ = ("marker",)

    def __new__(cls, message: str, marker: str) -> "_MarkedRefusal":
        refusal = super().__new__(cls, message)
        refusal.marker = marker
        return refusal


def _vault_admission_error() -> str | None:
    """Refuse the call when the caller has no resolvable vault root.

    Unassigning `users.vault_path` used to revoke only the *disk*-touching
    tools: `semantic_search`, `keyword_search`, `list_notes`, `get_recent` and
    every graph tool are served entirely from `notes_metadata` /
    `note_embeddings`, never call `_vault_root`, and those rows are never
    deleted (the indexer skips users with a NULL `vault_path`, so nothing ever
    prunes them). The result was an indefinite, fully queryable mirror of the
    content the user last held — file paths, titles, tags, frontmatter and
    chunk excerpts — reachable with an unchanged API key, while the panel told
    the operator "vault tools error" (issue #66).

    So the gate lives here, in the decorator every tool shares, rather than in
    the individual tools: resolve the root **once, before the body runs**, and
    fail the whole call if it cannot be resolved. Every `_tracked` tool reads
    or writes vault content or vault metadata, so there is nothing to exempt —
    `get_vault_guide` reads the vault's `CLAUDE.md`, `check_upload` reports a
    vault path. Fail closed and keep the list at zero.

    Single-user mode is untouched: `current_user_id` is None there (the
    sentinel's `id` is None and sandbox mode never sets it), and `_vault_root`
    answers from `settings.vault_path` without consulting the cache.

    Preserving the index rows is deliberate — a reassignment of the same path
    should not have to re-embed the vault from scratch.
    """
    uid = current_user_id.get()
    try:
        _vault_root(uid)
    except (VaultRootOverlap, VaultRootUnexaminable, VaultRootNotReady) as exc:
        # The vault-root quarantine (#199), ahead of the generic branch below
        # because these three are `RuntimeError` subclasses and would otherwise
        # be swallowed by it and filed under `no_vault_assigned`. They are
        # ordered first for that reason alone; the generic branch is unchanged.
        #
        # The wording comes from `src/services/vault.py` and **names no other
        # user, no other vault path and no note path, for any reason**. The
        # caller is a tenant's agent, and the whole point of the quarantine is
        # that two tenants were about to be able to see each other; a refusal
        # that says whose root it collided with would be the leak in miniature.
        # The panel, the log line and the `indexer_runs` row are where the
        # affected accounts, reasons and roots are named.
        message, marker, reason = _QUARANTINE_REFUSALS[type(exc)]
        security_events.emit(
            "tool_refused_vault_quarantined",
            subject=_security_subject(),
            user_id=uid,
            tool=_current_tool_name.get(),
            reason=reason,
        )
        return _MarkedRefusal(message, marker)
    except RuntimeError:
        # Unassigned, deactivated, or a cold cache. All three mean the same
        # thing to the caller and all three must refuse: a cold cache is not
        # permission to serve stale rows.
        security_events.emit(
            "tool_refused_no_vault",
            subject=_security_subject(),
            user_id=uid,
            tool=_current_tool_name.get(),
        )
        return _NO_VAULT_MESSAGE
    return None


async def _quota_admission_error() -> str | None:
    """Consume one quota slot, or refuse the call. `None` means "carry on".

    **Who this applies to.** Only a caller authenticated with an API key that
    has a non-null `daily_request_limit`. Both facts are already bound to the
    request by `APIKeyMiddleware` from the key row it loaded, so the common
    case — every key today, and all OAuth traffic — is two ContextVar reads and
    **no database statement at all**. That is the whole of "keys with a null
    limit behave exactly as today": there is no query to regress on, not a query
    whose result happens to be permissive.

    OAuth is exempt in v1 because panel OAuth is the operator, and an operator
    locked out of the panel by a ceiling they set on themselves cannot raise it.

    **Where it sits.** After the vault admission gate and the unencodable
    argument screen, before the tool body — so a call refused for having no
    vault, or for carrying an unpaired surrogate, consumes nothing. It is the
    *last* pre-body gate on purpose: a slot spent on a call that was never going
    to run is a slot an operator cannot account for.

    **What it costs when it does run.** One statement, committed in its own
    transaction, on its own pooled connection, released before the body starts
    (see `src/services/quotas.py`). The body never waits on it and never
    inherits it.
    """
    limit = current_daily_request_limit.get()
    if limit is None:
        return None
    key_id = current_api_key_id.get()
    if key_id is None:
        # A limit with no key is not a state the middleware produces — it binds
        # both together — but it is the state a direct in-process caller or a
        # half-set test fixture reaches, and counting against a key id of None
        # would violate the counter's own NOT NULL. Exempt rather than crash.
        return None
    decision = await _admit_quota(key_id, limit)
    if decision.admitted:
        return None
    security_events.emit(
        "tool_refused_over_quota",
        subject=_security_subject(),
        key_id=key_id,
        limit=limit,
        day=decision.day.isoformat(),
        user_id=current_user_id.get(),
        tool=_current_tool_name.get(),
    )
    # The reset comes from the decision, not from a fresh clock read. A refusal
    # that straddles UTC midnight would otherwise name the day-after-next's
    # midnight and tell an obedient agent to back off for nearly two days when
    # its quota was about to reset in milliseconds — a self-inflicted outage
    # produced entirely by reading the clock twice.
    #
    # `refusals.render` is idempotent, so this is the *fallback* rendering: the
    # sentinel line belongs on the message either way, and the moment
    # `quota_refusal_message` renders it from the admission's own recorded
    # decision instant this call sees a message that already carries one and
    # returns it untouched. Until then the interval is derived here, and the
    # `max(1, …)` is what keeps the UTC-midnight case honest — a decision whose
    # reset has already passed quotes one second, never a negative number and
    # never the day-after-next's midnight.
    prose = quota_refusal_message(limit, decision.reset_at)
    decided_at = getattr(decision, "decided_at", None) or datetime.now(timezone.utc)
    retry_after = max(
        1, math.ceil((decision.reset_at - decided_at).total_seconds())
    )
    return refusals.render(
        prose,
        refusals.Refusal(
            code=refusals.OVER_QUOTA,
            scope="api_key",
            limit=limit,
            limit_unit=refusals.CALLS_PER_DAY,
            retry_after_seconds=retry_after,
        ),
    )


def _response_size(result) -> int:
    """How many characters this result costs the caller's context.

    A tool that declares a structured output type does not put `str(result)` on
    the wire: FastMCP renders the text block with
    `pydantic_core.to_json(result, fallback=str, indent=2)` and sends
    `structuredContent` beside it. `len(str(model))` would record a pydantic
    `repr` — a number that tracks nothing an operator can act on. So models are
    measured as the JSON the client actually receives; everything else keeps
    the accounting it always had.
    """
    if isinstance(result, BaseModel):
        try:
            # The text block is the SDK's JSON with line separators escaped
            # (#442 part A, `server.LineSafeJsonTextMetadata`); measure that.
            return len(refusals.line_safe_text(
                pydantic_core.to_json(result, fallback=str, indent=2).decode()
            ))
        except Exception as exc:  # pragma: no cover — accounting never fails a call
            # `error_type` and no traceback: the failure is a serialisation of
            # the *result*, so its message and frames quote note content. The
            # allow-list has no field that could carry it (design D2).
            security_events.emit(
                "tool_result_measure_failed",
                subject=_security_subject(),
                tool=_current_tool_name.get(),
                error_type=type(exc).__name__,
            )
    return len(str(result))


def _first_unencodable_argument(bound) -> str | None:
    """The name of the first argument carrying an unpaired surrogate, or None.

    A JSON-RPC argument can hold `"\\ud800"`: a valid JSON string, a valid
    Python `str`, and not a Unicode scalar value — so it cannot be encoded as
    UTF-8. Nothing good happens downstream. It cannot name a file. It cannot be
    written to one. And when a tool quotes it back in an error message — which
    every not-found and every ambiguity listing does — the MCP layer's own
    serialization raises, turning a careful in-band error into a *protocol*
    error that the agent cannot act on and the audit trail does not explain.

    So the screen sits in the decorator every tool shares, above the individual
    error paths, for the same reason #66's vault gate does: auditing each
    interpolation one at a time is how the #149 forgery class stayed open for
    two audit rounds. `read_note`'s `path` and `section` were closed
    individually first; this closes `edit_note(section=…)`, `edit_note(find=…)`,
    `operation=`, `set_frontmatter(updates=…)` and everything added later,
    including arguments no error message quotes today but might tomorrow.
    """

    def offends(root) -> bool:
        # Iterative, with an explicit stack and **no depth limit**. The first
        # version was recursive and stopped at six levels, which is not a bound
        # — it is a hole with a number on it: `{"a": [[[[[[["\ud800"]]]]]]]}`
        # walked straight past it and the value was written to the note. Depth
        # is the only axis that needs a loop; total size is already bounded by
        # the transport's request-body limit, so a document that reaches this
        # function is finite and the walk terminates.
        #
        # Containers already visited are skipped, which makes a self-referential
        # argument terminate as well. An argument cannot be recursive over the
        # wire (JSON has no aliases), but this function is called on whatever a
        # caller passes an impl directly, in tests and in future in-process
        # callers.
        stack = [root]
        seen: set[int] = set()
        while stack:
            value = stack.pop()
            if isinstance(value, str):
                if not is_encodable(value):
                    return True
                continue
            if isinstance(value, dict):
                if id(value) in seen:
                    continue
                seen.add(id(value))
                stack.extend(value.keys())
                stack.extend(value.values())
                continue
            if isinstance(value, (list, tuple, set, frozenset)):
                if id(value) in seen:
                    continue
                seen.add(id(value))
                stack.extend(value)
        return False

    for name, value in bound.arguments.items():
        if offends(value):
            return name
    return None


def _unencodable_argument_error(name: str) -> str:
    """The refusal wording. Deliberately does not repeat the value.

    Quoting it back is the whole problem: the argument is precisely the one
    that cannot be encoded into the response carrying the complaint.
    """
    return refusals.render(
        f"Argument '{name}' is not valid UTF-8: it contains an unpaired "
        "surrogate code point. Re-send it as UTF-8 text.",
        # No retry interval: the argument's bytes are the problem, and they do
        # not improve while the caller waits.
        refusals.Refusal(code=refusals.ARGUMENT_NOT_ENCODABLE),
    )


async def _record_tool_failure(
    tool_name: str, exc: Exception, duration_ms: int, logged: dict
) -> None:
    """Record a tool body that raised, then let `_tracked` re-raise it (#193).

    `_tracked`'s wrapper used to have a `try`/`finally` and no `except`, so an
    exception from a tool body skipped `_log_usage` entirely — zero usage rows,
    no logger call, and nothing for the health page's ERROR ring buffer. A
    write tool that failed halfway left no trace at all.

    The order is deliberate. The record goes first because it is the cheapest
    step and the one the health page depends on; the row second, because it is
    the one that can fail; the re-raise last, and by the caller, so the SDK
    still produces its error result and the traceback is unchanged.

    **The audit write is best-effort, and this is the one place in the codebase
    that catches `BaseException`** — scoped to a single bookkeeping `await`. If
    the task is cancelled while the row is being written, the `CancelledError`
    is recorded as `tool_usage_log_failed` and **superseded**: the caller
    re-raises the tool's original exception instead. The coroutine still unwinds
    immediately, so cancellation achieves its purpose; what changes is only the
    exception type the awaiter observes on a call that had *already* failed. The
    accepted consequence, written down rather than glossed: a `wait_for` around
    such a call reports the tool's failure rather than the timeout. The
    alternative — letting the cancellation win — loses the tool exception
    entirely, which is the record this whole change exists to produce (D11).
    """
    actor = _actor_columns()
    security_events.emit(
        "tool_exception",
        level=logging.ERROR,
        subject=_security_subject(),
        exc_info=exc,
        tool=tool_name,
        error_type=type(exc).__name__,
        user_id=current_user_id.get(),
        actor_kind=actor.get("actor_kind"),
        # **Never `actor_ref`.** For an API-key caller that column holds
        # `api_keys.key_prefix`, which is the first twelve characters of the
        # live key — a credential substring, in a record that also carries a
        # traceback. `usage_logs` keeps it (that is the #77 attribution design,
        # and those rows are read behind the panel's own auth); a security
        # event, which goes to a shared log sink, identifies the credential by
        # its row id instead. The ids answer the same operator question — which
        # credential did this — without being any part of the secret.
        key_id=current_api_key_id.get(),
        oauth_token_id=current_oauth_token_id.get(),
        duration_ms=duration_ms,
    )
    try:
        written = await _log_usage(tool_name, logged, duration_ms, 0)
    except BaseException as audit_exc:
        security_events.emit(
            "tool_usage_log_failed",
            subject=_security_subject(),
            tool=tool_name,
            error_type=type(audit_exc).__name__,
        )
        return
    if not written:
        # No `error_type`: `_log_usage` swallowed the failure by design and
        # already emitted `usage_log_failed` carrying the class. What is worth
        # saying here is the thing only this caller knows — that the tool
        # exception's own audit row is missing.
        security_events.emit(
            "tool_usage_log_failed",
            subject=_security_subject(),
            tool=tool_name,
        )


def _bucket_admission(write_class: bool) -> tuple[str, int] | None:
    """`(scope, retry_after_seconds)` for the bucket that refused, or `None`.

    Two buckets, because velocity and destruction are different questions. The
    general one bounds the rate at which *any* work is created; the write one
    halves that for the write-budget tools (`write_class`). Neither bounds
    totality — 120 deletes a minute empties this vault in about twenty minutes
    — which is what the daily quota is for, and only for the credentials it
    reaches.

    The general bucket is charged first and its token is **spent** even when
    the write bucket then refuses: a token refills, and the refusal itself is
    work the server performed.

    A caller with no principal — sandbox mode, or a direct in-process caller —
    reads `None` and is exempt from both, the same shape as the quota gate's
    "a limit with no key is exempt rather than a crash".
    """
    principal = current_principal.get()
    admitted, retry_after = rate_limits.take(principal, refusals.SCOPE_PRINCIPAL)
    if not admitted:
        return refusals.SCOPE_PRINCIPAL, retry_after
    if write_class:
        admitted, retry_after = rate_limits.take(
            principal, refusals.SCOPE_PRINCIPAL_WRITE
        )
        if not admitted:
            return refusals.SCOPE_PRINCIPAL_WRITE, retry_after
    return None


def _rate_limited_message(scope: str, retry_after: int) -> str:
    """The refusal a rate-limited caller receives, prose plus sentinel line.

    It says what was *not* consumed, because the reader is an agent deciding
    what to do next: a refused call ran no body and spent no daily quota slot,
    so retrying after the quoted interval is exactly as good as the original
    call would have been.
    """
    limit = rate_limits.bucket_limit(scope)
    which = "write" if scope == refusals.SCOPE_PRINCIPAL_WRITE else "general"
    prose = (
        f"Error: this credential exceeded its {which} rate limit of {limit} "
        f"calls per minute, so the call was refused before it ran. Nothing "
        f"was read, written, or counted against the daily quota. Retry in "
        f"{retry_after} seconds, or slow the calling loop down."
    )
    return refusals.render(
        prose,
        refusals.Refusal(
            code=refusals.RATE_LIMITED,
            scope=scope,
            limit=limit,
            limit_unit=refusals.CALLS_PER_MINUTE,
            retry_after_seconds=retry_after,
        ),
    )


def _slot_timeout_message(pressure: concurrency.Pressure, queue_ms: float) -> str:
    waited = f" after waiting {queue_ms / 1000:.3f} seconds" if queue_ms > 0 else " now"
    return refusals.render(
        f"Error: no concurrency capacity is available{waited} "
        f"(scope {pressure.scope}, limit {pressure.limit}). The call was refused "
        "before its body ran and spent no daily quota. Retry later or reduce "
        "parallel calls; no release time is guaranteed.",
        refusals.Refusal(
            code=refusals.SLOT_TIMEOUT, scope=pressure.scope,
            limit=pressure.limit, limit_unit=refusals.CONCURRENT_CALLS,
        ),
    )


def _rate_refusal_template(tool_name: str, params: dict, scope: str) -> dict:
    """The complete row a coalescing window will write, captured when it opens.

    Everything the row needs, resolved **now**: the owner, both credential ids,
    the denormalised actor triple, the tool, the marker, the scope and the
    bounded arguments. That is what lets a deferred flush read no
    request-scoped context variable and depend on no live credential — by the
    time the tick or the shutdown flush runs, the request is long gone and the
    key may have been deleted, and `write_usage_row`'s existing 23503 recovery
    (clear the foreign keys, keep the `actor_*` columns) is what lands the row
    anyway.

    `duration_ms` and `response_size` are zero because they are meaningless for
    a call that never ran; the pre-body predicate keeps such rows out of the
    latency aggregates regardless.
    """
    # Auth/request pressure belongs to the actual refusal row too, without
    # replacing its real error or creating a synthetic observed request.
    measured = timing.current() or {}
    for key in ("concurrency_shadow", "concurrency_queue"):
        if measured.get(key) is not None:
            params = {**params, key: measured[key]}
    return dict(
        key_id=current_api_key_id.get(),
        oauth_token_id=current_oauth_token_id.get(),
        user_id=current_user_id.get(),
        tool=tool_name,
        # Provenance is captured with the template, so a deferred flush
        # carries the mode and epoch the refusal happened under (#188 D8).
        params=_with_provenance({
            **params,
            "error": _RATE_LIMITED_MARKER,
            _RATE_LIMIT_SCOPE_PARAM: scope,
        }),
        duration_ms=0,
        response_size=0,
        **_actor_columns(),
    )


def _argument_too_long_error(name: str, length: int, cap: int) -> str:
    """The over-long-argument refusal. **Never echoes the argument.**

    Quoting it back would be the #149 discipline broken by the very screen that
    exists to enforce it — and an 8 KB argument quoted into a tool result is 8
    KB of the caller's context spent on repeating what it just sent. The
    setting is named so an operator reading the agent's transcript knows what
    they would change.
    """
    setting = _CHAR_CAP_SETTING_NAMES.get(name)
    named = f" ({setting})" if setting else ""
    prose = (
        f"Error: argument '{name}' is {length} characters, above the limit of "
        f"{cap}{named}. The call was refused before it ran and the argument is "
        "not echoed back. Send a shorter one."
    )
    return refusals.render(
        prose,
        # No retry interval: re-sending the same argument fails identically,
        # however long the caller waits. What fixes it is a shorter argument.
        refusals.Refusal(
            code=refusals.ARGUMENT_TOO_LONG,
            scope="argument",
            limit=cap,
            limit_unit=refusals.CHARACTERS,
        ),
    )


def _first_over_long_argument(bound, caps: dict[str, int]) -> tuple[str, int] | None:
    """`(name, length)` of the first argument over its declared cap, or None."""
    for name, cap in caps.items():
        value = bound.arguments.get(name)
        if isinstance(value, str) and len(value) > cap:
            return name, len(value)
    return None


#: Structured results that carry their outcome privately (`_body_outcome`).
#: The task tools' two are appended where they are defined, at the end of
#: this module.
_TYPED_OUTCOME_RESULTS: tuple = (ReadNoteResult, ReadNotesResult, FetchPageResult)


def _tracked(
    tool_name: str,
    param_keys: list[str],
    transforms: dict | None = None,
    refusal_result=None,
    write_class: bool = False,
    arg_char_caps: dict[str, int] | None = None,
    resource_class: str | None = None,
):
    """Decorator that times the call and logs it to usage_logs.

    `transforms` maps a parameter name to a function applied before the value
    is logged. It exists for `import_from_url`, whose `url` must be reduced to
    its host: the whole point of the allow-list is that a capability or a URL
    carrying one never reaches `usage_logs`, and "just don't log the URL" would
    lose the one field that makes an import auditable.

    `refusal_result` maps the admission gate's refusal *message* onto the shape
    this particular tool returns. It exists for `read_note`, which declares a
    structured output type (#149): a bare string from a tool FastMCP validates
    against an output schema is not an in-band error, it is a protocol error —
    the agent sees a transport failure instead of "you have no vault". Tools
    that return strings leave it None and get the message unchanged. It maps
    *every* pre-body refusal, not just the vault one — the unencodable-argument
    screen and the quota gate (#162) reach the same branch, so a structured
    tool refuses over quota in its own shape rather than by breaking the wire
    format.

    `write_class` charges a tool to the per-principal **write** bucket (the
    write budget) in addition to the general one. Two groups carry it. Every
    tool that changes vault bytes — the five note tools, `write_file`,
    `delete_file`, `import_from_url`, the fork's `move_file` and
    `delete_folder`, and the three task writers — because those are the calls
    that amplify into the next indexer pass. And the fork's four agent-ledger
    writers, which change no vault byte but write primary data an agent acts
    on (docs/architecture/agent-ledger.md). `PUT /transfer/upload` writes vault bytes without being a
    tool call at all and consumes the same bucket at redemption, in
    `src/transfer/routes.py`; bounding only the tools would leave the write
    rate escapable by minting capabilities and redeeming them.

    `arg_char_caps` maps an argument name to the longest string this tool will
    accept for it, refused **pre-body** — before the embedding call, the
    `tsquery` parse, any search statement and the quota gate. Declarative and
    beside the unencodable-argument screen on purpose: a generic argument
    screen already lives there, and auditing each interpolation one at a time
    is how the #149 class stayed open for two audit rounds.

    **The gate order is L2 → L3 → L4 → L5 → slots → L6 → body** — general bucket,
    write bucket, vault admission, the two argument screens, concurrency, daily quota, and
    only then the tool. The buckets are first because they are the only gate
    that is pure arithmetic; the quota stays **last** because it is the only
    gate that consumes something durable, and nothing durable may be spent by a
    call that does not run.

    `resource_class` declares a class for internal test tools; registered tools
    use concurrency.TOOL_CLASSES and cannot override that closed mapping.
    """
    transforms = transforms or {}
    arg_char_caps = arg_char_caps or {}

    def decorator(fn):
        sig = inspect.signature(fn)

        @wraps(fn)
        async def wrapper(*args, **kwargs):
            start = time.monotonic()
            # The decorator owns the per-phase timing holder: a fresh dict per
            # call, reset in `finally`. That is what makes cross-call
            # attribution impossible — an early return or an exception leaves
            # measured phases at their measured value, and the *next* call in
            # the same task starts from empty rather than inheriting them.
            token = timing.begin()
            # The tool's name, for the helpers reached from inside its body
            # that must name it without growing a parameter — `_require_write`
            # above all (#192). Same lifecycle as the timing holder, reset in
            # the same `finally`.
            name_token = _current_tool_name.set(tool_name)

            def named_params() -> dict:
                """The row's named arguments, truncated. No outcome markers.

                Resolved by NAME via the wrapped signature so that a non-logged
                positional argument between logged ones cannot shift the
                mapping (positional zipping silently mislabelled params once).
                `transforms` reduces a value before it is logged (e.g. an
                import URL to its host) so no capability leaks.

                Both outcome paths build the row from this, so the failed call
                and the successful one carry the same arguments.
                """
                try:
                    bound = sig.bind(*args, **kwargs)
                    bound.apply_defaults()
                    params = {
                        key: transforms.get(key, lambda v: v)(bound.arguments[key])
                        for key in param_keys
                        if key in bound.arguments
                    }
                except TypeError:
                    params = {}
                return _truncate_params(params)

            # Whether this call writes its own `usage_logs` row. False for
            # exactly one case: a rate refusal folded into an already-open
            # coalescing window, where the whole point is that it issues no
            # statement of any kind. Its count lands on the next row that key
            # writes, or on the tick / shutdown flush.
            log_row = True
            slot_lease = None
            try:
                refusal = None
                extra: dict = {}
                controller = concurrency.get_controller()
                mode = controller.mode
                # The middleware's transport observations (#188 D4): zero-wait
                # would-refuses in shadow, waits and overruns in queue. They
                # annotate this call's own row and never replace its outcome.
                transport_observations = (
                    concurrency.request_observations.get()
                    if mode in ("shadow", "queue") else ()
                )
                configured_wait_ms = controller.configured_wait_ms()
                if mode == "shadow":
                    if shadow := concurrency.shadow_metadata(
                            transport_observations,
                            configured_wait_ms=configured_wait_ms):
                        timing.record("concurrency_shadow", shadow)
                elif mode == "queue":
                    if queued := concurrency.queue_metadata(transport_observations):
                        timing.record("concurrency_queue", queued)
                if mode in ("queue", "enforce"):
                    timing.record("transport_queue_ms", current_transport_queue_ms.get())

                # ── L2 and L3: the two per-principal token buckets, the first
                # gates in the decorator (design D3).
                #
                # First because they are the only gate that is pure arithmetic
                # — one dictionary lookup and some floats, no statement, no
                # session checkout, no lock and no `await` between the read and
                # the write — so the flood we most want to shed is shed before
                # anything touches a cache, an argument tree or the database.
                #
                # Above the vault gate, deliberately: a rate-refused call never
                # resolves a vault root, and it reveals nothing about the vault
                # by not doing so, because its content depends only on the
                # caller's own request rate.
                #
                # A token is not a quota slot. A token refills, so spending one
                # on a call a later gate refuses is correct — the refusal is
                # itself work. The daily quota keeps its #162 position as the
                # last pre-body gate, so a call refused here consumes no daily
                # slot.
                bucket = _bucket_admission(write_class)
                if bucket is not None:
                    scope, retry_after = bucket
                    refusal = _rate_limited_message(scope, retry_after)
                    security_events.emit(
                        "tool_refused_rate_limited",
                        subject=_security_subject(),
                        tool=tool_name,
                        reason=scope,
                        limit=rate_limits.bucket_limit(scope),
                        user_id=current_user_id.get(),
                        key_id=current_api_key_id.get(),
                        oauth_token_id=current_oauth_token_id.get(),
                    )
                    # Recorded through the coalescer, because a rate refusal
                    # arrives at the caller's *arrival* rate — precisely the
                    # rate nothing else bounds — so an uncoalesced row would
                    # make "generate database writes" the cheapest thing an
                    # agent could do. The template is built only when a window
                    # opens or rolls over.
                    def refusal_template():
                        # Guarded for the telemetry tail's reason: a
                        # `transforms` entry that raises on the value it was
                        # given must not turn a *refusal* into an exception.
                        # A row with no arguments is a worse row; a refusal
                        # that became a traceback is a worse bug.
                        try:
                            params = named_params()
                        except Exception:  # noqa: BLE001 - never fail a refusal
                            params = {}
                        return _rate_refusal_template(tool_name, params, scope)

                    planned = rate_limits.record_rate_refusal(
                        current_principal.get(),
                        tool_name,
                        _RATE_LIMITED_MARKER,
                        scope,
                        refusal_template,
                    )
                    # **The coalescer owns every `rate_limited` row**, this one
                    # included, and it writes them all from the template it
                    # captured. Two reasons, and the second is the one that was
                    # a bug: one code path builds every such row, immediate and
                    # deferred alike, so the deferred one is not the only path
                    # anybody has checked — and the write is *acknowledged*, so
                    # a row that does not land puts its whole weight
                    # (`1 + suppressed`) back into the window instead of
                    # vanishing between an advanced counter and a failed
                    # insert. The decorator's own tail therefore writes nothing
                    # here.
                    log_row = False
                    if planned is not None:
                        await rate_limits.write_planned_row(planned)

                if refusal is None:
                    # L4 — admission gate: a caller with no resolvable vault
                    # root never reaches the tool body, including the DB-only
                    # ones. The refusal is still logged, like any other tool
                    # error.
                    refusal = _vault_admission_error()
                    # **The refusal names its own marker.** The gate has four
                    # reasons now — no assignment, and the three vault-root
                    # quarantine reasons (#199) — and each is a different fact
                    # an operator acts on differently, so each gets its own
                    # value in `usage_logs.params["error"]`. A plain `str` is
                    # the no-assignment refusal, which keeps the historical
                    # default and keeps a monkeypatched gate returning a bare
                    # message working.
                    extra = (
                        {"error": getattr(refusal, "marker", _NO_VAULT_MARKER)}
                        if refusal is not None
                        else {}
                    )
                screened = None
                if refusal is None:
                    # L5a — second admission gate, same altitude: an argument
                    # that cannot be encoded as UTF-8 never reaches a tool
                    # body, where quoting it back into an error message would
                    # make the MCP layer's serialization raise.
                    try:
                        screened = sig.bind(*args, **kwargs)
                        screened.apply_defaults()
                    except TypeError:
                        screened = None
                    offender = (
                        None if screened is None
                        else _first_unencodable_argument(screened)
                    )
                    if offender is not None:
                        refusal = _unencodable_argument_error(offender)
                        extra = {"error": _UNENCODABLE_ARG_MARKER}
                if refusal is None and arg_char_caps and screened is not None:
                    # L5b — the declarative argument length cap, beside the
                    # screen above and for the same reason: before the tool
                    # body, so before the embedding-provider call, before the
                    # `tsquery` parse, before any search or quota statement,
                    # and before the value is interpolated into a
                    # server-authored string.
                    #
                    # **Not coalesced**, unlike the rate refusals: this gate
                    # sits *below* the general bucket, so a principal can
                    # produce at most `MCP_RATE_LIMIT_PER_MINUTE` of these a
                    # minute — the same bound an admitted call's row already
                    # has. A second mechanism would buy nothing.
                    over_long = _first_over_long_argument(screened, arg_char_caps)
                    if over_long is not None:
                        name, length = over_long
                        refusal = _argument_too_long_error(
                            name, length, arg_char_caps[name]
                        )
                        extra = {"error": _ARGUMENT_TOO_LONG_MARKER}
                if refusal is None:
                    # All tool dimensions are admitted together before quota,
                    # with one bounded wait and no held database connection.
                    principal = current_principal.get()
                    if principal is not None:
                        admission = await controller.tool(
                            tool_name, current_user_id.get(), principal,
                            resource_class=resource_class,
                        )
                        # The lease is held through quota, the body and the
                        # telemetry tail, and released in the outer `finally`
                        # (D5: the lease stays held through telemetry).
                        slot_lease = admission.lease
                        if mode != "off":
                            timing.record("queue_ms", admission.queue_ms)
                        if mode == "shadow":
                            shadow = concurrency.shadow_metadata(
                                (*transport_observations, admission.pressure),
                                configured_wait_ms=configured_wait_ms,
                            )
                            if shadow is not None:
                                timing.record("concurrency_shadow", shadow)
                        elif mode == "queue":
                            # An ordinary wait or an overrun. An overrun is a
                            # grant: it takes no `slot_timeout` path and goes
                            # on to the quota gate exactly like any other call
                            # (D7); the annotation never changes its outcome.
                            queued = concurrency.queue_metadata(
                                (*transport_observations, admission.observation))
                            if queued is not None:
                                timing.record("concurrency_queue", queued)
                        if not admission.admitted:
                            pressure = admission.pressure
                            refusal = _slot_timeout_message(pressure, admission.queue_ms)
                            def slot_template():
                                try:
                                    params = named_params()
                                except Exception:
                                    params = {}
                                row = _rate_refusal_template(tool_name, params, pressure.scope)
                                row["params"].pop(_RATE_LIMIT_SCOPE_PARAM, None)
                                row["params"].update(
                                    error=refusals.SLOT_TIMEOUT,
                                    concurrency_scope=pressure.scope,
                                    queue_ms=admission.queue_ms,
                                )
                                return row
                            planned = rate_limits.record_rate_refusal(
                                principal, tool_name, refusals.SLOT_TIMEOUT,
                                pressure.scope, slot_template,
                            )
                            log_row = False
                            if planned is not None:
                                await rate_limits.write_planned_row(planned)
                if refusal is None:
                    # L6 — the last admission gate (#162), deliberately after
                    # every other one: a call refused for having no vault or for
                    # an unencodable argument must consume no quota, because
                    # its body was never going to run. This one *does* consume
                    # — the increment commits before the body starts, so an
                    # admitted call that later raises has still spent its slot,
                    # and a refusal never increments at all.
                    #
                    # Only an API-key caller with a non-null limit reaches a
                    # database statement here; for everyone else this is two
                    # ContextVar reads.
                    over_quota = await _quota_admission_error()
                    if over_quota is not None:
                        refusal = over_quota
                        # The one marker in `params` that is a JSON boolean
                        # rather than an `error` string. `usage_stats` reads it
                        # as `(params->>'over_quota')::boolean` with no guard,
                        # so `True` is the only value that may ever be written.
                        extra = {_OVER_QUOTA_MARKER: True}
                if refusal is not None:
                    result = refusal if refusal_result is None else refusal_result(refusal)
                else:
                    # **The only guarded expression** (design D5). The handler
                    # wraps the body call and nothing else: not the three
                    # admission gates above it — a database fault inside the
                    # quota gate is not a tool failure, and `quotas.admit`
                    # already logs and re-raises it deliberately — and not the
                    # telemetry below it, because reporting a completed
                    # `edit_note` as `tool_exception` because `_log_usage`
                    # failed *after* the bytes landed is precisely the silently
                    # wrong record this change exists to prevent.
                    #
                    # `Exception`, never `BaseException`: `asyncio.CancelledError`
                    # is a `BaseException` in 3.8+, and a client disconnect or a
                    # shutdown must not be recorded as a tool failure or write a
                    # row.
                    try:
                        # The body-boundary write gate (#358, design D2): for a
                        # tool in the one write-required registry — the same
                        # object `tools/list` filters on — the read-only check
                        # runs here, after every admission gate and exactly
                        # where the body would start, so tokens and the quota
                        # slot are spent as before and the refusal is the
                        # body's own (same marker, event and outcome). Looked
                        # up per call, so the registry is the live source. The
                        # in-body `_require_write()` calls stay as defence in
                        # depth.
                        gate = (
                            _require_write()
                            if tool_name in tool_permissions.WRITE_REQUIRED_TOOLS
                            and tool_name not in _STRUCTURED_WRITE_REFUSERS
                            else None
                        )
                        result = gate if gate is not None else await fn(*args, **kwargs)
                    except Exception as exc:
                        # Guarded: a `transforms` entry that raises on a value
                        # the body already choked on must not become the
                        # exception the caller sees. A row with no arguments is
                        # a worse row; a masked failure is a worse bug.
                        try:
                            failed = named_params()
                            failed.update(timing.current() or {})
                        except Exception:  # noqa: BLE001 - never mask `exc`
                            failed = {}
                        # Merged over the top: a body that recorded
                        # `related_source_not_found` and *then* raised is
                        # logged as `tool_exception`, because the exception is
                        # the outcome.
                        failed["error"] = _TOOL_EXCEPTION_MARKER
                        failed["error_type"] = type(exc).__name__
                        await _record_tool_failure(
                            tool_name,
                            exc,
                            int((time.monotonic() - start) * 1000),
                            failed,
                        )
                        # Bare, so the SDK still produces its error result over
                        # the *original* traceback. It re-raises `exc` even when
                        # the audit above swallowed a cancellation of its own.
                        raise
                # From here the body has COMPLETED. Nothing below may write
                # `_TOOL_EXCEPTION_MARKER` — and nothing below may fail the
                # call either. Keeping the tail outside the exception
                # classifier stops a failed audit being *reported* as a tool
                # failure (design D5); it did not stop a failed audit
                # **being** one. `named_params()` runs the tools' `transforms`,
                # `_response_size` serialises the result, and `_log_usage`
                # takes a pooled connection: any of the three can raise after
                # `edit_note` has already written the bytes, and the caller
                # then sees an error for a write that stood. So the tail is
                # best-effort and response-neutral — the completed result is
                # returned either way, and the bookkeeping failure is recorded
                # as itself.
                #
                # `Exception`, not `BaseException`: a cancellation here is a
                # client that went away or a shutdown, and it must keep
                # unwinding rather than be swallowed into a returned result.
                try:
                    duration_ms = int((time.monotonic() - start) * 1000)
                    logged = named_params()
                    logged.update(extra)
                    # Whatever the service measured. Absent for tools that
                    # measure nothing, so `params` keeps its current shape.
                    logged.update(timing.current() or {})
                    # Only the terminal typed body result decides this outcome.
                    # A plain string, even one quoting a sentinel, is content.
                    body_outcome = (
                        result if isinstance(result, BodyOutcome)
                        else result._body_outcome
                        if isinstance(result, _TYPED_OUTCOME_RESULTS)
                        else None
                    ) if refusal is None else None
                    if body_outcome is not None:
                        logged["error"] = body_outcome.marker
                        logged["body_outcome"] = body_outcome.disposition
                        # Generic observation failure must not suppress the
                        # usage row or alter a completed publication's result.
                        try:
                            security_events.emit(
                                "tool_body_outcome",
                                subject=_security_subject(),
                                tool=tool_name,
                                reason=body_outcome.marker,
                                outcome=body_outcome.disposition,
                                user_id=current_user_id.get(),
                                key_id=current_api_key_id.get(),
                                oauth_token_id=current_oauth_token_id.get(),
                            )
                        except Exception:
                            pass
                    if log_row:
                        await _log_usage(
                            tool_name, logged, duration_ms, _response_size(result)
                        )
                except Exception as tail_exc:  # noqa: BLE001 - see above
                    # Class only, and structurally distinct from
                    # `tool_exception`: an operator filtering for failed tool
                    # calls must not find a call that succeeded. The exception's
                    # own text is withheld because a `transforms` or
                    # serialisation failure quotes the arguments or the result,
                    # which are note content and vault paths (design D2).
                    try:
                        security_events.emit(
                            "tool_telemetry_failed",
                            subject=_security_subject(),
                            tool=tool_name,
                            error_type=type(tail_exc).__name__,
                        )
                    except Exception:
                        pass
                return result
            finally:
                if slot_lease is not None:
                    slot_lease.release()
                timing.clear(token)
                _current_tool_name.reset(name_token)

        # Structural marker. `tests/test_issue_66_*` asserts that every tool
        # registered on the MCP server delegates to something carrying it, so
        # "the admission gate is inherited by construction" is checked rather
        # than asserted.
        wrapper.__tracked_tool__ = tool_name
        wrapper.__concurrency_class__ = resource_class or concurrency.TOOL_CLASSES.get(tool_name)
        # Read by `production_write_bucket_tools()` (#343): the write-bucket
        # membership, stamped on the wrapper rather than collected into a
        # module-level set. The first design had the decorator append to a
        # global `WRITE_BUCKET_TOOLS`; Codex's spec review (round 1, MAJOR)
        # pointed out that test modules decorate probes with
        # `_tracked(write_class=True)` at import, so that set would carry
        # `write_probe` / `rate_probe_write` and depend on collection order.
        wrapper.__write_class__ = write_class
        return wrapper
    return decorator


#: Fork: write tools with a structured result, whose bodies refuse a
#: read-only caller in their own result shape as their first step
#: (`_task_write_parameters`, `_ledger_write_gate`). The body-boundary gate
#: would hand them a plain `BodyOutcome`, which their callers cannot read; they
#: stay in `WRITE_REQUIRED_TOOLS`, so a read-only grant still does not list them.
_STRUCTURED_WRITE_REFUSERS = frozenset({
    "create_task", "edit_task", "set_task_status", "move_task",
    "ledger_add", "ledger_update", "ledger_digest_edit", "ledger_topic_edit",
})


def production_write_bucket_tools() -> frozenset[str]:
    """The names of the tools this module registers with ``write_class=True``.

    This is the write-bucket set as the code defines it, derived for
    `tests/test_issue_343_tool_metadata.py`, which reconciles the published
    `readOnlyHint` annotations against it rather than against a list kept
    in the test. Only callables that are attributes of *this* module and whose
    `__module__` is this module count — `functools.wraps` copies the
    implementation's module onto the wrapper — so a probe a test module
    decorates with `_tracked(write_class=True)` (``write_probe`` in
    `tests/test_concurrency_provenance.py`, ``rate_probe_write`` in
    `tests/test_mcp_rate_limits.py`), or one it decorates under a production
    tool's name, is never enumerated. It consults nothing registered on the MCP
    server; the test cross-checks the result against the registry and against
    `concurrency.TOOL_CLASSES`.
    """
    module = sys.modules[__name__]
    names: set[str] = set()
    for value in vars(module).values():
        if getattr(value, "__module__", None) != __name__:
            continue
        tool_name = getattr(value, "__tracked_tool__", None)
        if tool_name and getattr(value, "__write_class__", False):
            names.add(tool_name)
    return frozenset(names)


# The tool this impl backs is registered as `keyword_search` (server.py takes
# the function name), so that is what `usage_logs.tool` must record — the old
# "search_notes" named a tool no client was ever offered, which made the audit
# trail unsearchable in both directions (#78).
@_tracked(
    "keyword_search",
    ["query", "folder", "limit", "tags", "frontmatter", "include_private"],
    arg_char_caps={"query": MAX_SEARCH_QUERY_CHARS},
)
async def search_notes_impl(
    query: str,
    folder: str | None = None,
    limit: int = 20,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    include_private: bool = False,
) -> str:
    """Full-text keyword search across vault notes."""
    limit = _clamp_limit(limit)
    uid = current_user_id.get()
    counts: dict = {}
    async with async_session() as session:
        results = await full_text_search(
            session,
            query,
            folder=folder,
            limit=limit,
            tags=tags,
            frontmatter=frontmatter,
            user_id=uid,
            hide_private=not include_private,
            counts=counts,
        )
    hidden = _private_hidden_suffix(counts)
    if counts.get("stop_words_only"):
        return (f"'{query}' holds only words the keyword index leaves out (stop words such as `it` or `the`), so "
                "nothing was searched. Add a more specific word, or use `semantic_search`.")
    if not results:
        return f"No results for '{query}'" + hidden
    return render_keyword_results(query, results, full_page=len(results) >= limit) + hidden


def _private_hidden_suffix(counts: dict) -> str:
    """The last line of a search that left private notes out, or nothing (P98)."""
    hidden = counts.get("private_hidden", 0)
    if hidden:
        # An empty page isn't "the vault doesn't hold it" then: the search analytics read this.
        timing.record("private_hidden", int(hidden))
    return "\n\n" + private_folders.hidden_line(hidden) if hidden else ""


async def _enter_keyword_generation(session) -> None:
    """The two statements every keyword-vector writer opens with (#344, D6):
    the index generation lock — before any row lock, the documented order —
    and the keyword fingerprint re-read under it, which raises on a mismatch.
    `move_note`'s metadata transaction calls this first, because the title it
    rewrites is inside the vector. A module-level seam so the offline move
    tests, which script a fake session by statement order, can stand it down;
    the real behaviour is pinned on PostgreSQL in
    `tests/integration/test_keyword_ranking_pg.py`.
    """
    from src.services.index_state import acquire_generation_lock
    from src.services.indexer import (  # local: avoids a cycle
        _assert_fts_generation_current,
    )

    await acquire_generation_lock(session)
    await _assert_fts_generation_current(session)


_LINE_BREAKS_AND_SPACE_RE = re.compile(r"\s+")


def _one_line(value: str) -> str:
    """Note-controlled text rendered as exactly one line (Codex C-2).

    `ts_headline` keeps the excerpt's newlines and markdown, so a note body
    holding `\n- **Forged Note** (`x.md`) — rank: 1.000 …` would otherwise
    print a line indistinguishable from a server-authored result row. Every
    run of whitespace — `\r`, `\n`, U+2028/U+2029, tabs — becomes one space;
    nothing else is changed, so the text is still not cut or marked.
    """
    return _LINE_BREAKS_AND_SPACE_RE.sub(" ", value).strip()


def render_keyword_results(query: str, results: list[dict], *, full_page: bool = False) -> str:
    """The `keyword_search` text form (#344, design D4).

    A `full_page` holds the best matches and there may be more, so its header
    says so rather than give the page's size as what was found.

    The header carries the `all` and `any` counts and the count of rows
    without a stored excerpt **always, including zero** (#200's rule: an
    absent token is not evidence of absence), plus `snippets: first N` when
    the page is longer than the snippet cap. Per row, `match`, `matched_in`
    and `terms` ride the first line; the second line is `snippet:` (the
    highlighted fragments, `«»`) or `head:` (the excerpt's leading words, when
    the excerpt held no highlight — a title/alias match, or a match beyond the
    stored excerpt). A row with no stored excerpt has no second line and is
    counted; a row beyond the cap carries neither; a row whose stored excerpt
    is empty (a note with no body) has no second line and is not counted. The
    snippet is a note-controlled field: never cut or marked by the server,
    and rendered on one line (whitespace runs, line breaks included, become
    one space) so a note cannot forge a result row. `matched_in` names the
    parts — `title` (title or aliases), `tags`, `body` — that alone match,
    comma-joined; a split match names its first minimal combination
    (`title+tags`, `title+body`, `tags+body`, else `title+tags+body`), and a
    tags-only or split match renders `head:` (tags are not in the excerpt,
    #391). `rank` is
    rendered with three significant digits, not three decimals (#380): a
    body-only cover under the default weights is on the order of 1e-4, which
    `.3f` printed as `0.000` beside an `any` row's `2.66` — seven apparent
    ties under one apparent strong hit.
    """
    cap = settings.keyword_snippet_rows
    all_count = sum(1 for r in results if r.get("match") == "all")
    any_count = len(results) - all_count
    computed = [r for r in results if "has_excerpt" in r]
    no_excerpt = sum(1 for r in computed if not r["has_excerpt"])
    header = (
        f"{'The first' if full_page else 'Found'} {len(results)} results for '{query}' — "
        f"all terms: {all_count}, any term: {any_count} — without excerpt: {no_excerpt}"
    )
    if full_page:
        header += " — page full, more may match (" + (
            "raise `limit`" if len(results) < _MAX_QUERY_RESULTS else "`limit` goes no higher, so narrow the query") + ")"
    if cap == 0:
        header += " — snippets: off"
    elif len(results) > cap:
        header += f" — snippets: first {cap}"
    lines = [header + ":\n"]
    for r in results:
        tags_str = f" [{', '.join(r['tags'])}]" if r.get("tags") else ""
        line = (
            f"- **{r['title']}** (`{r['path']}`){tags_str} — rank: {r['rank']:.3g}"
            f" — match: {r.get('match', 'all')}"
        )
        if r.get("matched_in"):
            line += f" — matched_in: {','.join(r['matched_in'])}"
        terms = r.get("matched_terms")
        if terms:
            line += f" — terms: {terms[0]}/{terms[1]}"
        lines.append(line + _open_note_url.text_suffix(r["path"]))
        # Three states, decided by identity, never truthiness (#391, Codex r1
        # m1): a snippet; a computed head (a string — the empty string for a
        # note with no body, which renders no line and is not a missing
        # excerpt); or nothing computed (`None`: beyond the cap, or a NULL
        # excerpt, counted in the header).
        snippet, head = r.get("snippet"), r.get("head")
        if snippet is not None:
            lines.append(f"  snippet: {_one_line(snippet)}")
        elif head is not None and head != "":
            lines.append(f"  head: {_one_line(head)}")
    if no_excerpt:
        lines.append(
            f"\n**{no_excerpt} of these notes {'has' if no_excerpt == 1 else 'have'} "
            "no stored excerpt yet** (indexed before this version), so no snippet "
            "is shown for them; ranking is unaffected. One run of "
            "`make rebuild-tsvectors` (or the Kubernetes rebuild Job) stores one "
            "for every note."
        )
    return "\n".join(lines)


def _window(body: str, offset: int, limit: int) -> tuple[str, int | None]:
    """Slice `body` to a window. Returns `(chunk, next_offset)`.

    `next_offset` is None when the window reached the end of `body`.
    """
    start = max(0, offset)
    chunk = body[start:start + limit]
    end = start + len(chunk)
    return chunk, (end if end < len(body) else None)


# How much of a caller-supplied section selector may be quoted back inside a
# server-authored notice or error. The selector is an argument, not note text,
# but it is unbounded, and the response requirement is that error and notice
# strings interpolate only bounded values (#149).
_NOTICE_SELECTOR_MAX = 256


def _bounded(text: str, limit: int) -> str:
    """Cut `text` to `limit` characters. No marker — see below.

    **Only ever applied to server-authored prose** (`error`, `notice`, and the
    caller-supplied selector they quote). Note-controlled *fields* are never cut
    at all: they are dropped whole, because a shortened or marked value inside
    one is indistinguishable from note content, which is the forgery class #149
    exists to end. A marker is left off here too, for the same reason — the
    selector a message quotes is caller text sitting inside server text.
    """
    return text if len(text) <= limit else text[:limit]


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _scalar_safe(text: str) -> str:
    """Server-authored prose, guaranteed UTF-8-encodable.

    The one place a replacement character is acceptable. `error` and `notice`
    are server prose, not note-controlled fields, so substituting U+FFFD for an
    unpaired surrogate cannot be mistaken for content — and the alternative is
    `pydantic_core` refusing to serialize the response at all, which turns an
    in-band error into a protocol error. Every known route to an unencodable
    interpolation is already closed upstream (the path and the selector are
    refused at admission, in both tools); this catches the next one.

    It substitutes explicitly rather than via `encode(errors="replace")`, which
    despite the name emits ASCII `?` on the encode side — indistinguishable from
    a question mark the caller actually sent, in a message a human is meant to
    read.
    """
    if is_encodable(text):
        return text
    return _SURROGATE_RE.sub("\ufffd", text)


def _origin_label(section: str | None) -> str:
    """What a notice or error calls the thing being read."""
    if section is None:
        return "note"
    return f"section '{_bounded(section, _NOTICE_SELECTOR_MAX)}'"


def _truncation_lines(
    path: str,
    section: str | None,
    offset: int,
    shown_to: int,
    total: int,
    next_offset: int | None,
) -> list[str]:
    """What was shown and the call that reads on: the opening of every read notice."""
    origin = _origin_label(section)
    parts = [
        f"This {origin} is truncated, so it shows characters {offset:,}–{shown_to:,} of {total:,}."
    ]
    if next_offset is not None:
        call = f'read_note(path="{path}"'
        if section is not None:
            call += f', section="{_bounded(section, _NOTICE_SELECTOR_MAX)}"'
        call += f", offset={next_offset})"
        parts.append(f"Continue with `{call}`.")
    return parts


def _read_notice(
    path: str,
    section: str | None,
    offset: int,
    shown_to: int,
    total: int,
    next_offset: int | None,
    outline,
) -> str:
    """The server-authored prose beside a truncated read's truncation fields.

    Truncation itself is *data* now (`truncated`, `offset`, `next_offset`,
    `total_chars`, and the outline object); this string is the guidance an
    agent acts on, and it is the single producer of the narrowing guidance the
    note-read spec requires to name only registered tools. Every value it
    interpolates is bounded: `path` by `MAX_PATH_CHARS` at admission, the
    selector by `_NOTICE_SELECTOR_MAX`, the rest are integers.
    """
    parts = _truncation_lines(path, section, offset, shown_to, total, next_offset)

    if section is None:
        if outline is not None and outline.entries:
            parts.append(
                "This note's sections are listed in the outline field, each with "
                "the ordinal that addresses it. Read one directly with "
                f'`read_note(path="{path}", section="<heading>")`, or by ordinal '
                '(`section="#7"`). A bare `#N` always selects by position, so it '
                "stays reliable when titles repeat."
            )
            if outline.truncated:
                listed = len(outline.entries)
                parts.append(
                    f"The outline lists {listed:,} of {listed + (outline.omitted or 0):,} "
                    "sections; the ones it left out are counted in its own "
                    "omission fields rather than left silent."
                )
        elif outline is not None:
            parts.append(
                "This note has sections, but not one outline entry fits the "
                "response budget, so the outline carries only its truncation "
                "marker."
            )
        parts.append(
            "You can also narrow the request with `keyword_search` instead of "
            "reading the whole note."
        )
    return "\n\n".join(parts)


def _read_note_refusal(message: str) -> ReadNoteResult:
    """The admission gate's refusal, in the shape this tool declares.

    `read_note` declares a structured output schema, so the gate cannot
    hand back a bare string: FastMCP would fail output validation and the agent
    would see a protocol error where the contract promises an in-band one. The
    path is deliberately NOT echoed — the gate runs before any validation, so
    the argument is unbounded, and this response's whole discipline is that
    nothing unbounded is interpolated.
    """
    return ReadNoteResult(error=message)


@_tracked(
    "read_note",
    ["path", "section", "offset", "limit"],
    refusal_result=_read_note_refusal,
)
async def read_note_impl(
    path: str,
    section: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> ReadNoteResult:
    """Read a note by its vault-relative path, capped to a context-safe size.

    Returns a **structured result**, not a rendered string: metadata and note
    content sit in separate fields, so nothing a note contains can change which
    field anything else appears in (#149 — the previous envelope was forgeable
    by a note's own frontmatter, twice reproduced).

    - `content` — whole-note reads: the body with a valid frontmatter block
      stripped, which is what `edit_note(path, content)` full replacement
      accepts, but **only** when the read is complete and unwindowed
      (`offset=0`, `truncated` false). Section reads: the section's **body
      only**, byte-exact input for `edit_note(path, content, section=…)`.
    - `heading` — section reads: the matched heading line, no terminator. It is
      NOT part of `content`, and a section write must not be sent it.
    - `frontmatter_yaml` — the block's YAML source, authoritative, and
      LF-normalized rather than byte-exact (a CRLF block's terminators come
      back as LF, the same declared residual `content` carries; `edit_note`
      still reattaches the original block byte-identically). `frontmatter` is a
      best-effort JSON view beside it and can be absent — with the reason in
      `metadata_omissions` — because dates, non-string keys, recursive aliases
      and unpaired-surrogate escapes have no faithful JSON form. Mutate
      frontmatter through `set_frontmatter` or the raw block, never by
      round-tripping the view.
    - `metadata_omissions` — every metadata field this response dropped, and
      why. Nothing is signalled inside a note-controlled field.
    - `content_hash` — the **whole file's** digest,
      `sha256:<64 lowercase hex>`, from the same read that built this response
      (never a second one, which could describe different bytes). It is the
      whole file's for a section read and a truncated read alike, so the token
      means one thing wherever it came from, and it is **not** a hash of
      `content`: a note with frontmatter or CRLF terminators has a digest the
      returned text cannot reproduce. Hand it to a write tool as
      `expected_hash` to bind the write to the bytes this read saw.

    The content comes back with LF line endings; `edit_note` writes text with
    the note's own most common ending, so a round trip of a CRLF (or lone-CR)
    note is byte-identical too, unless the note mixes endings.

    There is no textual procedure for recovering content from this response,
    and none is needed: the field is the recovery.
    """
    uid = current_user_id.get()
    # `limit` lowers the CONTENT window (and, as it always has, the outline's
    # own budget). The metadata budget is the server cap: `limit` is documented
    # as bounding what content comes back, and letting `limit=1` silently drop
    # a note's title and tags would make a cheap probe useless.
    metadata_budget = settings.max_read_response_chars
    cap = settings.max_read_response_chars

    # Error precedence, in this order and no other: path resolution first, then
    # parameter validation, then section resolution. Exactly one error comes
    # back, and no content-bearing field rides with it.
    # The disk read and the parsing off the event loop, as in `read_notes`.
    note = await asyncio.to_thread(_read_note_file, path, uid, metadata_budget)
    if isinstance(note, ReadNoteResult):
        return note

    if limit is not None:
        if limit < 1:
            return _read_note_error(
                path, _body_refusal(f"read_note: limit must be >= 1 (got {limit}).", "invalid_argument"), metadata_budget
            )
        cap = min(limit, cap)
    if offset < 0:
        return _read_note_error(
            path, _body_refusal(f"read_note: offset must be >= 0 (got {offset}).", "invalid_argument"), metadata_budget
        )
    return await asyncio.to_thread(
        _note_result, note, path, section, offset, cap, metadata_budget, with_outline=True)


def _read_note_error(path: str, message: BodyOutcome, metadata_budget: int) -> ReadNoteResult:
    """One note's error result: the refusal, bounded, naming the path asked for."""
    # `_scalar_safe` is the last line of defence, not the first: the path
    # and the selector are both refused at admission when they carry an
    # unpaired surrogate, precisely so no error message has to quote one.
    # It stays because an error string that cannot be serialized is a
    # protocol error, and this function is the only place every one of them
    # passes through.
    # Sanitize before truncation: escaping a surrogate expands its prose.
    # Reserve the authoritative machine line, never truncate it away.
    sentinel_budget = len(refusals.sentinel_line(message.refusal)) + 1
    prose = _bounded(_scalar_safe(message.prose), metadata_budget - sentinel_budget)
    outcome = message.with_prose(prose)
    result = ReadNoteResult(error=str(outcome))
    result._body_outcome = outcome
    # An over-long or unencodable path is refused before it is echoed
    # anywhere; every other error names the path the caller asked for,
    # exactly.
    if len(path) <= MAX_PATH_CHARS and is_encodable(path):
        result.path = path
    return result


def _read_note_file(path: str, uid: int | None, metadata_budget: int) -> dict | ReadNoteResult:
    """`read_file`'s note, or the error result for a path that does not resolve."""
    try:
        return read_file(path, user_id=uid)
    except FileNotFoundError:
        return _read_note_error(path, _body_refusal(f"Note not found: {path}", "not_found"), metadata_budget)
    except ValueError as e:
        return _read_note_error(path, _path_refusal(e), metadata_budget)


def _note_result(
    note: dict,
    path: str,
    section: str | None,
    offset: int,
    cap: int,
    metadata_budget: int,
    *,
    with_outline: bool,
) -> ReadNoteResult:
    """Build one note's read from `read_file`'s single read of it.

    `cap` bounds `content` (and the outline, when there is one); every
    metadata field shares `metadata_budget`. `read_notes` passes each note its
    share of the response cap and no outline: a caller who wants a note's
    sections reads that note with `read_note`.
    """
    content = note["content"]
    heading: str | None = None
    body = content
    if section is not None:
        parts, err = extract_section_parts(content, section)
        if err is not None:
            return _read_note_error(path, _body_refusal(err, "selector_unresolved"), metadata_budget)
        heading, body = parts

    total = len(body)
    chunk, next_offset = _window(body, offset, cap)
    if not chunk and offset > 0:
        # Empty content at offset 0 is a successful read of an empty section;
        # only a *continuation* offset can run off the end.
        if offset == total:
            return _read_note_error(
                path,
                _body_refusal(f"read_note: offset {offset:,} is exactly the end of "
                f"{_origin_label(section)} in {path} ({total:,} chars) — the "
                "whole selection has been read, there is nothing further.", "read_window_unavailable"),
                metadata_budget,
            )
        return _read_note_error(
            path,
            _body_refusal(f"read_note: offset {offset:,} is past the end of "
            f"{_origin_label(section)} in {path} ({total:,} chars).", "read_window_unavailable"),
            metadata_budget,
        )

    truncated = offset > 0 or next_offset is not None
    view, view_omission, view_coercions = frontmatter_view(note["frontmatter"])
    result = ReadNoteResult(
        path=note["path"],
        # From `read_file`'s single read of the note's bytes — the same bytes
        # every field beside it was derived from. A second open here could
        # hash a different file than the one this response describes, which is
        # worse than no hash at all (#149's D3, #205's D6). Set for every
        # successful read: whole-note, section, windowed and truncated alike,
        # and always the whole file's.
        content_hash=note["content_hash"],
        open_url=_open_note_url.open_note_url(note["path"]),
        title=note["title"],
        tags=list(note["tags"]) or None,
        frontmatter_yaml=note["frontmatter_yaml"],
        frontmatter=view,
        heading=heading,
        content=chunk,
        truncated=truncated,
        offset=offset,
        next_offset=next_offset,
        total_chars=total,
    )
    if truncated:
        shown_to = min(offset, total) + len(chunk)
        # `_scalar_safe` on the notice as well as the error. Nothing can reach
        # it today — the path and the selector it interpolates are both refused
        # at admission — but "cannot happen today" is the reasoning that kept
        # this class open for two audit rounds, and the guard is one call.
        if with_outline:
            # The outline is a whole-note affordance: a caller who named a section
            # has already chosen, and does not need the others listed.
            if section is None:
                result.outline = build_outline(content, cap)
            result.notice = _scalar_safe(_read_notice(
                note["path"], section, offset, shown_to, total, next_offset, result.outline,
            ))
        else:
            # `read_notes`: the cut-off note carries its own warning, where the
            # agent decides what to do with this content, rather than the
            # description every call reads (owner, 2026-11-18; ledger C145).
            result.notice = _scalar_safe("\n\n".join(
                _truncation_lines(note["path"], section, offset, shown_to, total, next_offset)
                + [_CUT_OFF_WRITE_BACK]
            ))
    # Values that would not render are reported BEFORE the budget runs, so
    # `metadata_omissions` reads in decision order and the budget never spends
    # room on a field that is about to be dropped anyway.
    carried = [] if view_omission is None else [view_omission]
    carried += screen_unrenderable(result, note["lossy_metadata"])
    # Coercions go in beside the omissions and are filtered against what
    # survives the budget: a retained-but-altered value is a different fact
    # from a dropped one, and the two lists never carry each other's entries
    # (#154, design D10).
    apply_metadata_budget(result, carried, metadata_budget, view_coercions)
    return result


#: A full replacement written from a cut-off note's `content` would replace
#: the whole note with that part: the destructive write the round-trip rules
#: exist to prevent (vault-tools.md, #149).
_CUT_OFF_WRITE_BACK = (
    "Don't write this note's `content` back with `edit_note` before reading "
    "the rest, because it would replace the whole note with this part."
)


def _read_notes_refusal(message: str) -> ReadNotesResult:
    """The admission gate's refusal, in the shape `read_notes` declares (no paths echoed)."""
    return ReadNotesResult(error=message)


def share_budget(lengths: list[int], budget: int) -> list[int]:
    """Split `budget` between notes of these lengths: equal shares, and what a
    short note does not use goes to the others.

    Shortest first: each note takes what it needs, up to an equal share of what
    is left, so a share never shrinks as the loop goes on.
    """
    shares = [0] * len(lengths)
    left = budget
    remaining = len(lengths)
    for i in sorted(range(len(lengths)), key=lambda i: lengths[i]):
        shares[i] = min(lengths[i], left // remaining)
        left -= shares[i]
        remaining -= 1
    return shares


def share_budget_keeping_whole(lengths: list[int], whole: list[bool], budget: int, whole_budget: int) -> list[int]:
    """`share_budget`, but the notes marked `whole` first get all they need.

    When they fit in `budget` together, the other notes share what is left.
    When they don't, they share `whole_budget` among themselves (`share_budget`)
    and the others get nothing: a plugin marks a note whole because a part of
    it misleads (a rule note read in part is followed in part, ledger F261).
    """
    kept = [i for i, w in enumerate(whole) if w]
    others = [i for i, w in enumerate(whole) if not w]
    shares = [0] * len(lengths)
    need = sum(lengths[i] for i in kept)
    if need <= budget:
        room = budget - need
        for i in kept:
            shares[i] = lengths[i]
    else:
        room = 0
        for i, share in zip(kept, share_budget([lengths[i] for i in kept], whole_budget)):
            shares[i] = share
    for i, share in zip(others, share_budget([lengths[i] for i in others], room)):
        shares[i] = share
    return shares


def _gave_way_line(kept_paths: list[str]) -> str:
    """Why a note `read_notes` didn't keep whole was cut: it gave its room to the ones it did."""
    names = ", ".join(f"`{_bounded(p, _NOTICE_SELECTOR_MAX)}`" for p in kept_paths)
    return (
        f"This note was cut to leave room for the notes this call is asked to return whole ({names}), "
        "because the notes of one call share one response, and those come first. This is expected, "
        "not an error; read the rest with `read_note`, as below."
    )


def _read_notes_files(paths: list[str], uid: int | None,
                      metadata_budget: int) -> tuple[list[dict | ReadNoteResult], dict[str, str]]:
    """The notes' reads, and the paths the plugins want whole with their notice lines (`plugins.read_whole`)."""
    return [_read_note_file(path, uid, metadata_budget) for path in paths], _plugins.read_whole(tuple(paths), uid)


@_tracked(
    "read_notes",
    ["paths"],
    # Twenty paths of up to 1,024 characters each would land whole in
    # `usage_logs.params`; the search tools' bound on logged paths applies.
    transforms={"paths": timing.fit_result_paths},
    refusal_result=_read_notes_refusal,
)
async def read_notes_impl(paths: list[str]) -> ReadNotesResult:
    """Read up to `READ_NOTES_MAX_PATHS` whole notes in one call (ledger Q127).

    Each note is built exactly as a whole-note `read_note` builds it, from one
    read of its bytes, so every round-trip rule holds per note: `content` is
    full-replacement input only when that note's `truncated` is false. The
    notes share the response cap: `content` by `share_budget`, the metadata
    fields by an equal split, and there is no outline, so the whole response
    stays within what one `read_note` may return. A path that fails gets its
    own error; the call is refused only for a bad `paths` list, and logged as
    failed when no path could be read.
    """
    uid = current_user_id.get()
    cap = settings.max_read_response_chars
    if not paths or len(paths) > READ_NOTES_MAX_PATHS:
        outcome = _body_refusal(
            f"read_notes: give 1 to {READ_NOTES_MAX_PATHS} paths (got {len(paths)}).",
            "invalid_argument",
        )
        result = ReadNotesResult(error=str(outcome))
        result._body_outcome = outcome
        return result

    metadata_budget = cap // len(paths)
    # Up to twenty file reads: off the event loop, in one hop.
    reads, whole = await asyncio.to_thread(_read_notes_files, paths, uid, metadata_budget)
    lengths = [0 if isinstance(r, ReadNoteResult) else len(r["content"]) for r in reads]
    keep = [path in whole and not isinstance(r, ReadNoteResult) for path, r in zip(paths, reads)]
    shares = share_budget_keeping_whole(lengths, keep, cap, settings.read_notes_whole_max_chars or cap)
    notes = [
        r if isinstance(r, ReadNoteResult)
        # An empty note's share is 0, and so is a note's that the whole notes left no room for;
        # `_window` needs a positive one, and the note's notice says it was cut.
        else _note_result(r, path, None, 0, max(shares[i], 1), metadata_budget, with_outline=False)
        for i, (path, r) in enumerate(zip(paths, reads))
    ]
    kept_paths = [path for path, kept in zip(paths, keep) if kept]
    for path, note, kept in zip(paths, notes, keep):
        if kept and note.truncated:
            # Still cut: the plugin's line says what reading part of this note costs, ahead of how to go on.
            note.notice = _scalar_safe(f"{whole[path]}\n\n{note.notice}")
        elif kept_paths and note.truncated:
            # Without the reason, a short note cut to a few characters beside two long whole ones reads as a bug.
            note.notice = _scalar_safe(f"{_gave_way_line(kept_paths)}\n\n{note.notice}")
    result = ReadNotesResult(notes=notes)
    if all(note.error is not None for note in notes):
        # Nothing was read: the call's outcome is the first note's refusal, so
        # the usage row records a failed call rather than a successful empty one.
        result._body_outcome = notes[0]._body_outcome
    return result



# ── `since` / `until` / `order_by` / `cursor` on the two listings (#351, D8) ──

_NOTE_ORDERS = {"mtime": "modified", "content_changed": "changed"}
NOTE_CURSOR_VERSION = 1
NOTE_CURSOR_MAX_CHARS = 8192
_NOTE_WINDOW_CHAR_CAPS = {
    "since": change_feed.MAX_BOUND_CHARS,
    "until": change_feed.MAX_BOUND_CHARS,
    "order_by": 32,
    "cursor": NOTE_CURSOR_MAX_CHARS,
}


class _NoteWindowRefused(Exception):
    def __init__(self, prose: str):
        super().__init__(prose)
        self.prose = prose


def _note_window_requested(since, until, order_by, cursor) -> bool:
    """Whether the call used any of the four #351 parameters. A call that used
    none issues the pre-#351 statement and returns its exact bytes."""
    return any(v is not None for v in (since, until, order_by, cursor))


def _note_filters_digest(folder, tags, frontmatter, since, until) -> str:
    """`f`: the call's normalised filters (`limit` and `order_by` excluded —
    the order is its own field)."""
    normalised = json.dumps(
        {
            "folder": folder or "",
            "tags": sorted(set(tags or [])),
            "frontmatter": frontmatter or {},
            "since": since.isoformat() if since else "",
            "until": until.isoformat() if until else "",
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]


def encode_note_cursor(*, order: str, time_us: int, path: str, filters: str,
                       owner: str) -> str:
    """The `more: cursor=` token: list-tasks' envelope (`_b64url` over compact
    JSON) and its owner discriminator, carrying the keyset of the last row."""
    payload = {"v": NOTE_CURSOR_VERSION, "o": order, "t": time_us, "p": path,
               "f": filters, "w": owner}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _b64url(raw.encode("utf-8"))


def decode_note_cursor(token: str, *, order: str, filters: str, owner: str) -> tuple[int, str]:
    """`(time_us, path)` of a valid cursor for exactly this call; raises
    `_NoteWindowRefused` on any mismatch (version, order, filters, owner) or
    on a token that does not decode."""
    foreign = _NoteWindowRefused(
        "cursor does not belong to this query (other filters, another order, "
        "another owner, or not a cursor this server issued); start without one."
    )
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token or ""):
            raise ValueError("alphabet")
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise foreign from None
    if not isinstance(payload, dict) or set(payload) != {"v", "o", "t", "p", "f", "w"}:
        raise foreign
    v, o, t, p, f, w = (payload[k] for k in ("v", "o", "t", "p", "f", "w"))
    if type(v) is not int or v != NOTE_CURSOR_VERSION:
        raise foreign
    if o != order or f != filters or w != owner:
        raise foreign
    if type(t) is not int or not -(2**62) < t < 2**62:
        raise foreign
    if (not isinstance(p, str) or not p or len(p) > MAX_PATH_CHARS
            or "\x00" in p or not is_encodable(p)):
        raise foreign
    return t, p


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _to_us(value: datetime) -> int:
    delta = value - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _from_us(value: int) -> datetime:
    from datetime import timedelta

    return _EPOCH + timedelta(microseconds=value)


async def _note_window(tool, columns, *, folder, tags, frontmatter, since, until,
                       order_by, cursor, limit, uid):
    """The bounded listing: `order_by`'s column DESC, `file_path` ASC, bounds
    on that column (NULL excluded), keyset continuation
    `col < t OR (col = t AND file_path > p)`, and a `limit + 1` fetch."""
    from sqlalchemy import and_, or_, select
    from src.models.db import NoteMetadata

    order = "mtime" if order_by is None else order_by
    if order not in _NOTE_ORDERS:
        raise _NoteWindowRefused(
            f"{tool}: `order_by` must be \"mtime\" or \"content_changed\", "
            f"not {str(order_by)[:32]!r}."
        )
    try:
        lo, hi = change_feed.parse_window(since, until, tool=tool)
    except change_feed.BoundError as e:
        raise _NoteWindowRefused(str(e)) from None
    filters = _note_filters_digest(folder, tags, frontmatter, lo, hi)
    owner = _task_owner_discriminator(uid)
    col = (NoteMetadata.modified_at if order == "mtime"
           else NoteMetadata.content_changed_at)
    stmt = select(*columns, col.label("window_time")).where(col.is_not(None))
    stmt = apply_note_filters(stmt, folder=folder, tags=tags,
                              frontmatter=frontmatter, user_id=uid)
    if lo is not None:
        stmt = stmt.where(col >= lo)
    if hi is not None:
        stmt = stmt.where(col < hi)
    if cursor is not None:
        t_us, p = decode_note_cursor(cursor, order=order, filters=filters, owner=owner)
        t = _from_us(t_us)
        stmt = stmt.where(or_(col < t, and_(col == t, NoteMetadata.file_path > p)))
    stmt = stmt.order_by(col.desc(), NoteMetadata.file_path.asc()).limit(limit + 1)
    async with async_session() as session:
        rows = (await session.execute(stmt)).all()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = encode_note_cursor(
            order=order, time_us=_to_us(last.window_time), path=last.file_path,
            filters=filters, owner=owner,
        )
    return SimpleNamespace(rows=rows, next_cursor=next_cursor,
                           label=_NOTE_ORDERS[order])


def _list_notes_description_column() -> tuple:
    """The column `list_notes` adds for `LIST_NOTES_DESCRIPTION_FIELD`: the
    field's JSONB value from the indexed frontmatter, or nothing when unset."""
    field = settings.list_notes_description_field
    if not field:
        return ()
    from src.models.db import NoteMetadata

    return (NoteMetadata.frontmatter[field].label("description"),)


def _list_notes_description_suffix(row, described: tuple) -> str:
    """` — description: "…"` for a note whose field holds a string; nothing
    otherwise, and nothing for a note in a private folder."""
    if not described or private_folders.is_private(row.file_path):
        return ""
    text_ = note_description.one_line(row.description)
    return f" — description: {note_description.render(text_)}" if text_ else ""


@_tracked(
    "list_notes",
    ["folder", "limit", "tags", "frontmatter", "since", "until", "order_by", "cursor"],
    arg_char_caps=_NOTE_WINDOW_CHAR_CAPS,
)
async def list_notes_impl(
    folder: str = "",
    limit: int = 50,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    since: str | None = None,
    until: str | None = None,
    order_by: str | None = None,
    cursor: str | None = None,
) -> str:
    """List notes in a vault folder, sourced from the index."""
    from sqlalchemy import select
    from src.models.db import NoteMetadata

    limit = _clamp_limit(limit)
    uid = current_user_id.get()
    # Fork: with `LIST_NOTES_DESCRIPTION_FIELD` set, each line carries that
    # frontmatter field; unset, the statements and bytes are as before.
    described = _list_notes_description_column()
    if _note_window_requested(since, until, order_by, cursor):
        # #351, D8: any new parameter switches to the bounded, keyset-paged
        # path. A call with none of them keeps today's statement and bytes.
        try:
            window = await _note_window(
                "list_notes",
                (NoteMetadata.file_path, NoteMetadata.file_size, *described),
                folder=folder or None, tags=tags, frontmatter=frontmatter,
                since=since, until=until, order_by=order_by, cursor=cursor,
                limit=limit, uid=uid,
            )
        except _NoteWindowRefused as refused:
            return _body_refusal(refused.prose, "invalid_argument")
        if not window.rows:
            return f"No markdown files in '{folder or '/'}' in that window"
        lines = [f"Found {len(window.rows)} notes in '{folder or '/'}' "
                 f"(by {window.label} time):\n"]
        for n in window.rows:
            mod = n.window_time.astimezone(timezone.utc).strftime("%Y-%m-%d")
            lines.append(f"- `{n.file_path}` ({n.file_size or 0:,}B, {window.label} {mod})"
                         f"{_list_notes_description_suffix(n, described)}")
        if window.next_cursor:
            lines.append(f"\nmore: cursor={window.next_cursor}")
        return "\n".join(lines)
    async with async_session() as session:
        # Only the columns the listing renders (#280, D6); `file_path` breaks
        # exact `modified_at` ties so membership and order at the LIMIT no
        # longer depend on the plan.
        stmt = select(
            NoteMetadata.file_path, NoteMetadata.file_size, NoteMetadata.modified_at, *described
        ).order_by(NoteMetadata.modified_at.desc(), NoteMetadata.file_path.asc())
        stmt = apply_note_filters(
            stmt, folder=folder or None, tags=tags, frontmatter=frontmatter, user_id=uid
        )
        notes, total = await _page_and_total(session, stmt, limit)

    if not notes:
        return f"No markdown files in '{folder or '/'}'"

    lines = [_found(len(notes), total, f"notes in '{folder or '/'}'",
                    instead='give `order_by="mtime"` to page with a cursor')]
    for n in notes:
        if n.modified_at:
            mod = n.modified_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
        else:
            mod = "unknown"
        size = n.file_size or 0
        lines.append(f"- `{n.file_path}` ({size:,}B, modified {mod})"
                     f"{_list_notes_description_suffix(n, described)}{_open_note_url.text_suffix(n.file_path)}")
    return "\n".join(lines)


@_tracked("get_tags", ["limit"])
async def get_tags_impl(limit: int = 50) -> str:
    """List all tags with counts."""
    from sqlalchemy import func, select
    from src.models.db import NoteMetadata

    limit = _clamp_limit(limit)
    uid = current_user_id.get()
    async with async_session() as session:
        tag_query = select(
            func.unnest(NoteMetadata.tags).label("tag"),
            func.count().label("count"),
        )
        # Total mapping: an ownerless call counts the NULL-owned rows' tags
        # and nobody else's. A named user's private tag vocabulary is exactly
        # the kind of thing this used to hand over wholesale (#127).
        tag_query = tag_query.where(_note_owner_predicate(uid))
        result = await session.execute(
            tag_query.group_by("tag")
            .order_by(func.count().desc())
            .limit(limit)
        )
        rows = result.fetchall()

    if not rows:
        return "No tags found"

    lines = [f"Top {len(rows)} tags:\n"]
    for row in rows:
        lines.append(f"- #{row.tag} ({row.count})")
    return "\n".join(lines)


@_tracked(
    "get_recent",
    ["limit", "folder", "tags", "frontmatter", "since", "until", "order_by", "cursor"],
    arg_char_caps=_NOTE_WINDOW_CHAR_CAPS,
)
async def get_recent_impl(
    limit: int = 20,
    folder: str | None = None,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    since: str | None = None,
    until: str | None = None,
    order_by: str | None = None,
    cursor: str | None = None,
) -> str:
    """Recently modified notes."""
    from sqlalchemy import select
    from src.models.db import NoteMetadata

    limit = _clamp_limit(limit)
    uid = current_user_id.get()
    if _note_window_requested(since, until, order_by, cursor):
        try:
            window = await _note_window(
                "get_recent",
                (NoteMetadata.file_path, NoteMetadata.title, NoteMetadata.tags),
                folder=folder, tags=tags, frontmatter=frontmatter,
                since=since, until=until, order_by=order_by, cursor=cursor,
                limit=limit, uid=uid,
            )
        except _NoteWindowRefused as refused:
            return _body_refusal(refused.prose, "invalid_argument")
        if not window.rows:
            return "No recent notes found in that window"
        heading = "modified" if window.label == "modified" else "content-changed"
        lines = [f"Last {len(window.rows)} {heading} notes:\n"]
        for n in window.rows:
            when = n.window_time.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            tags_str = f" [{', '.join(n.tags)}]" if n.tags else ""
            lines.append(f"- `{n.file_path}` — {n.title}{tags_str} ({window.label} {when})")
        if window.next_cursor:
            lines.append(f"\nmore: cursor={window.next_cursor}")
        return "\n".join(lines)
    async with async_session() as session:
        # Only the columns the listing renders (#280, D6), with the same
        # `file_path` tie-break as `list_notes`.
        query = select(
            NoteMetadata.file_path,
            NoteMetadata.title,
            NoteMetadata.tags,
            NoteMetadata.modified_at,
        ).order_by(NoteMetadata.modified_at.desc(), NoteMetadata.file_path.asc())
        query = apply_note_filters(
            query, folder=folder, tags=tags, frontmatter=frontmatter, user_id=uid
        )
        query = query.limit(limit)
        result = await session.execute(query)
        notes = result.all()

    if not notes:
        return "No recent notes found"

    lines = [f"Last {len(notes)} modified notes:\n"]
    for n in notes:
        # Explicitly UTC, like `list_notes`, and labelled: a bare HH:MM is read
        # as the reader's local time, which an agent then reports to a person.
        mod = (
            n.modified_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if n.modified_at
            else "unknown"
        )
        tags_str = f" [{', '.join(n.tags)}]" if n.tags else ""
        lines.append(
            f"- `{n.file_path}` — {n.title}{tags_str} (modified {mod})"
            f"{_open_note_url.text_suffix(n.file_path)}"
        )
    return "\n".join(lines)


@_tracked(
    "semantic_search",
    ["query", "limit", "folder", "tags", "frontmatter", "include_private", "rerank"],
    arg_char_caps={"query": MAX_SEARCH_QUERY_CHARS},
)
async def semantic_search_impl(
    query: str,
    limit: int = 15,
    folder: str | None = None,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    include_private: bool = False,
    rerank: bool = False,
) -> str:
    """Vector similarity search over the configured embedding provider's vectors.

    Reports `stale: true` for a note whose stored vectors predate its indexed
    content, and **withholds that row's preview** rather than quoting text the
    note no longer has (#200); `embedding_truncated: true` for a note the
    indexer capped at `MAX_CHUNKS_PER_NOTE` chunks (#202). Both counts are on
    the header line whether or not they are zero, for the reason
    `get_links`'s `truncated` is: an absent token is not evidence of absence.
    """
    limit = _clamp_limit(limit, _MAX_SEMANTIC_RESULTS)
    uid = current_user_id.get()
    counts: dict = {}
    if rerank:
        return await _semantic_search_reranked(
            query, limit, folder, tags, frontmatter, uid, include_private=include_private)
    try:
        async with async_session() as session:
            results = await semantic_search(
                session,
                query,
                limit=limit,
                folder=folder,
                tags=tags,
                frontmatter=frontmatter,
                user_id=uid,
                hide_private=not include_private,
                counts=counts,
            )
            # Same `REPEATABLE READ, READ ONLY` transaction as the vector
            # query, so the transition count describes the index this page
            # was ranked against (#355, D4). Owner-scoped.
            pending = await rechunk_pending_count(session, uid)
    except refusals.ProviderInputTooLarge as exc:
        return _semantic_provider_refusal(exc)
    # #389 (D1): the first row of the ordered, deduplicated candidate list
    # (`results[0]` is the overfetch's first row; the cut to `limit` keeps it).
    confidence = _semantic_confidence(results[0]["similarity"] if results else None)
    conf_token = search_confidence.token(confidence)
    # The legacy page has no character budget, so the hint is unconditional
    # here (D4): it can cost no row. Directly after the header — and after the
    # `index_transition:` line, which `_with_transition` puts after line 0.
    hint = [search_confidence.SEMANTIC_LOW_CONFIDENCE_HINT] if confidence == "low" else []
    hidden = _private_hidden_suffix(counts)
    if not results:
        return "\n".join(_with_transition(
            [f"No semantic results for '{_header_scalar(query)}' (embeddings may still be "
             f"building) — {conf_token}", *hint],
            pending,
        )) + hidden
    stale_count = sum(1 for r in results if r["stale"])
    truncated_count = sum(1 for r in results if r["embedding_truncated"])
    header = (
        f"Found {len(results)} semantic matches for '{_header_scalar(query)}' — "
        f"{stale_count} stale, {truncated_count} truncated — {conf_token}:"
    )
    lines = [header, hint[0] + "\n"] if hint else [header + "\n"]
    for r in results:
        tags_str = f" [{', '.join(r['tags'])}]" if r.get("tags") else ""
        lines.append(
            f"- **{r['title']}** (`{r['path']}`){tags_str} — "
            f"similarity: {r['similarity']:.3f}"
            f"{_degradation_suffix(r['stale'], r['embedding_truncated'])}"
            f"{_open_note_url.text_suffix(r['path'])}"
            f"{_section_locator(r.get('section'))}"
        )
        # `chunk` is `None` for a stale row — the service withholds it there,
        # so no caller can obtain the superseded text at all. The substitute is
        # a notice and **never the note's current leading text**: that is a
        # different span from the one that matched, presented where the
        # matching span goes, which is a fabricated excerpt and worse than
        # none.
        if r["chunk"] is None:
            lines.append(f"  > {_STALE_PREVIEW_NOTICE}")
        else:
            lines.append(f"  > {_preview_line(r['chunk'], 200)}...")
    lines.extend(_degradation_footer(stale_count, truncated_count))
    return "\n".join(_with_transition(lines, pending)) + hidden


async def _semantic_search_reranked(query, limit, folder, tags, frontmatter, uid, *,
                                    include_private: bool = False):
    """`semantic_search(rerank=true)` (#367, D4–D11). The candidates come
    from the shared `semantic_candidates` service inside the session; the
    session is **closed** before the rerank exchange (no pooled connection is
    held during it); the page is rendered in the quoted-object encoding on
    success and on every fallback alike."""
    counts: dict = {}
    try:
        async with async_session() as session:
            found = await semantic_candidates(
                session,
                query,
                limit=limit,
                folder=folder,
                tags=tags,
                frontmatter=frontmatter,
                user_id=uid,
                hide_private=not include_private,
                counts=counts,
            )
            # The same snapshot as the vector query (#355, D4), owner-scoped,
            # read before the session closes and the rerank hop begins.
            pending = await rechunk_pending_count(session, uid)
    except refusals.ProviderInputTooLarge as exc:
        # Nothing was searched, so there is no reason code and no candidate
        # count; the row still says the page was not reranked (verifier V4),
        # beside the refusal's own `provider_input_rejected` marker.
        timing.record("reranked", False)
        return _semantic_provider_refusal(exc)
    candidates = found.rows
    # #389 (D1, D6): taken from the candidate list before rerank, so
    # `rerank=true` and `rerank=false` carry the same value.
    confidence = _semantic_confidence(candidates[0]["similarity"] if candidates else None)
    # #402 (rerank-documents D1–D4): per-chunk documents, every candidate's
    # primary first, the per-note maximum; the winning chunk's preview and
    # locator on a reranked row.
    groups = rerank_service.semantic_document_groups(candidates)
    outcome = await rerank_service.rerank_groups(query, [[d.text for d in g] for g in groups])
    if outcome.reranked:
        candidates = [
            _semantic_winner_row(r, g[b]) if b > 0 else r
            for r, g, b in zip(candidates, groups, outcome.best)
        ]
    page = [candidates[i] for i in outcome.order][:limit]
    scores = [outcome.scores[i] for i in outcome.order][:limit] if outcome.reranked else None
    # The private-folder line (P98) is reserved in the response budget, as
    # on hybrid's page (`_hybrid_response`).
    hidden = _private_hidden_suffix(counts)
    rendered, paths = render_semantic_rerank_results(
        query, page, outcome, scores=scores, pending=pending, confidence=confidence,
        budget=settings.max_read_response_chars - len(hidden))
    _record_rerank(outcome)
    timing.record_results(paths)
    return rendered + hidden


def _record_confidence(confidence: str, top_similarity: float | None) -> None:
    """#389 (D7): on every page of both tools, whatever the threshold —
    `confidence`, and `top_similarity` (three decimals) when a candidate
    existed. Neither is an `error` marker; a refusal records neither."""
    timing.record("confidence", confidence)
    if top_similarity is not None:
        timing.record("top_similarity", round(float(top_similarity), 3))


def _semantic_confidence(top_similarity: float | None) -> str:
    """`semantic_search`'s token (#389, D1): no keyword arm, so
    `keyword_all` is 0. Records the usage keys as a side effect."""
    value = search_confidence.confidence(
        0, top_similarity, settings.search_low_confidence_similarity)
    _record_confidence(value, top_similarity)
    return value


def _semantic_winner_row(r: dict, doc) -> dict:
    """#402 (D4): a reranked `semantic_search` row whose winning document is a
    non-primary chunk shows that chunk's preview and locator — its recorded
    section, or none (never the primary's). Every other field is kept."""
    if doc.chunk is None:
        return r
    return {
        **r,
        "chunk": doc.chunk["chunk_text"],
        "chunk_index": doc.chunk["chunk_index"],
        "section": doc.chunk["section"],
    }


def _record_rerank(outcome) -> None:
    """D10: the rerank keys on the usage row. `reranked: false` is not an
    error marker — the call returned an honest, labelled page."""
    timing.record("reranked", outcome.reranked)
    if not outcome.reranked:
        timing.record("rerank_reason", outcome.reason)
    if outcome.ms is not None:
        timing.record("rerank_ms", int(outcome.ms))
    timing.record("rerank_candidates", outcome.candidates)
    # #402: the documents allocated (≤ RERANK_MAX_DOCUMENTS).
    timing.record("rerank_documents", outcome.documents)


def _semantic_provider_refusal(exc: refusals.ProviderInputTooLarge):
    """The `argument_too_long` refusal for a query the provider rejected,
    on both `semantic_search` paths (no rerank token: nothing was searched)."""
    # The provider refused the input against **its own** token limit,
    # which `MAX_SEARCH_QUERY_CHARS` cannot promise: 8,192 characters of a
    # densely-tokenizing script still exceed it. The caller sees the same
    # `argument_too_long` code it would have seen from the character cap,
    # carrying the provider's stated reason, so there is one actionable
    # failure mode for "the query was too large" rather than a raw
    # provider error.
    #
    # **The marker is different, and post-body.** This branch is reached
    # only after the body ran, resolved a vault and made a network round
    # trip, so `provider_input_rejected` stays out of the pre-body refusal
    # predicate: enumerating it would drop a real provider round trip out
    # of the latency percentiles. The caller-facing code and the
    # operator-facing marker answer different questions and are permitted
    # to differ — here they do.
    return BodyOutcome(
        "Error: the embedding provider refused this query as too large "
        f"for its own input limit: {exc.reason} The query is under "
        f"{MAX_SEARCH_QUERY_CHARS} characters, but a character cap cannot "
        "promise a token limit. Send a shorter query.",
        refusals.Refusal(
            code=refusals.ARGUMENT_TOO_LONG,
            scope="provider",
            # **No `limit` and no `limit_unit`.** The limit that actually
            # fired is the provider's, it is a *token* limit, and this
            # server does not know its value — the provider states it in
            # prose or not at all. Quoting `MAX_SEARCH_QUERY_CHARS` here
            # (the previous shape) told a parsing agent that a
            # 8,192-character bound had been exceeded by a query that was
            # under it, which is a machine-readable falsehood: an agent
            # trimming to that number would be refused again, identically.
            # The prose still explains *why* the character cap did not
            # catch it; the payload asserts nothing it cannot support.
            limit=None,
            limit_unit=None,
        ),
        marker=_PROVIDER_INPUT_REJECTED_MARKER,
    )


# ══════════════════════════════════════════════════════════════════════════
# hybrid_search (#354): rendering (D6) and the response bound (D7)
# ══════════════════════════════════════════════════════════════════════════
#
# Every note-controlled value (title, path, each tag, the preview) and the
# echoed query is a JSON string literal under the `get_changes` rule
# (`change_feed.quote`), inside a fixed-key object that always ends with the
# `preview` literal. The object therefore always ends with an unescaped `"}`,
# which no literal can contain, and every server-authored field follows the
# separator `"} — `. A note can forge neither a row (no literal holds a line
# break) nor a field on its own row (no note text is outside quotes).
#
# Every length below is a **rendered** length — after escaping, where a
# control character costs six and `"` or `\` two — and no cut ever splits an
# escape or adds a character inside a literal; a cut is stated only by a
# server label.

HYBRID_QUERY_ECHO_MAX = 64
HYBRID_CUT_MIN = 40
HYBRID_CUT_KEEP_WHOLE = 45
HYBRID_CHUNK_PREVIEW_CHARS = 200
HYBRID_KEYWORD_ONLY_FOOTER = (
    "Keyword arm only: the semantic arm was unavailable; see keyword_search."
)
#: The fixed bounds the floor arithmetic (D7) rests on, pinned by the tests.
HYBRID_HEADER_MAX = 405
HYBRID_ROW_STRUCTURE_MAX = 345
HYBRID_FOOTER_MAX = 75
_HYBRID_SEP = " — "


def _hybrid_cap_footer(omitted: int) -> str:
    noun = "result" if omitted == 1 else "results"
    return f"Response cap reached: {omitted} more {noun} omitted; narrow the query."


def _rendered_len(value: str) -> int:
    """The rendered content length of `value` as a literal (quotes excluded)."""
    return len(change_feed.quote(value)) - 2


def _rendered_prefix(value: str, *, at_most: int | None = None,
                     at_least: int | None = None) -> str:
    """A prefix of whole characters of `value`, measured on rendered length:
    the longest one whose rendered content is ≤ `at_most`, or the shortest
    whose rendered content is ≥ `at_least`. Never splits an escape, because
    it never splits a character."""
    total = 0
    for i, ch in enumerate(value):
        width = _rendered_len(ch)
        if at_most is not None and total + width > at_most:
            return value[:i]
        total += width
        if at_least is not None and total >= at_least:
            return value[: i + 1]
    return value


def _hybrid_query_echo(query: str) -> tuple[str, bool]:
    echo = _rendered_prefix(query, at_most=HYBRID_QUERY_ECHO_MAX)
    return change_feed.quote(echo), len(echo) < len(query)


def _hybrid_cut(value: str, *, floor: int = HYBRID_CUT_MIN,
                keep_whole: int = HYBRID_CUT_KEEP_WHOLE) -> tuple[str, bool]:
    """The D7 title/path cut: unchanged when its rendered content is ≤ 45,
    otherwise the shortest whole-character prefix rendering to ≥ 40. A
    `hybrid_search(rerank=true)` page cuts to 20–25 instead (#367, D9)."""
    if _rendered_len(value) <= keep_whole:
        return value, False
    return _rendered_prefix(value, at_least=floor), True


def _hybrid_arms_token(result) -> str:
    if result.arms == hybrid_service.ARMS_BOTH:
        return "arms: both"
    return f"arms: keyword-only (semantic unavailable: {result.semantic_unavailable})"


def _hybrid_preview(r) -> tuple[str, str]:
    """`(preview_kind, preview)`: the arm with the smaller rank supplies it;
    on equal ranks the keyword highlight when there is one, otherwise the
    chunk; the other arm's when the chosen one has none (D6). A stale row's
    chunk is never shown — the semantic arm's preview is then the notice.

    #402 (D4): a reranked row whose winning document is a semantic chunk
    shows that chunk, whatever the arm ranks."""
    if getattr(r, "rerank_chunk_winner", False) and r.chunk is not None:
        chunk = _preview_line(r.chunk, HYBRID_CHUNK_PREVIEW_CHARS)
        return ("chunk", chunk) if chunk else ("none", "")
    kw = None
    if r.snippet:
        kw = ("snippet", r.snippet)
    elif r.head:
        kw = ("head", r.head)
    sem = None
    if r.semantic_rank is not None:
        if r.stale or r.chunk is None:
            sem = ("stale_notice", _STALE_PREVIEW_NOTICE)
        else:
            # One line from the uncut chunk, as the other vector tools
            # (#355, D6); the literal then escapes it again.
            sem = ("chunk", _preview_line(r.chunk, HYBRID_CHUNK_PREVIEW_CHARS))
    kr, sr = r.keyword_rank, r.semantic_rank
    if kr is not None and (sr is None or kr < sr):
        order = [kw, sem]
    elif sr is not None and (kr is None or sr < kr):
        order = [sem, kw]
    else:
        order = [kw if kw and kw[0] == "snippet" else None, sem, kw]
    for choice in order:
        if choice:
            return choice
    return ("none", "")


def _hybrid_server_fields(r, k: int, *, omit_explain: bool = False) -> list[str]:
    fields = [f"score: {r.score:.4g}"]
    if r.semantic_rank is not None:
        fields.append(f"semantic_rank: {r.semantic_rank} (similarity {r.similarity:.3f})")
    else:
        fields.append("semantic_rank: -")
    if r.keyword_rank is not None:
        detail = f"match: {r.match}"
        if r.matched_in:
            detail += f", matched_in: {','.join(r.matched_in)}"
        fields.append(f"keyword_rank: {r.keyword_rank} ({detail})")
    else:
        fields.append("keyword_rank: -")
    terms = [f"1/({k}+{rank})" for rank in (r.semantic_rank, r.keyword_rank)
             if rank is not None]
    if omit_explain:
        # The last rung of the first-row ladder (#389, D5): the terms follow
        # from the row's ranks and the header's `rrf_k`, so nothing is lost.
        fields.append("explain omitted")
    elif len(terms) == 2:
        fields.append(f"explain: {terms[0]} + {terms[1]}")
    elif r.semantic_rank is not None:
        fields.append(f"explain: {terms[0]}, semantic only")
    else:
        fields.append(f"explain: {terms[0]}, keyword only")
    if r.stale:
        fields.append("stale: true")
    if r.embedding_truncated:
        fields.append("embedding_truncated: true")
    return fields


def _hybrid_locator(r) -> list[str]:
    """The semantic arm's section locator as one server field (#355): the
    path is one JSON literal, the `(#N)` after it the server's. Full rows
    only — an abbreviated row drops it and says `section omitted`."""
    loc = _section_locator(r.section)
    return [loc[len(" · "):]] if loc else []


def _object_row_line(*, title: str, path: str, tags: list[str],
                     preview: tuple[str, str], fields: list[str]) -> str:
    """One row: the fixed-key quoted object, `preview` last, then the
    server-authored fields after the separator (#354 D6; reused by
    `semantic_search(rerank=true)`, #367 D9)."""
    q = change_feed.quote
    obj = (
        "{"
        f'"title":{q(title)},"path":{q(path)},'
        f'"tags":[{",".join(q(t) for t in tags)}],'
        f'"preview_kind":{q(preview[0])},"preview":{q(preview[1])}'
        "}"
    )
    return "- " + obj + _HYBRID_SEP + _HYBRID_SEP.join(fields)


def _hybrid_row_line(r, k: int, *, title: str, path: str, tags: list[str],
                     preview: tuple[str, str], labels: list[str],
                     extra: tuple[str, ...] = (), omit_explain: bool = False) -> str:
    return _object_row_line(
        title=title, path=path, tags=tags, preview=preview,
        fields=[*_hybrid_server_fields(r, k, omit_explain=omit_explain), *extra, *labels],
    )


def _hybrid_full_row(r, k: int, extra: tuple[str, ...] = ()) -> str:
    return _hybrid_row_line(
        r, k, title=r.title or "", path=r.path, tags=list(r.tags or []),
        preview=_hybrid_preview(r), labels=_hybrid_locator(r), extra=extra,
    )


def _hybrid_abbreviated_row(r, k: int, room: int, *, extra: tuple[str, ...] = (),
                            cut=_hybrid_cut) -> str:
    """The first row when it does not fit (D7): drop the tags, drop the
    preview, cut the title, cut the path, then the empty omitted forms —
    stopping as soon as it fits. Every step is labelled after the separator,
    and the row ends `abbreviated`."""
    return _abbreviated_row(
        lambda **kw: _hybrid_row_line(r, k, extra=extra, **kw),
        title=r.title or "", path=r.path, tags=list(r.tags or []),
        preview=_hybrid_preview(r), room=room, cut=cut,
        labels=["section omitted"] if _hybrid_locator(r) else [],
        explain_rung=True,
    )


def _abbreviated_row(line_for, *, title: str, path: str, tags: list[str],
                     preview: tuple[str, str], room: int, cut,
                     labels: list[str] | None = None,
                     explain_rung: bool = False) -> str:
    """The abbreviation ladder shared by `hybrid_search` and
    `semantic_search(rerank=true)`; `line_for(title=, path=, tags=, preview=,
    labels=)` renders one candidate line. `labels` are the ones the row
    starts with (`section omitted` when a locator is dropped, #355).
    `explain_rung` (hybrid only, #389 D5) appends a last step after the
    omitted forms: `line_for(..., omit_explain=True)` replaces the row's
    `explain` field by the label `explain omitted`."""
    labels = list(labels or [])
    omit_explain = False

    def line() -> str:
        kw = {"omit_explain": True} if omit_explain else {}
        return line_for(title=title, path=path, tags=tags,
                        preview=preview, labels=[*labels, "abbreviated"], **kw)

    steps = []
    if tags:
        steps.append("tags")
    if preview != ("none", ""):
        steps.append("preview")
    steps += ["title_cut", "path_cut", "title_omit", "path_omit"]
    if explain_rung:
        steps.append("explain_omit")
    for step in steps:
        if step == "tags":
            tags = []
            labels.append("tags omitted")
        elif step == "preview":
            preview = ("none", "")
            labels.append("preview omitted")
        elif step == "title_cut":
            title, was_cut = cut(title)
            if not was_cut:
                continue
            labels.append("title_cut")
        elif step == "path_cut":
            path, was_cut = cut(path)
            if not was_cut:
                continue
            labels.append("path_cut")
        elif step == "title_omit":
            title = ""
            if "title_cut" not in labels:
                labels.append("title_cut")
            labels.append("title omitted")
        elif step == "path_omit":
            path = ""
            if "path_cut" not in labels:
                labels.append("path_cut")
            labels.append("path omitted")
        elif step == "explain_omit":
            omit_explain = True
        if len(line()) <= room:
            break
    return line()


def hybrid_confidence(result) -> "search_confidence.Confidence":
    """The `confidence` value of a hybrid page (#389, D1): the shared rule
    over `keyword_all` and the semantic arm's best similarity, at the
    configured threshold. The same value for `rerank` true and false — both
    inputs are fixed before rerank."""
    return search_confidence.confidence(
        result.keyword_all, getattr(result, "top_similarity", None),
        settings.search_low_confidence_similarity,
    )


def _hybrid_provenance_tokens(query_cut: bool, result, rows,
                              rerank_token: str | None = None,
                              confidence: str | None = None) -> list[str]:
    """The provenance tokens every hybrid response carries, the zero-result
    line included (each stated even when zero): `query_cut` when cut, `arms`,
    the rerank token on a rerank=true call, `confidence` (#389), `rrf_k`,
    `arm_depth`, the per-arm counts, stale/truncated, `without excerpt`,
    `shown`, and the snippet-cap token."""
    keyword_rows = [r for r in rows if r.keyword_rank is not None]
    parts = ["query_cut"] if query_cut else []
    parts.append(_hybrid_arms_token(result))
    if rerank_token is not None:
        # #367 (D9): after `arms:`, on every return path of a rerank=true call.
        parts.append(rerank_token)
    # #389 (D3): after `arms:` and the rerank token, on every page. Base
    # budget, like `arm_depth`: no compaction absorbs it (L14).
    parts.append(search_confidence.token(confidence or hybrid_confidence(result)))
    parts += [
        f"rrf_k: {result.rrf_k}",
        f"arm_depth: keyword {result.keyword_rows}/{hybrid_service.HYBRID_ARM_DEPTH}, "
        f"semantic {result.semantic_chunks}/{hybrid_service.HYBRID_ARM_DEPTH} chunks",
        f"semantic: {result.semantic_rows} notes, keyword: {result.keyword_rows} notes "
        f"(all {result.keyword_all}, any {result.keyword_any}), in both: {result.overlap}",
        f"stale: {sum(1 for r in rows if r.stale)}, "
        f"truncated: {sum(1 for r in rows if r.embedding_truncated)}",
        f"without excerpt: {sum(1 for r in keyword_rows if r.no_excerpt)}",
        f"shown: {len(rows)}",
    ]
    if result.snippet_cap == 0:
        parts.append("snippets: off")
    elif len(keyword_rows) > result.snippet_cap:
        parts.append(f"snippets: first {result.snippet_cap}")
    return parts


def _hybrid_header(q_lit: str, query_cut: bool, result, rows, found: int,
                   rerank_token: str | None = None, confidence: str | None = None) -> str:
    return _HYBRID_SEP.join([
        f"Found {found} hybrid results for {q_lit}",
        *_hybrid_provenance_tokens(query_cut, result, rows, rerank_token, confidence),
    ]) + ":"


def _with_conditional_hint(render, hint: str | None):
    """D4 (#389): `render(hint)` returns `(text, row_lines, paths)`. The page
    is rendered without the hint; when there is one, again with it reserved,
    and the hint is kept only when that rendering shows the same paths in
    the same order with byte-identical row lines. Otherwise it is withdrawn
    **before** the abbreviation ladder or any row drop could change a row:
    the hint never costs a row."""
    text, row_lines, paths = render(None)
    if hint is None:
        return text, paths
    hinted, hinted_lines, hinted_paths = render(hint)
    if hinted_paths == paths and hinted_lines == row_lines:
        return hinted, hinted_paths
    return text, paths


def render_hybrid_results(query: str, result, *, budget: int | None = None,
                          rerank: "rerank_service.RerankOutcome | None" = None,
                          rerank_scores: dict[str, float] | None = None,
                          ) -> tuple[str, list[str]]:
    """The `hybrid_search` text form and the paths it rendered, in order.

    Bounded by `budget` (default `MAX_READ_RESPONSE_CHARS`) on rendered
    length: the header and both footers are reserved, rows are appended in
    fused order while each fits, the first that does not ends the page, and
    later rows are dropped whole. A first row that does not fit is abbreviated
    instead, so the page always makes progress. On a `confidence: low` page
    the hint line is kept only when it costs no row (#389, D4).
    """
    confidence = hybrid_confidence(result)
    hint = (search_confidence.HYBRID_LOW_CONFIDENCE_HINT
            if confidence == "low" else None)
    return _with_conditional_hint(
        lambda h: _render_hybrid_page(query, result, budget=budget, rerank=rerank,
                                      rerank_scores=rerank_scores,
                                      confidence=confidence, hint=h),
        hint,
    )


def _render_hybrid_page(query: str, result, *, budget: int | None,
                        rerank, rerank_scores, confidence: str,
                        hint: str | None) -> tuple[str, list[str], list[str]]:
    """One rendering of the hybrid page, with `hint` reserved and placed
    after the header and the transition line when given. Returns the text,
    the row lines and the paths."""
    limit_chars = settings.max_read_response_chars if budget is None else budget
    q_lit, query_cut = _hybrid_query_echo(query)
    keyword_only = result.arms != hybrid_service.ARMS_BOTH
    # #367 (D9): a rerank=true page carries the token after `arms:`, the
    # rerank_score after hybrid's server fields, the 20–25 cut floor and the
    # `more: true` cap footer. `rerank is None` is today's page, unchanged.
    token = rerank.token if rerank is not None else None
    cut = _hybrid_rerank_cut if rerank is not None else _hybrid_cut
    cap_footer = _rerank_cap_footer if rerank is not None else _hybrid_cap_footer

    def extra(r) -> tuple[str, ...]:
        if rerank_scores is None:
            return ()
        return (_rerank_score_field(rerank_scores[r.path]),)

    # The mixed-generation warning, exactly as the other vector tools give it
    # (#355, D4): directly after the header, only when the semantic arm ran.
    transition = transition_line(getattr(result, "rechunk_pending", 0) or 0)
    if not result.rows:
        # The same provenance tokens as a non-empty header, all at zero where
        # nothing was found: an absent token is not evidence of absence.
        line = _HYBRID_SEP.join([
            f"No hybrid results for {q_lit}",
            *_hybrid_provenance_tokens(query_cut, result, [], token, confidence),
        ])
        if transition:
            line += "\n" + transition
        if hint:
            # After the zero-result line and the transition line, before the
            # keyword-only footer (#389, D4).
            line += "\n" + hint
        if keyword_only:
            line += "\n" + HYBRID_KEYWORD_ONLY_FOOTER
        return line, [], []

    page = result.rows
    k = result.rrf_k
    # Counts over the whole page bound the counts over any prefix of it, so
    # this header is never shorter than the one finally rendered.
    reserved = len(_hybrid_header(q_lit, query_cut, result, page, len(page), token,
                                  confidence))
    if keyword_only:
        reserved += 1 + len(HYBRID_KEYWORD_ONLY_FOOTER)
    if transition:
        reserved += 1 + len(transition)
    if hint:
        reserved += 1 + len(hint)
    reserved += 1 + HYBRID_FOOTER_MAX
    room = limit_chars - reserved
    lines: list[str] = []
    for r in page:
        line = _hybrid_full_row(r, k, extra(r))
        if 1 + len(line) > room:
            break
        lines.append(line)
        room -= 1 + len(line)
    if not lines:
        lines.append(_hybrid_abbreviated_row(page[0], k, room - 1, extra=extra(page[0]),
                                             cut=cut))
    shown = page[: len(lines)]

    out = [_hybrid_header(q_lit, query_cut, result, shown, len(page), token, confidence),
           *([transition] if transition else []), *([hint] if hint else []), *lines]
    if keyword_only:
        out.append(HYBRID_KEYWORD_ONLY_FOOTER)
    omitted = len(page) - len(shown)
    if omitted:
        out.append(cap_footer(omitted))
    return "\n".join(out), lines, [r.path for r in shown]


# ══════════════════════════════════════════════════════════════════════════
# rerank=true rendering (#367, D9)
# ══════════════════════════════════════════════════════════════════════════
#
# Both tools' `rerank=true` responses — reranked and every fallback alike —
# use the quoted-object row encoding above. `rerank=false` keeps each tool's
# own rendering byte for byte. The only rerank-derived text is the header
# token (a closed code or a count) and `rerank_score`, server-formatted from
# a validated finite score, always after the `"} — ` separator.

#: The `hybrid_search(rerank=true)` title/path cut floor (D9): 20–25
#: rendered characters, so the floor sum with the rerank token and
#: `rerank_score` still fits 1,000.
HYBRID_RERANK_CUT_MIN = 20
HYBRID_RERANK_CUT_KEEP_WHOLE = 25
#: Pinned by the tests (D9): the semantic rerank=true header and the
#: abbreviated row's structure at their worst case.
SEMANTIC_RERANK_HEADER_MAX = 199
SEMANTIC_RERANK_ROW_STRUCTURE_MAX = 235
#: The hybrid rerank=true header and structure worst cases (D9).
HYBRID_RERANK_HEADER_MAX = 444
HYBRID_RERANK_ROW_STRUCTURE_MAX = 367


def _hybrid_rerank_cut(value: str) -> tuple[str, bool]:
    return _hybrid_cut(value, floor=HYBRID_RERANK_CUT_MIN,
                       keep_whole=HYBRID_RERANK_CUT_KEEP_WHOLE)


def _rerank_cap_footer(omitted: int) -> str:
    """The rerank=true cap footer: the omitted count and `more: true`, with
    the remedy — neither tool has a cursor (D9, L14). ≤ 75 characters."""
    return f"Response cap: {omitted} omitted — more: true; narrow with limit= or folder=."


def _rerank_score_field(score: float) -> str:
    return f"rerank_score: {score:.4g}"


def _semantic_rerank_preview(r: dict) -> tuple[str, str]:
    """`chunk` (one line of the uncut stored chunk, at most 200 characters,
    by `_preview_line` as on the `rerank=false` page, #355 D6), the stale
    notice (a stale row's chunk is withheld by the service), or `none`."""
    if r["chunk"] is None:
        return ("stale_notice", _STALE_PREVIEW_NOTICE)
    chunk = _preview_line(r["chunk"], HYBRID_CHUNK_PREVIEW_CHARS)
    return ("chunk", chunk) if chunk else ("none", "")


def _semantic_locator(r: dict) -> list[str]:
    """The row's section locator as one server field after the markers, as on
    `hybrid_search` (#355); an abbreviated row drops it with `section
    omitted`."""
    loc = _section_locator(r.get("section"))
    return [loc[len(" · "):]] if loc else []


def _semantic_rerank_fields(r: dict, score: float | None) -> list[str]:
    fields = [f"similarity: {r['similarity']:.3f}"]
    if score is not None:
        fields.append(_rerank_score_field(score))
    if r["stale"]:
        fields.append("stale: true")
    if r["embedding_truncated"]:
        fields.append("embedding_truncated: true")
    return fields


def _semantic_rerank_line(r: dict, score: float | None, *, title: str, path: str,
                          tags: list[str], preview: tuple[str, str],
                          labels: list[str]) -> str:
    return _object_row_line(title=title, path=path, tags=tags, preview=preview,
                            fields=[*_semantic_rerank_fields(r, score), *labels])


def _semantic_rerank_header(q_lit: str, query_cut: bool, rows: list[dict], found: int,
                            token: str, confidence: str = "ok") -> str:
    return _HYBRID_SEP.join([
        f"Found {found} semantic matches for {q_lit}",
        *(["query_cut"] if query_cut else []),
        f"{sum(1 for r in rows if r['stale'])} stale, "
        f"{sum(1 for r in rows if r['embedding_truncated'])} truncated",
        # #389 (D3): after the counts, before the rerank token.
        search_confidence.token(confidence),
        token,
        f"shown: {len(rows)}",
    ]) + ":"


def render_semantic_rerank_results(
    query: str, rows: list[dict], outcome, *, scores: list[float] | None = None,
    budget: int | None = None, pending: int = 0, confidence: str = "ok",
) -> tuple[str, list[str]]:
    """`semantic_search(rerank=true)`: the page `rows` (already in final
    order and truncated to `limit`) in the quoted-object encoding, bounded by
    `budget` (default `MAX_READ_RESPONSE_CHARS`) on rendered length under
    hybrid's rules. `scores[i]` is row `i`'s rerank score, only when the page
    was reranked. `confidence` is computed by the caller from the candidate
    list before rerank (#389, D1); on `low` the semantic hint is kept only
    when it costs no row (D4). Returns the text and the paths rendered, in
    order."""
    hint = (search_confidence.SEMANTIC_LOW_CONFIDENCE_HINT
            if confidence == "low" else None)
    return _with_conditional_hint(
        lambda h: _render_semantic_rerank_page(query, rows, outcome, scores=scores,
                                               budget=budget, pending=pending,
                                               confidence=confidence, hint=h),
        hint,
    )


def _render_semantic_rerank_page(
    query: str, rows: list[dict], outcome, *, scores: list[float] | None,
    budget: int | None, pending: int, confidence: str, hint: str | None,
) -> tuple[str, list[str], list[str]]:
    limit_chars = settings.max_read_response_chars if budget is None else budget
    q_lit, query_cut = _hybrid_query_echo(query)
    token = outcome.token
    # The `index_transition:` line directly after the header, as on the
    # `rerank=false` page (#355, D4), reserved in the budget; the hint
    # (#389) after it.
    transition = transition_line(pending)
    if not rows:
        zero = _HYBRID_SEP.join([
            f"No semantic results for {q_lit} (embeddings may still be building)",
            *(["query_cut"] if query_cut else []),
            "0 stale, 0 truncated",
            search_confidence.token(confidence),
            token,
            "shown: 0",
        ])
        return (zero + ("\n" + transition if transition else "")
                + ("\n" + hint if hint else "")), [], []

    def score_of(i: int) -> float | None:
        return scores[i] if scores is not None else None

    reserved = len(_semantic_rerank_header(q_lit, query_cut, rows, len(rows), token,
                                           confidence))
    if transition:
        reserved += 1 + len(transition)
    if hint:
        reserved += 1 + len(hint)
    reserved += 1 + HYBRID_FOOTER_MAX
    room = limit_chars - reserved
    lines: list[str] = []
    for i, r in enumerate(rows):
        line = _semantic_rerank_line(
            r, score_of(i), title=r["title"] or "", path=r["path"],
            tags=list(r.get("tags") or []), preview=_semantic_rerank_preview(r),
            labels=_semantic_locator(r),
        )
        if 1 + len(line) > room:
            break
        lines.append(line)
        room -= 1 + len(line)
    if not lines:
        first = rows[0]
        lines.append(_abbreviated_row(
            lambda **kw: _semantic_rerank_line(first, score_of(0), **kw),
            title=first["title"] or "", path=first["path"],
            tags=list(first.get("tags") or []), preview=_semantic_rerank_preview(first),
            room=room - 1, cut=_hybrid_cut,
            labels=["section omitted"] if _semantic_locator(first) else [],
        ))
    shown = rows[: len(lines)]
    out = [_semantic_rerank_header(q_lit, query_cut, shown, len(rows), token, confidence),
           *([transition] if transition else []), *([hint] if hint else []), *lines]
    omitted = len(rows) - len(shown)
    if omitted:
        out.append(_rerank_cap_footer(omitted))
    return "\n".join(out), lines, [r["path"] for r in shown]


@_tracked(
    "hybrid_search",
    ["query", "limit", "folder", "tags", "frontmatter", "include_private", "rerank"],
    arg_char_caps={"query": MAX_SEARCH_QUERY_CHARS},
)
async def hybrid_search_impl(
    query: str,
    limit: int = 10,
    folder: str | None = None,
    tags: list[str] | None = None,
    frontmatter: dict | None = None,
    include_private: bool = False,
    rerank: bool = False,
) -> str:
    """Reciprocal rank fusion of the keyword and semantic arms (#354).

    An embedding failure is not a refusal: the service returns the keyword
    arm alone, marked `arms: keyword-only (semantic unavailable: <code>)` on
    every return path and in the usage row, which carries no error marker
    (D4). `result_count` / `result_paths` are the rows actually rendered.
    Without `include_private`, notes in private folders are left out of both
    arms and counted on the last line (fork, P98).
    """
    limit = _clamp_limit(limit, hybrid_service.HYBRID_MAX_LIMIT)
    uid = current_user_id.get()
    if rerank:
        return await _hybrid_search_reranked(query, limit, folder, tags, frontmatter, uid,
                                             include_private=include_private)
    async with async_session() as session:
        result = await hybrid_service.hybrid_search(
            session,
            query,
            limit=limit,
            folder=folder,
            tags=tags,
            frontmatter=frontmatter,
            user_id=uid,
            hide_private=not include_private,
        )
    _record_confidence(hybrid_confidence(result), result.top_similarity)
    rendered, paths = _hybrid_response(query, result)
    timing.record_results(paths)
    return rendered


def _hybrid_response(query: str, result, **render_kw) -> tuple[str, list[str]]:
    """The rendered page and its paths, ending with the private-folder line
    when the service left private notes out (P98). The line is reserved in
    the response budget like the page's own footers; only at a cap too small
    for a worst-case first row can it carry the page past the cap."""
    suffix = _private_hidden_suffix({"private_hidden": result.private_hidden or 0})
    if not suffix:
        return render_hybrid_results(query, result, **render_kw)
    rendered, paths = render_hybrid_results(
        query, result, budget=settings.max_read_response_chars - len(suffix), **render_kw)
    return rendered + suffix, paths


async def _hybrid_search_reranked(query, limit, folder, tags, frontmatter, uid, *,
                                  include_private: bool = False) -> str:
    """`hybrid_search(rerank=true)` (#367, D6, D9): the first 50 fused rows
    and their candidate text in the hybrid snapshot; the session is **closed**
    before the rerank exchange, so no pooled connection is held during it."""
    async with async_session() as session:
        result = await hybrid_service.hybrid_search(
            session,
            query,
            limit=limit,
            folder=folder,
            tags=tags,
            frontmatter=frontmatter,
            user_id=uid,
            rerank_candidates=True,
            hide_private=not include_private,
        )
    candidates = result.rows
    _record_confidence(hybrid_confidence(result), result.top_similarity)
    # #402 (D1/D2/D7): the partition — (a) fresh semantic, known stamp: its
    # fetched chunks; (b) fresh semantic, NULL/unknown stamp: the title;
    # (c) stale or keyword-only: title + excerpt (`rerank_text` from
    # `_fill_excerpts`). Every candidate's primary first.
    groups = rerank_service.hybrid_document_groups(candidates)
    outcome = await rerank_service.rerank_groups(query, [[d.text for d in g] for g in groups])
    if outcome.reranked:
        for r, g, b in zip(candidates, groups, outcome.best):
            doc = g[b]
            if doc.chunk is not None:
                # D4: any chunk winner, the primary included — its preview
                # (over the keyword snippet) and its locator, or none.
                r.chunk = doc.chunk["chunk_text"]
                r.section = doc.chunk["section"]
                r.rerank_chunk_winner = True
    result.rows = [candidates[i] for i in outcome.order][:limit]
    scores = (
        {candidates[i].path: outcome.scores[i] for i in range(len(candidates))}
        if outcome.reranked else None
    )
    rendered, paths = _hybrid_response(query, result, rerank=outcome, rerank_scores=scores)
    _record_rerank(outcome)
    timing.record_results(paths)
    return rendered


@_tracked("get_vault_guide", [])
async def get_vault_guide_impl() -> str:
    """Return the Obsidian primer plus the vault's own conventions, read from
    the note `VAULT_GUIDE_NOTE` names (`CLAUDE.md` by default)."""
    uid = current_user_id.get()
    guide_note = settings.vault_guide_note
    try:
        note = read_file(guide_note, user_id=uid)
        vault_section = (
            "# Vault-Specific Conventions\n"
            "\n"
            f"{note['content']}"
        )
    except FileNotFoundError:
        vault_section = _no_guide_note_message(guide_note)
    except ValueError as e:
        vault_section = f"# Vault-Specific Conventions\n\n{e}"
    return f"{await vault_guide_server_part(uid)}\n\n---\n\n{vault_section}"


async def vault_guide_server_part(uid) -> str:
    """`get_vault_guide`'s own part, ahead of the vault's conventions note: the primer and this server's sections.

    Its own function so the kelno_vault plugin's path tools hash and serve the
    guide exactly as `get_vault_guide` returns it, without a second, tracked call.
    """
    ledger_section = await _ledger_guide(uid)
    return (f"{_primer_for(settings.vault_guide_note)}{_plugins.guide_text()}{_agent_edit_stamp_guide()}"
            f"{_private_folders_guide()}{ledger_section}")


async def _ledger_guide(uid) -> str:
    """The guide's section on logging to the agent ledger, with the live names.

    Agents skip a separate `ledger_topics` call (ledger F34), so the guide
    every agent reads first carries what an entry needs: each kind's required
    field and the topic and area names. Best-effort: without the database the
    guide still answers, without this section.
    """
    try:
        async with async_session() as session:
            topics = await _ledger.topics_allowed(session, uid)
            vocabulary = await _ledger.names(session, uid)
    except Exception:  # noqa: BLE001 - the guide must not fail for its ledger section
        # debug, not warning: a caller drives this path (the D18 permit rule),
        # and a database outage is reported by /health and every ledger tool.
        logger.debug("get_vault_guide: the ledger section is left out (database unavailable)", exc_info=True)
        return ""
    certainty = ", ".join(_ledger.ENUM_FIELDS["certainty"])
    subtype = ", ".join(_ledger.ENUM_FIELDS["subtype"])
    outcome = ", ".join(_ledger.ENUM_FIELDS["outcome"])
    expected_by = ", ".join(_ledger.ENUM_FIELDS["expected_by"])
    topic_lines = "\n".join(
        f"- `{t['name']}`: {t['description']}" if t["description"] else f"- `{t['name']}`" for t in topics
    ) or "- none yet"
    return (
        "\n\n## Logging to the agent ledger (this server)\n\n"
        "Search first (`ledger_search`), because the same thing seen again is an `append` to the existing entry, "
        "not a new one. Give every new entry (`ledger_add`) an area and the topics that fit (none when none "
        "does), since searches by area or topic miss an entry without them. Each kind has required fields in "
        f"`details`: a quirk needs `certainty` ({certainty}); feedback needs `subtype` ({subtype}); a proposal "
        f"needs `target` and `proposed_text`, plus `status`; a case needs `outcome` ({outcome}), `expected` and `expected_by` "
        f"({expected_by}), and its rules as proposal refs in `rules`. Titles are one line of at most "
        f"{_ledger.TITLE_MAX} characters.\n\n"
        f"Topics:\n{topic_lines}\n\n"
        f"Areas: {vocabulary['areas']}. Their descriptions are in `ledger_topics`."
    )


def _private_folders_guide() -> str:
    """The guide's section on private folders, when they are configured (P98)."""
    if not private_folders.enabled():
        return ""
    names = ", ".join(f"`{n}`" for n in private_folders.patterns())
    return (
        "\n\n## Private folders (this server)\n\n"
        f"Folders named {names} (any case, at any depth) are private, with everything under them, which means their "
        "content stays out of what you come across, and you go there when asked.\n\n"
        "- By default `keyword_search`, `semantic_search`, `hybrid_search` and `find_related` leave private "
        "notes out and end "
        "with how many would have been listed (\"2 matches in private folders not shown.\"). `list_tasks`, "
        "`ledger_get` and `ledger_update` list private tasks and note lines by location only, without their "
        "text" + (", and so does `open_area`, which has no argument to show them (`list_tasks` does)"
                  if any(t.name == "open_area" for p in _plugins.active() for t in p.tools) else "") + ".\n"
        "- `include_private=true` on those seven tools (the four searches, `list_tasks`, `ledger_get` and "
        "`ledger_update`) shows them in full. Set it only when the owner asked for "
        "something in a private folder, or a protocol the owner set up (a written procedure you were told to "
        "follow) reaches into one, and then only for what it covers.\n"
        "- A question private notes might answer is not enough. When the count may matter to what the owner "
        "asked, tell them how many were left out, and they decide.\n"
        "- `read_note` on a path, and the listing and link tools (`list_notes`, `get_recent`, `get_backlinks`, "
        "`get_links`, `get_neighborhood`, `find_orphans`), are not filtered, so they show private paths and "
        "titles. That is no leave to open a private note, because the rule above decides when you read one."
    )


def _agent_edit_stamp_guide() -> str:
    """The guide's line on the agent-edit stamp, when it is configured."""
    field = settings.last_ai_edit_field
    if not field:
        return ""
    excluded = settings.last_ai_edit_exclude
    except_clause = (
        " (except notes matching " + ", ".join(f"`{p}`" for p in excluded) + ")"
        if excluded else ""
    )
    return (
        "\n\n## The agent-edit stamp (this server)\n\n"
        f"Every tool that writes a note's text sets its `{field}` property to the "
        "write's date, time and UTC offset"
        f"{except_clause}, so a reader can tell an agent's last edit from a "
        f"person's. Don't set `{field}` yourself through this connector, since it is "
        "overwritten on the write."
    )


# ══════════════════════════════════════════════════════════════════════════
# The write precondition (#205)
# ══════════════════════════════════════════════════════════════════════════
#
# **Two windows, and they are a pair.** `_atomic_write_at(expected=…)` re-reads
# the destination through the same parent descriptor immediately before the
# publishing rename, so it closes *this call's read → this call's rename*. It
# structurally cannot see a change that landed between the caller's own
# `read_note` and its `edit_note`, because the bytes it compares are the ones
# this call read. `expected_hash` closes that other window — *the caller's read
# → this call's read* — and neither subsumes the other. Both stay. What is left
# after both is the rename syscall itself, against a writer who can already
# write the destination directory: the residual `vault-tools.md` has declared
# since #59, narrowed here rather than widened.
#
# **Two helpers, not one, and the split is the design.** The syntax check is a
# pure function of the argument, so it runs at a tool's *entry* — before path
# resolution, before the leaf check, before any read — which is what makes a
# malformed hash outrank "not found", a symlinked leaf and the size cap. A
# caller told "not found" for a call whose argument was never valid fixes the
# wrong thing. The rest of the ladder needs the file, so it lives in the
# second helper and runs where the tool has read the incumbent.
#
# The ladder, in order, first match wins:
#
#   1. syntax          — not `sha256:<64 lowercase hex>`  → malformed_precondition
#   2. no incumbent    — nothing at this path to bind      → no_incumbent
#   3. unavailable     — incumbent over the tool's cap     → precondition_unavailable
#   4. required        — no hash while the deployment      → precondition_required
#                        requires one
#   5. comparison      — digest differs                    → stale_precondition
#   6. publication     — the in-call compare (elsewhere)   → concurrent_write
#
# Ordering is observable and therefore normative: the comparison runs *before*
# mode dispatch, before the result size cap, before a `dry_run` diff and before
# any no-op or defect determination, because a diff or a "no changes" answer
# computed against a base the caller does not hold is a wrong answer, not a
# cheap one.

#: The one sentence that says where a usable hash comes from — carried by
#: every refusal a read can resolve, and by `malformed_precondition`, which
#: must name where a *valid* hash comes from as well as the form it takes.
#: `no_incumbent` and `precondition_unavailable` deliberately omit it: no
#: re-read resolves either, and pointing at one would send a caller after a
#: hash that changes nothing.
_PRECONDITION_READ_HINT = (
    "`read_note` returns a note's hash as `content_hash`; "
    "`read_file(hash_only=true)` returns a raw file's."
)

#: What a caller may send. Stated in one place so every refusal spells it the
#: same way.
_PRECONDITION_CANONICAL_FORM = "sha256:<64 lowercase hex>"


def _precondition_path(path: str | None) -> str | None:
    """`path` if it can be quoted into a refusal, else `None`.

    The same bound every other path-bearing message obeys: `MAX_PATH_CHARS`
    and UTF-8-encodability. A path that fails either is refused at admission
    long before a write tool runs, so this is the belt to that braces — an
    unencodable path in a sentinel line would be a serialization failure in the
    one message whose job is to be parseable.
    """
    if path is None:
        return None
    if len(path) <= MAX_PATH_CHARS and is_encodable(path):
        return path
    return None


def _precondition_refusal(
    prose: str,
    code: str,
    *,
    path: str | None = None,
    current_hash: str | None = None,
    cap_name: str | None = None,
    cap_bytes: int | None = None,
    nothing_written: bool | None = True,
) -> str:
    """`prose` with the typed sentinel line appended.

    Prose an agent has to pattern-match is not a contract, which is the whole
    reason these refusals are typed; the prose half stays because a human reads
    it too. No refusal here carries note content — no excerpt, no diff, no
    length — and none carries a retry delay: no interval makes a stale hash
    match, a malformed one canonical, or a file smaller than a cap.
    """
    return BodyOutcome(
        prose,
        refusals.Refusal(
            code=code,
            path=_precondition_path(path),
            current_hash=current_hash,
            cap_name=cap_name,
            cap_bytes=cap_bytes,
            nothing_written=nothing_written,
        ),
        disposition="partial" if nothing_written is None else "refused",
    )


def _precondition_syntax_error(
    tool: str, expected_hash: str | None, *, path: str | None = None
) -> str | None:
    """`malformed_precondition` when `expected_hash` is not canonical.

    **A pure function of the argument.** It needs no path, no descriptor and no
    filesystem, and every guarded tool calls it at its entry — ahead of
    `open_mutable`, `_leaf_state_error` and every read — so that a caller who
    sent the wrong *kind* of value learns that, rather than learning something
    about a file its argument never validly named. `path` is quoted into the
    prose when the tool has one to quote; it is not needed to decide.

    The caller's value is deliberately **not** echoed: it is unbounded input,
    and the refusal names the accepted form instead, which is the actionable
    half.
    """
    if expected_hash is None or is_canonical_content_hash(expected_hash):
        return None
    where = f" for {path}" if _precondition_path(path) else ""
    return _precondition_refusal(
        f"{tool}: expected_hash{where} is not a content hash this server can "
        f"compare. The one accepted form is `{_PRECONDITION_CANONICAL_FORM}` — "
        "the exact value a read returns, prefix included. It was not compared "
        "against the file and nothing was written. "
        f"{_PRECONDITION_READ_HINT} (Note: `notes_metadata`'s own content hash "
        "is a different digest of different bytes and is not accepted here.)",
        refusals.MALFORMED_PRECONDITION,
        path=path,
    )


# The outcome sentence of a refused move's precondition prose.
_NOTHING_MOVED = "Nothing was moved."


def _precondition_error(
    tool: str,
    path: str,
    incumbent: bytes | None,
    expected_hash: str | None,
    *,
    cap_name: str | None = None,
    cap_bytes: int | None = None,
    no_incumbent: bool = False,
    over_cap: bool = False,
    enforceable: bool = True,
    action: str = "write",
    outcome: str = "Nothing was written.",
) -> str | None:
    """The rest of the ladder. `None` means "the write may proceed".

    Arguments:
        tool: the tool's name, for the prose.
        path: the vault-relative path the refusal is about.
        incumbent: the bytes this call read for the file, or `None` when it
            read none (which must be explained by `no_incumbent` or
            `over_cap`).
        expected_hash: exactly what the caller supplied, `None` when it
            supplied nothing.
        cap_name / cap_bytes: the cap that governs this tool's reads. Required
            when `over_cap` is set — a cap without its name is a number no
            operator can act on.
        no_incumbent: this tool or mode can never bind incumbent bytes
            (`create_note`, `write_file(overwrite=False)`) or the path holds no
            file. Such calls are also **exempt from required mode**: requiring
            a hash where none can exist would make creation impossible.
        over_cap: the incumbent exists but is larger than `cap_bytes`, so no
            comparison is possible.
        enforceable: whether `WRITE_PRECONDITION_REQUIRED` applies to this
            call at all.
        action / outcome: what the refused call is, and the sentence saying
            it did not happen, for the prose (a move is not a write).
    """
    syntax = _precondition_syntax_error(tool, expected_hash, path=path)
    if syntax is not None:
        return syntax

    if no_incumbent:
        if expected_hash is None:
            # Exempt from required mode by construction: there is nothing here
            # a precondition could bind.
            return None
        return _precondition_refusal(
            f"{tool}: there are no existing bytes at {path} for expected_hash "
            "to bind — nothing was overwritten, so there was nothing to "
            "guard. Nothing was written. Call again without expected_hash if "
            "you meant to create this file.",
            refusals.NO_INCUMBENT,
            path=path,
        )

    required = enforceable and settings.write_precondition_required

    if over_cap:
        # "I could not check" is not "I checked and it differs", and it is not
        # "you forgot to send one" either. Under required mode this outranks
        # `precondition_required`, because telling such a caller to supply a
        # hash sends it after one it can never obtain.
        if expected_hash is None and not required:
            # The compatibility rule: an unguarded call on an over-cap file
            # behaves exactly as it does today and simply reports no hash.
            # Nothing that works now may stop working because a file is too
            # large to hash.
            return None
        return _precondition_refusal(
            f"{tool}: {path} is larger than {cap_name} ({cap_bytes:,} bytes), "
            "the most this tool may read, so its current bytes cannot be "
            f"hashed and no precondition can be checked. {outcome} "
            f"Raising {cap_name} is an operator action; to fetch this file's "
            "bytes, use the transfer download route (`request_download`).",
            refusals.PRECONDITION_UNAVAILABLE,
            path=path,
            cap_name=cap_name,
            cap_bytes=cap_bytes,
        )

    if incumbent is None:
        # A wiring error, not a caller error: a tool that read nothing must say
        # why with `no_incumbent` or `over_cap`. Failing loudly here is the
        # only way a green-but-unwired guard is caught before it silently
        # admits every write.
        raise ValueError(
            f"{tool}: _precondition_error was given no incumbent bytes and "
            "neither no_incumbent nor over_cap — the guard would admit every "
            "write."
        )

    current_hash = content_hash_for_bytes(incumbent)

    if expected_hash is None:
        if not required:
            return None
        return _precondition_refusal(
            f"{tool}: this deployment requires every write to name the bytes "
            "it is replacing (WRITE_PRECONDITION_REQUIRED). Resend with "
            f"expected_hash. {outcome} {path} currently hashes to "
            f"{current_hash}, which you may send as expected_hash if nothing "
            "changes in between.",
            refusals.PRECONDITION_REQUIRED,
            path=path,
            current_hash=current_hash,
        )

    if expected_hash == current_hash:
        return None

    return _precondition_refusal(
        f"{tool}: {path} has changed since the hash you supplied was taken, so "
        f"this {action} was refused rather than applied to bytes you have not "
        f"seen. {outcome} Its current content_hash is {current_hash}"
        f" — re-read the file, recompute the {action} from its current bytes, and "
        "resend; the hash named here may be sent as expected_hash if nothing "
        f"else changes in between. {_PRECONDITION_READ_HINT}",
        refusals.STALE_PRECONDITION,
        path=path,
        current_hash=current_hash,
    )


def _concurrent_write_refusal(
    prose: str, path: str | None = None, *, nothing_written: bool | None = True
) -> str:
    """The **in-call** conflict, typed, with its prose untouched.

    `_atomic_write_at` refuses with `File changed while editing: <name>` and
    that wording stays exactly as it is — every existing `in` / `startswith`
    assertion still holds — with the sentinel appended, which is the same
    additive rule the pre-body refusals follow. The two windows then differ by
    **code** rather than by prose shape: `stale_precondition` means "the file
    moved before you called, and here is the new hash"; `concurrent_write`
    means "the file moved during my call, so no hash from before it can be
    valid — re-read and retry".

    `nothing_written` is a parameter because a post-rename failure is a
    *partial success*: `move_note`'s rename has committed, and a caller told
    "nothing was written" would go looking for a note that has already
    relocated.
    """
    return _precondition_refusal(
        prose, refusals.CONCURRENT_WRITE, path=path, nothing_written=nothing_written
    )


def _note_precondition_cap() -> tuple[str, int]:
    """The cap a *note* tool may read, by name and value."""
    return "MAX_NOTE_BYTES", MAX_NOTE_BYTES


def _file_precondition_cap() -> tuple[str, int]:
    """The cap a *raw-file* tool may read, by name and value."""
    return "MAX_FILE_READ_BYTES", settings.max_file_read_bytes


def _read_incumbent(target, path: str, cap_bytes: int) -> tuple[bytes | None, bool]:
    """The incumbent bytes at `target`, bounded. Returns `(bytes, over_cap)`.

    `(None, False)` means there is no file there; `(None, True)` means there is
    one and it is over `cap_bytes`.

    **The size is established from the descriptor the tool already holds and
    the read runs through that same descriptor** — `read_bytes_at` opens the
    leaf `O_NOFOLLOW` under the pinned parent, `fstat`s it and then reads it —
    so the bytes measured are the bytes hashed and no second pathname is
    resolved. The bound is the one that already governs that tool's content
    (`MAX_NOTE_BYTES` for a note tool, `MAX_FILE_READ_BYTES` for a raw-file
    tool): this capability adds no unbounded read anywhere.

    A tool whose path guard is not `open_mutable` — `delete_file` walks
    `vault_fs`'s beneath-root lookup — performs its own equally anchored
    bounded read and passes the result to `_precondition_error` directly.
    """
    try:
        return read_bytes_at(target, max_bytes=cap_bytes, label=path), False
    except FileNotFoundError:
        return None, False
    except ValueError:
        # `read_bytes_at` raises `ValueError` for an over-cap file and for a
        # non-regular one. The latter is already refused by `_leaf_state_error`
        # ahead of every guarded write, so what reaches here is the size — and
        # reporting "I could not hash it" for a leaf that changed shape under
        # us is the honest answer either way, since no comparison happened.
        return None, True


def _require_write() -> str | None:
    """Return an error message if the current credential lacks write permission.

    Credential-neutral on purpose: `current_permission` is set from an API
    key's `permission` *or* from an OAuth token's scope (`src/mcp_server/auth.py`),
    so naming "a readwrite API key" told an OAuth caller to go get a kind of
    credential it does not use and cannot mint.

    **The refusal is recorded here and only here** (#192, design D4). Both the
    `usage_logs` marker and the log record are written at this single
    definition, so all nine gated call sites inherit them without being
    touched; a per-caller marker would be eight chances to forget one and a
    tenth tool that silently has none. `request_download` asks
    `_mint_preflight` for `need_write=False`, never reaches this function, and
    is deliberately unaffected.

    Until this existed, the row written for a refused write was shaped
    *exactly* like a successful one, so `/admin/usage` showed a read-only
    credential apparently writing.

    `timing.record` is a no-op outside a tracked call
    (`src/services/timing.py`), so a call from a test or a future non-tool path
    records nothing and cannot raise; `_tracked` merges the holder into
    `params`. The tool name comes from the tracked context for the same reason
    the marker does — no caller signature changes — and is simply absent when
    there is no tracked call to name.
    """
    if current_permission.get() == "readwrite":
        return None
    uid = current_user_id.get()
    actor = _actor_columns()
    security_events.emit(
        "tool_write_refused",
        subject=_security_subject(),
        tool=_current_tool_name.get(),
        user_id=uid,
        actor_kind=actor.get("actor_kind"),
        # Never `actor_ref` — see `_record_tool_failure`. `key_id` and
        # `oauth_token_id` were already here; the prefix added nothing but risk.
        key_id=current_api_key_id.get(),
        oauth_token_id=current_oauth_token_id.get(),
    )
    return (
        _body_refusal("Permission denied: this credential has read-only access. Write "
        "permission is required — a 'readwrite' API key, or an OAuth token "
        "carrying the 'readwrite' scope.", "permission_denied")
    )


def _leaf_state_error(target, path: str, *, missing: str | None = None) -> str | None:
    """Refuse a leaf that is a link, not a regular file, or (optionally) absent.

    `open_mutable` already refused a symlinked leaf; this re-checks through the
    parent descriptor immediately before the tool acts, so a leaf swapped for a
    link in the interval is *named* as such. Reporting it as a missing note
    would be worse than unhelpful: the obvious next move an agent makes is to
    create it, which writes through the link.

    `missing` is the message for an absent leaf. Omitting it means absence is
    fine — that is the creating tools (`create_note`, `write_file`), which need
    the link and non-regular refusals but must still write when nothing is
    there. Returning `None` therefore means "an ordinary regular file, or
    nothing", which is also what makes this usable as the `or`-fallback on a
    no-clobber `FileExistsError`: a link that appeared is named, a real file
    keeps the tool's own "already exists" wording.
    """
    info = target.lstat()
    if info is None:
        return _body_refusal(missing, "not_found") if missing is not None else None
    if stat.S_ISLNK(info.st_mode):
        return (
            _body_refusal(f"{path} became a symbolic link after it was validated — mutating "
            "tools act only on the named file. Nothing was changed.", "unsafe_path")
        )
    if not stat.S_ISREG(info.st_mode):
        return _body_refusal(f"{path} is not a regular file. Nothing was changed.", "unsafe_path")
    return None


@contextmanager
def _pin_source_inode(target):
    """`(dev, ino)` of the source, pinned through an `O_PATH|O_NOFOLLOW` fd.

    Taken *before* the rename. `O_PATH` opens the directory entry without
    opening the file — it works for a symlink or a directory as happily as for
    a regular file and never has side effects — which is what makes it usable
    as a witness here: whatever is at the source when the rename runs is what
    moves, so the only way to talk about "the thing we moved" afterwards is to
    have identified it beforehand.

    `None` when the source cannot be pinned; the caller then treats the
    post-rename state as unverifiable rather than guessing.
    """
    parent_fd = target.parent_fd
    if parent_fd is None:
        yield None
        return
    flags = os.O_PATH | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target.name, flags, dir_fd=parent_fd)
    except OSError:
        yield None
        return
    try:
        try:
            info = os.stat(fd)
            identity = (info.st_dev, info.st_ino)
        except OSError:
            identity = None
        # Keep the inode allocated until verification and any rollback end.
        # A sampled number alone can be reused immediately after unlink.
        yield identity
    finally:
        vault_fs.close_quietly(fd, f"move source witness for {target.rel}")


def _verify_the_moved_inode(
    src_target,
    dst_target,
    moved: tuple[int, int] | None,
    from_path: str,
    to_rel: str,
    *,
    permit=None,
) -> str | None:
    """Check that what arrived at the destination is our source, and a file.

    `renameat2` relocates whichever inode sits at the source when it runs —
    the property that stops a file which replaced the source from being
    destroyed — so the regular-file check made before the preflight does not
    bind the commit. Three outcomes, and the distinction between the last two
    is the point:

    * the destination is **our** inode and a regular file → the move stands;
    * the destination is **our** inode but a directory or a symlink → somebody
      swapped the source after the check and we relocated that instead. Roll
      back with a second `RENAME_NOREPLACE` (the shape
      `vault_fs._refuse_a_moved_directory` uses, so the rollback can never
      clobber whatever now holds the source name) and refuse;
    * the destination is **not** our inode, or cannot be identified → something
      landed there after our rename. Do **not** roll back: moving it away would
      relocate a third party's file on the strength of a name. Report where
      things are and let the caller look.

    Returns an error message, or `None` when the move stands. Never touches the
    database — the caller returns first — and never raises: every failure has
    to become an explicit result, because by this point the file has already
    been published somewhere and a traceback would leave the caller with no
    idea where.
    """
    try:
        info = dst_target.lstat()
    except OSError as exc:
        return (
            _body_refusal(f"Move published but unverifiable: {from_path} was moved to "
            f"{to_rel} and the result could not be inspected ({exc}). Nothing "
            "was reindexed; check both paths before retrying.", "publication_uncertain", disposition="partial")
        )
    if info is None:
        return (
            _body_refusal(f"Move published but {to_rel} is already gone: something removed "
            f"or replaced it immediately after {from_path} was moved there. "
            "Nothing was reindexed; check both paths before retrying.", "publication_uncertain", disposition="partial")
        )

    arrived = (info.st_dev, info.st_ino)
    if moved is not None and arrived != moved:
        return (
            _body_refusal(f"Move published but {to_rel} is not the file that was moved: "
            "something else took that name immediately afterwards. Nothing was "
            "reindexed and nothing was moved back — check both paths before "
            "retrying.", "publication_uncertain", disposition="partial")
        )
    if moved is None:
        return (
            _body_refusal(f"Move published but unverifiable: {from_path} could not be "
            f"identified before it was moved to {to_rel}. Nothing was "
            "reindexed; check both paths before retrying.", "publication_uncertain", disposition="partial")
        )
    if stat.S_ISREG(info.st_mode):
        return None

    kind = (
        "a directory"
        if stat.S_ISDIR(info.st_mode)
        else "a symbolic link"
        if stat.S_ISLNK(info.st_mode)
        else "not a regular file"
    )
    try:
        # The rollback is authorised by the permit the forward move returned —
        # a licence to undo exactly that move and nothing else (#88). It is not
        # a second confirmation: it undoes the very publication the
        # confirmation covered, synchronously, inside that same window.
        move_file_no_clobber(dst_target, src_target, permit=permit)
    except Exception as exc:
        return (
            _body_refusal(f"Move refused: {from_path} was replaced by {kind} after it was "
            f"checked, and it could not be moved back ({exc}). It is now at "
            f"{to_rel} — restore it from there. Nothing was reindexed.", "partial_completion", disposition="partial")
        )
    return (
        _body_refusal(f"Move refused: {from_path} was replaced by {kind} after it was "
        "checked. It was moved back and nothing was reindexed.", "concurrent_write")
    )


def _note_size_error_for(size: int) -> str | None:
    """`_note_size_error` for a caller that already knows the encoded length.

    Split out so a path that must encode the content anyway (the `move_note`
    preflight, which also sums the encoded lengths) can reuse that one encode
    instead of paying for a second one inside the check.
    """
    if size > MAX_NOTE_BYTES:
        return _body_refusal(f"Content too large ({size} bytes, max {MAX_NOTE_BYTES})", "size_limit")
    return None


def _note_size_error(content: str) -> str | None:
    """Refuse a note write whose *result* would exceed `MAX_NOTE_BYTES`.

    Every note write tool applies this to the content it is about to write, so
    a supported write is always decided here — with an actionable message —
    rather than by the MCP transport's body limit, which sits well above it.
    """
    return _note_size_error_for(len(content.encode("utf-8")))


def _frontmatter_defect_error(tool: str, path: str, diagnosis) -> str:
    """Refuse a write over a defective frontmatter block, naming the defect.

    The two callers refuse for different immediate reasons and share this text
    because the caller's next move is the same in both: `set_frontmatter`
    would otherwise prepend a *second* block above the broken one and report
    success, and a section write would otherwise resolve headings over raw
    bytes where a YAML `#` comment is selectable and a replacement can delete
    the closing fence.

    The repair named is `edit_note(replace_frontmatter=True)` — the one mode
    that replaces the block wholesale — because nothing else in the tool
    surface can rewrite a block that does not parse.
    """
    return (
        _body_refusal(f"{tool}: {path} has a malformed frontmatter block — "
        f"{diagnosis.message}. Nothing was written. Read the note, then repair "
        "the whole file with `edit_note(path, content=<complete note text>, "
        "replace_frontmatter=True)`, which replaces the frontmatter block "
        "along with the body.", "content_unsafe")
    )


def _note_unmatched_openers(scan_text: str, diagnosis=None):
    """Unmatched indented fence openers in `scan_text`, positioned on the file.

    `scan_text` is what the write path resolves over — the frontmatter-stripped
    body when the note carries a valid block — so the recognizer runs in `BODY`
    context (it must never re-partition a body whose own first line is `---`)
    and the reported position is then re-based onto the whole file, which is
    the only coordinate the caller can act on.
    """
    from src.services.links import BODY, unmatched_indented_openers

    openers = unmatched_indented_openers(scan_text, context=BODY)
    if not openers or diagnosis is None or not getattr(diagnosis, "valid", False):
        return openers
    block = diagnosis.block
    return tuple(
        o.shifted(chars=len(block), lines=len(_LINE_BREAK_SPLIT_RE.findall(block)))
        for o in openers
    )


_LINE_BREAK_SPLIT_RE = re.compile(r"\r\n|\n|\r")


def _scan_rewrite_source(content: str):
    """The one fence scan a `move_note` rewrite source gets.

    `FULL_NOTE`, unlike the section-write guard: a rewrite is spliced into the
    source's raw bytes, so the frontmatter block is part of the scanned text
    and must be held out of fence recognition rather than stripped first.

    Returned whole rather than reduced to its unmatched openers, because the
    caller needs the masked text too and the recognizer's contract is that the
    frontmatter partition runs **at most once per note**.
    """
    from src.services.links import FULL_NOTE, scan_fences

    return scan_fences(content, context=FULL_NOTE)




def _unmatched_fence_error(path: str, scan_text: str, diagnosis=None) -> str | None:
    """Refuse a section write over an undecidable fence, naming the opener.

    `None` when the note has none, so the caller can use it as a guard. The
    refusal is deliberately asymmetric with reads, exactly as the defective-
    frontmatter refusal is: reads destroy nothing, so `read_note(section=…)`
    and the truncation outline keep working under the not-a-fence reading,
    and the guarantee on such a note is the refusal rather than the round trip.
    """
    openers = _note_unmatched_openers(scan_text, diagnosis)
    if not openers:
        return None
    where = "; ".join(o.describe() for o in openers)
    return (
        _body_refusal(f"edit_note: {path} contains an indented fence opener that nothing "
        f"below it closes — {where}. Nothing was written. A fence indented by "
        "one to three spaces may be inside a list item, whose code block ends "
        "where the item does; this server does not parse container blocks, so "
        "it cannot tell whether the text below the opener is code or content, "
        "and a section write there would either split the block or replace "
        "real content. Close the fence (or unindent it to column zero), then "
        "reissue the section write. `read_note(path, section=...)` still "
        "works, and a whole-note `edit_note` without `section=` is unaffected.", "content_unsafe")
    )


# ────────────────────────────────────────────────────────────────────────────
# Note-write preconditions (#205)
#
# The caller-visible half of the pair `vault-tools.md` documents: `expected=`
# closes *this call's* read→rename window, `expected_hash` closes the caller's
# read→this call's read window. Neither subsumes the other, so both run.
# ────────────────────────────────────────────────────────────────────────────


#: `_atomic_write_at`'s in-call conflict, by its opening words. The prose is
#: unchanged by this change (#205 D3) — every existing `in`/`startswith`
#: assertion still holds — so recognising it is a prefix test, and the typed
#: `concurrent_write` sentinel is appended to whatever it said.
_IN_CALL_CONFLICT_PREFIX = "File changed while editing:"


def _is_in_call_conflict(exc: BaseException) -> bool:
    """Is `exc` the publish-time comparison refusing, rather than an I/O error?

    The two are told apart because they mean different things to an agent:
    a conflict says "re-read and retry", an `OSError` says "this write did not
    happen for a reason retrying will not fix". `_atomic_write_at` raises the
    conflict as a `RuntimeError` carrying `File changed while editing: <name>`.
    """
    return isinstance(exc, RuntimeError) and str(exc).startswith(
        _IN_CALL_CONFLICT_PREFIX
    )


#: #392: the one line `create_note` and a fully successful `move_note` append
#: when the note they published has a sync-conflict name the index excludes.
#: Exact text pinned by the index-integrity spec delta.
CONFLICT_EXCLUSION_NOTICE = (
    "note: this name matches the sync-conflict exclusion "
    "(INDEX_EXCLUDE_CONFLICT_FILES); the note is stored but not indexed, so "
    "searches and listings will not return it once the next index pass has "
    "run. Read it by exact path."
)

#: #392 r1: the line a fully successful `move_note(rewrite_links=True)`
#: appends when its SOURCE has an excluded sync-conflict name. Exact text
#: pinned by the index-integrity spec delta.
CONFLICT_REWRITE_NOTICE = (
    "note: the source name matches the sync-conflict exclusion "
    "(INDEX_EXCLUDE_CONFLICT_FILES), so it may no longer be in the index "
    "and links to its old name may not have been found or rewritten; search "
    "for the old name and fix any by hand."
)


def _with_conflict_notice(message: str, rel: str) -> str:
    """`message`, plus the exclusion notice line when it applies (#392).

    Byte-identical to `message` while `INDEX_EXCLUDE_CONFLICT_FILES` is off or
    the basename of `rel` matches no conflict pattern.
    """
    if settings.index_exclude_conflict_files and is_conflict_copy(
        rel.rsplit("/", 1)[-1]
    ):
        return f"{message}\n{CONFLICT_EXCLUSION_NOTICE}"
    return message


def _published_hash_clause(data: bytes) -> str:
    """The `content_hash` a successful note write ends its result with (D9).

    The value describes **the bytes this call published**, not whatever is on
    disk by the time the caller reads the message; the docstrings say so. It is
    appended rather than interpolated so the existing result prose — which
    plenty of callers and tests match with `in` / `startswith` — is unchanged
    ahead of it.
    """
    return f" — content_hash: {content_hash_for_bytes(data)}"


def _hash_unavailable_clause(path: str) -> str:
    """Why a successful write reported no hash: the file is over the note cap.

    A call that has already succeeded must not be failed merely because its
    result is too large to hash (design D4, L16), so the hash is omitted and
    the reason named.
    """
    cap_name, cap_bytes = _note_precondition_cap()
    return (
        f"content_hash not reported: {path} is larger than {cap_name} "
        f"({cap_bytes:,} bytes), the most this tool may read back"
    )


def _move_precondition_error(
    from_path: str,
    incumbent: bytes | None,
    expected_hash: str | None,
    *,
    over_cap: bool = False,
) -> str | None:
    """`_precondition_error` for `move_note`, with the binding scope spelled out.

    A `move_note` precondition binds **`from_path`'s own bytes and nothing
    else** (design D8, L3). The backlink sources a `rewrite_links=True` move
    rewrites are unbound because the caller never read them, and a precondition
    that covered one of N files while implying all of them would be worse than
    none — so the refusal says it, rather than leaving an agent to infer the
    scope from a tool name.

    The sentence goes into the **prose** half: the sentinel is a final,
    line-initial single line by contract, so it stays last.
    """
    cap_name, cap_bytes = _note_precondition_cap()
    err = _precondition_error(
        "move_note",
        from_path,
        incumbent,
        expected_hash,
        cap_name=cap_name,
        cap_bytes=cap_bytes,
        over_cap=over_cap,
        action="move",
        outcome=_NOTHING_MOVED,
    )
    if err is None:
        return None
    scope = (
        " (A move_note precondition binds this note's own bytes only: the "
        "backlink sources a rewrite_links=True move would rewrite are not "
        "bound, because you never read them.)"
    )
    return err.with_prose(err.prose + scope)


@_tracked("create_note", ["path", "expected_hash"], write_class=True)
async def create_note_impl(
    path: str, content: str, expected_hash: str | None = None, allow_html: bool = False
) -> str:
    """Create a new note in the vault.

    Accepts `expected_hash` and can never honour it: there are no incumbent
    bytes at a path this tool is willing to write, so a supplied hash is
    `no_incumbent`, answered **before any filesystem work**. The argument is in
    the signature deliberately — a signature that rejected it would answer with
    a protocol-level argument error instead of the typed refusal #205 promises
    — and a malformed hash still outranks it, so a caller that sent the wrong
    *kind* of value learns that first. Exempt from `WRITE_PRECONDITION_REQUIRED`
    for the same reason: requiring a hash where none can exist would make
    creation impossible.

    Confirms the caller's vault assignment immediately before it
    publishes (#88). That narrows the window in which an administrator's
    reassignment can be missed to staging, the durability flush and one
    publishing call — it does not close it, the same optimistic guarantee
    the system declares for `edit_note(expected=…)`.
    """
    if err := _require_write():
        return err
    if not path.endswith(".md"):
        path += ".md"
    # The tool's entry, ahead of `open_mutable` and every read: a malformed
    # hash is a pure function of the argument and must win over "not found"
    # and over a symlinked leaf. `.md` is appended first because it is a
    # string normalisation, not a resolution, and both refusals should name
    # the same path.
    if err := _precondition_syntax_error("create_note", expected_hash, path=path):
        return err
    # Still before any filesystem work. `enforceable=False` states the required
    # -mode exemption at the call site rather than leaving it to be inferred.
    if err := _precondition_error(
        "create_note",
        path,
        None,
        expected_hash,
        no_incumbent=True,
        enforceable=False,
    ):
        return err
    uid = current_user_id.get()
    # Validate before the size check: a caller naming an alias should learn
    # that the path is a symlink, not that its content is too big — the second
    # message sends it off to trim content that was never the problem.
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with target:
        name_err, name_flag = (None, "")
        if target.lstat() is None:
            name_err, name_flag = await _note_name_check(uid, "create_note", target.rel)
            if name_err:
                return name_err
        # An existing note is refused as `already_exists` below: that answer wins.
        plugin_run = _plugins.NoteWriteRun("create_note", target.rel, None, dry_run=False, user_id=uid,
                                           allow_html=allow_html)
        if target.lstat() is None and (refusal := await plugin_run.check(content)):
            return _body_refusal(refusal.message, refusal.code)
        content = await plugin_run.rewrite(content)
        # The agent-edit stamp, before the size check: the cap binds what is
        # written.
        unstamped_lines = _line_count(content)
        content = ai_edit_stamp.stamp(content, target.rel)
        stamp_shift = _line_count(content) - unstamped_lines
        if err := _note_size_error(content):
            return err
        # #88, immediately before the publication and after every refusal that
        # writes nothing: the assignment this request was admitted for must
        # still be the caller's. The confirming read and the write happen in
        # one uninterrupted step — no `await` of this tool's can sit between
        # them. A symlinked leaf is still named as one: the no-clobber `link`
        # refuses it and `_leaf_state_error` says so.
        try:
            err, _ = await _confirmed_publication(
                uid,
                lambda c: write_file_at(
                    target, content, overwrite=False, confirmation=c
                ),
            )
            if err:
                return err
            await _record_note_events(
                uid, [_content_event("created", target.rel, content.encode("utf-8"))]
            )
            # D9: the bytes this call published, which `_atomic_write_at`
            # encoded exactly this way.
            created = _with_conflict_notice(
                f"Created note: {path}"
                + _published_hash_clause(content.encode("utf-8"))
                + _open_note_url.text_suffix(target.rel),
                target.rel,
            )
        except FileExistsError:
            # No-clobber `link` refuses a plain file, a directory *and* a
            # symlink identically, so the bare "already exists" would hide a
            # leaf that turned into a link after validation.
            return _leaf_state_error(target, path) or (
                _body_refusal(f"Note already exists: {path}. Use edit_note to modify it.", "already_exists")
            )
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
            # #447: under VAULT_ALLOW_NAMED_STAGING_FALLBACK the staged copy
            # has a name, and bytes altered at it before publication are the
            # in-call conflict — the only way a no-clobber write meets one.
            if _is_in_call_conflict(e):
                return _concurrent_write_refusal(str(e), path)
            if isinstance(e, RuntimeError):
                raise
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Failed to write {path}: {e}", "io_failure")
    return created + name_flag + \
        plugin_run.render(shift=stamp_shift) + \
        await _note_refs_report(uid, None, content)


# Row-level excerpt bound for the graph tools. `link_text` is note text the
# indexer stored verbatim — a wikilink alias is caller-controlled and can be
# thousands of characters — and a tool result is model input, so a row is
# bounded the same way the response as a whole is. Newlines collapse because a
# multi-line alias would otherwise break the bullet list it sits in.
_LINK_EXCERPT_CHARS = 120


#: Endings of the files Obsidian embeds that are not notes. A closed list, since
#: a note's name may hold a dot (`[[Notes v1.2]]`).
_ATTACHMENT_SUFFIXES = tuple(
    ".avif .bmp .gif .jpeg .jpg .png .svg .webp .flac .m4a .mp3 .ogg .wav .3gp .mkv .mov .mp4 .ogv .webm .pdf "
    ".base .canvas".split()
)


def _link_excerpt(link_text: str | None) -> str:
    """`link_text` flattened to one line and clipped, with an ellipsis when
    it was actually clipped (silent truncation reads as the note's real
    text)."""
    flat = (link_text or "").replace("\n", " ")
    if len(flat) <= _LINK_EXCERPT_CHARS:
        return flat
    return flat[:_LINK_EXCERPT_CHARS] + "…"


@_tracked("get_backlinks", ["path", "limit"])
async def get_backlinks_impl(path: str, limit: int = 50) -> str:
    """Notes that link TO `path` (resolved links only)."""
    from sqlalchemy import and_, select
    from src.models.db import NoteLink, NoteMetadata

    uid = current_user_id.get()
    limit = max(1, min(limit, 500))
    async with async_session() as session:
        target_stmt = select(NoteMetadata).where(
            NoteMetadata.file_path == path, _note_owner_predicate(uid)
        )
        target = (await session.execute(target_stmt)).scalar_one_or_none()
        if target is None:
            return _body_refusal(f"Note not found: {path}", "not_found")

        SourceMeta = NoteMetadata
        # The owner predicate rides the JOIN: a link row whose *source* is
        # another owner's note resolves to nothing here, so neither its title
        # nor its path can be printed. `note_links` carries no `user_id` of its
        # own, which is why the scope has to be expressed through the endpoint
        # rows (#127, D1).
        stmt = (
            select(
                SourceMeta.file_path,
                SourceMeta.title,
                NoteLink.link_text,
                NoteLink.position,
                NoteLink.kind,
            )
            .join(
                SourceMeta,
                and_(
                    NoteLink.source_note_id == SourceMeta.id,
                    _owner_predicate_for(SourceMeta, uid),
                ),
            )
            .where(NoteLink.target_note_id == target.id)
            .order_by(SourceMeta.file_path, NoteLink.position)
        )
        rows, total = await _page_and_total(session, stmt, limit)

    if not rows:
        return f"No backlinks to `{path}`"
    lines = [_found(len(rows), total, f"backlinks to `{path}`")]
    for r in rows:
        # A link's display text is the note's own words, which a private note keeps to itself (D-116).
        excerpt = "" if private_folders.is_private(r.file_path) else f" `{_link_excerpt(r.link_text)}`"
        lines.append(
            f"- **{r.title}** (`{r.file_path}`) — {r.kind}{excerpt} @ pos {r.position}"
        )
    return "\n".join(lines)


@_tracked("get_links", ["path", "limit"])
async def get_links_impl(path: str, limit: int = 100) -> str:
    """Outgoing links from `path` — both resolved and dangling.

    Reports `truncated: true` when the indexer capped this note's link
    extraction at `MAX_LINKS_PER_NOTE`, so a capped set is never read as a
    complete one (#203).

    **Bounded like every other list tool.** `get_backlinks` and
    `get_neighborhood` have always clamped; this one selected every row a note
    had, which for a note the indexer capped is up to `MAX_LINKS_PER_NOTE`
    (10,000) rows rendered into one tool result — the answer an agent least
    wants and the payload the read caps exist to prevent.

    **The default is below the hard cap on purpose.** A default equal to the
    cap makes the over-limit notice's "raise `limit`" advice unactionable —
    the caller is already at the ceiling — so the notice would be telling an
    agent to retry a call that cannot return anything new. 100 leaves that
    advice a real move, and the notice says plainly that rows past 500 are
    not reachable through this tool at all.
    """
    from sqlalchemy import and_, func, or_, select
    from sqlalchemy.orm import aliased
    from src.models.db import NoteLink, NoteMetadata

    uid = current_user_id.get()
    limit = max(1, min(limit, 500))
    async with async_session() as session:
        src_stmt = select(NoteMetadata).where(
            NoteMetadata.file_path == path, _note_owner_predicate(uid)
        )
        source = (await session.execute(src_stmt)).scalar_one_or_none()
        if source is None:
            return _body_refusal(f"Note not found: {path}", "not_found")

        TargetMeta = aliased(NoteMetadata)
        # The owner predicate is part of the outer join's ON clause, not a
        # WHERE on the joined row: as a WHERE it would discard every dangling
        # link (`target_note_id IS NULL` joins to a NULL row), which this tool
        # exists to report. In the ON clause a cross-owner target simply fails
        # to resolve, and the link is reported by the `target_path` string
        # stored on the caller's *own* note — nothing of the other owner's row
        # is read (#127, D1).
        resolved_id = TargetMeta.id.label("resolved_id")
        stmt = (
            select(
                NoteLink.kind,
                NoteLink.link_text,
                NoteLink.position,
                NoteLink.target_path,
                resolved_id,
                TargetMeta.file_path,
                TargetMeta.title,
            )
            .outerjoin(
                TargetMeta,
                and_(
                    NoteLink.target_note_id == TargetMeta.id,
                    _owner_predicate_for(TargetMeta, uid),
                ),
            )
            .where(
                NoteLink.source_note_id == source.id,
                # Three cases, not two. A row with no `target_note_id` is
                # genuinely dangling and is reported — that is why the owner
                # predicate is in the ON clause above and not here. A row that
                # resolved inside the owned set is reported. A row that names a
                # `target_note_id` outside it is **omitted**: it is not
                # dangling, and reporting it would print the other owner's path
                # (a state the per-user link resolution does not produce, so
                # this is the corrupted/adversarial path).
                or_(
                    NoteLink.target_note_id.is_(None),
                    TargetMeta.id.isnot(None),
                ),
            )
            .order_by(NoteLink.position)
            # One over the limit, so "there are more" is read off the result
            # rather than guessed from a full page.
            .limit(limit + 1)
        )
        rows = (await session.execute(stmt)).all()
        over_limit = len(rows) > limit
        if over_limit:
            rows = rows[:limit]

        # **How many rows the pass actually persisted for this note**, counted
        # only when a notice is going to quote it. `len(rows)` is not that
        # number: the scoped join above omits any row that resolved to a note
        # outside the owned set, so a notice built from it would tell the
        # caller "the N above are the first in document order" about an N that
        # is neither the page size nor the persisted total.
        persisted: int | None = None
        if over_limit or source.links_truncated:
            persisted = await session.scalar(
                select(func.count())
                .select_from(NoteLink)
                .where(NoteLink.source_note_id == source.id)
            )

    # Read off the note row the pass wrote it on, never inferred from the row
    # count: a capped set is exactly `MAX_LINKS_PER_NOTE` rows and looks like
    # any other complete set from here. An agent that read a truncated set as
    # complete would act on a graph answer that is silently wrong, which is
    # what the column exists to prevent (#203).
    truncated = "true" if source.links_truncated else "false"

    if not rows:
        return f"`{path}` has no outgoing links — truncated: {truncated}"
    # Classified by what the *scoped* join resolved, never by the raw
    # `note_links.target_note_id`: that column can name a row outside the
    # owned set, and calling such a link "resolved" would print a `None` title
    # and path for it.
    resolved = [r for r in rows if r.resolved_id is not None]
    unresolved = [r for r in rows if r.resolved_id is None]
    # The index holds notes only, so it can't say whether an attachment exists.
    dangling, files = [], []
    for r in unresolved:
        (files if r.target_path.lower().endswith(_ATTACHMENT_SUFFIXES) else dangling).append(r)
    lines = [
        f"`{path}` — {len(resolved)} resolved, {len(dangling)} dangling"
        f"{f', {len(files)} to files' if files else ''} — "
        f"truncated: {truncated}:\n"
    ]
    if resolved:
        lines.append("**Resolved:**")
        for r in resolved:
            lines.append(
                f"- {r.kind} → **{r.title}** (`{r.file_path}`) — "
                f"`{_link_excerpt(r.link_text)}`"
            )
    if dangling:
        lines.append("\n**Dangling:**")
        for r in dangling:
            lines.append(
                f"- {r.kind} → `{r.target_path}` — `{_link_excerpt(r.link_text)}`"
            )
    if files:
        lines.append("\n**Files (attachments, not checked: `list_files` shows whether one exists):**")
        for r in files:
            lines.append(
                f"- {r.kind} → `{r.target_path}` — `{_link_excerpt(r.link_text)}`"
            )
    if over_limit:
        # "Raise `limit`" only while raising it can do something. At the hard
        # cap it cannot, and the remainder is stated as unreachable rather
        # than dressed up as a paging step the caller could take.
        advice = "Raise `limit` (hard cap 500) to see more. " if limit < 500 else ""
        lines.append(
            f"\n… showing {len(rows)} of {persisted:,} link rows persisted for "
            f"this note (limit={limit}, hard cap 500), in document order. "
            f"{advice}Rows past the first 500 are NOT reachable through this "
            "tool — read the note itself if you need them."
        )
    if source.links_truncated:
        lines.append(
            f"\n**This note's link extraction was capped at "
            f"{MAX_LINKS_PER_NOTE} links. The {persisted:,} rows persisted for "
            "it are the first in document order and the set is INCOMPLETE** — "
            "do not treat it as the note's full outgoing-link set."
        )
    return "\n".join(lines)


@_tracked("get_neighborhood", ["path", "depth", "limit"])
async def get_neighborhood_impl(path: str, depth: int = 1, limit: int = 50) -> str:
    """BFS over the resolved-link graph treating links as undirected."""
    from sqlalchemy import and_, or_, select
    from sqlalchemy.orm import aliased
    from src.models.db import NoteLink, NoteMetadata

    uid = current_user_id.get()
    depth = max(1, min(depth, 5))
    limit = max(1, min(limit, 200))

    async with async_session() as session:
        src_stmt = select(NoteMetadata).where(
            NoteMetadata.file_path == path, _note_owner_predicate(uid)
        )
        source = (await session.execute(src_stmt)).scalar_one_or_none()
        if source is None:
            return _body_refusal(f"Note not found: {path}", "not_found")

        # BFS state.
        seen: dict[int, dict] = {source.id: {"distance": 0, "via": None}}
        frontier: list[int] = [source.id]
        truncated = False

        for d in range(1, depth + 1):
            if not frontier:
                break
            # **Both endpoints must be inside the owned set**, and that has
            # to happen here rather than when the metadata is hydrated below.
            # A cross-owner edge admitted into the traversal changes what the
            # answer *is*, not merely what is printed: it occupies a slot in
            # `seen` (so it counts against `limit` and can truncate the walk
            # early), and it can act as a bridge — a foreign note linking two
            # owned notes would make them distance-2 neighbours through a row
            # the caller cannot see. Dropping it at hydration time is too late
            # for both (#127, D1).
            SrcMeta = aliased(NoteMetadata)
            TgtMeta = aliased(NoteMetadata)
            stmt = (
                select(
                    NoteLink.source_note_id,
                    NoteLink.target_note_id,
                )
                .join(
                    SrcMeta,
                    and_(
                        NoteLink.source_note_id == SrcMeta.id,
                        _owner_predicate_for(SrcMeta, uid),
                    ),
                )
                .join(
                    TgtMeta,
                    and_(
                        NoteLink.target_note_id == TgtMeta.id,
                        _owner_predicate_for(TgtMeta, uid),
                    ),
                )
                .where(
                    or_(
                        NoteLink.source_note_id.in_(frontier),
                        NoteLink.target_note_id.in_(frontier),
                    ),
                    NoteLink.target_note_id.isnot(None),
                )
            )
            edges = (await session.execute(stmt)).all()
            next_frontier: list[int] = []
            for src_id, tgt_id in edges:
                # Walk both directions.
                for from_id, to_id in ((src_id, tgt_id), (tgt_id, src_id)):
                    if from_id in seen and to_id not in seen:
                        if len(seen) - 1 >= limit:
                            truncated = True
                            break
                        seen[to_id] = {"distance": d, "via": from_id}
                        next_frontier.append(to_id)
                if truncated:
                    break
            frontier = next_frontier
            if truncated:
                break

        # Hydrate metadata for everything except the source. The BFS edges are
        # already closed over the owned set by the joins above; this repeats
        # the predicate as defence in depth, on the same total mapping.
        ids = [nid for nid in seen if nid != source.id]
        if not ids:
            return f"`{path}` has no resolved-link neighbors"
        # Only the columns the listing renders (#280, D6).
        meta_stmt = select(
            NoteMetadata.id, NoteMetadata.file_path, NoteMetadata.title, NoteMetadata.tags
        ).where(
            NoteMetadata.id.in_(ids), _note_owner_predicate(uid)
        )
        meta_rows = (await session.execute(meta_stmt)).all()
        meta_by_id = {m.id: m for m in meta_rows}
        # Drop any ids that the user_id filter excluded (shouldn't happen
        # under normal operation but keeps the output consistent).
        ids = [i for i in ids if i in meta_by_id]
        if not ids:
            return f"`{path}` has no resolved-link neighbors"
        # We also need `via` paths — fetch those.
        via_ids = {seen[nid]["via"] for nid in ids if seen[nid]["via"] is not None}
        via_paths = {source.id: source.file_path}
        if via_ids - {source.id}:
            via_stmt = select(NoteMetadata.id, NoteMetadata.file_path).where(
                NoteMetadata.id.in_(via_ids), _note_owner_predicate(uid)
            )
            via_rows = (await session.execute(via_stmt)).all()
            for vid, vpath in via_rows:
                via_paths[vid] = vpath

    ordered = sorted(ids, key=lambda nid: (seen[nid]["distance"], meta_by_id[nid].file_path))
    lines = [
        f"Neighborhood of `{path}` (depth ≤ {depth}, {len(ordered)} notes"
        + (", truncated" if truncated else "") + "):\n"
    ]
    for nid in ordered:
        m = meta_by_id[nid]
        info = seen[nid]
        via_path = via_paths.get(info["via"], "?")
        tags_str = f" [{', '.join(m.tags)}]" if m.tags else ""
        lines.append(
            f"- d={info['distance']} **{m.title}** (`{m.file_path}`){tags_str} via `{via_path}`"
        )
    return "\n".join(lines)


def find_related_stmt(source_id: int, avg_embedding: list[float], user_id: int | None,
                      limit: int, private: str | None = None):
    """The vector statement `find_related` runs, and its overfetch.

    Factored out of `find_related_impl` so the recall benchmark in
    `tests/integration/test_search_recall.py` can EXPLAIN and re-run *this*
    statement rather than a hand-copied lookalike — a benchmark that measures a
    query production does not issue measures nothing.

    The three metadata columns the degradation markers read (#200, #202) are
    **projected, never filtered on**: they are scalar columns of a table the
    statement already joins, so they change no plan and the benchmark's EXPLAIN
    assertions hold unchanged. A staleness predicate was rejected outright —
    see `semantic_search`.
    """
    from sqlalchemy import select
    from src.models.db import NoteEmbedding, NoteMetadata
    from src.services import vector_index

    # Pull more than `limit` so we can dedupe by note. Same overfetch as
    # semantic_search so both vector paths share one recall contract.
    overfetch = max(limit * 5, 50)
    # As in `semantic_search` (#283, D19): ORDER BY the half-precision index
    # expression, so the HNSW index picks the candidates; select, re-sort by
    # and report the full-precision distance. Above 2000 dimensions there is
    # no index and the two are one expression.
    order, distance = vector_index.order_and_full_distance(avg_embedding)
    stmt = (
        select(
            NoteEmbedding.note_id,
            NoteEmbedding.chunk_text,
            # The locator (#355, D6). Never `embed_prefix`, never the vector.
            NoteEmbedding.heading_path,
            NoteEmbedding.section_ordinal,
            NoteMetadata.file_path,
            NoteMetadata.title,
            NoteMetadata.tags,
            NoteMetadata.content_hash,
            NoteMetadata.embedded_content_hash,
            NoteMetadata.chunks_truncated,
            distance.label("distance"),
        )
        .join(NoteMetadata, NoteEmbedding.note_id == NoteMetadata.id)
        .where(NoteEmbedding.note_id != source_id)
    )
    # Total mapping, as everywhere else on the read path (#127, D1): `None`
    # scopes to the NULL-owned slice rather than to everything. This is also
    # why the caller's zero-row exact fallback is unconditional — there is no
    # unfiltered form of this statement left (D1a).
    stmt = stmt.where(_note_owner_predicate(user_id))
    # `private`: "exclude" or "only" notes under a private folder (P98), as
    # `apply_note_filters` does for the other searches.
    if private is not None and private_folders.enabled():
        under_private = private_folders.sql_predicate(NoteMetadata.file_path)
        stmt = stmt.where(~under_private if private == "exclude" else under_private)
    return stmt.order_by(order).limit(overfetch)


@_tracked("find_related", ["path", "limit", "include_private"])
async def find_related_impl(path: str, limit: int = 10, include_private: bool = False) -> str:
    """Semantic neighbors via averaged chunk embeddings.

    Carries `semantic_search`'s per-row `stale` / `embedding_truncated`
    markers, and one more that only this tool can have: **the source note can
    itself be stale**, in which case the averaged query vector describes the
    source's *previous* content and every neighbour answers a superseded
    question. No per-row flag can express that, so it is stated once, on every
    return path where the source row was loaded — the empty one included.
    """
    import numpy as np
    from sqlalchemy import select
    from src.models.db import NoteEmbedding, NoteMetadata

    uid = current_user_id.get()
    limit = max(1, min(limit, 50))

    # The grouping key for this tool's analytics, recorded before anything can
    # return: every row this call writes — the two failures below included —
    # has to name the source it was asked about, or the failures cannot be
    # attributed to a note. The named `path` param is truncated at 200
    # characters and would collapse distinct long paths onto one row.
    timing.record_source_path(path)

    async with async_session() as session:
        # One `REPEATABLE READ, READ ONLY` snapshot for the source read, the
        # vector query and the transition count (#355, D4). First statement.
        await session.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        # `db_ms` covers every database phase of this tool, the source-chunk
        # fetch included — it is accumulated, so the early returns below still
        # report the work they actually did.
        db_start = time.monotonic()
        src_stmt = select(NoteMetadata).where(
            NoteMetadata.file_path == path, _note_owner_predicate(uid)
        )
        source = (await session.execute(src_stmt)).scalar_one_or_none()
        if source is None:
            timing.add_ms("db_ms", time.monotonic() - db_start)
            # Marked, and marked *distinctly*: this call never reached a
            # vector query, so it is an operational failure and not a
            # zero-result. `result_count` is still recorded so the key's type
            # is uniform across every row this tool writes — the analytics
            # page excludes the row on the marker, not on a missing key.
            timing.record_results(())
            return _body_refusal(f"Note not found: {path}", "related_source_not_found")

        # `IS DISTINCT FROM`, so a NULL `embedded_content_hash` is stale rather
        # than NULL-propagating into "fresh" — Python's `!=` against `None` is
        # already that operator. Computed here, from the row every return path
        # below has in hand, so no path can quietly omit it.
        source_stale = source.embedded_content_hash != source.content_hash

        chunks = (await session.execute(
            select(NoteEmbedding.embedding).where(NoteEmbedding.note_id == source.id)
        )).scalars().all()
        timing.add_ms("db_ms", time.monotonic() - db_start)
        if not chunks:
            # The other operational failure: the note is there, with no
            # vectors. A fact about the indexer, not about the vault's
            # contents, so it carries its own marker and stays out of the
            # zero-result view.
            timing.record_results(())
            return _body_refusal(
                _not_embedded_message(path, source.file_path, source_stale),
                _RELATED_SOURCE_NOT_EMBEDDED_MARKER,
            )

        # The query vector: the mean of this note's own chunk vectors. NumPy is
        # still the right tool here (pgvector returns plain lists); what moved
        # to the database is the *scoring*, below.
        avg_list = np.mean(
            [np.asarray(c, dtype=float) for c in chunks], axis=0
        ).tolist()

        vector_start = time.monotonic()
        # Same HNSW tuning as semantic_search — see embeddings.py for the
        # full rationale, including why iterative_scan is what keeps a
        # filtered vector query from silently coming back empty. This query is
        # always filtered (`note_id != source.id`, plus the user scope), so it
        # is exposed to exactly the same post-filter candidate loss.
        await session.execute(text("SET LOCAL hnsw.ef_search = 80"))
        await session.execute(text("SET LOCAL random_page_cost = 1.1"))
        await session.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))

        private = "exclude" if not include_private and private_folders.enabled() else None
        stmt = find_related_stmt(source.id, avg_list, uid, limit, private=private)
        rows = (await session.execute(stmt)).all()

        # Zero-row exact fallback, as in semantic_search: an empty result from
        # an approximate filtered scan is ambiguous, so re-run the identical
        # statement as an exact sequential scan before believing it. It is
        # unconditional here and there (#127, D1a) — the owner predicate is
        # itself a filter, so there is no unfiltered form of this query.
        exact_fallback = False
        if not rows:
            # Transaction-scoped, like every other SET LOCAL here: it applies
            # to the re-run below and dies with this transaction. The session
            # closes immediately after the re-sort, so nothing else in this
            # call can inherit the exact plan — do not append further
            # statements to this block without re-reading that.
            await session.execute(text("SET LOCAL enable_indexscan = off"))
            rows = (await session.execute(stmt)).all()
            exact_fallback = True
        # The private notes the results would have held (P98): the same scan
        # over private notes only. No fallback of its own: empty undercounts.
        private_rows = (
            (await session.execute(find_related_stmt(source.id, avg_list, uid, limit, private="only"))).all()
            if private else []
        )
        timing.record("exact_fallback", exact_fallback)
        timing.add_ms("db_ms", time.monotonic() - vector_start)

        # `relaxed_order` does not promise a globally sorted stream, and the
        # scan was ordered by the half-precision index expression (#283, D19).
        # Re-sort by the selected full-precision `distance` **before** the
        # dedupe, so the nearest chunk per note and the presented order are
        # both full precision.
        rows = sorted(rows, key=lambda r: r.distance)
        # The owner-scoped transition count, in the vector query's snapshot.
        pending = await rechunk_pending_count(session, uid)

    hidden_suffix = ""
    if private:
        nearest: dict[int, float] = {}
        for r in private_rows:
            nearest[r.note_id] = min(float(r.distance), nearest.get(r.note_id, float("inf")))
        hidden_suffix = _private_hidden_suffix({"private_hidden": _related_hidden_count(rows, nearest, limit)})

    if not rows:
        # A **true** zero-result: the source exists, it is embedded, the exact
        # fallback has already re-run the query, and the vault holds nothing
        # near it. No marker — this is precisely the row the zero-result view
        # is built to count.
        timing.record_results(())
        # **The empty result is where the stale-source line matters most.** A
        # bare "no related notes" from a stale source is the reading a caller
        # acts on — that the note has no neighbours — when the truth is that
        # the vector searched with describes content the note no longer has.
        # A first draft put this line only above a non-empty list, which loses
        # it exactly where it explains the most.
        empty = [f"No related notes for `{_header_scalar(path)}`"]
        if source_stale:
            empty.append(_stale_source_line(path))
        return "\n".join(_with_transition(empty, pending)) + hidden_suffix

    # Dedupe by note_id, keeping the nearest chunk — ranked by the
    # full-precision cosine distance the database selected (#283: the scan
    # itself is ordered by the half-precision index expression), never by a
    # distance recomputed here. pgvector compares float32 vectors; NumPy would recompute in
    # float64 from the round-tripped values and order near-ties differently,
    # so a recomputed ranking could invert two rows relative to the ORDER BY
    # that selected them (and relative to the recall baseline). `similarity`
    # is the cosine similarity that distance encodes: `1 - distance`.
    best: dict[int, dict] = {}
    for r in rows:
        dist = float(r.distance)
        prev = best.get(r.note_id)
        if prev is None or dist < prev["distance"]:
            stale = r.embedded_content_hash != r.content_hash
            best[r.note_id] = {
                "path": r.file_path,
                "title": r.title,
                "tags": r.tags,
                "distance": dist,
                # Withheld for a stale row, exactly as `semantic_search` does
                # it: the chunk is the one field that is a verbatim quotation
                # of the note's text and the one a caller reproduces in an
                # answer. Both vector tools must behave the same way, or the
                # remedy depends on which tool the caller happened to reach
                # for.
                "chunk": None if stale else r.chunk_text,
                # Withheld on a stale row, absent on a pre-034 one (D6).
                "section": section_of(r, stale),
                "stale": stale,
                # From the durable column, never inferred from the number of
                # chunk rows: a capped note holds exactly the cap.
                "embedding_truncated": bool(r.chunks_truncated),
            }

    ranked = sorted(best.values(), key=lambda x: x["distance"])[:limit]
    # After the dedupe and the truncation to `limit`: the telemetry names what
    # the caller was handed, not what the overfetch scanned.
    timing.record_results(r["path"] for r in ranked)
    stale_count = sum(1 for r in ranked if r["stale"])
    truncated_count = sum(1 for r in ranked if r["embedding_truncated"])
    lines = [
        f"Top {len(ranked)} related notes for `{_header_scalar(path)}` — "
        f"{stale_count} stale, {truncated_count} truncated:\n"
    ]
    if source_stale:
        lines.append(_stale_source_line(path) + "\n")
    for r in ranked:
        tags_str = f" [{', '.join(r['tags'])}]" if r["tags"] else ""
        lines.append(
            f"- **{r['title']}** (`{r['path']}`){tags_str} — "
            f"sim: {1 - r['distance']:.3f}"
            f"{_degradation_suffix(r['stale'], r['embedding_truncated'])}"
            f"{_open_note_url.text_suffix(r['path'])}"
            f"{_section_locator(r.get('section'))}"
        )
        if r["chunk"] is None:
            lines.append(f"  > {_STALE_PREVIEW_NOTICE}")
        else:
            lines.append(f"  > {_preview_line(r['chunk'], 200)}…")
    lines.extend(_degradation_footer(stale_count, truncated_count))
    return "\n".join(_with_transition(lines, pending)) + hidden_suffix



def _related_hidden_count(rows, private_nearest: dict[int, float], limit: int) -> int:
    """How many private notes `find_related` would have listed (P98).

    Every private neighbour when the results did not fill `limit`, else those
    nearer than the last one listed; at most `limit`.
    """
    shown: dict[int, float] = {}
    for r in rows:
        shown[r.note_id] = min(float(r.distance), shown.get(r.note_id, float("inf")))
    if len(shown) >= limit:
        last = sorted(shown.values())[limit - 1]
        ahead = [d for d in private_nearest.values() if d < last]
    else:
        ahead = list(private_nearest.values())
    return min(len(ahead), limit)


@_tracked("find_orphans", ["folder", "limit"])
async def find_orphans_impl(folder: str | None = None, limit: int = 50) -> str:
    """Notes no note links to, and that hold no link themselves, dangling ones included."""
    from sqlalchemy import and_, or_, select, union
    from src.models.db import NoteLink, NoteMetadata

    uid = current_user_id.get()
    limit = max(1, min(limit, 500))

    async with async_session() as session:
        # The "connected" subquery collects every NoteLink endpoint id, and it
        # is closed over the owned set before it does so. `note_links` carries
        # no `user_id`, and the outer filter on `notes_metadata` is not enough:
        # a *foreign* note linking to an owned one puts the owned id into
        # `targets` and silently strips its orphan status — an edge the caller
        # cannot see deciding an answer about a note they own. So an edge
        # counts only when its source is owned **and** its target is either
        # owned or genuinely dangling (#127, D1).
        #
        # Keeping dangling edges in is today's behaviour, deliberately: a note
        # whose only link points at nothing is not an orphan here, and that is
        # unrelated to ownership.
        owned_ids = select(NoteMetadata.id).where(_note_owner_predicate(uid))
        edge_within_owned_set = and_(
            NoteLink.source_note_id.in_(owned_ids),
            or_(
                NoteLink.target_note_id.is_(None),
                NoteLink.target_note_id.in_(owned_ids),
            ),
        )
        sources = select(NoteLink.source_note_id.label("nid")).where(
            NoteLink.source_note_id.isnot(None), edge_within_owned_set
        )
        targets = select(NoteLink.target_note_id.label("nid")).where(
            NoteLink.target_note_id.isnot(None), edge_within_owned_set
        )
        connected = union(sources, targets).subquery()
        # Only the columns the listing renders (#280, D6). NULL `modified_at`
        # stays last; `file_path` breaks exact ties deterministically.
        stmt = select(
            NoteMetadata.file_path,
            NoteMetadata.title,
            NoteMetadata.tags,
            NoteMetadata.modified_at,
        ).where(NoteMetadata.id.notin_(select(connected.c.nid)))
        stmt = apply_note_filters(stmt, folder=folder, user_id=uid)
        stmt = stmt.order_by(
            NoteMetadata.modified_at.desc().nullslast(), NoteMetadata.file_path.asc()
        )
        notes, total = await _page_and_total(session, stmt, limit)

    if not notes:
        scope = f" in `{folder}`" if folder else ""
        return f"No orphan notes{scope}"
    lines = [_found(len(notes), total, "orphan notes")]
    for n in notes:
        mod = n.modified_at.strftime("%Y-%m-%d") if n.modified_at else "unknown"
        tags_str = f" [{', '.join(n.tags)}]" if n.tags else ""
        lines.append(
            f"- `{n.file_path}` — {n.title}{tags_str} (modified {mod})"
            f"{_open_note_url.text_suffix(n.file_path)}"
        )
    return "\n".join(lines)


_LINE_WITH_BREAK_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def _note_diff(path: str, old: str, new: str) -> str:
    """A unified diff in which every header and changed line stands on its own line.

    A last line with no line break is marked as `diff` does: run into the
    next one, `-old` and `+new` read as a single removed line.
    """
    import difflib

    diff = difflib.unified_diff(
        _LINE_WITH_BREAK_RE.findall(old), _LINE_WITH_BREAK_RE.findall(new), fromfile=path, tofile=path)
    return "".join(
        line if line.endswith(("\n", "\r")) else f"{line}\n\\ No newline at end of file\n" for line in diff)


@_tracked(
    "edit_note",
    # `replace_frontmatter` is logged because it is the destructive-intent flag
    # on this tool: it is the difference between a write that preserved the
    # note's frontmatter and one that replaced it wholesale, and an operator
    # reading `usage_logs` after a block went missing needs to see which was
    # asked for. `content` stays out, as it always has.
    # `expected_hash` is logged for every tool that accepts it (design D11):
    # it is a digest, not a secret, and an operator reading `usage_logs` after
    # a lost update needs to see which writes were guarded and against which
    # base.
    [
        "path", "append", "operation", "find", "section", "replace_all",
        "dry_run", "replace_frontmatter", "expected_hash",
    ],
    write_class=True,
)
async def edit_note_impl(
    path: str,
    content: str,
    append: bool = False,
    operation: str | None = None,
    find: str | None = None,
    section: str | None = None,
    replace_all: bool = False,
    dry_run: bool = False,
    replace_frontmatter: bool = False,
    expected_hash: str | None = None,
    allow_html: bool = False,
) -> str:
    """Edit an existing note in the vault.

    **Full replacement preserves an existing valid frontmatter block by
    default.** `content` is the note's new *body*; a valid line-1 `---` block
    is kept byte-identical ahead of it (with one `\\n` inserted when the block
    ends at EOF without a newline and `content` is non-empty). No property of
    `content`'s shape changes that — a leading `---`, or a complete
    mapping-shaped fenced block, is body. Pass `replace_frontmatter=True` to
    overwrite the whole file, frontmatter included; that is the escape hatch
    for replacing, dropping or repairing a block, and the only way to fix a
    malformed one. A note with no valid block (absent or malformed) is
    replaced wholesale by default, since there is nothing valid to preserve.

    **The round-trip guarantee covers a complete, unwindowed whole-note read
    only** — `read_note(path)` with no `section`, `offset=0` and `truncated`
    false in the response. Feed that response's `content` field back through
    default full replacement and the note is unchanged. A truncated read must
    be completed (page with `offset`) before it is written back. To change the
    frontmatter itself use `set_frontmatter` or edit the raw block with
    `find=`; the response's `frontmatter` JSON view is a lossy convenience and
    is never valid input to a write.

    **Section mode: what `content` replaces.** In section mode `content` is the
    section's **body**: the text beginning on the line immediately after the
    matched heading line, running to the next heading of equal-or-shallower
    depth or to end of note. The heading line itself is never removed or
    rewritten. A section write replaces that body **whole**, so anything
    `content` does not resend is **deleted** — a blank line, and a **fenced
    code block sitting directly under the heading**, included; there is no
    third region between the heading line and the body that survives a write.
    A blank line wanted between the heading and its content therefore belongs
    in `content`. `read_note(path, section=...)` is the matching read: its
    response carries the heading line in the `heading` field and the body in
    the `content` field, and this tool takes exactly that `content` — pass the
    field through unchanged; there is nothing to split off it and nothing to
    strip from it. (There used to be: the response was one rendered string and
    the docstrings had to describe recovering the body from it. Every such
    procedure was forgeable by a note's own frontmatter into a write that
    clobbered the section, which is why the response is fields now — #149,
    `docs/architecture/vault-tools.md`.) Every mode but `replace_frontmatter`
    writes the caller's text with the note's own most common line ending
    (CRLF, LF or a lone CR), so a note keeps its endings whatever the caller
    sends, and `find` matches whether the caller's text and the note use the
    same endings or not. Terminators outside the text written are untouched.

    Section mode resolves and replaces over the frontmatter-stripped body, so
    a YAML `#` comment is never selectable and never counted by an ordinal,
    and the block is reattached byte-identically. Over a *defective* block
    (unclosed fence, YAML error, non-mapping) a section write is refused by
    name; reads are deliberately asymmetric there — `read_note` still extracts
    from such a note, because a read destroys nothing.

    **A section write is also refused, by name and without writing, on a note
    containing a fence opener indented by one to three spaces that nothing
    below it closes.** Such an opener may sit inside a list item, whose code
    block ends where the item does; this server does not parse container
    blocks, so it cannot tell code from content there and will not guess.
    Reads stay asymmetric for the same reason as above: `read_note(section=…)`
    and the truncation outline keep resolving on such a note under the
    not-a-fence reading. Selector parity between the two tools is therefore a
    claim about **how a selector resolves on a write this tool admits**, not a
    promise that every readable section is writable.

    Every mode that writes confirms the caller's vault assignment immediately
    before it publishes (#88). `dry_run` publishes nothing and takes no
    confirmation — and must never be the reason a later mode skips one. The
    confirmation narrows the window to staging, the durability flush and one
    publishing call; it does not close it, at the same optimistic level as this
    tool's own `expected=` conflict check.

    **`expected_hash` binds the whole file, in every mode.** It is the
    caller-visible half of the pair: `expected=` below closes this call's
    read→rename window, `expected_hash` closes the caller's read→this call's
    read window (#205 D2). It is compared **immediately after the in-call read
    and before mode dispatch, the size cap, the `dry_run` diff and every no-op
    branch** — a diff or a "no changes" answer computed against a base the
    caller does not hold is a wrong answer, not a cheap one. A section write is
    bound to the *whole file's* hash because `#N` ordinals are positional, so a
    body-only digest could certify an unchanged body while an insertion above
    it changed which section the selector names (D5); the price is that an
    unrelated edit elsewhere refuses the safest mode, which is why the argument
    is optional.
    """
    if err := _require_write():
        return err

    # The tool's entry: ahead of `open_mutable`, `_leaf_state_error` and every
    # read, so a malformed hash outranks not-found, a symlinked leaf and the
    # size cap. A caller told "not found" for a call whose argument was never
    # valid fixes the wrong thing.
    if err := _precondition_syntax_error("edit_note", expected_hash, path=path):
        return err

    if operation is not None:
        operation = operation.lower()
        if operation not in {"append", "replace"}:
            return (
                _body_refusal('edit_note: operation must be "append" or "replace" '
                f'(got {operation!r}).', "invalid_argument")
            )
        if operation == "append":
            append = True

    selected = []
    if append:
        selected.append("append=True")
    if find is not None:
        selected.append("find=...")
    if section is not None:
        selected.append("section=...")
    if operation == "replace" and selected:
        selected.append('operation="replace"')
    if replace_frontmatter and selected:
        # `replace_frontmatter` selects wholesale full replacement, so it is
        # meaningless in the other three modes. Ignoring it there would be the
        # worse failure: a caller who passed it with `section=` believes the
        # block was replaced, and it was not.
        selected.append("replace_frontmatter=True")
    if len(selected) > 1:
        message = (
            "edit_note: choose at most one of append, find, section "
            f"(got {', '.join(selected)})."
        )
        if replace_frontmatter:
            message += (
                " replace_frontmatter applies to full replacement only — it "
                "is what makes a full replacement overwrite the frontmatter "
                "block instead of preserving it."
            )
        return _body_refusal(message, "invalid_argument")

    uid = current_user_id.get()
    from src.services.vault import parse_frontmatter_diagnose, replace_section

    try:
        # Resolved and *opened* before the read, so every mode — `dry_run`
        # included — refuses an alias rather than diffing (and then reporting
        # on) a note the caller did not name. Everything below acts on this
        # target's parent descriptor: no pathname is resolved again, so neither
        # an ancestor repointed nor the parent directory renamed between the
        # read and the write can redirect the write.
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with target:
        if err := _leaf_state_error(
            target,
            path,
            missing=f"Note not found: {path}. Use create_note to create it.",
        ):
            return err

        cap_name, cap_bytes = _note_precondition_cap()
        try:
            # The bounded incumbent read this tool has always performed: one
            # `fstat` and one read through the descriptor already open above,
            # bounded by this tool's own content cap, so the bytes measured are
            # the bytes hashed and no second pathname is resolved.
            existing_bytes = read_bytes_at(target, max_bytes=cap_bytes, label=path)
        except ValueError as e:
            # `read_bytes_at` raises `ValueError` only for an over-cap file
            # here — a non-regular leaf was refused by `_leaf_state_error`
            # above. A guarded call learns *why the guard could not run*
            # (`precondition_unavailable`, naming the cap) rather than being
            # told the file differs; an unguarded call with required mode off
            # keeps today's message, which is the compatibility rule.
            if err := _precondition_error(
                "edit_note",
                path,
                None,
                expected_hash,
                cap_name=cap_name,
                cap_bytes=cap_bytes,
                over_cap=True,
            ):
                return err
            return _body_refusal(f"Failed to read {path}: {e}", "size_limit")
        except Exception as e:
            # Includes OSError: an ELOOP from the `O_NOFOLLOW` read means the leaf
            # became a symlink after validation. That is a refusal, not a crash.
            return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

        # Immediately after the read and before everything else this tool does:
        # mode dispatch, the size cap, the `dry_run` diff and every no-op or
        # defect branch. Ordering here is observable and therefore normative.
        if err := _precondition_error(
            "edit_note",
            path,
            existing_bytes,
            expected_hash,
            cap_name=cap_name,
            cap_bytes=cap_bytes,
        ):
            return err

        try:
            existing = existing_bytes.decode("utf-8")
        except Exception as e:
            return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

        new_content: str | None = None
        success_message: str = f"Updated note: {path}"
        # The note's own line ending: what the caller's text is written with,
        # so a CRLF note stays CRLF and an LF one LF.
        eol = _dominant_eol(existing)

        if section is not None:
            # D5. A valid block is held out of the scan entirely, so heading
            # resolution, the replacement and the not-found/ambiguity listings
            # all run over exactly the text `read_note` scans — restoring the
            # selector parity the spec already promises — and the block is
            # reattached byte-identically. A *defective* block is refused
            # rather than scanned: over raw bytes a YAML `#` comment inside a
            # broken block is selectable as a heading, and the replacement span
            # can swallow the closing fence.
            _, stripped_body, diagnosis = parse_frontmatter_diagnose(existing)
            if diagnosis.defect is not None:
                return _frontmatter_defect_error("edit_note", path, diagnosis)
            scan_text = stripped_body if diagnosis.valid else existing
            # An indented fence opener with no closer below it is the one
            # shape the flat grammar cannot decide: under CommonMark the block
            # may end at an enclosing list item's end, so any flat reading
            # either splits a code block or extends a section over real
            # content. Reads keep working under the not-a-fence reading;
            # writes are refused by name, exactly as a defective frontmatter
            # block is (#150).
            if err := _unmatched_fence_error(path, scan_text, diagnosis):
                return err
            new_body, err = replace_section(scan_text, section, _to_eol(content, eol), eol)
            if err is not None:
                return _body_refusal(err, "selector_unresolved")
            new_content = diagnosis.block + new_body
        elif find is not None:
            if find == "":
                return (
                    _body_refusal("edit_note: find must be a non-empty string. "
                    "An empty find would match every position and corrupt the note.", "invalid_argument")
                )
            # Line endings don't matter for a match: each line break in
            # `find` matches any line ending in the note (CRLF, CR or LF),
            # never the LF half of a CRLF; the count and `replace_all` run
            # over those matches, and the replacement is written with the
            # note's own ending.
            find_re = _eol_insensitive(find)
            matches = list(find_re.finditer(existing))
            count = len(matches)
            content = _to_eol(content, eol)
            if count == 0:
                preview = existing[:500]
                return (
                    _body_refusal(f"Find text not found in {path}. "
                    f"First 500 chars of note:\n---\n{preview}\n---", "match_not_found")
                )
            if count > 1 and not replace_all:
                return (
                    _body_refusal(f"Find text matches {count} locations in {path}. "
                    "Provide more surrounding context to match a unique section, "
                    "or set replace_all=True.", "match_ambiguous")
                )
            if replace_all:
                new_content = find_re.sub(lambda _m: content, existing)
                success_message = (
                    f"Replaced {count} occurrence(s) in {path}"
                )
            else:
                new_content = find_re.sub(lambda _m: content, existing, count=1)
        elif append:
            new_content = existing + eol + _to_eol(content, eol)
        elif replace_frontmatter:
            # Today's behaviour, now opt-in: the whole file, frontmatter
            # included, becomes exactly `content`. Also the escape hatch for
            # dropping a block or repairing a defective one.
            new_content = content
        else:
            # D1/D2. `content` is always the new *body*; an existing valid
            # block is preserved byte-identically ahead of it. `content` is
            # NEVER classified — a body whose first line is a thematic break
            # `---`, or which itself opens with a complete mapping-shaped
            # fenced block (exactly what `read_note` returns for such a note),
            # is body. Three audit rounds established that destructive intent
            # cannot be inferred from content shape, so it is asked for
            # explicitly instead.
            _, _, diagnosis = parse_frontmatter_diagnose(existing)
            # The note keeps its own line endings (`replace_frontmatter=True`
            # is the byte-exact way to change them).
            content = _to_eol(content, eol)
            if not diagnosis.valid:
                # Nothing valid to preserve (absent or defective) — wholesale,
                # which is what keeps the repair path open without the flag.
                new_content = content
            else:
                block = diagnosis.block
                # A metadata-only note whose closing fence sits at EOF without
                # a terminator. Exactly one `\n` goes in, and only when there is
                # a body to separate — otherwise `---Body` would corrupt the
                # fence, or an empty `content` would gain a stray line.
                #
                # The test is "ends in a line terminator", not "ends in `\n`":
                # a lone-CR note's block ends `\r`, which already terminates
                # the fence line, and adding `\n` there would rewrite that
                # terminator to CRLF — the block would no longer be the
                # byte-identical slice this branch promises.
                separator = (
                    eol if content and not block.endswith(("\n", "\r")) else ""
                )
                new_content = block + separator + content

        # The plugins' checks, in every mode and on a dry run, before anything
        # else is said about the write.
        plugin_run = _plugins.NoteWriteRun("edit_note", target.rel, existing, dry_run=dry_run, user_id=uid,
                                           allow_html=allow_html)
        if new_content != existing and (refusal := await plugin_run.check(new_content)):
            return _body_refusal(refusal.message, refusal.code)

        # The plugins' rewrites, before the diff and the stamp.
        if new_content != existing:
            new_content = await plugin_run.rewrite(new_content)
            if new_content == existing:
                # A plugin's rewrite undid the whole change (a dropped title
                # heading that was all of it): nothing to write, in a dry run or not.
                return f"No changes for {path}" + plugin_run.render(dry_run=dry_run)

        # The agent-edit stamp, on a write that changes something (a no-op
        # stays a no-op), before the size cap and the diff so both see the
        # bytes that would be written.
        stamp_shift = 0
        if new_content != existing:
            unstamped_lines = _line_count(new_content)
            new_content = ai_edit_stamp.stamp(new_content, target.rel)
            stamp_shift = _line_count(new_content) - unstamped_lines

        # Bound the *result*, before the diff and before the atomic write, so an
        # over-cap edit is refused by the tool in every mode (including dry_run)
        # and nothing is written. Must stay ahead of the `expected=` write below,
        # which is what detects a concurrent read-modify-write conflict.
        if err := _note_size_error(new_content):
            return err

        if dry_run:
            if new_content == existing:
                return f"No changes for {path}"
            diff = _note_diff(path, existing, new_content)
            if not diff:
                return f"No changes for {path}"
            return (diff + plugin_run.render(shift=stamp_shift, dry_run=True)
                    + await _note_refs_report(uid, existing, new_content))

        # #88. Placed after the `dry_run` return above on purpose: a dry run
        # publishes nothing and so needs no confirmation, but every mode that
        # does publish takes its own — the dry run must never become the reason
        # a later write skipped one.
        try:
            err, _ = await _confirmed_publication(
                uid,
                lambda c: write_file_at(
                    target, new_content, expected=existing_bytes, confirmation=c
                ),
            )
            if err:
                return err
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
            if _is_in_call_conflict(e):
                # The *other* window, typed. Prose byte-unchanged, sentinel
                # appended, so an agent tells this from `stale_precondition`
                # by code: that one means "the file moved before you called,
                # and here is the new hash", this one means "the file moved
                # during my call, so no hash from before it can be valid".
                return _concurrent_write_refusal(str(e), path)
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Failed to write {path}: {e}", "io_failure")
        if new_content.encode("utf-8") != existing_bytes:
            # A rewrite to identical bytes changes nothing the feed reports.
            await _record_note_events(
                uid, [_content_event("modified", target.rel, new_content.encode("utf-8"))]
            )
            # #432: after the event, best effort and silent.
            await _refresh_after_write(
                uid, target, replaced=existing_bytes,
                published=new_content.encode("utf-8"),
            )
        # The link ends the first line, after the hash, as in create_note and
        # move_note: "I updated X" is when an agent points the owner to X.
        return success_message + _published_hash_clause(
            new_content.encode("utf-8")
        ) + _open_note_url.text_suffix(target.rel) + \
            plugin_run.render(shift=stamp_shift) + \
            await _note_refs_report(uid, existing, new_content)


# ────────────────────────────────────────────────────────────────────────────
# move_note
# ────────────────────────────────────────────────────────────────────────────


# The rewrite grammar. It MUST apply the same closed-class rules as the
# extraction grammar in `src/services/links.py` (see the long comment there):
# wikilink target/anchor/alias exclude `[` and `]`, markdown link text
# excludes `[`, the markdown href is length-bounded to 2,048 rather than
# bracket-free, and every quantifier is possessive. A class that can swallow
# the rest of a line before the tail fails makes `move_note(rewrite_links=…)`
# a quadratic stall for every other tenant, exactly as it did in extraction.
#
# Two divergences from `_MDLINK_RE` are PRE-EXISTING and deliberately left
# alone here — fixing either changes what `move_note` rewrites, which is its
# own change with its own audit. Both are recorded as known gaps in
# `tests/test_asvs_link_grammar.py`:
#   1. no CommonMark `<href>` alternative, so `[t](<a.md>)` is extracted but
#      never rewritten;
#   2. the anchor class is `[^)]` (crosses newlines) where extraction's is
#      `[^)\n]`.
#
# The markdown half is no longer a regex at all. `{1,2048}?` is linear but
# with a 2,048× constant — 4.7 s per 512 KiB of `[a](`, ≈ 90 s for a 10 MiB
# note — and `asyncio.to_thread` cannot shorten it, because CPython holds the
# GIL for the whole of one `re` step and a scan that matches nothing is a
# single step. `scan_md_links` is a hand-written linear scanner with EXACTLY
# these semantics; the two divergences above are its two keyword arguments,
# and the retired pattern is kept as a differential oracle in
# `tests/test_asvs_mdlink_scanner.py`. See the long comment in
# `src/services/links.py`.
_WIKILINK_REWRITE_RE = re.compile(
    r"(?P<embed>!)?\[\[(?P<target>[^\[\]\|#\n]++)"
    r"(?P<rest>(?:#[^\[\]\|\n]*+)?(?:\|[^\[\]\n]*+)?)\]\]"
)
# The rewrite grammar's markdown scan, as keyword arguments: no `<href>`
# alternative (divergence 1), anchor crosses newlines (divergence 2).
MDLINK_REWRITE_FLAGS = {"angle": False, "anchor_crosses_newlines": True}


class MoveRewriteCapExceeded(Exception):
    """One `move_note` source carries more rewrites than the per-note cap.

    The same bound the indexer applies to extraction (`MAX_LINKS_PER_NOTE`),
    applied to the *write* side, and for the same reason: a 10 MiB note of
    `[[Old]] ` holds ~1.7 million rewritable links, and rewriting them all
    would build a note whose `note_links` set the indexer then truncates at
    10,000 — the graph would assert a link set the vault bytes contradict.
    Raised out of the pure rewrite function and turned into an in-band
    refusal by `_move_note_locked`, which aborts the move **before any
    mutation**, exactly as the `MAX_NOTE_BYTES` and `MAX_MOVE_REWRITE_BYTES`
    preflight refusals do.
    """

    def __init__(self, source_path: str, count: int, cap: int):
        self.source_path = source_path
        self.count = count
        self.cap = cap
        super().__init__(
            f"{source_path} holds {count} links to rewrite, more than "
            f"MAX_LINKS_PER_NOTE={cap}"
        )


class MoveRewriteOverlap(Exception):
    """Two of one source's rewrites claim overlapping spans of the note.

    Sibling of `MoveRewriteCapExceeded`, with the same disposition: raised out
    of the pure rewrite function, turned into a whole-move refusal by
    `_move_note_locked` **before any mutation**.

    The spans come from two scans that are each non-overlapping, and they were
    believed unable to overlap *each other*. They can: a markdown link's
    ANCHOR class is `[^)]`, so `[x](Old.md#anchor[[Old]])` is one markdown
    link whose anchor contains a whole wikilink, and when both halves resolve
    to the moved note both are planned. There is no correct way to apply two
    replacements to one region — the retired reverse splice applied the inner
    one first and then used the outer one's now-stale `end`, deleting bytes
    *outside* the link (`…[[Old]])TAIL` came back as `…[[Old]])IL`) and
    reporting two successful rewrites — so this is refused rather than
    resolved. The agent renames the anchor, or moves without `rewrite_links`.
    """

    def __init__(
        self,
        source_path: str | None,
        first: tuple[int, int],
        second: tuple[int, int],
    ):
        self.source_path = source_path
        self.first = first
        self.second = second
        where = source_path or "the rewrite input"
        super().__init__(
            f"{where} holds two overlapping link rewrites: "
            f"{first[0]}–{first[1]} and {second[0]}–{second[1]}"
        )


def _splice_rewrites(
    content: str,
    rewrites: list[tuple[int, int, str]],
    source_path: str | None = None,
) -> str:
    """Apply `(start, end, replacement)` spans to `content` in one pass.

    **Linear, and byte-for-byte what the retired reverse-splice produced**
    for every plan it now accepts (overlapping ones are refused, below).
    The old shape was `out = out[:start] + repl + out[end:]` per rewrite over
    a descending sort — a fresh copy of the whole note per link, so a note of
    `[[Old]] ` cost 0.07 / 0.18 / 0.72 / 5.3 s at 64 / 128 / 256 / 512 KiB
    (clean O(n²), ~35 minutes at `MAX_NOTE_BYTES`) while holding the
    process-wide `_MOVE_REWRITE_LOCK` — one caller's move stalling every
    other tenant's, which is the exact shape of the extraction stall this
    change exists to close.

    The spans come from two non-overlapping scans (`_WIKILINK_REWRITE_RE`
    leftmost-non-overlapping, `scan_md_links` resuming at each match's end),
    and the cursor walk is equivalent to any per-span splice only while they
    do not overlap **each other**. They can: a markdown link's anchor class is
    `[^)]`, so a wikilink can sit inside a markdown link's anchor and both
    halves can resolve to the moved note.

    That is a **refusal**, not a fallback. This function used to hand such a
    plan to a reverse splice, on the theory that the retired implementation
    defined the answer. It does not define a correct one: applying the inner
    replacement first changes the string's length, so the outer one then
    splices at a stale `end` and deletes bytes *outside* the link, while the
    tool reports both rewrites as successes — a silent destructive write, the
    exact class this whole area exists to prevent. There is no right way to
    apply two replacements to one region, so an overlap raises
    `MoveRewriteOverlap` and `_move_note_locked` aborts the move before
    anything is renamed or written.
    """
    if not rewrites:
        return content
    ordered = sorted(rewrites, key=lambda r: r[0])
    cursor = 0
    previous = (0, 0)
    parts: list[str] = []
    for start, end, replacement in ordered:
        if start < cursor:
            raise MoveRewriteOverlap(source_path, previous, (start, end))
        parts.append(content[cursor:start])
        parts.append(replacement)
        cursor = end
        previous = (start, end)
    parts.append(content[cursor:])
    return "".join(parts)


class MoveNameBreaksLinks(Exception):
    """A wikilink cannot hold the path a link would need: `[[C# notes]]` names heading " notes" of note "C".

    `moved` is False when the path is another note's, whose bare name the moved note would take.
    """

    def __init__(self, path: str, moved: bool):
        self.moved = moved
        super().__init__(path)


class MoveBreaksProperties(Exception):
    """Rewriting this source's links would leave its frontmatter unreadable."""

    def __init__(self, source_path: str):
        self.source_path = source_path
        super().__init__(source_path)


def _index_after_move(pre_move_index: dict, from_rel: str, to_rel: str) -> dict:
    """The link index as it will stand once the note is at `to_rel`, under the same id."""
    from src.services.links import build_vault_index

    # A row still at `to_rel` is stale: the move refuses a taken destination.
    return build_vault_index(
        (to_rel if path == from_rel else path, note_id)
        for path, note_id in pre_move_index["paths"].items() if path != to_rel or path == from_rel
    )


#: Characters that end or escape a markdown link's bare href, or that start its anchor or query.
_HREF_UNSAFE_RE = re.compile(r"[\s%()<>#?\\]")


def _href(path: str) -> str:
    return _HREF_UNSAFE_RE.sub(lambda m: quote(m.group(0), safe=""), path)


def _rewrite_links_in_text(
    content: str,
    from_rel: str,
    to_rel: str,
    source_path: str,
    pre_move_index: dict,
    output_source_path: str | None = None,
    fence_scan=None,
    post_move_index: dict | None = None,
) -> tuple[str, int]:
    """Rewrite the links in `content` that the move would break, so each names
    the note it named before.

    Those are the links to the moved note, and any other whose target the move
    changes: a link of the moved note itself that only its old folder made
    resolve, or a bare name the moved note now takes.

    Preserves alias (`|...`) and anchor (`#...`) parts, except that an alias
    or markdown link text that is exactly the old note name becomes the new
    one (`_renamed_display`). For wikilinks to the moved note, a bare target
    stays bare (uses the new stem) when that still names it, and is otherwise
    written as the full path, like a path-style target (preserving any
    trailing `.md`). Markdown links always get a path relative to their note.
    Code blocks are skipped.

    `fence_scan` is the caller's already-computed `FULL_NOTE` scan of this
    exact `content` — the preflight has one, and passing it keeps the
    frontmatter partition to one run per note. Omitted, this scans for itself.
    `post_move_index` is `_index_after_move`'s, likewise.
    """
    from src.services.links import (
        FULL_NOTE,
        apply_fence_mask,
        is_web_href,
        resolve_target,
        scan_fences,
        scan_md_links,
        split_table_pipe,
    )

    from_id = pre_move_index.get("paths", {}).get(from_rel)
    if from_id is None:
        return content, 0
    if post_move_index is None:
        post_move_index = _index_after_move(pre_move_index, from_rel, to_rel)
    path_after = {note_id: path for path, note_id in post_move_index["paths"].items()}
    output_path = output_source_path or source_path

    def _new_path(target: str) -> str | None:
        """Where the note `target` names will be, or None when the link can stay as it is."""
        named = resolve_target(target, source_path, pre_move_index)
        if named is None:
            return None
        if named != from_id:
            # A tie the move makes would leave to Obsidian's load order which note opens; one there before stays.
            after = resolve_target(target, output_path, post_move_index, settle_ties=False)
            tied_before = resolve_target(target, source_path, pre_move_index, settle_ties=False) is None
            if after == named or (tied_before and resolve_target(target, output_path, post_move_index) == named):
                return None
        return path_after.get(named)

    to_stem = PurePosixPath(to_rel).stem

    # `FULL_NOTE`: `content` is the source note's raw bytes, frontmatter block
    # included, and the rewrite is spliced back into those same bytes.
    if fence_scan is None:
        fence_scan = scan_fences(content, context=FULL_NOTE)
    masked = apply_fence_mask(content, fence_scan)
    rewrites: list[tuple[int, int, str]] = []

    def _kept(start: int, masked_slice: str) -> str:
        """The bytes at a match's span, taken from `content`, not `masked`.

        The recognizers below run over `masked` — links inside code must not
        be rewritten, and that is the whole reason the mask exists. But every
        byte this function *writes back* has to come from the unmasked
        `content`: masking is a same-length substitution, so a span found in
        `masked` indexes the identical region of `content`, and splicing the
        masked slice instead replaced any inline code inside a link's alias,
        anchor or text with spaces — a silent destructive write on every
        `move_note(rewrite_links=True)` over a source like
        ``See [the `foo` option](Old.md)`` (#211).
        """
        return content[start:start + len(masked_slice)]

    def _unmasked_target(start: int, masked_slice: str) -> bool:
        """Is the part that DECIDES the rewrite free of masked bytes?

        The other half of #211. Slicing the written-back bytes out of
        `content` fixes what a rewrite publishes; it does not fix *which*
        links are rewritten, and that is decided from the masked target or
        href. The mask's filler is spaces, so ``[[`x`Old]]`` reaches
        `resolve_target` as `"   Old"`, strips to `Old`, and a move of
        `Old.md` rewrote a link that names a *different* note — publishing
        `[[New]]` over a link the author never pointed at the moved note.
        A candidate whose deciding span differs between `masked` and
        `content` is therefore skipped outright: this server cannot know what
        note the masked bytes were naming, and the safe answer on a
        destructive path is to leave the link exactly as written.
        """
        return content[start:start + len(masked_slice)] == masked_slice

    # A property's quotes may escape what a link holds. Every part of a rewrite is
    # put together as it reads, and escaped again when it is spliced in.
    plain = _as_its_quotes_read(content)

    from_stem = PurePosixPath(from_rel).stem

    def _renamed_display(display: str) -> str:
        """A link's display text, renamed with the note when it IS the name.

        Display text that is exactly the old note name (the stem, compared
        case-sensitively, surrounding whitespace ignored and kept) follows the
        rename; anything else — a custom label, a differently cased name, the
        full old path, `Foo > Heading` — is the author's own text and stays
        byte for byte. `display` comes from `content` (`_kept`), never from
        the mask.
        """
        core = display.strip()
        if core != from_stem or core == to_stem:
            return display
        # A new name that cannot stand literally in display text (a backtick
        # opens code, brackets and a backslash end or escape the link) would
        # turn a working link into a broken one: keep the text as written.
        if any(ch in to_stem for ch in "`[]\\%"):
            return display
        lead = display[: len(display) - len(display.lstrip())]
        trail = display[len(display.rstrip()):]
        return lead + to_stem + trail

    for m in _WIKILINK_REWRITE_RE.finditer(masked):
        target_raw = m.group("target")
        if not _unmasked_target(m.start("target"), target_raw):
            continue
        rest = plain(m.start("rest"), _kept(m.start("rest"), m.group("rest") or ""))
        target, escape = split_table_pipe(plain(m.start("target"), target_raw), rest.startswith("|"))
        target = target.strip()
        if not target:
            continue
        new_path = _new_path(target)
        if new_path is None:
            continue
        has_md = target.lower().endswith(".md")
        new_target = to_stem
        if "/" in target or has_md or resolve_target(
            to_stem, output_path, post_move_index, settle_ties=False
        ) != from_id or (
            new_path != to_rel
        ):
            new_target = new_path.removesuffix(".md") + (".md" if has_md else "")
        if any(ch in new_target for ch in "[]|#^"):
            raise MoveNameBreaksLinks(new_path, moved=new_path == to_rel)
        embed_prefix = "!" if m.group("embed") else ""
        # The anchor class excludes `|`, so the first `|` in `rest` opens the
        # alias.
        anchor, bar, alias = rest.partition("|")
        if bar and new_path == to_rel:
            alias = _renamed_display(alias)
        rewrites.append((
            m.start(), m.end(), f"{embed_prefix}[[{new_target}{anchor}{escape}{bar}{alias}]]"))

    for link in scan_md_links(masked, **MDLINK_REWRITE_FLAGS):
        if not _unmasked_target(link.href_start, link.href):
            continue
        href = plain(link.href_start, link.href).strip()
        if not href or is_web_href(href):
            continue
        new_path = _new_path(unquote(href).removesuffix(".md"))
        if new_path is None:
            continue
        anchor = plain(link.anchor_start, _kept(link.anchor_start, link.anchor))
        text = plain(link.text_start, _kept(link.text_start, link.text))
        if new_path == to_rel:
            text = _renamed_display(text)
        # Resolved from where the source is now, written relative to where it
        # will be: these differ for the moved note's own links.
        relative = posixpath.relpath(new_path, PurePosixPath(output_path).parent.as_posix())
        if resolve_target(
            relative, output_path, post_move_index, settle_ties=False
        ) != post_move_index["paths"][new_path]:
            # `Archive/Plan.md` names the one at the vault's root first.
            relative = f"./{relative}"
        rewrites.append((link.start, link.end, f"[{text}]({_href(relative)}{anchor})"))

    if not rewrites:
        return content, 0
    # Bounded per source by the same cap the indexer applies to extraction.
    # Raised, not truncated: a partial rewrite would leave some links pointing
    # at a path the move is about to vacate, reported as a success.
    if len(rewrites) > MAX_LINKS_PER_NOTE:
        raise MoveRewriteCapExceeded(source_path, len(rewrites), MAX_LINKS_PER_NOTE)
    return _splice_keeping_properties(content, rewrites, source_path), len(rewrites)


def _still_names_old_place(content: str, from_rel: str, source_path: str, output_path: str,
                           pre_move_index: dict, post_move_index: dict) -> bool:
    """Whether `content`, once rewritten, still holds a link the move breaks: a form the
    rewriter doesn't write, such as `[text](<Old.md>)`. The result then says so."""
    from src.services.links import FULL_NOTE, extract_links, extract_property_links, resolve_target
    from src.services.vault import parse_frontmatter

    moved = pre_move_index["paths"].get(from_rel)
    return any(
        resolve_target(link.target, source_path, pre_move_index) == moved
        and resolve_target(link.target, output_path, post_move_index) != moved
        for link in (*extract_links(content, context=FULL_NOTE), *extract_property_links(parse_frontmatter(content)[0]))
    )


def _as_its_quotes_read(content: str):
    """A function from a position in `content` and the text there to that text as it reads: in a quoted
    property, `L''été` is `L'été`. Elsewhere, the text itself."""
    from src.services.vault import parse_frontmatter_diagnose

    spans: list[tuple[int, int, str]] | None = None

    def read(start: int, raw: str) -> str:
        nonlocal spans
        if "''" not in raw and "\\" not in raw:
            return raw
        if spans is None:
            diagnosis = parse_frontmatter_diagnose(content)[2]
            spans = []
            if diagnosis.valid and diagnosis.yaml_text:
                at = diagnosis.block.index(diagnosis.yaml_text)
                spans = [(at + s.start_mark.index, at + s.end_mark.index, s.style)
                         for s in _yaml_scalars(diagnosis.yaml_text) if s.style in ("'", '"')]
        for begin, end, style in spans:
            if begin < start < end:
                return _read_quoted(raw, style)
        return raw

    return read


def _read_quoted(raw: str, style: str) -> str:
    """Part of a quoted YAML text, read. As it is when the part doesn't stand alone, such as half an escape."""
    try:
        return yaml.safe_load(style + raw + style)
    except yaml.YAMLError:
        return raw


def _splice_keeping_properties(content: str, rewrites: list[tuple[int, int, str]], source_path: str) -> str:
    """`_splice_rewrites`, with each new name in a property escaped as the quotes around that link need.

    `up: '[[Old]]'` renamed to `L'été` must become `up: '[[L''été]]'`, while
    `"[[Old]]"` and a plain value take the name as it is. The new texts come as
    they read (`_as_its_quotes_read`). Refused unless every
    property then reads as before with the new names in it.
    """
    from src.services.vault import parse_frontmatter_diagnose

    diagnosis = parse_frontmatter_diagnose(content)[2]
    block_end = len(diagnosis.block)
    if not diagnosis.valid or not any(start < block_end for start, _, _ in rewrites):
        return _splice_rewrites(content, rewrites, source_path)
    at = diagnosis.block.index(diagnosis.yaml_text) if diagnosis.yaml_text else 0
    scalars = _yaml_scalars(diagnosis.yaml_text)
    starts = [at + scalar.start_mark.index for scalar in scalars]
    expected = [scalar.value for scalar in scalars]
    escaped = []
    for start, end, new in rewrites:
        i = bisect.bisect_right(starts, start) - 1
        if start >= block_end:
            pass
        elif i >= 0 and end <= at + scalars[i].end_mark.index:
            style, old = scalars[i].style, content[start:end]
            if style in ("'", '"'):
                old = _read_quoted(old, style)
            expected[i] = expected[i].replace(old, new)
            if style == "'":
                new = new.replace("'", "''")
            elif style == '"':
                new = json.dumps(new, ensure_ascii=False)[1:-1]
        elif i + 1 < len(starts) and starts[i + 1] < end:
            # `up: [[Old]]` with no quotes is a list in a list, whose scalar is the name.
            expected[i + 1] = new.strip("[]")
        escaped.append((start, end, new))
    result = _splice_rewrites(content, escaped, source_path)
    after = parse_frontmatter_diagnose(result)[2]
    if not after.valid or [scalar.value for scalar in _yaml_scalars(after.yaml_text)] != expected:
        raise MoveBreaksProperties(source_path)
    return result


def _yaml_scalars(yaml_text: str) -> list[yaml.ScalarToken]:
    """The scalars of a block that parses, in order: a link outside them all is in a comment."""
    return [token for token in yaml.scan(yaml_text, Loader=yaml.SafeLoader) if isinstance(token, yaml.ScalarToken)]


def _rewrite_failure_warning(
    failed_sources: list[str],
    *,
    stopped: str | None = None,
    admitted_root: str | None = None,
) -> str | None:
    """Describe backlink rewrites that did not happen after the move committed.

    `stopped` switches the wording to one of the two #88 partial outcomes, and
    `admitted_root` names the root the move completed in:

    - `"reassigned"` — an administrator changed the vault assignment part way
      through, the confirming read said so, and the rewrites were stopped.
    - `"unavailable"` — the confirming read **failed**, so this server cannot
      say what the assignment is. Named as an outage rather than as a
      reassignment: reporting a database failure as an administrator's action
      states something nobody did, and an agent that relays it to a human has
      then relayed a fiction.

    Both reuse this one idiom rather than inventing a second reporting
    mechanism — they are new *reasons*, not a new mechanism — and it is what
    stops a half-rewritten link graph being reported as a clean move, which is
    precisely the "graph asserting a link the vault bytes do not contain" the
    preflight exists to prevent.
    """
    if not failed_sources:
        return None
    preview = ", ".join(failed_sources[:3])
    if len(failed_sources) > 3:
        preview += f", and {len(failed_sources) - 3} more"
    where = f" ({admitted_root})" if admitted_root else ""
    if stopped == "reassigned":
        return (
            "partial success: the note was moved in the vault this call was "
            f"admitted for{where}, but the vault assignment changed while the "
            "call was in flight, so the link rewrites were stopped. "
            f"{len(failed_sources)} note(s) still link to the old path and "
            f"were left unrewritten: {preview}"
        )
    if stopped == "unavailable":
        return (
            "partial success: the note was moved in the vault this call was "
            f"admitted for{where}, but the vault assignment could not be "
            "re-read before the link rewrites — the database was unreachable. "
            "This is a confirmation outage, not a reassignment: nobody is "
            "known to have changed the assignment. The rewrites were stopped, "
            f"so {len(failed_sources)} note(s) still link to the old path and "
            f"were left unrewritten: {preview}"
        )
    if stopped == "db_failed":
        return (
            "partial success: the note was moved, but the index update for the "
            "move failed, so the link rewrites were stopped to keep the moved "
            "note's bytes as renamed (the next index pass pairs the move). "
            f"{len(failed_sources)} note(s) still link to the old path and "
            f"were left unrewritten: {preview}"
        )
    return (
        "partial success: note moved, but link rewrites failed in "
        f"{len(failed_sources)} note(s): {preview}"
    )


def _owner_predicate_for(entity, uid: int | None):
    """The ownership predicate for one `notes_metadata` entity or alias.

    Takes the entity so a graph query can carry the predicate in a JOIN's ON
    clause — for an outer join that is the difference between "this edge
    resolves to nothing I own" and "drop the row entirely", and dangling links
    must still be reported (#127, D1).
    """
    return entity.user_id.is_(None) if uid is None else entity.user_id == uid


def _note_owner_predicate(uid: int | None):
    """Return the exact NoteMetadata ownership predicate for a vault context.

    Total over `uid`: `None` is `IS NULL`, never "no predicate". Read paths use
    the same mapping as the write paths — see `apply_note_filters`.
    """
    from src.models.db import NoteMetadata

    return _owner_predicate_for(NoteMetadata, uid)


async def _stale_extraction_error(session, uid) -> str | None:
    """Refuse a rewrite-enabled move while this owner's re-derivation is open.

    `None` when every one of the caller's rows is stamped with the current
    grammar, so the caller can use it as a guard.

    Owner-scoped, and that is load-bearing on a multi-user server: another
    user's unfinished pass says nothing about whether *this* caller's
    `note_links` rows can be trusted, and refusing on it would wedge every
    account behind one idle vault.

    One indexed row, `LIMIT 1` — the predicate is over
    `(user_id, extraction_version)` on a table already indexed by `user_id`, so
    it costs one row read on the overwhelmingly common path where nothing is
    stale.
    """
    from sqlalchemy import select

    from src.models.db import NoteMetadata
    from src.services.indexer import CURRENT_EXTRACTION_VERSION

    stale = (
        await session.execute(
            select(NoteMetadata.file_path)
            .where(_note_owner_predicate(uid))
            .where(NoteMetadata.extraction_version != CURRENT_EXTRACTION_VERSION)
            .limit(1)
        )
    ).all()
    if not stale:
        return None
    return (
        _body_refusal("Move aborted: this vault's index is still being re-derived after a "
        "note-parsing change, so the link graph is not yet a trustworthy list "
        "of the notes that link here — a link the previous parser read as code "
        "has no row yet, and rewriting would silently leave it pointing at the "
        f"old path (first note still pending: {stale[0].file_path}). Nothing was "
        "moved, rewritten or reindexed. The re-derivation runs automatically "
        "on the indexer's next pass (within about two minutes); retry after "
        "that, or move now with rewrite_links=False and update the links "
        "yourself.", "index_not_ready")
    )


async def _refresh_index_before_move(uid: int | None) -> str | None:
    """Run the pre-move index refresh; a refusal string if it cannot finish.

    A seam of its own so offline tests, which have no database, can stand in
    for the pass (`tests/conftest.py`); the pass itself is
    `indexer.refresh_index_for_move`.
    """
    from src.services import indexer

    try:
        await indexer.refresh_index_for_move(
            uid, wait_seconds=settings.move_index_refresh_wait_seconds
        )
    except indexer.MoveRefreshRefused as e:
        return _body_refusal(
            f"Move aborted: {e}. With rewrite_links=True the move first brings "
            "the link index up to date, so that every note linking here is "
            "found, since without that, links written recently would be left "
            "pointing at the old path. Nothing was moved or rewritten (the "
            "index itself may have been brought partly up to date). Retry in "
            "a minute, or move with rewrite_links=False and update the links "
            "yourself.",
            "index_not_ready",
        )
    return None


def _ensure_move_source_in_index(index: dict, from_rel: str) -> None:
    """Make stale/missing metadata unable to suppress moved-note self rewrites."""
    from src.services.links import add_to_vault_index

    if from_rel in index["paths"]:
        return
    add_to_vault_index(index, from_rel, -1)


@_tracked(
    "move_note",
    ["from_path", "to_path", "rewrite_links", "expected_hash"],
    write_class=True,
)
async def move_note_impl(
    from_path: str,
    to_path: str,
    rewrite_links: bool = False,
    expected_hash: str | None = None,
) -> str:
    """Move (rename or relocate) a note inside the vault.

    **`rewrite_links=True` preflights every source it would rewrite — the
    moved note's own body included — and refuses the whole move, before the
    rename, if any of them contains a fence opener indented by one to three
    spaces that nothing below it closes.** The refusal names each such source
    and where its opener sits. Rewriting mutates note text, and a link under
    an unmatched indented opener may be inside a list item's code block, which
    this server does not parse; it will not silently rewrite text whose
    code-or-content status it had to guess. `rewrite_links=False` is
    unaffected and remains the way to move such a note.

    Confirms the caller's vault assignment immediately before the `renameat2`
    that commits the move **and again before every link rewrite** (#88): the
    metadata transaction between them is an `await` of unbounded duration, so
    one confirmation cannot cover both. A rewrite refused after the move has
    committed — whether because the assignment changed or because the
    confirming read itself failed — stops the loop and is reported as a partial
    outcome naming which of the two it was; the move is not rolled back, and
    the metadata rows keep describing where the note now is. Each publication
    therefore carries its own narrowed window rather than one for the whole
    call; the tool has several such windows and can be refused part way
    through.

    **`expected_hash` binds `from_path`'s own bytes and nothing else** (design
    D8): it is compared in the preflight, before the rename and before any
    rewrite, and the backlink sources a `rewrite_links=True` move would rewrite
    are unbound because the caller never read them. Success reports the hash of
    the bytes **actually published at the destination** — see the matrix in
    `_move_note_locked`.
    """
    if err := _require_write():
        return err

    # The tool's entry: ahead of the descriptor gate, `open_mutable` and every
    # read, so a malformed hash outranks a missing source and a symlinked leaf
    # at either endpoint.
    if err := _precondition_syntax_error("move_note", expected_hash, path=from_path):
        return err

    if from_path.lower().endswith(".md") and not to_path.endswith(".md"):
        folder = to_path.rstrip("/")
        return _body_refusal(
            f"move_note: {to_path} doesn't end in .md, so the note would drop out of every search and listing. "
            f"Nothing was moved. To rename it, give {folder}.md; to move it into that folder, "
            f"{folder}/{PurePosixPath(from_path).name}.", "invalid_argument")

    uid = current_user_id.get()
    # A move that rewrites links pins one descriptor per planned rewrite for
    # the whole preflight-plus-rewrite span. Two such moves running at once can
    # jointly exhaust the process table even though each is inside its own
    # budget, so they are serialised — the bound has to hold for the process,
    # not per call. Moves without rewrites pin two descriptors and are not
    # serialised.
    async with _move_rewrite_gate(rewrite_links):
        return await _move_note_locked(
            from_path, to_path, rewrite_links, uid, expected_hash
        )


# Process-wide, so the descriptor budget is a bound on the *process* and not
# merely on each call: two moves that are each inside their own budget can
# still exhaust the table between them. Held for the whole preflight-plus-
# rewrite span, which is exactly the span descriptors are pinned for.
_MOVE_REWRITE_LOCK = asyncio.Lock()


@asynccontextmanager
async def _move_rewrite_gate(rewrite_links: bool):
    """Serialise moves that rewrite links; let plain moves through."""
    if not rewrite_links:
        yield
        return
    async with _MOVE_REWRITE_LOCK:
        yield


def _archive_counterpart_hint(uid: int | None, from_rel: str, to_rel: str) -> str | None:
    """A note for `move_note`'s result when the folder the note left has a
    counterpart under `ARCHIVE_FOLDER`, or None.

    The archive mirrors the tree outside it, so when a folder is renamed, moved
    or split, its counterpart should follow. This server only says so: it never
    moves archive content. Silent when the setting is unset, when the note
    stays in its folder or sits at the root, and when either end of the move is
    inside the archive (that is archiving, not restructuring). Read-only and
    best-effort: any error is no hint.
    """
    archive = settings.archive_folder
    if not archive:
        return None
    src_dir = posixpath.dirname(from_rel)
    dst_dir = posixpath.dirname(to_rel)
    if not src_dir or src_dir == dst_dir:
        return None

    def inside_archive(rel_dir: str) -> bool:
        return rel_dir == archive or rel_dir.startswith(archive + "/")

    if inside_archive(src_dir) or inside_archive(dst_dir):
        return None
    counterpart = f"{archive}/{src_dir}"
    try:
        st = os.lstat(_vault_root(uid) / counterpart)
    except Exception:  # an unassigned or quarantined root, too: the move stood
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return (
        f"note: the folder this note left, {src_dir}/, has a counterpart "
        f"{counterpart}/, and since the archive mirrors the tree, if {src_dir}/ was "
        f"renamed, moved or split, move or rename {counterpart}/ to match, or "
        f"ask the user. Nothing under {archive}/ was changed."
    )


async def _links_ending_with(session, uid: int | None, path: str) -> dict[int, tuple[str, str]]:
    """The resolved links whose text ends with the name of `path`: link id → the note holding it, the note it names."""
    from sqlalchemy import func, or_, select
    from sqlalchemy.orm import aliased

    from src.models.db import NoteLink, NoteMetadata
    from src.services.links import link_name

    target = aliased(NoteMetadata)
    written = func.lower(func.normalize(NoteLink.target_path))
    name = link_name(path)
    rows = await session.execute(
        select(NoteLink.id, NoteMetadata.file_path, target.file_path.label("names"))
        .join(NoteMetadata, NoteLink.source_note_id == NoteMetadata.id)
        .join(target, NoteLink.target_note_id == target.id)
        .where(or_(written.endswith(name, autoescape=True), written.endswith(f"{name}.md", autoescape=True)),
               _owner_predicate_for(target, uid), _note_owner_predicate(uid))
    )
    return {r.id: (r.file_path, r.names) for r in rows.all()}


async def _linking_notes(session, uid: int | None, path: str) -> set[str]:
    """The notes, other than `path`, holding a link that names it."""
    from sqlalchemy import select
    from sqlalchemy.orm import aliased
    from src.models.db import NoteLink, NoteMetadata

    target = aliased(NoteMetadata)
    rows = await session.execute(
        select(NoteMetadata.file_path)
        .join(NoteLink, NoteLink.source_note_id == NoteMetadata.id)
        .join(target, NoteLink.target_note_id == target.id)
        .where(target.file_path == path, _owner_predicate_for(target, uid), _note_owner_predicate(uid))
        .distinct()
    )
    return {r.file_path for r in rows.all()} - {path}


def _links_left_note(from_rel: str, notes: list[str], *, rewrote: bool) -> str:
    """Said on every move, so a broken link is known while it is cheap to fix."""
    shown = ", ".join(notes[:MOVE_LEFT_LINKS_SHOWN])
    more = f" and {len(notes) - MOVE_LEFT_LINKS_SHOWN} more" if len(notes) > MOVE_LEFT_LINKS_SHOWN else ""
    how = ("by hand, since they are written in a form this tool doesn't rewrite, such as `[text](<name.md>)`"
           if rewrote else "(rewrite_links=True does it with the move)")
    return (f"{len(notes)} note(s) still link to {from_rel}, which no longer names this note: "
            f"{shown}{more}. Update those links {how}")


def _path_refusal(e: Exception) -> BodyOutcome:
    """The refusal for a path (or its text) a guard turned down. A read-only
    path has a code of its own, since agents act on the code, and what helps
    is telling the user, not sending the path again corrected."""
    return _body_refusal(str(e), "read_only_path" if isinstance(e, read_only_paths.ReadOnlyPath)
                         else "validation_failed")


def _links_read_only_note(from_rel: str, notes: list[str]) -> str:
    """Said when a note this server may not write (`READ_ONLY_PATHS`) links to the moved one."""
    shown = ", ".join(notes[:MOVE_LEFT_LINKS_SHOWN])
    more = f" and {len(notes) - MOVE_LEFT_LINKS_SHOWN} more" if len(notes) > MOVE_LEFT_LINKS_SHOWN else ""
    return (f"{len(notes)} note(s) that are read-only through this server still link to {from_rel}: {shown}{more}. "
            "Tell the user, since only someone with direct access to the vault's files can update those links")


def _links_taken_note(to_rel: str, taken: list[tuple[str, str]]) -> str:
    """Said when the note's new place takes links that named another note of that name."""
    shown = ", ".join(f"{source} (named {names})" for source, names in taken[:MOVE_LEFT_LINKS_SHOWN])
    more = f" and {len(taken) - MOVE_LEFT_LINKS_SHOWN} more" if len(taken) > MOVE_LEFT_LINKS_SHOWN else ""
    said = (f"links in {len(taken)} note(s) that named another note now open {to_rel}: {shown}{more}. "
            "Give those links the other note's full path if that is the one they mean")
    locked = sorted({source for source, _ in taken if read_only_paths.protecting_entry(source) is not None})
    if locked:
        said += f". {', '.join(locked)}: read-only through this server, so tell the user about those links instead"
    return said


MOVE_LEFT_LINKS_SHOWN = 10


async def _move_note_locked(
    from_path: str,
    to_path: str,
    rewrite_links: bool,
    uid: int | None,
    expected_hash: str | None = None,
) -> str:
    """`move_note`'s body, under the descriptor gate. See `move_note_impl`.

    **What the success result's `content_hash` is** (design D4). A
    `rewrite_links=True` move publishes twice — the `renameat2`, then the moved
    note's own body rewrite — and the second can fail after the first has
    committed, so the reported value is always the hash of the bytes *actually
    published*, never of bytes this call intended to publish:

    - plain move (`rewrite_links=False`) → the moved bytes, read back through
      the destination's own verified descriptor;
    - the moved note's own rewrite published → the post-rewrite bytes;
    - that rewrite failed **without observing a change** (I/O, a stopped loop
      under a reassignment or a confirmation outage) → the rename's bytes,
      which are what is on disk;
    - that rewrite lost the in-call conflict (`concurrent_write`) → **no hash
      at all**: the destination holds a third writer's bytes this call never
      read, and naming the rename's hash would hand back a token that binds
      nothing;
    - a **backlink source's** rewrite failing changes none of the above.

    A post-rename failure is a **partial success**, never a whole-call refusal,
    and never carries `nothing_written: true`: the move happened, and a caller
    told otherwise goes looking for a note that has already relocated.
    """
    from sqlalchemy import func, select, update
    from src.models.db import NoteLink, NoteMetadata
    from src.services.links import build_vault_index, link_name

    # Every target below is resolved and opened exactly once and closed in the
    # `finally`. The descriptors are what the move and the rewrites act on, so
    # renaming a parent directory mid-call cannot redirect either. Both
    # endpoints are acquired inside the same guard: a non-`ValueError` failure
    # opening the destination would otherwise strand the source's descriptors.
    targets: list = []
    shared_root_fd: int | None = None
    try:
        try:
            src_target = open_mutable(from_path, user_id=uid)
            targets.append(src_target)
            dst_target = open_mutable(to_path, user_id=uid)
            targets.append(dst_target)
        except ValueError as e:
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Could not open {from_path} or {to_path}: {e}", "io_failure")
        if err := _leaf_state_error(
            src_target,
            from_path,
            missing=f"Source note not found: {from_path}",
        ):
            return err

        # The precondition, before the rename and before any rewrite — and
        # before the index queries and the preflight too, so a refused move
        # costs the database nothing. It binds `from_path`'s own bytes only,
        # and the refusal says so. Read only when a hash was supplied or the
        # deployment requires one: an unguarded move reads nothing here that it
        # does not read today. (Under required mode the read is what tells an
        # over-cap source from a missing hash, which the ladder ranks in that
        # order.)
        if expected_hash is not None or settings.write_precondition_required:
            _, note_cap_bytes = _note_precondition_cap()
            try:
                incumbent, over_cap = _read_incumbent(
                    src_target, from_path, note_cap_bytes
                )
            except OSError as e:
                return _body_refusal(f"Failed to read {from_path}: {e}", "io_failure")
            if incumbent is None and not over_cap:
                return _body_refusal(f"Source note not found: {from_path}", "not_found")
            if err := _move_precondition_error(
                from_path, incumbent, expected_hash, over_cap=over_cap
            ):
                return err

        # Both targets carry `resolved_parent / name`, so `rel` is the path the
        # indexer stores for a note reached through a symlinked folder — the DB
        # rows below, and the backlink lookup keyed on `from_rel`, line up with it.
        from_rel = src_target.rel
        to_rel = dst_target.rel

        # The destination's name, through the plugins' `check_name`: before
        # the index queries, the preflight and the rename.
        name_err, name_flag = await _note_name_check(uid, "move_note", to_rel, from_rel)
        if name_err:
            return name_err

        pre_move_index: dict | None = None
        rewrite_sources: list[str] = [from_rel] if rewrite_links else []
        only_namesakes: set[str] = set()
        if rewrite_links:
            # The inventory below is `note_links`, which only an index pass
            # writes. Without this refresh, a link written since the last
            # pass (up to `INDEX_INTERVAL_SECONDS` ago, longer behind a slow
            # pass) had no row, so the move left it at the old path and
            # reported success. The refresh runs the index stage for this
            # scope now, or the move is refused here, before anything moved.
            if err := await _refresh_index_before_move(uid):
                return err
            # The precondition again: the refresh can take tens of seconds
            # (its lock wait, then the pass), and the check above binds the
            # bytes as they were before it (review, 2026-11-09).
            if expected_hash is not None:
                _, note_cap_bytes = _note_precondition_cap()
                try:
                    incumbent, over_cap = _read_incumbent(
                        src_target, from_path, note_cap_bytes
                    )
                except OSError as e:
                    return _body_refusal(f"Failed to read {from_path}: {e}", "io_failure")
                if incumbent is None and not over_cap:
                    return _body_refusal(f"Source note not found: {from_path}", "not_found")
                if err := _move_precondition_error(
                    from_path, incumbent, expected_hash, over_cap=over_cap
                ):
                    return err
            async with async_session() as session:
                rows_stmt = select(NoteMetadata.file_path, NoteMetadata.id).where(
                    _note_owner_predicate(uid)
                )
                rows = (await session.execute(rows_stmt)).all()
                pre_move_index = build_vault_index([(r.file_path, r.id) for r in rows])
                _ensure_move_source_in_index(pre_move_index, from_rel)
                target_id = pre_move_index["paths"].get(from_rel)
                if target_id is not None:
                    src_q = (
                        select(NoteMetadata.file_path)
                        .join(NoteLink, NoteLink.source_note_id == NoteMetadata.id)
                        .where(NoteLink.target_note_id == target_id)
                        .distinct()
                    )
                    src_q = src_q.where(_note_owner_predicate(uid))
                    src_rows = (await session.execute(src_q)).all()
                    rewrite_sources.extend(r.file_path for r in src_rows)
                    # The new place can also take links from a namesake
                    # (`[[Log]]`), so the notes holding links by that name are
                    # planned too; most turn out to need nothing.
                    linking = set(rewrite_sources)
                    namesakes = await _links_ending_with(session, uid, to_rel)
                    rewrite_sources.extend(sorted({source for source, _ in namesakes.values()}))
                    rewrite_sources = list(dict.fromkeys(rewrite_sources))
                    only_namesakes = set(rewrite_sources) - linking

                # **That inventory is `note_links`, so it is only as good as
                # the grammar that built it (#150).** While any row in this
                # caller's scope still carries a stale extraction marker, some
                # of those rows came out of the previous fence grammar — and a
                # link the old grammar masked as code but the new one reads as
                # prose has NO row at all, so it is not in `rewrite_sources`
                # and never will be on this call. The move would then succeed,
                # report success, and silently strand that link: exactly the
                # class of failure the rest of this preflight exists to
                # prevent. Checked here, still before the rename, and it clears
                # itself once the re-derivation pass finishes.
                if err := await _stale_extraction_error(session, uid):
                    return err

        # ── Phase 1: preflight ──────────────────────────────────────────────────
        # Compute every rewritten body *before* anything is mutated. If one would
        # exceed the note cap the whole move aborts: the alternative (move, update
        # note_links, then skip the over-cap source) leaves the graph asserting a
        # link the vault bytes do not contain, and an agent acting on that graph
        # never sees the discrepancy.
        #
        # Memory: `read_bytes_at` bounds each source at MAX_NOTE_BYTES, but the number
        # of sources is unbounded — a target with hundreds of near-cap backlinks
        # would buffer gigabytes before a single byte is mutated. So the originals
        # and the rewrites are summed as they accumulate and the move aborts (still
        # before any mutation) once that total would exceed MAX_MOVE_REWRITE_BYTES.
        planned_rewrites: list[tuple[str, object, bytes, str, int]] = []
        rewrite_bytes_held = 0
        failed_rewrite_sources: list[str] = []
        unwritten_forms: list[str] = []
        # Sources the flat fence grammar cannot decide. Collected across the
        # whole preflight and refused as a set *before* phase 2, so the move
        # is never published half-decided; see `_unmatched_fence_error`.
        undecidable_sources: list[tuple[str, tuple]] = []
        # One vault-root descriptor for the whole rewrite phase, shared by every
        # planned rewrite (`MutableTarget.share_root`). It is a `dup` of a root
        # the kernel has already proved, never a fresh open of the root
        # *pathname* — re-resolving the name is the substitution surface #59
        # exists to close, and a `dup` resolves nothing.
        #
        # Each target still needs *a* root after its publish: since the chain
        # rule (#97) a successful write flushes every directory above its
        # parent, up to the root, and a target with no root descriptor cannot
        # look those up. Releasing the root — the previous shape — silently
        # reduced every backlink rewrite to a leaf-parent flush.

        def drop(candidate) -> None:
            """Close a per-source target we are not going to keep.

            A backlink source only has to stay open if its rewrite is actually
            *planned*: the point of holding it is that the phase-1 read and the
            phase-3 write go through one descriptor. Every other exit — not a
            file, nothing to rewrite, a failed read — has no phase 3, so
            holding the descriptor would pin one fd per source for the whole
            call and a hub note with hundreds of backlinks would exhaust the
            table. `targets` keeps the entry as a backstop; `close()` is
            idempotent, and the two move endpoints are never dropped here
            because the move itself still needs them.
            """
            if candidate is None or candidate is src_target or candidate is dst_target:
                return
            candidate.close()

        if rewrite_links and pre_move_index is not None:
            post_move_index = await asyncio.to_thread(_index_after_move, pre_move_index, from_rel, to_rel)
            try:
                shared_root_fd = os.dup(src_target.root_fd)
            except OSError as e:
                return (
                    _body_refusal("Move aborted: ran out of file descriptors before the link "
                    f"rewrites could be planned ({e}). Nothing was moved, "
                    "rewritten or reindexed.", "resource_limit")
                )
            for original_src_path in rewrite_sources:
                # A moved note may link to itself: it is still at its old path now,
                # so read it there, but emit link targets relative to where it is
                # about to land — and write it at its new location.
                moved_note = original_src_path == from_rel
                out_path = to_rel if moved_note else original_src_path
                if not moved_note and read_only_paths.protecting_entry(original_src_path) is not None:
                    # Its text stays as it is (`READ_ONLY_PATHS`). The move
                    # goes ahead, and `left_behind` below names this note if
                    # one of its links breaks.
                    continue
                read_target = None
                try:
                    # Each source is resolved and opened once here and mutated
                    # through that descriptor in phase 3. Re-passing the string to
                    # `write_file` would resolve it a second time, after the move,
                    # so an ancestor repointed — or the parent renamed — in between
                    # would send the rewritten body somewhere the preflight never
                    # checked.
                    if moved_note:
                        read_target, write_target = src_target, dst_target
                    else:
                        read_target = open_mutable(original_src_path, user_id=uid)
                        targets.append(read_target)
                        write_target = read_target
                    if not read_target.is_file():
                        drop(read_target)
                        continue
                    if not moved_note:
                        # Pinned from here until phase 3 writes it. The number of
                        # backlink sources is unbounded, so this target hands
                        # back its *own* root and borrows the phase's shared one:
                        # one fd per source plus one for the phase, rather than
                        # two per source. `share_root` verifies the shared
                        # descriptor names the same inode this target's parent
                        # was proved beneath before it swaps — a mismatch means
                        # the vault root was repointed mid-call and is refused
                        # below, while nothing has been mutated yet.
                        read_target.share_root(shared_root_fd)
                    original_bytes = read_bytes_at(
                        read_target, max_bytes=MAX_NOTE_BYTES, label=original_src_path
                    )
                    content = original_bytes.decode("utf-8")
                    # Every SELECTED source is inspected, whether or not it
                    # turns out to carry a link to rewrite: the refusal is
                    # about text this call would mutate, and the decision has
                    # to be made before phase 2 publishes the rename. The scan
                    # is `FULL_NOTE` because a rewrite splices back into these
                    # raw bytes, frontmatter block included — and it is taken
                    # ONCE and handed on to the rewriter, because the
                    # recognizer's contract is that the frontmatter partition
                    # runs at most once per note.
                    #
                    # Off the loop for the same reason as the rewrite below
                    # (#180): the scan is linear but over up to
                    # `MAX_NOTE_BYTES` of text, seconds of solid CPU on a
                    # near-cap note, and it runs once per backlink source
                    # while the process-wide `_MOVE_REWRITE_LOCK` is held.
                    # Dispatching only the rewrite left the larger half of the
                    # per-source work on the loop.
                    fence_scan = await asyncio.to_thread(_scan_rewrite_source, content)
                    # Off the loop (#180). The rewrite is a pure function of a
                    # string, and a hub note's backlink sources are read one
                    # after another — linear work on a near-cap note is still
                    # dead air for every other tenant if it runs here.
                    new_content, n = await asyncio.to_thread(
                        _rewrite_links_in_text,
                        content,
                        from_rel,
                        to_rel,
                        original_src_path,
                        pre_move_index,
                        output_source_path=out_path,
                        fence_scan=fence_scan,
                        post_move_index=post_move_index,
                    )
                    if await asyncio.to_thread(_still_names_old_place, new_content, from_rel, original_src_path,
                                               out_path, pre_move_index, post_move_index):
                        unwritten_forms.append(out_path)
                    if fence_scan.unmatched_indented_openers and (
                        n or original_src_path not in only_namesakes
                    ):
                        undecidable_sources.append(
                            (original_src_path, fence_scan.unmatched_indented_openers)
                        )
                except OSError as e:
                    if getattr(e, "errno", None) in (errno.EMFILE, errno.ENFILE):
                        # Not a per-source failure. Running out of descriptors
                        # says the *plan* is too big for this process, and
                        # carrying on would move the note and silently drop
                        # every remaining rewrite — while the exhaustion takes
                        # concurrent requests down too. Abort before any
                        # mutation, which is still free at this point.
                        drop(read_target)
                        return (
                            _body_refusal("Move aborted: ran out of file descriptors while "
                            f"planning the link rewrites ({e}). Nothing was "
                            "moved, rewritten or reindexed. Move without "
                            "rewrite_links and update links in batches, or "
                            "raise the process's RLIMIT_NOFILE.", "resource_limit")
                        )
                    # `move_rewrite_failed` rather than a bare
                    # `logger.warning`: a caller can drive this branch on
                    # demand, and a direct logger call is an unbounded flood
                    # channel beside the bounded one (design D18). The path it
                    # used to interpolate has no allow-listed field to ride in
                    # and `emit`'s message is the event name, so the note is
                    # named where the caller and the operator both still see
                    # it: in `failed_rewrite_sources` on the tool's own reply,
                    # and in the move's `params` on `/admin/usage`.
                    security_events.emit(
                        "move_rewrite_failed",
                        subject=_security_subject(),
                        tool=_current_tool_name.get(),
                        error_type=type(e).__name__,
                    )
                    failed_rewrite_sources.append(original_src_path)
                    drop(read_target)
                    continue
                except VaultRootMismatch as e:
                    # Not a per-source failure: the vault root itself moved, so
                    # every remaining target is suspect and the endpoints we
                    # already validated may no longer describe the vault the
                    # caller meant. Abort while that is still free — phase 2 has
                    # not run, so nothing has been mutated.
                    drop(read_target)
                    return (
                        _body_refusal(f"Move aborted: {e} Nothing was moved, rewritten or "
                        "reindexed.", "unsafe_path")
                    )
                except MoveNameBreaksLinks as e:
                    drop(read_target)
                    why = (f"so the links in {original_src_path} would break" if e.moved else
                           f"and {to_rel} would take its bare name in {original_src_path}")
                    advice = ("a name without these characters" if e.moved else
                              "another name, or rename that note first")
                    return _body_refusal(
                        f"Move aborted: a wikilink can't hold the path {e} (`#`, `^`, `|`, `[` and `]` "
                        f"mean something else in it), {why}. "
                        f"Nothing was moved, rewritten or reindexed. Choose {advice}.", "invalid_argument")
                except MoveBreaksProperties as e:
                    drop(read_target)
                    return _body_refusal(
                        f"Move aborted: rewriting the links in {e.source_path}'s properties would leave its "
                        "frontmatter unreadable. Nothing was moved, rewritten or reindexed. Choose a name "
                        "without quotes, or change that note's properties by hand and move with "
                        "rewrite_links=False.", "content_unsafe")
                except MoveRewriteCapExceeded as e:
                    # Not a per-source failure either: rewriting all but this
                    # source would move the note and leave this one pointing
                    # at the vacated path, reported as success. Same
                    # disposition as the `MAX_NOTE_BYTES` and
                    # `MAX_MOVE_REWRITE_BYTES` refusals above — abort before
                    # phase 2, while that is still free.
                    drop(read_target)
                    return (
                        _body_refusal(f"Move aborted: rewriting links in {e.source_path} would "
                        f"change {e.count} links, more than the per-note limit "
                        f"(MAX_LINKS_PER_NOTE={e.cap}). Nothing was moved, "
                        "rewritten or reindexed. Move without rewrite_links and "
                        "update that note's links in batches instead.", "resource_limit")
                    )
                except MoveRewriteOverlap as e:
                    # Same disposition, and for a stronger reason: this source
                    # has no correct rewritten form at all. One link nests
                    # inside another — a wikilink inside a markdown link's
                    # anchor — and both name the note being moved, so applying
                    # either replacement destroys the other's span. Refused
                    # here, before phase 2, rather than published as two
                    # "successful" rewrites over mangled bytes (#211).
                    # Migrated off the bare logger for the reason the
                    # three siblings above it were (design D18): a caller
                    # drives this branch on demand, by moving a note some
                    # other note links to twice over, so a direct
                    # `logger.warning` is an unbounded flood channel beside
                    # the bounded one. Its own event rather than
                    # `move_rewrite_failed`, because the dispositions differ:
                    # this one *aborts the whole move* before any mutation,
                    # while `move_rewrite_failed` skips one source and carries
                    # on. The path has no allow-listed field to ride in and is
                    # named where both the caller and the operator still see
                    # it — in the aborting reply below, and in the move's own
                    # `params` on `/admin/usage`.
                    security_events.emit(
                        "move_rewrite_overlap_refused",
                        subject=_security_subject(),
                        tool=_current_tool_name.get(),
                        error_type=type(e).__name__,
                    )
                    drop(read_target)
                    return (
                        _body_refusal(f"Move aborted: {original_src_path} holds a link to "
                        f"{from_rel} nested inside another link to it, and "
                        "rewriting either would corrupt the other. Nothing was "
                        "moved, rewritten or reindexed. Move without "
                        "rewrite_links, or rewrite that note's nested link by "
                        "hand first.", "content_unsafe")
                    )
                except Exception as e:
                    security_events.emit(
                        "move_rewrite_failed",
                        subject=_security_subject(),
                        tool=_current_tool_name.get(),
                        error_type=type(e).__name__,
                    )
                    failed_rewrite_sources.append(original_src_path)
                    drop(read_target)
                    continue
                if n == 0:
                    drop(read_target)
                    continue
                # The agent-edit stamp, here so the size cap and the memory
                # bound below see the bytes that will be written. Keyed on the
                # path the note is written at (the destination, for the moved
                # note's own rewrite).
                new_content = ai_edit_stamp.stamp(new_content, out_path)
                # A rewrite can only grow a note (the new path is usually longer
                # than the old one), so it is a note write like any other and gets
                # the same cap — enforced here, where refusing costs nothing. The
                # one encode also feeds the aggregate below.
                new_size = len(new_content.encode("utf-8"))
                if err := _note_size_error_for(new_size):
                    return (
                        _body_refusal(f"Move aborted: rewriting links in {original_src_path} would "
                        f"exceed the note size limit ({err.prose}). Nothing was moved, "
                        "rewritten or reindexed.", "size_limit")
                    )
                rewrite_bytes_held += len(original_bytes) + new_size
                if rewrite_bytes_held > MAX_MOVE_REWRITE_BYTES:
                    return (
                        _body_refusal(f"Move aborted: rewriting links across "
                        f"{len(planned_rewrites) + 1} notes would need "
                        f"{rewrite_bytes_held} bytes in memory (limit "
                        f"{MAX_MOVE_REWRITE_BYTES} bytes, "
                        f"{MAX_MOVE_REWRITE_BYTES // (1024 * 1024)} MiB). Nothing "
                        "was moved, rewritten or reindexed. Move without "
                        "rewrite_links and update links in batches instead.", "resource_limit")
                    )
                # Descriptors, for the same reason as the bytes above: each
                # planned rewrite pins one open parent fd from here until its
                # phase-3 write. Unbounded, one hub note's move exhausts the
                # *process* table and breaks every concurrent request — so the
                # move aborts here, before any mutation, rather than hitting
                # EMFILE half way through the rewrites.
                # `max_move_rewrite_sources()` already charges the phase's one
                # shared root, so this compares planned rewrites against what is
                # left for their parent descriptors.
                fd_budget = max_move_rewrite_sources()
                if len(planned_rewrites) + 1 > fd_budget:
                    return (
                        _body_refusal(f"Move aborted: rewriting links across more than "
                        f"{fd_budget} notes would hold more open file "
                        "descriptors than this process can spare. Nothing was "
                        "moved, rewritten or reindexed. Move without "
                        "rewrite_links and update links in batches instead.", "resource_limit")
                    )
                planned_rewrites.append(
                    (out_path, write_target, original_bytes, new_content, n)
                )

        if undecidable_sources:
            # Refused as a set, and before the rename: a link inside an actual
            # list-contained unterminated fence is code, and rewriting it
            # would silently mutate code the flat grammar only guessed at.
            # `rewrite_links=False` never reaches here, and is unaffected.
            where = "; ".join(
                f"{src} — {', '.join(o.describe() for o in openers)}"
                for src, openers in undecidable_sources
            )
            return (
                _body_refusal("Move aborted: rewriting links would touch "
                f"{len(undecidable_sources)} note(s) containing an indented "
                f"fence opener that nothing below them closes — {where}. "
                "Nothing was moved, rewritten or reindexed. A fence indented "
                "by one to three spaces may be inside a list item, whose code "
                "block ends where the item does; this server does not parse "
                "container blocks, so it cannot tell whether a link below the "
                "opener is code or content. Close the fences (or unindent "
                "them to column zero), or move with rewrite_links=False and "
                "update the links yourself.", "content_unsafe")
            )

        # ── Phase 2: commit ─────────────────────────────────────────────────────
        # #88, after the whole preflight so a refusal here still aborts before
        # any mutation, and immediately before the `renameat2` that commits the
        # move. The confirmation, the rename **and** the inode verification —
        # including the rollback that verification may have to perform — are
        # one synchronous step, so no `await` sits anywhere inside the window
        # the confirmation covers. The rollback is authorised by the
        # `MovePermit` the forward move returns, not by a second confirmation
        # and not by a spare copy of the first: it undoes the very publication
        # that confirmation covered, and it can undo nothing else.
        def _commit_the_move(confirmation):
            # Identify the source *before* the rename: `renameat2` moves
            # whichever inode is there when it runs, so this is the only chance
            # to know what we actually moved.
            with _pin_source_inode(src_target) as moved_inode:
                permit = move_file_no_clobber(
                    src_target, dst_target, confirmation=confirmation
                )
                # What actually arrived at the destination: our inode, and a
                # regular file? Anything else is refused, and only our own inode is
                # ever moved back — see `_verify_the_moved_inode`.
                return _verify_the_moved_inode(
                    src_target, dst_target, moved_inode, from_path, to_rel,
                    permit=permit,
                )

        try:
            err, verify_error = await _confirmed_publication(uid, _commit_the_move)
        except FileExistsError:
            return _leaf_state_error(dst_target, to_path) or _body_refusal(
                f"Destination already exists: {to_path}", "already_exists"
            )
        except FileNotFoundError:
            return _body_refusal(f"Source note not found: {from_path}", "not_found")
        except (ValueError, vault_fs.VaultFSError) as e:
            return _body_refusal(f"Move failed: {e}", "validation_failed")
        except OSError as e:
            return _body_refusal(f"Move failed: {e}", "io_failure")
        if err:
            return err
        if verify_error:
            return verify_error
        # The root the move completed in, for the partial-outcome report. It
        # is the target's own canonical assignment string, which is exactly
        # what the confirmation was checked against — no second source of
        # truth, and nothing retained from the confirmation object.
        admitted_root = src_target.assignment

        # ── The title is derived from the path, so a move changes it ──────
        # `notes_metadata.title` falls back to the filename stem when the
        # frontmatter sets none, so a row that keeps its old title after
        # `Alpha.md → Beta.md` reports `Alpha` in `list_notes`, `get_recent`,
        # every graph tool and both searches — for ever, because the content
        # hash is unchanged and the scan therefore never revisits the row
        # (#127, D3).
        #
        # It is derived from the **file**, through the same helper and the same
        # parser the indexer uses, so the result is byte-identical to what a
        # fresh index would write — every falsy-title case (`false`, `0`, `[]`,
        # `{}`, `""`) falls back to the new stem, which a SQL `CASE` over the
        # stored JSONB got wrong. Reading the file also means frontmatter added
        # or removed since the last pass decides, rather than a stale copy.
        #
        # The read happens *after* `_verify_the_moved_inode`, through the
        # destination target's own descriptor: the inode there has been proved
        # to be the one we moved, and the descriptor resolves no pathname.
        from src.services.indexer import _note_title, _reresolve_scope_links  # local: avoids a cycle
        from src.services.vault import extract_tags, parse_frontmatter

        dest_name = PurePosixPath(to_rel).name
        moved_title: str | None = None
        # The parsed frontmatter of the moved file, for the vector's head
        # (#344, D6): the aliases come from the same parse as the title.
        moved_frontmatter: dict | None = None
        # The moved file's tags, for the vector's `B` part (#391, D6): the
        # shared extraction over the same parse's body and frontmatter.
        moved_tags: list[str] | None = None
        # The bytes the **rename** published, captured from the same read the
        # title derivation already performs (D9: one read, and the hash it
        # yields describes exactly the bytes that read saw). `None` when the
        # destination could not be read back within `MAX_NOTE_BYTES` — the
        # move still stands and the result then says why it names no hash.
        renamed_bytes: bytes | None = None
        try:
            renamed_bytes = read_bytes_at(
                dst_target, max_bytes=MAX_NOTE_BYTES, label=to_rel
            )
            parsed_frontmatter, moved_body = parse_frontmatter(
                renamed_bytes.decode("utf-8")
            )
            parsed_tags = extract_tags(moved_body, parsed_frontmatter)
            moved_title = _note_title(parsed_frontmatter, dest_name)
            # All three together or none: the head falls back as one unit.
            moved_frontmatter, moved_tags = parsed_frontmatter, parsed_tags
        except Exception as exc:
            # Best-effort fallback, declared: the file vanished, is no longer
            # decodable, or its frontmatter no longer parses. Derive from the
            # row's stored sanitized frontmatter instead — possibly stale, and
            # self-healing at the note's next content change. Never a reason to
            # fail a move that has already stood.
            # Post-rename, so `reason` separates it from the other
            # best-effort failure below: both happen after the move has stood
            # and neither fails the call, and an operator reading a burst of
            # them needs to know whether the *file* or the *database* is the
            # one misbehaving. The two paths are already in the reply and in
            # the move's `params`; no structured field carries one (D16).
            security_events.emit(
                "move_post_rename_failed",
                subject=_security_subject(),
                tool=_current_tool_name.get(),
                reason="title_read_failed",
                error_type=type(exc).__name__,
            )

        db_failed = False
        left_behind: list[str] = []
        taken: list[tuple[str, str]] = []
        try:
            async with async_session() as session:
                # **This transaction writes a keyword vector, so it is a
                # tsvector writer like every other** (#344, D6): the title is
                # inside the vector at weight A since 031, and a move that
                # rewrote `title` but kept the vector would serve the old stem
                # as a false positive and miss the new one for ever (#127 D3's
                # class, one column over). The generation lock comes first —
                # before any row lock, the documented order — and the keyword
                # fingerprint is re-read under it; a wait past the statement
                # timeout or a mismatch raises into the `except` below, the
                # move on disk stands, the result reports the partial outcome,
                # and the next pass's move detection (itself under the lock)
                # repairs path, title and head. Nothing is written under a
                # configuration the store does not certify.
                await _enter_keyword_generation(session)
                # **A path change invalidates the embedding certification.**
                # `embedded_content_hash` records that the row's *current
                # content* has been dealt with, and one of the things that
                # decides how it was dealt with is the path: `embed_vault`'s
                # exclusion branch matches `embedding_exclude_patterns` against
                # `file_path`. A move changes that answer while changing no
                # content, so carrying the stamp across it freezes the old
                # decision forever — the pass selects on
                # `embedded_content_hash != content_hash`, which is now false.
                #
                # Both directions are wrong and both are permanent. A note
                # moved *out* of an excluded folder keeps a stamp written by
                # the branch that deleted its vectors, so it is included, has
                # none, is never selected again, and is silently absent from
                # `semantic_search`. A note moved *into* one keeps its vectors
                # and stays searchable although it is now excluded.
                #
                # NULL is the conservative repair and needs no knowledge of the
                # exclusion configuration here: it means "re-evaluate at the
                # next pass". A note whose content did not really change is
                # re-embedded only because the hash check selects it, and the
                # exclusion decision is re-taken against the path it now has.
                title = moved_title
                head_frontmatter = moved_frontmatter
                head_tags = moved_tags
                if title is None or head_frontmatter is None or head_tags is None:
                    # The fallback needs the row, so it is resolved inside the
                    # same transaction as the UPDATE. Title, aliases and tags
                    # fall back together, from **this owner's** row (the owner
                    # predicate: two tenants may hold the same path) — the
                    # stored sanitized frontmatter and the stored `tags`, one
                    # statement (#391, D6). Best-effort; the next content
                    # change rewrites the whole vector from the file.
                    row = (await session.execute(
                        select(NoteMetadata.frontmatter, NoteMetadata.tags).where(
                            NoteMetadata.file_path == from_rel,
                            _note_owner_predicate(uid),
                        )
                    )).first()
                    head_frontmatter = (row.frontmatter if row is not None else None) or {}
                    head_tags = list((row.tags if row is not None else None) or [])
                    title = _note_title(head_frontmatter, dest_name)

                # The vector's head, from the same title and the shared
                # aliases rule; the body part and `body_excerpt` are untouched
                # — the content did not move. Bind names are the head's own so
                # they cannot collide with the column assignments' binds.
                rehead_frag, rehead_params = rehead_tsvector_sql(
                    "head_title", "head_aliases", tags_bind="head_tags"
                )
                rehead_expr = text(rehead_frag).bindparams(
                    head_title=title_text(title),
                    head_aliases=aliases_text(head_frontmatter),
                    head_tags=tags_text(head_tags),
                    **rehead_params,
                )

                nm_update = (
                    update(NoteMetadata)
                    .where(
                        NoteMetadata.file_path == from_rel,
                        _note_owner_predicate(uid),
                    )
                    .values(
                        file_path=to_rel,
                        title=title,
                        content_tsvector=rehead_expr,
                        embedded_content_hash=None,
                        # Re-derive progress (#311, D3): a move is not a
                        # re-deriving pass's derivation of this row.
                        derived_under=None,
                        # The scan's stat shortcut (#282, D10): NULL makes the
                        # next pass read and hash the moved file rather than
                        # trust a stat recorded for the old path. Carrying it
                        # would be sound (it names an inode state), but one
                        # extra read per move buys not having to argue it.
                        stat_size=None,
                        stat_mtime_ns=None,
                        stat_ctime_ns=None,
                        stat_ino=None,
                    )
                )
                await session.execute(nm_update)

                # Re-derive progress (#311, D3). The planned rewrites are about
                # to change these files: none may stay marked derived under a
                # root, or a later re-derive could carry the old link state
                # forward and certify it.
                rewritten_sources = [planned[0] for planned in planned_rewrites]
                await session.execute(
                    update(NoteMetadata)
                    .where(
                        _note_owner_predicate(uid),
                        NoteMetadata.derived_under.is_not(None),
                        NoteMetadata.file_path.in_(rewritten_sources),
                    )
                    .values(derived_under=None)
                )
                # The next pass finds the row at its new path and sees no
                # change, so what the new name breaks or attaches is settled
                # here. The notes rewritten below are derived again anyway.
                linked_before = await _linking_notes(session, uid, to_rel)
                named_before = await _links_ending_with(session, uid, to_rel)
                await _reresolve_scope_links(
                    session, uid, names={link_name(from_rel), link_name(to_rel)},
                    except_sources=rewritten_sources,
                )
                left_behind = sorted(linked_before - await _linking_notes(session, uid, to_rel))
                named_after = await _links_ending_with(session, uid, to_rel)
                taken = sorted({
                    (source, names) for link, (source, names) in named_before.items()
                    if names != to_rel and source not in rewritten_sources
                    and named_after.get(link, ("", ""))[1] == to_rel
                })
                # The change-feed `moved` event, **in this transaction** (#351,
                # D3): this update is what tells the next pass there was no
                # move, so an event committed separately and lost would be lost
                # for good. Unbounded, so a failure rolls the path update back
                # with it and takes the "DB update failed; reindex will
                # reconcile" branch below — the pass then pairs the move by
                # hash and records it `human/sync`: misattributed, never lost.
                # The feed lock is the last lock this transaction takes.
                if change_feed.is_note_path(from_rel) and change_feed.is_note_path(to_rel):
                    await change_feed.append_events(
                        session, uid,
                        [change_feed.Event(
                            "moved", path=to_rel, from_path=from_rel,
                            content_hash=(canonical_note_hash(renamed_bytes)
                                          if renamed_bytes is not None else None),
                        )],
                        source=change_feed.SOURCE_MCP,
                        attribution=change_feed.current_attribution(),
                        binding=(change_feed.root_binding(admitted_root)
                                 if uid is not None else None),
                        bounded=False,
                    )
                await session.commit()
        except Exception as e:
            security_events.emit(
                "move_post_rename_failed",
                subject=_security_subject(),
                tool=_current_tool_name.get(),
                reason="db_update_failed",
                error_type=type(e).__name__,
            )
            db_failed = True

        rewrites_done = 0
        files_modified = 0
        stopped: str | None = None
        partial_marker: str | None = None
        # The moved note's own rewrite, tracked apart from the backlink
        # sources: only it can change what is at the destination, so only it
        # can change which hash this call may honestly report.
        moved_rewrite_bytes: bytes | None = None
        moved_rewrite_conflicted = False
        # The rewrites this call actually published, for the change feed: on a
        # partial completion only what was written is recorded (#351, D3).
        rewrite_events: list = []
        if db_failed and planned_rewrites:
            # #351 (Codex implementation review r1): the metadata transaction —
            # and with it the `moved` event — rolled back, so the next pass must
            # pair the move by hash. A rewrite of the moved note's own links
            # would change that hash and turn the move into `deleted` +
            # `created`. Stop before any rewrite; report every source unrewritten.
            stopped = "db_failed"
            for remaining in planned_rewrites:
                failed_rewrite_sources.append(remaining[0])
                drop(remaining[1])
            planned_rewrites = []
        for position, planned in enumerate(planned_rewrites):
            write_path, write_target, original_bytes, new_content, n = planned
            # The moved note is the one source written through the destination
            # target itself (`read_target, write_target = src_target,
            # dst_target` in the preflight), so identity is exact and needs no
            # path comparison against a name that may repeat.
            is_moved_note = write_target is dst_target
            # #88, one confirmation per publication. The confirmation taken
            # before the move covers none of this: the metadata transaction
            # above is an `await` of unbounded duration, and so is every
            # rewrite already done. Reusing it here would be the same staleness
            # this change exists to narrow, merely relocated inside one call.
            outcome: str | None = None
            try:
                err, _ = await _confirmed_publication(
                    uid,
                    lambda c, t=write_target, b=new_content, o=original_bytes: (
                        write_file_at(t, b, expected=o, confirmation=c)
                    ),
                )
                if err:
                    partial_marker = err.marker
                    outcome = "reassigned"
            except VaultConfirmationUnavailable as exc:
                # The assignment could **not be read at all** — a database
                # outage, not a reassignment. Before the move this propagates
                # and the call fails; here the move has already stood, so
                # letting it escape would take a completed publication with it
                # and tell the agent nothing about the note that has already
                # been renamed. Stop the remaining rewrites and report the
                # partial outcome, naming the outage *as an outage*: reporting
                # it as a reassignment would put a claim in the audit trail
                # about something no administrator did.
                # `move_rewrite_failed`, reused: this is the same loop and
                # the same disposition as the `except Exception` below — one
                # rewrite that did not happen — and `error_type` already tells
                # the two apart (`VaultConfirmationUnavailable` against
                # whatever the write raised). A separate event would split one
                # operator question across two names.
                security_events.emit(
                    "move_rewrite_failed",
                    subject=_security_subject(),
                    tool=_current_tool_name.get(),
                    error_type=type(exc).__name__,
                )
                partial_marker = _CONFIRMATION_UNAVAILABLE_MARKER
                outcome = "unavailable"
            except UnconfirmedPublication:
                # A publish helper refusing an unconfirmed target is a bug in
                # this repository, not a per-source rewrite failure. Never let
                # it be logged as one.
                raise
            except Exception as e:
                security_events.emit(
                    "move_rewrite_failed",
                    subject=_security_subject(),
                    tool=_current_tool_name.get(),
                    error_type=type(e).__name__,
                )
                outcome = "failed"
                if is_moved_note and _is_in_call_conflict(e):
                    # The one case where the *rename's* hash is wrong too:
                    # somebody changed the destination between the rename and
                    # this rewrite's publication, so the bytes there are
                    # theirs and this call never read them.
                    moved_rewrite_conflicted = True

            if outcome in ("reassigned", "unavailable"):
                # Stop. Under a reassignment every remaining rewrite would
                # write into a vault the caller no longer holds, through
                # descriptors pinned before it; under an outage this server
                # cannot say which vault it holds at all. Either way the move
                # is **not** rolled back and the metadata update is **not**
                # undone: the note really is at its new path and the rows must
                # keep saying so. This source and every one after it are
                # reported unrewritten, through the same idiom a per-source
                # failure uses.
                stopped = outcome
                for remaining in planned_rewrites[position:]:
                    failed_rewrite_sources.append(remaining[0])
                    drop(remaining[1])
                break

            if outcome == "failed":
                failed_rewrite_sources.append(write_path)
            else:
                rewrites_done += n
                files_modified += 1
                rewrite_events.append(_content_event(
                    "modified", write_target.rel, new_content.encode("utf-8")
                ))
                if is_moved_note:
                    # Published, so these are the bytes at the destination —
                    # exactly what `write_file_at` encoded.
                    moved_rewrite_bytes = new_content.encode("utf-8")
            # Its descriptor has done both jobs now. Closing here — rather than
            # in the outer `finally` — keeps the peak at the number of
            # *planned* rewrites still awaiting their write, not the number of
            # sources the move started with.
            drop(write_target)

        if rewrite_events:
            await _record_note_events(uid, rewrite_events)
        parts = [f"Moved {from_rel} → {to_rel}"]
        if db_failed:
            parts.append("(warning: DB update failed; reindex will reconcile)")
        if rewrite_links:
            parts.append(
                f"rewrote {rewrites_done} link(s) across {files_modified} note(s)"
            )
            warning = _rewrite_failure_warning(
                failed_rewrite_sources, stopped=stopped, admitted_root=admitted_root
            )
            if warning is not None:
                parts.append(f"(warning: {warning})")

        left_behind = sorted({*left_behind, *unwritten_forms} - set(failed_rewrite_sources))
        read_only_left = [p for p in left_behind if read_only_paths.protecting_entry(p) is not None]
        if writable_left := [p for p in left_behind if p not in read_only_left]:
            parts.append(_links_left_note(from_rel, writable_left, rewrote=rewrite_links))
        if read_only_left:
            parts.append(_links_read_only_note(from_rel, read_only_left))
        if taken:
            parts.append(_links_taken_note(to_rel, taken))

        if moved_rewrite_conflicted:
            # A post-rename partial success, and the one case that reports no
            # hash at all. The two statements are said in full — the move
            # completed, the rewrite did not — and the refusal is typed with
            # `nothing_written` **absent**: something was written (the
            # rename), and claiming otherwise would send the caller looking
            # for a note that has already relocated.
            parts.append(
                f"(the move completed, but the moved note's own link rewrite "
                f"did not: {to_rel} was changed by another writer between the "
                "rename and the rewrite's publication, so the destination "
                "holds bytes this call never read. No content_hash is "
                "reported, because none this server could name would describe "
                f"what is on disk. Re-read {to_rel} before writing to it.)"
            )
            conflict = _concurrent_write_refusal(
                " — ".join(parts) + _open_note_url.text_suffix(to_rel),
                to_rel, nothing_written=None,
            )
            # A later publication refusal historically wins usage attribution;
            # the caller still needs the moved note's concurrent-write code.
            return BodyOutcome(
                conflict.prose, conflict.refusal,
                marker=partial_marker or conflict.marker, disposition="partial",
            )

        published = (
            moved_rewrite_bytes if moved_rewrite_bytes is not None else renamed_bytes
        )
        if published is not None:
            parts.append(f"content_hash: {content_hash_for_bytes(published)}")
        else:
            parts.append(_hash_unavailable_clause(to_rel))
        if hint := _archive_counterpart_hint(uid, from_rel, to_rel):
            parts.append(hint)
        # The note is at `to_rel` now, whatever else the result reports, so
        # the link to give the owner is the new one (as in create_note).
        message = (
            (" — ".join(parts) if len(parts) > 1 else parts[0])
            + _open_note_url.text_suffix(to_rel)
            + name_flag
        )
        if db_failed or failed_rewrite_sources or stopped:
            return _body_refusal(
                message, partial_marker or "partial_completion", disposition="partial"
            )
        # #392: a fully successful move onto an excluded sync-conflict name
        # says so; partial and refused outcomes are unchanged.
        # #392 r1: backlink discovery is keyed on the source's index row,
        # which the exclusion removed, so a link rewrite out of an excluded
        # name cannot find the links to it. Say so rather than refuse the
        # recovery move. Then the destination notice, if that name matches.
        if (
            rewrite_links
            and settings.index_exclude_conflict_files
            and is_conflict_copy(from_rel.rsplit("/", 1)[-1])
        ):
            message = f"{message}\n{CONFLICT_REWRITE_NOTICE}"
        return _with_conflict_notice(message, to_rel)
    finally:
        for opened in targets:
            opened.close()
        # After the targets: they borrowed this descriptor, and `close()` on a
        # borrower deliberately leaves it alone.
        if shared_root_fd is not None:
            vault_fs.close_quietly(shared_root_fd, "shared vault root for rewrites")


# ────────────────────────────────────────────────────────────────────────────
# delete_note
# ────────────────────────────────────────────────────────────────────────────


@_tracked("delete_note", ["path", "permanent", "expected_hash"], write_class=True)
async def delete_note_impl(
    path: str, permanent: bool = False, expected_hash: str | None = None
) -> str:
    """Soft-delete a note to `.trash/`, or unlink it when `permanent=True`.

    Both forms confirm the caller's vault assignment immediately before they
    act, and both are refused by the shared publish helpers if they do not
    (#88). The confirmation narrows the window to the publishing call itself;
    it does not close it — a reassignment committing inside that call still
    takes effect in the former root, at the same optimistic level as
    `edit_note(expected=…)`.

    **`expected_hash` applies in both modes** (design O3). A permanent delete
    is irreversible and a soft delete puts the bytes under a `.trash` name only
    an agent that knows to look will find, so both destroy content the caller
    may have read; the comparison runs **before** the pin, the `.trash` rename
    and the unlink. Success reports no `content_hash` — nothing remains to
    hash. The incumbent is read **only** when a hash was supplied or the
    deployment requires one, so an unguarded delete reads nothing it does not
    read today. When it was read, the result also lists the ledger refs its
    lines cite (`_note_refs_report`).
    """
    if err := _require_write():
        return err

    # The tool's entry, before `open_mutable` and `_leaf_state_error`.
    if err := _precondition_syntax_error("delete_note", expected_hash, path=path):
        return err

    uid = current_user_id.get()
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with target:
        if err := _leaf_state_error(
            target, path, missing=f"Note not found: {path}"
        ):
            return err

        # The note's text, for the ledger refs its lines cite: only when the
        # precondition below reads it anyway. An unguarded delete reads
        # nothing (a tested guarantee), so it lists no refs.
        deleted_text, deleted_unread = None, False

        if expected_hash is not None or settings.write_precondition_required:
            # The read is not "solely to populate `current_hash`": under
            # required mode it is the only way to learn whether the incumbent
            # is over the cap, and `precondition_unavailable` must outrank
            # `precondition_required` there — telling such a caller to supply a
            # hash sends it after one it can never obtain. Having read, the
            # refusal carries the hash, which saves the compliant caller a call.
            cap_name, cap_bytes = _note_precondition_cap()
            try:
                incumbent, over_cap = _read_incumbent(target, path, cap_bytes)
                try:
                    deleted_text = incumbent.decode("utf-8") if incumbent is not None else None
                except UnicodeDecodeError:
                    deleted_text = None
                deleted_unread = deleted_text is None
            except OSError as e:
                return _body_refusal(f"Failed to read {path}: {e}", "io_failure")
            if incumbent is None and not over_cap:
                # It was there for `_leaf_state_error` and is gone now. Today's
                # answer for a delete of a note that does not exist, not a
                # precondition refusal about bytes that no longer exist either.
                return _body_refusal(f"Note not found: {path}", "not_found")
            if err := _precondition_error(
                "delete_note",
                path,
                incumbent,
                expected_hash,
                cap_name=cap_name,
                cap_bytes=cap_bytes,
                over_cap=over_cap,
            ):
                return err

        if permanent:
            # #88. The unlink itself lives in `vault.unlink_at`, which takes
            # the confirmation — the refusal for an unconfirmed target comes
            # from the helper, not from a check written into this tool, which
            # is what makes the enforcement structural rather than
            # conventional.
            try:
                err, _ = await _confirmed_publication(
                    uid, lambda c: unlink_at(target, confirmation=c)
                )
                if err:
                    return err
            except OSError as e:
                return _body_refusal(f"Permanent delete failed: {e}", "io_failure")
            await _record_note_events(uid, [change_feed.Event(
                "deleted", path=target.rel, reason=change_feed.REASON_REMOVED
            )])
            # #432 D3: the absence form, after every confirmed delete (never
            # gated: the unlink removed whatever stood at the leaf by then).
            await _refresh_after_write(
                uid, target, replaced=None, published=task_index.ABSENT
            )
            return f"Permanently deleted: {path}" + await _note_refs_report(
                uid, deleted_text, None, old_unread=deleted_unread)

        # One `renameat2(RENAME_NOREPLACE)` from the note's own parent
        # descriptor into `.trash`, walked from the same resolved root: the
        # trash name is created or refused (never overwritten), and whichever
        # inode sits at the source when the call runs is what moves.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        def _probe_then_soft_delete(confirmation):
            # The trash probe runs **inside** the confirmed step and ahead of
            # the delete (#88): `check_trash_support` creates `.trash` and a
            # file inside it, so a delete refused for a changed assignment must
            # not reach it. It must also run *after* the not-found check above
            # — the probe creates `.trash`, and a delete of a note that does
            # not exist must not.
            try:
                vault_fs.check_trash_support(target.root, root_fd=target.root_fd)
            except vault_fs.UnsupportedFilesystem:
                raise
            except (OSError, vault_fs.VaultFSError) as exc:
                raise _TrashUnusable(f"Vault root is not usable: {exc}") from exc
            return soft_delete_target(
                target, stamp=stamp, label=target.rel, confirmation=confirmation
            )

        try:
            err, dest = await _confirmed_publication(uid, _probe_then_soft_delete)
            if err:
                return err
        except _TrashUnusable as e:
            return _body_refusal(str(e), "io_failure")
        except vault_fs.UnsupportedFilesystem as e:
            return _body_refusal(str(e), "unsupported_filesystem")
        except FileNotFoundError:
            return _body_refusal(f"Note not found: {path}", "not_found")
        except vault_fs.UnsafePath as e:
            return _body_refusal(str(e), "unsafe_path")
        except vault_fs.Conflict as e:
            return _body_refusal(f"{e}. Nothing was deleted.", "concurrent_write")
        except vault_fs.VaultFSError as e:
            return _body_refusal(str(e), "io_failure")
        except OSError as e:
            return _body_refusal(f"Soft-delete failed: {e}", "io_failure")
        await _record_note_events(uid, [change_feed.Event(
            "deleted", path=target.rel, reason=change_feed.REASON_REMOVED
        )])
        # #432 D3: the absence form, after every confirmed delete.
        await _refresh_after_write(
            uid, target, replaced=None, published=task_index.ABSENT
        )
        return f"Soft-deleted: {path} → {dest}" + await _note_refs_report(
            uid, deleted_text, None, old_unread=deleted_unread)


# ────────────────────────────────────────────────────────────────────────────
# set_frontmatter
# ────────────────────────────────────────────────────────────────────────────


@_tracked("set_frontmatter", ["path", "expected_hash"], write_class=True)
async def set_frontmatter_impl(
    path: str,
    updates: dict | None = None,
    remove: list[str] | None = None,
    expected_hash: str | None = None,
) -> str:
    """Merge `updates` into a note's YAML frontmatter and drop keys in `remove`.

    **A malformed block is refused, not worked around.** An unclosed line-1
    fence, a fenced block that fails YAML parsing, and one whose YAML is not a
    mapping (`null`, `~`, comments only, a list, a scalar) each produce an
    error naming the defect and pointing at
    `edit_note(replace_frontmatter=True)` as the repair; nothing is written,
    and in particular no second block is prepended above the broken one.
    `remove=` refuses identically rather than silently doing nothing. The
    diagnosis runs *before* the empty-`updates`/`remove` no-op check, so a
    caller that passes neither still learns the note is broken.

    A whitespace-only fenced block (`---\n---\n`) is a **valid empty
    mapping** and is updated in place. A note with no line-1 fence at all
    still gets a fresh block prepended ahead of its unchanged body.

    Only an *effective* mutation writes: `updates` that set every named key to
    the value it already holds (compared type-sensitively — `True` is not `1`)
    and `remove` naming only absent keys is a byte-identical no-op. That is
    what keeps a remove-of-nothing from dropping a valid empty block, which
    would promote a mapping-shaped body prefix into active frontmatter.
    Removing the last key removes the block entirely — no fences, no YAML
    region, no separator, exactly the prior body.

    Confirms the caller's vault assignment immediately before it
    publishes (#88). That narrows the window in which an administrator's
    reassignment can be missed to staging, the durability flush and one
    publishing call — it does not close it, the same optimistic guarantee
    the system declares for `edit_note(expected=…)`.

    **`expected_hash` binds the whole file** and is compared immediately after
    the incumbent read — ahead of the defect diagnosis, the lossy refusal and
    the empty-`updates` no-op (#205 D2). A "no changes" answer computed against
    a base the caller does not hold is a wrong answer, and a defect report on
    bytes it has not seen sends it to repair something it cannot see.
    """
    if err := _require_write():
        return err

    # The tool's entry, before `open_mutable` and before any read (#205 D2).
    if err := _precondition_syntax_error("set_frontmatter", expected_hash, path=path):
        return err

    updates = dict(updates or {})
    remove = list(remove or [])

    from src.services import frontmatter_edit
    from src.services.vault import parse_frontmatter_diagnose

    uid = current_user_id.get()
    try:
        # One resolution — and one open parent descriptor — for the whole
        # read-modify-write (see `edit_note_impl`).
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with target:
        if err := _leaf_state_error(
            target, path, missing=f"Note not found: {path}"
        ):
            return err

        cap_name, cap_bytes = _note_precondition_cap()
        try:
            raw_bytes = read_bytes_at(target, max_bytes=cap_bytes, label=path)
        except ValueError as e:
            # Over cap: the guard cannot run, which is its own answer and not a
            # mismatch (see the twin branch in `edit_note_impl`). Unguarded and
            # not required, today's message stands.
            if err := _precondition_error(
                "set_frontmatter",
                path,
                None,
                expected_hash,
                cap_name=cap_name,
                cap_bytes=cap_bytes,
                over_cap=True,
            ):
                return err
            return _body_refusal(f"Failed to read {path}: {e}", "size_limit")
        except Exception as e:
            # OSError included — an ELOOP here means the leaf was swapped for a
            # link after validation; report it rather than raising.
            return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

        # Immediately after the read: ahead of the defect diagnosis, the lossy
        # refusal and the empty-`updates` no-op.
        if err := _precondition_error(
            "set_frontmatter",
            path,
            raw_bytes,
            expected_hash,
            cap_name=cap_name,
            cap_bytes=cap_bytes,
        ):
            return err

        try:
            raw = raw_bytes.decode("utf-8")
        except Exception as e:
            return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

        fm, body, diagnosis = parse_frontmatter_diagnose(raw)
        # D6: diagnosis precedes the no-op check. A caller passing neither
        # `updates` nor `remove` on a broken note must be told the note is
        # broken, not handed a success report about a file this tool cannot
        # safely touch.
        if diagnosis.defect is not None:
            return _frontmatter_defect_error("set_frontmatter", path, diagnosis)

        if diagnosis.lossy:
            # The edited block is checked against the parsed mapping before it
            # is written, and the parser drops what nothing can render (a hex
            # integer past the digit limit, an unpaired surrogate), so nobody
            # could tell whether those keys survived. Refused by name, like a
            # defective block: the repair is the caller's to make deliberately.
            keys = ", ".join(f"`{k}`" for k in sorted(diagnosis.lossy))
            return (
                _body_refusal(f"set_frontmatter: {path} has frontmatter this server cannot "
                f"represent, under {keys}, so a change to the block could not be "
                "checked to leave it intact. Edit the raw block "
                "with `edit_note(find=...)`, or replace it with "
                "`edit_note(replace_frontmatter=True)`.", "content_unsafe")
            )

        if not updates and not remove:
            return f"No changes for {path} (empty updates and remove)"

        # The comparison baseline: the mapping as the file holds it, deep-copied
        # so nothing below can mutate it. Per-key bookkeeping alone was not
        # enough — it records the steps, and the question is whether the
        # *destination* differs. `updates={"temp": 1}, remove=["temp"]` takes
        # two recorded steps back to where it started, and on a note whose
        # valid EMPTY block sits above a mapping-shaped fenced body prefix,
        # serializing that unchanged mapping drops the block and promotes the
        # prefix into active frontmatter.
        original_fm = copy.deepcopy(fm)

        written = frontmatter_edit.keys_as_written(diagnosis)

        def _key(name: str):
            parsed = written.get(name)
            return parsed if name not in fm and name in written and parsed in original_fm else name

        set_keys: list[str] = []
        changed: set = set()
        for name, v in updates.items():
            k = _key(name)
            # Only an *effective* set is named in the summary. `==` alone
            # conflates `True` with `1` and `False` with `0`, which would
            # report a real type change as a no-op and leave the note carrying
            # the old type.
            if k in fm and frontmatter_edit.same_value(fm[k], v):
                continue
            fm[k] = v
            set_keys.append(name)
            changed.add(k)
        removed_keys: list[str] = []
        # Documented precedence: every update is applied first, then every
        # removal — so a key named in both ends up removed.
        for name in remove:
            k = _key(name)
            if k in fm:
                del fm[k]
                removed_keys.append(name)

        if frontmatter_edit.same_value(original_fm, fm):
            # No NET change, so nothing is serialized. This is the guard that
            # stops a remove-of-nothing — and a cancelling update+remove pair —
            # from dropping a valid EMPTY block: an empty mapping is written
            # with no fences at all, which on a note whose body opens
            # with a mapping-shaped fenced block would promote that body prefix
            # into active frontmatter.
            return f"No changes for {path}"

        try:
            new_raw = frontmatter_edit.apply(
                raw, diagnosis, fm, {k for k in changed if k in fm}, _dominant_eol(raw))
        except frontmatter_edit.NotEditable as e:
            return _body_refusal(
                f"set_frontmatter: the frontmatter of {path} cannot be changed one key at a time: {e}. "
                "Nothing was written. Edit the raw block with `edit_note(find=...)`, or replace it with "
                "`edit_note(replace_frontmatter=True)`.", "content_unsafe")
        if new_raw == raw:
            return f"No changes for {path}"
        # The agent-edit stamp, on the serialized result (a line edit of the
        # block just written, so it cannot reorder what the caller set). Not
        # when the caller removed the last key: the result says the block is
        # gone, and a stamp would bring one back.
        if fm:
            new_raw = ai_edit_stamp.stamp(new_raw, target.rel)

        # Bound the result before writing (see `edit_note_impl`). A remove-only
        # call can only shrink the note, but the check is uniform.
        if err := _note_size_error(new_raw):
            return err

        try:
            err, _ = await _confirmed_publication(  # #88
                uid,
                lambda c: write_file_at(
                    target, new_raw, expected=raw_bytes, confirmation=c
                ),
            )
            if err:
                return err
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
            if _is_in_call_conflict(e):
                return _concurrent_write_refusal(str(e), path)
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Failed to write {path}: {e}", "io_failure")

        await _record_note_events(
            uid, [_content_event("modified", target.rel, new_raw.encode("utf-8"))]
        )
        # #432: after the event, best effort and silent. A block that changes
        # size moves every task's line number.
        await _refresh_after_write(
            uid, target, replaced=raw_bytes, published=new_raw.encode("utf-8")
        )
        summary: list[str] = []
        if set_keys:
            summary.append(f"set: {', '.join(set_keys)}")
        if removed_keys:
            summary.append(f"removed: {', '.join(removed_keys)}")
        if not fm and removed_keys:
            summary.append("frontmatter block removed (last key)")
        return (
            f"Updated frontmatter in {path} ({'; '.join(summary)})"
            + _published_hash_clause(new_raw.encode("utf-8"))
        )


# ────────────────────────────────────────────────────────────────────────────
# Raw file-access tools: read_file / write_file / list_files
# ────────────────────────────────────────────────────────────────────────────


def _base64_payload(path: str, data: bytes, mime: str) -> str:
    """Format raw bytes as a labeled base64 block.

    The header makes the encoding explicit and warns that the body is opaque
    (a skill/client decodes it; the model cannot read it). The base64 string
    is the final block, separated by a blank line.
    """
    b64 = base64.b64encode(data).decode("ascii")
    return (
        "encoding: base64\n"
        f"mime: {mime}\n"
        f"bytes: {len(data)}\n"
        f"path: {json.dumps(path)}\n"
        f"content_hash: {content_hash_for_bytes(data)}\n"
        "(opaque bytes — not human-readable; pass to a skill/client to decode)\n\n"
        f"{b64}"
    )


def _capped_text(text: str, path: str, offset: int, cap: int) -> str:
    """Return a context-safe window of decoded file text."""
    if offset == 0 and len(text) <= cap:
        return text
    chunk, next_offset = _window(text, offset, cap)
    if not chunk and offset > 0:
        if offset == len(text):
            return (
                _body_refusal(f"read_file: offset {offset:,} is exactly the end of {path} "
                f"({len(text):,} chars) — the whole file has been read, there "
                f"is nothing further.", "read_window_unavailable")
            )
        return (
            _body_refusal(f"read_file: offset {offset:,} is past the end of {path} "
            f"({len(text):,} chars).", "read_window_unavailable")
        )
    shown_to = min(offset, len(text)) + len(chunk)
    notice = (
        f"\n\n---\n**[TRUNCATED]** Showing chars {offset:,}–{shown_to:,} "
        f"of {len(text):,} for {path}."
    )
    if next_offset is not None:
        notice += (
            f' Continue with `read_file(path="{path}", offset={next_offset})`.'
        )
    return chunk + notice


@_tracked("read_file", ["path", "encoding", "offset", "limit", "hash_only"])
async def read_file_impl(
    path: str,
    encoding: str = "auto",
    offset: int = 0,
    limit: int | None = None,
    hash_only: bool = False,
):
    """Read text, inline images, base64 bytes, or metadata with `hash_only`.

    Encoding is validated first, then hash_only/window compatibility, then
    ranges. A valid encoding has no effect under hash_only. Text is bare; use
    base64 for a byte-exact frontmatter block, or hash_only for its file hash.
    """
    if encoding not in ("auto", "text", "base64"):
        return _body_refusal(f"Invalid encoding '{encoding}'. Use 'auto', 'text', or 'base64'.", "invalid_argument")
    if hash_only and (offset != 0 or limit is not None):
        return _body_refusal("read_file: hash_only cannot be combined with offset or limit windows.", "invalid_argument")
    if offset < 0:
        return _body_refusal(f"read_file: offset must be >= 0 (got {offset}).", "invalid_argument")
    cap = settings.max_read_response_chars
    if limit is not None:
        if limit < 1:
            return _body_refusal(f"read_file: limit must be >= 1 (got {limit}).", "invalid_argument")
        cap = min(limit, cap)

    uid = current_user_id.get()
    try:
        data = read_bytes(path, user_id=uid, max_bytes=settings.max_file_read_bytes)
    except FileNotFoundError:
        return _body_refusal(f"File not found: {path}", "not_found")
    except ValueError as e:
        return _path_refusal(e)

    if hash_only:
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return (
            f"path: {json.dumps(path)}\n"
            f"bytes: {len(data)}\n"
            f"mime: {mime}\n"
            f"content_hash: {content_hash_for_bytes(data)}"
        )

    if encoding == "text":
        try:
            return _capped_text(data.decode("utf-8"), path, offset, cap)
        except UnicodeDecodeError:
            return (
                _body_refusal(f"Cannot decode {path} as UTF-8 text (not valid UTF-8). "
                'Use encoding="base64" for binary files.', "invalid_argument")
            )

    if encoding == "base64":
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return _base64_payload(path, data, mime)

    # encoding == "auto"
    kind, mime = classify_bytes(data, path)
    if kind == "text":
        try:
            return _capped_text(data.decode("utf-8"), path, offset, cap)
        except UnicodeDecodeError:
            return _base64_payload(path, data, mime)
    if kind == "image":
        # FastMCP wraps this into an MCP image content block. `format` becomes
        # the `image/<format>` MIME (e.g. "png", "jpeg", "gif", "webp").
        return Image(data=data, format=mime.split("/", 1)[1])
    return _base64_payload(path, data, mime)


def _write_cap_for(path: str) -> tuple[int, str]:
    """The byte cap for a raw-transport write to `path`, and its name.

    The note tools cap every note at `MAX_NOTE_BYTES`, but `write_file`, the
    transfer upload and `import_from_url` are byte transport with no extension
    allowlist — so a 25 MiB `.md` could be landed by the tool the note tools
    would have refused, and the indexer then reads it as a note. The cap
    follows the EXTENSION, not the tool.

    It is the *smaller* of the two limits so an operator who lowers
    `MAX_FILE_WRITE_BYTES` below 10 MiB is not surprised by a more permissive
    markdown limit, and the name that comes back is whichever one actually
    applied — a caller told "max 10,485,760" without being told which knob
    that is cannot act on it.
    """
    if path.lower().endswith(".md") and MAX_NOTE_BYTES < settings.max_file_write_bytes:
        return MAX_NOTE_BYTES, "MAX_NOTE_BYTES"
    return settings.max_file_write_bytes, "MAX_FILE_WRITE_BYTES"


@_tracked("write_file", ["path", "encoding", "overwrite", "expected_hash"], write_class=True)
async def write_file_impl(
    path: str,
    content: str,
    encoding: str = "base64",
    overwrite: bool = False,
    expected_hash: str | None = None,
) -> str:
    """Write a file into the vault from base64 or text content.

    Confirms the caller's vault assignment immediately before it
    publishes (#88). That narrows the window in which an administrator's
    reassignment can be missed to staging, the durability flush and one
    publishing call — it does not close it, the same optimistic guarantee
    the system declares for `edit_note(expected=…)`.
    """
    if err := _precondition_syntax_error("write_file", expected_hash, path=path):
        return err
    if not overwrite and expected_hash is not None:
        return _precondition_error(
            "write_file", path, None, expected_hash, no_incumbent=True
        )
    if err := _require_write():
        return err
    if encoding not in ("base64", "text"):
        return _body_refusal(f"Invalid encoding '{encoding}'. Use 'base64' or 'text'.", "invalid_argument")

    uid = current_user_id.get()
    # Validate before decoding and before the size check, for the same reason
    # as `create_note_impl`: a symlinked destination is a path problem, and
    # saying so beats sending the caller away to shrink its payload.
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)

    with target:
        # Absence is fine — this tool creates — but a leaf that became a link
        # or a directory after validation is not. `overwrite=True` publishes
        # with `renameat`, which replaces the *link* rather than following it:
        # safe for the file it pointed at, but it silently consumes an alias
        # the caller still believes in and reports "Wrote N bytes" for it.
        #
        # Ahead of the decode and the size check for the same reason the
        # validation guard is: a path problem outranks a payload problem, and
        # reporting the size limit would send the caller off to shrink content
        # that was never why the write is refused.
        if err := _leaf_state_error(target, path):
            return err

        incumbent = None
        over_cap = False
        read_cap_name, read_cap = _file_precondition_cap()
        if overwrite and (expected_hash is not None or settings.write_precondition_required):
            try:
                incumbent, over_cap = _read_incumbent(target, path, read_cap)
            except OSError as exc:
                return _leaf_state_error(target, path) or _body_refusal(f"Failed to read {path}: {exc}", "io_failure")
            if err := _precondition_error(
                "write_file", path, incumbent, expected_hash,
                no_incumbent=incumbent is None and not over_cap,
                over_cap=over_cap, cap_name=read_cap_name, cap_bytes=read_cap,
            ):
                return err
        elif overwrite:
            # Preserve unconditional writes: stat is enough to suppress a result
            # hash for an over-cap incumbent; never read its content here.
            info = target.lstat()
            over_cap = info is not None and info.st_size > read_cap

        # A markdown note's previous text, for the ledger refs on the lines
        # this write replaces (best-effort, bounded like a note read).
        previous_note, previous_unread = None, False
        if overwrite and target.rel.lower().endswith(".md"):
            if incumbent is not None:
                previous_note = incumbent if len(incumbent) <= MAX_NOTE_BYTES else None
                previous_unread = previous_note is None
            elif over_cap:
                previous_unread = True
            else:
                try:
                    previous_note, over_note_cap = _read_incumbent(target, path, MAX_NOTE_BYTES)
                    previous_unread = over_note_cap
                except OSError:
                    previous_unread = True

        if encoding == "base64":
            try:
                data = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError):
                return (
                    _body_refusal("Invalid base64 content: could not decode. "
                    "No file was written.", "invalid_argument")
                )
        else:
            data = content.encode("utf-8")

        # The plugins' checks. Bytes that are not UTF-8 are read leniently, so
        # they cannot switch a check off. Not checked: a write the no-clobber
        # publish refuses as `already_exists` (that answer wins), and an
        # overwrite whose old text could not be read (every line in it would
        # look new).
        exists = target.lstat() is not None
        name_flag = ""
        if not exists:
            name_err, name_flag = await _note_name_check(uid, "write_file", target.rel)
            if name_err:
                return name_err
        if target.rel.lower().endswith(".md") and (overwrite or not exists) and not (
                overwrite and exists and previous_note is None):
            old_note = previous_note.decode("utf-8", errors="replace") if previous_note is not None else None
            new_lenient = data.decode("utf-8", errors="replace")
            plugin_run = _plugins.NoteWriteRun("write_file", target.rel, old_note, dry_run=False, user_id=uid)
            if new_lenient != old_note and (refusal := await plugin_run.check(new_lenient)):
                return _body_refusal(refusal.message, refusal.code)
        else:
            plugin_run = None
        links_text = ""
        # Not when the old text could not be read: every line would look new.
        if target.rel.lower().endswith(".md") and not (overwrite and exists and previous_note is None):
            try:
                new_note = data.decode("utf-8")
            except UnicodeDecodeError:
                new_note = None   # not text a link can be rewritten in safely: left as sent
            if new_note is not None:
                try:
                    old_text = previous_note.decode("utf-8") if previous_note is not None else None
                    readable = True
                except UnicodeDecodeError:
                    readable = False   # every line would look new: links left as sent
                if readable:
                    rewritten = new_note
                    if plugin_run is not None and new_note != old_text:
                        rewritten = await plugin_run.rewrite(rewritten)
                    if rewritten != new_note:
                        data = rewritten.encode("utf-8")
        if plugin_run is not None:
            # The plugins' blocks (and any check error), even when the text
            # could not be rewritten.
            links_text += plugin_run.render()

        # **The cap follows the NORMALISED name, not the caller's string.**
        # `open_mutable` drops empty and `.` components, so `"big.md/."` is
        # written to `big.md` — while `"big.md/.".lower().endswith(".md")` is
        # False. Testing the raw argument therefore admitted a 25 MiB markdown
        # note through the tool whose whole job here is to refuse one, and the
        # indexer then read it as a note. `target.rel` is the path the bytes
        # actually land on, which is the only path a cap may be derived from.
        cap, cap_name = _write_cap_for(target.rel)
        if len(data) > cap:
            return (
                _body_refusal(f"Content too large ({len(data):,} bytes, "
                f"max {cap:,} — {cap_name}). No file was written.", "size_limit")
            )

        # Whether an incumbent stood here, for the event's kind only (#351): a
        # wrong guess mislabels `created`/`modified`, both content events.
        had_incumbent = overwrite and target.lstat() is not None
        try:
            err, _ = await _confirmed_publication(  # #88
                uid,
                lambda c: write_bytes_at(
                    target, data, overwrite=overwrite, expected=incumbent, confirmation=c
                ),
            )
            if err:
                return err
        except FileExistsError:
            return _leaf_state_error(target, path) or (
                _body_refusal(f"File already exists: {path}. Pass overwrite=True to replace it.", "already_exists")
            )
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
            if _is_in_call_conflict(e):
                return _concurrent_write_refusal(str(e), path)
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Failed to write {path}: {e}", "io_failure")
        if change_feed.is_note_path(target.rel):
            await _record_note_events(uid, [_content_event(
                "modified" if had_incumbent else "created", target.rel, data
            )])
            # #432: after the event, best effort and silent, after EVERY
            # publication to a note path. Never keyed on `had_incumbent`:
            # that is sampled before the publication, and a note moved onto
            # the path in between would be overwritten without a refresh
            # (impl review r1). The replaced bytes are known only when the
            # publication was bound to them (`expected=incumbent`); otherwise
            # they are unknown and assumed to have held a task. A genuine
            # creation finds no index row: `not_indexed`, nothing written.
            await _refresh_after_write(
                uid, target,
                replaced=incumbent if incumbent is not None else _UNKNOWN_BYTES,
                published=data,
            )
        result = f"Wrote {len(data):,} bytes to {path}"
        refs = await _write_file_refs_report(uid, target.rel, previous_note, data, previous_unread)
        if over_cap or len(data) > read_cap:
            return result + (
                f" — hash not reported: incumbent or published file exceeds "
                f"{read_cap_name} ({read_cap:,} bytes)"
            ) + name_flag + links_text + refs
        return result + _published_hash_clause(data) + name_flag + links_text + refs


async def _write_file_refs_report(uid, rel: str, previous: bytes | None, data: bytes, unread: bool) -> str:
    """`_note_refs_report` for a `write_file` that wrote a markdown note; "" otherwise."""
    if not rel.lower().endswith(".md"):
        return ""
    old = None
    if previous is not None:
        try:
            old = previous.decode("utf-8")
        except UnicodeDecodeError:
            unread = True
    try:
        new = data.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return await _note_refs_report(uid, old, new, old_unread=unread)


@_tracked("list_files", ["folder", "pattern", "recursive", "limit"])
async def list_files_impl(
    folder: str = ".",
    pattern: str = "*",
    recursive: bool = False,
    limit: int = 200,
) -> str:
    """Browse vault files and subdirectories (`ls`-style)."""
    uid = current_user_id.get()
    limit = max(1, min(limit, 1000))
    try:
        entries, truncated = await asyncio.to_thread(
            list_dir, folder, pattern=pattern, recursive=recursive, limit=limit, user_id=uid
        )
    except FileNotFoundError as e:
        return _body_refusal(str(e), "not_found")
    except NotADirectoryError as e:
        return _body_refusal(str(e), "invalid_path")
    except ValueError as e:
        return _path_refusal(e)

    where = folder or "."
    if not entries:
        return f"No entries in '{where}' matching '{pattern}'"

    header = f"{len(entries)} " + ("entry" if len(entries) == 1 else "entries")
    header += f" in '{where}'"
    if pattern != "*":
        header += f" matching '{pattern}'"
    if recursive:
        header += " (recursive)"
    if truncated:
        header += ", truncated"
    lines = [header + ":\n"]
    for e in entries:
        if e.get("unreadable"):
            lines.append(f"- `{e['path']}` (can't be read: a broken link, a link out of the vault, or a file just removed)")
        elif e["is_dir"]:
            lines.append(f"- 📁 `{e['path']}/`")
        else:
            mod = datetime.fromtimestamp(e["mtime"], timezone.utc).strftime(
                "%Y-%m-%d %H:%M"
            )
            lines.append(f"- `{e['path']}` ({e['size']:,}B, modified {mod})")
    if truncated:
        lines.append(
            f"\n… more than {limit} entries; narrow with `pattern` or a subfolder."
        )
    return "\n".join(lines)


# ────────────────────────────────────────────────────────────────────────────
# File-transfer tools: request_upload / check_upload / request_download /
# import_from_url / delete_file
#
# No MCP client can hand a tool raw attachment bytes, and no agent shell can
# reach into the user's downloads folder. These five close that gap without
# widening the vault's write surface: each mint pins one path, one direction
# and one identity into a short-lived capability, and the `/transfer/*` routes
# will act on nothing but what was pinned.
# ────────────────────────────────────────────────────────────────────────────


_NO_PUBLIC_ORIGIN = (
    "This server has no public origin configured, so it cannot build a "
    "shareable transfer link. Set MCP_HOSTNAME (preferred) or BASE_URL in the "
    "server's environment and restart. Nothing was minted."
)


def _transfer_identity() -> transfer.Identity:
    return transfer.Identity(
        key_id=current_api_key_id.get(),
        oauth_token_id=current_oauth_token_id.get(),
        user_id=current_user_id.get(),
    )


def _vault_context(path: str, uid: int | None) -> tuple[str, str]:
    """`(canonical vault root, canonical vault-relative path)` for a transfer.

    Both are frozen into the token, so both have to be exactly what the routes
    will later re-derive: the root as `_vault_root` yields it, the path as the
    caller named it.

    **The relative path is normalised lexically, not through `resolve()`.**
    `validate_visible_path` still runs — it is the shared traversal and dot-dir
    guard, and it is what refuses a link that points out of the vault — but its
    *return value* is the resolved path, and resolving follows symlinks. Taking
    the relative path from there would silently retarget the operation: a
    `delete_file("Attachments/alias.png")` where `alias.png` links to
    `secret.png` inside the vault would resolve to `secret.png` and delete
    that, reporting success for a path the caller never named. Keeping the
    caller's own components means the anchored `O_NOFOLLOW` walk in
    `vault_fs` is the thing that meets the symlink, and it refuses it.
    """
    root = _vault_root(uid)
    validate_visible_path(path, user_id=uid)

    rel = PurePosixPath(str(path).replace(os.sep, "/"))
    if rel.is_absolute():
        raise ValueError(f"Path traversal denied: {path}")
    parts = [part for part in rel.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"Path traversal denied: {path}")
    if not parts:
        raise ValueError(f"Not a file path: {path!r}")
    canonical = "/".join(parts)
    if is_hidden_path(canonical):
        raise ValueError(f"Hidden path denied: {path}")
    return str(root), canonical


def _writable_vault_context(path: str, uid: int | None) -> tuple[str, str]:
    """`_vault_context` for a call that will write: also refuses a path
    `READ_ONLY_PATHS` covers, which `open_mutable` does for the other tools.
    The path as named is enough, since these tools' walk follows no symlink."""
    root, rel = _vault_context(path, uid)
    read_only_paths.require_writable(rel)
    return root, rel


def _fingerprint_of(root: str, rel_path: str) -> dict | None:
    """The target's identity at mint time, or `None` when it does not exist.

    `None` is meaningful: on an overwrite token it is the expected-*absence*
    sentinel and the publish step requires the target to still be absent.
    """
    root_fd = vault_fs.open_root(root)
    try:
        dir_fd, name = vault_fs.open_parent(root_fd, rel_path, create=False)
    except FileNotFoundError:
        return None  # the parent folder does not exist yet
    finally:
        os.close(root_fd)
    try:
        return vault_fs.fingerprint(
            dir_fd, name, hash_up_to=settings.max_file_write_bytes
        )
    finally:
        os.close(dir_fd)


def _mint_preflight(
    path: str, *, need_write: bool, overwrite: bool = False
) -> tuple | str:
    """Shared front half of the three mint tools: permission, origin, path, FS.

    Returns `(uid, root, rel, base)` or an error string. Every refusal happens
    before a row is written, so a failed mint leaves nothing behind.

    **The filesystem probe runs only for a write.** `probe_publication` creates
    a temp file and a hard link; running it for `request_download` would mean a
    read-only identity's read tool writing to the vault — on a fresh vault, the
    first thing it ever did would be to create files. A download publishes
    nothing, so it needs no proof that publication works.

    **So does the mount check**, for the same reason and one more: it is the
    only check here that can spare a body. A destination on a mount beneath the
    vault root refuses the link or rename that publishes it, and without this
    the refusal arrives after the whole 25 MB has been streamed. A download is
    a read and crosses nothing.
    """
    if need_write and (err := _require_write()):
        return err
    base = settings.public_base_url
    if base is None:
        return _body_refusal(_NO_PUBLIC_ORIGIN, "transfer_unavailable")
    uid = current_user_id.get()
    try:
        root, rel = (_writable_vault_context if need_write else _vault_context)(path, uid)
    except ValueError as e:
        return _path_refusal(e)
    except RuntimeError as e:  # cold vault-path cache in multi-user mode
        return _body_refusal(str(e), "transfer_unavailable")
    if need_write:
        try:
            vault_fs.check_publication_support(root)
            # And that the destination is on the staging directory's mount
            # (D23). Publication is a `link`/`rename` out of a root-level
            # staging directory, and both refuse to cross a mount boundary —
            # which the publication probe cannot see, because it links
            # root→root and is cached per root while this is a property of the
            # *pair*. Here, before the row is inserted for `request_upload` and
            # before the fetch begins for `import_from_url`, is the only place
            # a boundary that is *already there* costs a syscall instead of a
            # whole body. A boundary established afterwards is caught inside
            # the publish gate — still pre-publication, but by then the body
            # has streamed.
            vault_fs.check_destination_mount(root, rel, overwrite=overwrite)
        except vault_fs.UnsupportedFilesystem as e:
            return _body_refusal(str(e), "unsupported_filesystem")
        except (OSError, vault_fs.VaultFSError) as e:
            return _body_refusal(f"Vault root is not usable: {e}", "io_failure")
    return uid, root, rel, base.rstrip("/")


def _utc_stamp(value) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _expiry_line(row) -> str:
    return _utc_stamp(row.expires_at)


def _clamp_note(window) -> str:
    """Say so when the credential, not the caller, chose the deadline.

    The clamp is invisible otherwise — `expires_at` is simply earlier than
    asked — and an agent that quoted the TTL it requested would go on believing
    the link lives that long. Naming the cause is what makes the fix
    (re-authenticate, then mint) reachable.
    """
    if window is None or not window.clamped:
        return ""
    return (
        "NOTE: this link expires when the credential you are authenticated "
        "with does, which is sooner than the lifetime you asked for. "
        "Re-authenticate (or use a longer-lived API key) and mint again if you "
        "need the full window.\n\n"
    )


@_tracked("request_upload", ["path", "overwrite", "expires_in"])
async def request_upload_impl(
    path: str,
    overwrite: bool = False,
    expires_in: int | None = None,
) -> str:
    """Mint a one-shot link a human can drop a file onto."""
    pre = _mint_preflight(path, need_write=True, overwrite=overwrite)
    if isinstance(pre, str):
        return pre
    uid, root, rel, base = pre

    try:
        fingerprint = _fingerprint_of(root, rel)
    except vault_fs.UnsafePath as e:
        return _body_refusal(str(e), "unsafe_path")
    if fingerprint is not None and not overwrite:
        return (
            _body_refusal(f"File already exists: {rel}. Pass overwrite=True to replace it "
            "(the link will then refuse to publish if the file changes before "
            "the upload). Nothing was minted.", "already_exists")
        )

    # The number the agent is told **must be the number the route enforces**.
    # `/transfer/upload/info` and `PUT /transfer/upload` both derive their cap
    # from the token's stored (normalised) path via `_upload_max_bytes`, so a
    # markdown destination aborts at `MAX_NOTE_BYTES`; printing
    # `MAX_FILE_WRITE_BYTES` here promised 25 MiB over a route that refuses at
    # 10 MiB, which is worse than printing no number at all. `rel` is the
    # normalised path frozen into the token, so this is the same decision the
    # route makes, taken from the same string (#203).
    cap, cap_name = _write_cap_for(rel)

    async with async_session() as session:
        try:
            # `mint_token` reads the credential and decides the deadline itself,
            # in this transaction, immediately before the INSERT — this tool
            # cannot hand it a window, only receive the one it computed.
            token, row, window = await transfer.mint_token(
                session,
                "upload",
                rel,
                overwrite=overwrite,
                identity=_transfer_identity(),
                vault_root=root,
                # On a no-overwrite token the publish is a kernel-linearizable
                # hard link, so there is nothing to compare against; the
                # fingerprint only means anything when we intend to replace.
                expected_fingerprint=fingerprint if overwrite else None,
                expires_in=expires_in,
            )
        except transfer.CredentialNotUsable as e:
            return _body_refusal(f"{e} Nothing was minted.", "credential_unusable")

    return (
        f"Upload link for `{rel}` (expires {_expiry_line(row)}):\n\n"
        f"{base}/transfer/upload#{token}\n\n"
        f"{_clamp_note(window)}"
        f"upload_id: {row.public_id}\n"
        f"max_bytes: {cap:,} ({cap_name})\n"
        f"overwrite: {overwrite}\n\n"
        "If the file is in your own shell or code sandbox (a file attached in "
        "the chat often is), upload it yourself:\n\n"
        f'  curl -H "Authorization: Bearer <the part after the #>" '
        f'-T <file> {base}/transfer/upload\n\n'
        "If the sandbox's proxy refuses this host, it is not in the sandbox's "
        "network allowlist, and the person can add it in their client's settings. "
        "Otherwise give the URL to the person you are helping and ask them to "
        "open it — it is a page with a file picker. Treat it as a secret: "
        "anyone holding it can write this one path once, until it expires.\n\n"
        f"Then call `check_upload(\"{row.public_id}\")` to confirm the bytes "
        "landed and get their sha256. Do not paste the token into a query "
        "string — that would put it in access logs."
    )


def _loggable_upload_id(value) -> str:
    """What `check_upload` logs in place of a malformed `upload_id`.

    An `upload_id` is 22 characters of URL-safe base64 and nothing else. An
    agent that passes the whole `…/transfer/upload#<token>` URL, or the token
    itself, would otherwise put a live capability into `usage_logs` — a table
    the panel renders. Anything off-shape is logged as a fixed marker, so the
    log records *that* the tool was misused without recording the secret.
    """
    return value if transfer.is_public_id(value) else "<invalid>"


@_tracked(
    "check_upload", ["upload_id"], transforms={"upload_id": _loggable_upload_id}
)
async def check_upload_impl(upload_id: str) -> str:
    """Report the state of an upload link this identity minted."""
    if not transfer.is_public_id(upload_id):
        # Refused before the lookup *and* before `_tracked` logs it. The
        # message deliberately does not echo the value back: it may be the
        # token, and the tool result is itself model context.
        return (
            _body_refusal("not found: that is not an upload_id. `check_upload` takes the "
            "`upload_id` from `request_upload` (22 characters), not the upload "
            "URL and not the token after the `#`.", "invalid_argument")
        )
    # The identity is the request's credential as `APIKeyMiddleware` resolved
    # it. `lookup_by_public_id` is what turns it into a *principal*: an API key
    # is one, an OAuth access token is one hour of one, so the OAuth path
    # matches the whole grant family behind the presented token. Without that,
    # the hourly refresh made this tool answer "not minted by this identity"
    # about the agent's own completed upload (#74).
    identity = _transfer_identity()
    async with async_session() as session:
        row = await transfer.lookup_by_public_id(
            session, upload_id, identity=identity, direction="upload"
        )
        # **The liveness re-check runs inside the session**, before it closes.
        # `lookup_by_public_id` matches on public_id/direction/principal and
        # applies no state filter, but the redemption route decides usability
        # from a strictly larger predicate: `PUT /transfer/upload` also
        # requires `resolve_identity_ok(need_write=True)` and
        # `resolve_root_ok`. Reporting a row's own `state` alone therefore told
        # the agent a link was live after an OAuth scope downgrade or a vault
        # reassignment had already made every redemption a uniform 404 — the
        # agent's own status tool contradicting the page the human is looking
        # at. Only `pending`/`claimed` rows need it: a `completed` row records
        # something that already happened and no later revocation unhappens it.
        dead: list[str] = []
        if row is not None and row.state in (
            transfer.STATE_PENDING,
            transfer.STATE_CLAIMED,
        ):
            if not await transfer.resolve_identity_ok(session, row, need_write=True):
                dead.append(
                    "the credential that minted it no longer has write access "
                    "(revoked, downgraded, or expired)"
                )
            if not await transfer.resolve_root_ok(session, row):
                dead.append("the vault root it was minted against has changed")
    if row is None:
        # Also the answer for another identity's upload_id: an agent must not
        # be able to probe for handles it did not mint.
        return _body_refusal(f"not found: no upload link with id {upload_id} was minted by this identity.", "not_found")

    # Precise status is allowed here and only here: this side is authenticated
    # and identity-scoped, which is exactly where the transfer design puts
    # detail rather than the uniform 404 the public routes must return.
    dead_note = ""
    if dead:
        dead_note = (
            "\nThis link can no longer be redeemed in any case: "
            + " and ".join(dead)
            + "."
        )

    if row.state == transfer.STATE_COMPLETED:
        return (
            f"completed: {row.path}\n"
            f"size: {row.size:,} bytes\n"
            f"sha256: {row.sha256}\n"
            f"mime: {row.mime}\n"
            f"completed_at: {_utc_stamp(row.completed_at)}"
        )

    # **Claimed is answered before expiry, and never as "never used".** A claim
    # means a stream started, and the one failure the design deliberately
    # strands in `claimed` — `PostPublishFailure` — happens *after* the bytes
    # are in the vault. The old order tested `expires_at` first, so the state
    # an agent is most likely to observe (the TTL is ten minutes) answered
    # "the link was never used", about a file that is sitting at the path.
    if row.state == transfer.STATE_CLAIMED:
        started = _utc_stamp(row.claimed_at) if row.claimed_at else "an unknown time"
        # The same absolute instant the upload route enforces the stream
        # against, compared with the same clock (`transfer.now_utc`). Reading a
        # different clock here is how the two surfaces disagreed about whether
        # a stream was still live.
        deadline = transfer.upload_stream_deadline(row)
        if transfer.now_utc() < deadline:
            return (
                f"uploading: someone is sending {row.path} right now (started "
                f"{started}). The stream has until {_utc_stamp(deadline)}; check "
                "again after that and this tool will say whether the bytes "
                "landed." + dead_note
            )
        return (
            f"unknown: an upload of {row.path} started ({started}) and the "
            "server never recorded how it finished. The bytes may already be "
            "in the vault — a publish can succeed and still fail to record its "
            f"completion. Check `{row.path}` with `list_files` or `read_file` "
            "before you mint another link or tell anyone the file did not "
            "arrive. Do not assume nothing landed." + dead_note
        )

    # `consumed` is hoisted above the expiry test for the same reason
    # `claimed` is: a consumed token *was* used — a stream started and was cut
    # short — so once its TTL passed, the expiry branch answered "was never
    # used" about it too. Unlike `claimed` this one is provably empty: the
    # deadline and idle-timeout paths raise from inside the stream, always
    # before `publish`. So it can say what happened *and* that nothing landed.
    if row.state == transfer.STATE_CONSUMED:
        return (
            f"expired: the upload of {row.path} was cut short (it stalled or ran "
            "past its deadline) and the link is spent. Nothing was published: "
            "the deadline and idle-timeout paths abort before the bytes reach "
            "the vault. Call `request_upload` again for a fresh one."
        )
    # Only a `pending` row reaches here, which is the one state for which
    # "never used" is true.
    if row.expires_at.astimezone(timezone.utc) <= transfer.now_utc():
        return (
            f"expired: the link for {row.path} was never used and can no longer "
            "be redeemed. Call `request_upload` again for a fresh one."
        )
    if dead:
        return (
            f"revoked: the link for {row.path} is no longer redeemable — "
            + " and ".join(dead)
            + ". Nothing has been uploaded through it. Mint a new link with "
            "`request_upload` from a credential that still has write access."
        )
    return (
        f"pending: nothing has been uploaded to {row.path} yet. The link is "
        f"valid until {_expiry_line(row)}."
    )


@_tracked("request_download", ["path", "expires_in"])
async def request_download_impl(path: str, expires_in: int | None = None) -> str:
    """Mint a link a human can download one vault file from."""
    pre = _mint_preflight(path, need_write=False)
    if isinstance(pre, str):
        return pre
    uid, root, rel, base = pre

    try:
        fingerprint = _fingerprint_of(root, rel)
    except vault_fs.UnsafePath as e:
        # Covers both a symlink and a directory: neither is a file we will
        # hand out, and the message says which.
        return _body_refusal(str(e), "unsafe_path")
    if fingerprint is None:
        return _body_refusal(f"File not found: {rel}. Nothing was minted.", "not_found")

    try:
        head = _head_bytes(root, rel)
    except OSError as e:
        return _body_refusal(f"Could not read {rel}: {e}. Nothing was minted.", "io_failure")
    _kind, mime = classify_bytes(head, PurePosixPath(rel).name)

    async with async_session() as session:
        try:
            token, row, window = await transfer.mint_token(
                session,
                "download",
                rel,
                overwrite=False,
                identity=_transfer_identity(),
                vault_root=root,
                expected_fingerprint=fingerprint,
                expires_in=expires_in,
            )
        except transfer.CredentialNotUsable as e:
            return _body_refusal(f"{e} Nothing was minted.", "credential_unusable")

    return (
        f"Download link for `{rel}` (expires {_expiry_line(row)}):\n\n"
        f"{base}/transfer/download#{token}\n\n"
        f"{_clamp_note(window)}"
        f"size: {fingerprint['size']:,} bytes\n"
        f"mime: {mime}\n\n"
        "Give the URL to the person you are helping — it is a page with a save "
        "button, and it keeps working until it expires. Treat it as a secret: "
        "anyone holding it can read this one file. From a shell:\n\n"
        f'  curl -H "Authorization: Bearer <the part after the #>" '
        f'-o <file> {base}/transfer/download/file\n\n'
        "The link is bound to the file as it is right now; if it is edited or "
        "replaced the link stops working and you should mint a new one."
    )


def _head_bytes(root: str, rel_path: str, count: int = 8192) -> bytes:
    """First bytes of a vault file, read through anchored descriptors."""
    root_fd = vault_fs.open_root(root)
    try:
        dir_fd, name = vault_fs.open_parent(root_fd, rel_path, create=False)
    finally:
        os.close(root_fd)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        return os.read(fd, count)
    finally:
        os.close(fd)


def _url_host(url) -> str:
    """What `import_from_url` logs in place of the URL.

    A URL is caller-supplied and can carry a credential in its query string, so
    only the host goes to `usage_logs` — enough to audit where the server was
    made to connect, not enough to replay it.

    A value longer than `MAX_IMPORT_URL_CHARS` is never converted or parsed
    (#322): it is the fixed placeholder `<over-long>`. `named_params()` runs
    this transform on every row, the length refusal's included, and parsing a
    near-limit argument here was the highest memory peak in the reproduction.
    """
    try:
        if len(url) > MAX_IMPORT_URL_CHARS:
            return "<over-long>"
    except TypeError:
        pass  # no length: not a string; `str()` below decides
    try:
        return urlsplit(str(url)).hostname or "<no host>"
    except ValueError:
        return "<unparsable>"


@_tracked(
    "import_from_url",
    ["url", "path", "overwrite"],
    transforms={"url": _url_host},
    write_class=True,
    arg_char_caps={"url": MAX_IMPORT_URL_CHARS},
)
async def import_from_url_impl(url: str, path: str, overwrite: bool = False) -> str:
    """Fetch a public URL straight into the vault, under the outbound policy."""
    pre = _mint_preflight(path, need_write=True, overwrite=overwrite)
    if isinstance(pre, str):
        return pre
    _uid, root, rel, _base = pre

    try:
        fingerprint = _fingerprint_of(root, rel)
    except vault_fs.UnsafePath as e:
        return _body_refusal(str(e), "unsafe_path")
    if fingerprint is not None and not overwrite:
        return (
            _body_refusal(f"File already exists: {rel}. Pass overwrite=True to replace it. "
            "Nothing was fetched.", "already_exists")
        )

    # The four fields `stream_to_vault` reads. Not a token row: an import is
    # authenticated by the caller's own MCP identity, so there is no capability
    # to mint — but there is still an identity to re-validate, because the
    # fetch can run for 30 s and the key can die inside that window.
    row = SimpleNamespace(
        vault_root=root,
        path=rel,
        overwrite=overwrite,
        expected_fingerprint=fingerprint if overwrite else None,
    )
    # `.md`-aware (#203): the same cap `write_file` applies, so an import
    # cannot land a markdown file the note tools would refuse.
    cap, cap_name = _write_cap_for(rel)
    identity = _transfer_identity()

    @asynccontextmanager
    async def gate():
        """Lock this caller's own credential and user rows across the publish.

        Same guarantee the upload route's token gate gives, for the tool that
        has no token: a revocation, downgrade, deletion or root reassignment
        committed while the body streams either waits for these locks or beats
        us to them, and in the second case nothing is published.
        """
        async with async_session() as session:
            async with transfer.lock_identity_for_publish(
                session, identity, vault_root=root, need_write=True
            ) as handle:
                yield handle

    try:
        async with transfer.fetch_url_guarded(url, max_bytes=cap) as fetched:
            written = await transfer.stream_to_vault(
                row,
                fetched.chunks,
                max_bytes=cap,
                deadline=time.monotonic() + transfer.DEFAULT_FETCH_DEADLINE,
                idle_timeout=30.0,
                before_publish=gate,
            )
            final_url = fetched.final_url
            served = page_text.media_type(fetched.content_type)
    except transfer.SSRFError as e:
        return _body_refusal(f"Refused to fetch that URL: {e}", "fetch_refused")
    except transfer.TooLarge as e:
        return _body_refusal(f"{e} ({cap_name}). Nothing was written.", "size_limit")
    except transfer.QueueTimeout as e:
        # **Needs its own clause**: `QueueTimeout` is deliberately not a
        # `Timeout` subclass (the two are different verdicts about the same
        # request — see `transfer.QueueTimeout`), so without this it left the
        # tool as an exception rather than an in-band refusal. They are
        # siblings, not parent and child, so the order of the two clauses is
        # irrelevant — neither can shadow the other. An MCP tool that raises
        # returns a protocol error to the agent instead of a sentence it can
        # act on, and `_tracked` records the call as a server fault. Nothing
        # was staged and nothing was fetched; the same call may simply be
        # retried.
        return _body_refusal(f"{e}. Nothing was written.", "transfer_busy")
    except transfer.Timeout as e:
        return _body_refusal(f"{e}. Nothing was written.", "transfer_timeout")
    except transfer.PrePublishAborted:
        return (
            _body_refusal(f"Your credentials are no longer valid for writing to {rel} (the key "
            "was revoked, downgraded, or repointed while the fetch was in "
            "flight). Nothing was written.", "credential_unusable")
        )
    except transfer.PostPublishFailure as e:
        # The one outcome where "failed" would be a lie. The bytes are at
        # `rel`; only the bookkeeping around them did not finish. An agent told
        # "could not write" retries, and a retry of an import that already
        # landed is either a redundant fetch or — with overwrite — a second
        # write over the first. Say what is actually true instead.
        return (
            _body_refusal(f"Imported the file to {rel}, but the server could not finish "
            f"recording the import: {e}\n"
            "The file IS in place. Do not retry blindly — check it with "
            "`read_file` or `list_files` first.", "partial_completion", disposition="partial")
        )
    except vault_fs.Conflict as e:
        return _body_refusal(f"{e}. Nothing was written.", "concurrent_write")
    except vault_fs.UnsafePath as e:
        return _body_refusal(f"{e}. Nothing was written.", "unsafe_path")
    except vault_fs.UnsupportedFilesystem as e:
        # Not an OSError, so the clause below does not cover it. Reachable
        # from the publish itself and, since #95, from the staging directory
        # refusing to be made private.
        return _body_refusal(f"{e}. Nothing was written.", "unsupported_filesystem")
    except OSError as e:
        return _body_refusal(f"Could not write {rel}: {e}", "io_failure")

    if change_feed.is_note_path(rel):
        h = written.get("note_hash")
        await _record_note_events(_uid, [change_feed.Event(
            "modified" if fingerprint is not None else "created", path=rel,
            content_hash=h,
            reason=None if h is not None else change_feed.REASON_NOT_INDEXABLE,
        )])
    return (
        f"Imported {written['size']:,} bytes to {rel}\n"
        f"sha256: {written['sha256']}\n"
        f"mime: {written['mime']}\n"
        f"source: {final_url}"
        f"{_web_page_note(served, written['mime'])}"
    )


def _web_page_note(served: str | None, mime: str) -> str:
    """Said when a web page was imported under another kind of file's name: a link that expired or needs a login
    answers with a page, and `mime` comes from the name, so the page would pass for the file."""
    if served not in page_text.HTML_TYPES or mime in page_text.HTML_TYPES:
        return ""
    return (
        f"\n\nWARNING: the server sent a web page ({served}), not the file this path names. The link has probably "
        "expired or needs a login. Check it with `read_file` before using it or telling anyone it is in the vault."
    )


def _fetch_page_refusal(message: str) -> FetchPageResult:
    """The admission gate's refusal, in the shape this tool declares.

    Same reason as `_read_note_refusal`: a tool with an output schema cannot
    hand back a bare string. The URL is not echoed — the gate runs before the
    length cap is known to hold.
    """
    return FetchPageResult(error=message)


async def _read_capped(chunks, cap: int) -> bytes:
    """The whole body, refused past `cap` bytes.

    `fetch_url_guarded` only checks a declared `Content-Length`; a server that
    declares none, or lies, is bounded here.
    """
    body = bytearray()
    async for chunk in chunks:
        body += chunk
        if len(body) > cap:
            raise transfer.TooLarge(f"The page is larger than the {cap:,}-byte limit")
    return bytes(body)


@_tracked(
    "fetch_page",
    ["url", "keep_links", "raw", "max_chars"],
    transforms={"url": _url_host},
    refusal_result=_fetch_page_refusal,
    arg_char_caps={"url": MAX_IMPORT_URL_CHARS},
)
async def fetch_page_impl(
    url: str,
    keep_links: bool = False,
    raw: bool = False,
    max_chars: int | None = None,
) -> FetchPageResult:
    """Fetch a public page and return its text, under `import_from_url`'s outbound policy.

    Reads nothing from and writes nothing to the vault, so it needs no write
    permission and none of the transfer tools' vault preflight.
    """

    def _fail(outcome: BodyOutcome) -> FetchPageResult:
        result = FetchPageResult(error=str(outcome))
        result._body_outcome = outcome
        return result

    ceiling = settings.max_read_response_chars
    if max_chars is None:
        max_chars = min(FETCH_PAGE_DEFAULT_CHARS, ceiling)
    elif not 1 <= max_chars <= ceiling:
        return _fail(_body_refusal(
            f"max_chars must be between 1 and {ceiling:,}. Nothing was fetched.",
            "invalid_argument",
        ))

    cap = settings.fetch_page_max_bytes
    try:
        async with transfer.fetch_url_guarded(url, max_bytes=cap) as fetched:
            mtype = page_text.media_type(fetched.content_type)
            if not page_text.is_text_type(mtype):
                # Checked before the body is read: a PDF or an image is not
                # downloaded just to be refused.
                return _fail(_body_refusal(
                    f"Refused to fetch that URL, because it is not a text page (Content-Type: "
                    f"{mtype or 'none'}). To save a file into the vault, use "
                    "`import_from_url`.",
                    "fetch_refused",
                ))
            body = await _read_capped(fetched.chunks, cap)
            final_url, content_type = fetched.final_url, fetched.content_type
    except transfer.SSRFError as e:
        return _fail(_body_refusal(f"Refused to fetch that URL: {e}", "fetch_refused"))
    except transfer.TooLarge as e:
        return _fail(_body_refusal(f"{e} (FETCH_PAGE_MAX_BYTES).", "size_limit"))
    except transfer.Timeout as e:
        return _fail(_body_refusal(f"{e}.", "transfer_timeout"))

    # Parsing a page of up to `fetch_page_max_bytes` is CPU work measured in
    # hundreds of milliseconds; off the event loop, it stalls no other call.
    converted = await asyncio.to_thread(
        page_text.page_text,
        body,
        content_type,
        page_url=final_url,
        keep_links=keep_links,
        raw=raw,
    )
    total = len(converted.content)
    return FetchPageResult(
        notice=UNTRUSTED_NOTICE,
        url=url,
        final_url=final_url,
        content_type=content_type,
        format=converted.format,
        title=converted.title,
        content=converted.content[:max_chars],
        truncated=total > max_chars,
        total_chars=total,
        lossy_decoding=converted.lossy_decoding or None,
    )


@_tracked("delete_file", ["path", "permanent", "expected_hash"], write_class=True)
async def delete_file_impl(
    path: str, permanent: bool = False, expected_hash: str | None = None
) -> str:
    """Delete a non-markdown vault file, soft by default.

    Confirms the caller's vault assignment immediately before deleting (#88).
    This tool does **not** publish through a `MutableTarget` — it resolves via
    `_vault_context` and walks from its own `vault_fs.open_root(root)` — so the
    target-bound check that covers the note tools cannot reach it. The whole
    delete therefore runs inside the confirmed step and consumes the
    confirmation against the `(user, root)` it resolved for itself, rather than
    being left as an unremarked gap: a destructive operation in a vault the
    caller has been reassigned away from is the same defect as a write into
    one. As everywhere else, the check narrows the window to the deleting call
    and does not close it.
    """
    if err := _precondition_syntax_error("delete_file", expected_hash, path=path):
        return err
    if err := _require_write():
        return err
    uid = current_user_id.get()
    try:
        root, rel = _writable_vault_context(path, uid)
    except (ValueError, RuntimeError) as e:
        return _path_refusal(e)

    # **Canonicalise first, then refuse.** The markdown guard has to run on the
    # component the filesystem will actually open, because the caller's string
    # and that component are not the same thing: `note.md/.`, `note.md/` and
    # `a//note.md` all reach a `.md` file while failing a naive
    # `path.lower().endswith(".md")`, which is how a note gets deleted by the
    # tool that does not know about the index or the backlink graph.
    if PurePosixPath(rel).name.lower().endswith(".md"):
        return (
            _body_refusal(f"{rel} is a markdown note. Use `delete_note` for notes — it is the "
            "tool that knows about the index and about backlinks. `delete_file` "
            "handles everything else.", "invalid_argument")
        )

    # #88, before `check_trash_support` creates anything and before either
    # delete runs. This tool holds no `MutableTarget`, so the confirmation is
    # checked against the vault context it resolved for itself — and the whole
    # delete runs inside the confirmed step, which is what stops an `await`
    # ever being introduced between the two.
    precondition_refusal = None

    def _check_trash():
        if not permanent:
            # Only the soft delete needs the trash to be usable; `permanent=True`
            # is a plain unlink, and probing for it would create `.trash` for a
            # caller who explicitly asked not to use it.
            try:
                vault_fs.check_trash_support(root)
            except vault_fs.UnsupportedFilesystem:
                raise
            except (OSError, vault_fs.VaultFSError) as exc:
                raise _TrashUnusable(f"Vault root is not usable: {exc}") from exc

    def _delete(confirmation):
        nonlocal precondition_refusal
        confirmation.consume(uid, root, f"delete {rel}")
        if expected_hash is not None or settings.write_precondition_required:
            # Use this tool's beneath-root walk, never open_mutable's different
            # path policy. The shared reader fstats and bounds one leaf fd.
            root_fd = vault_fs.open_root(root)
            try:
                parent_fd, name = vault_fs.open_parent(root_fd, rel)
                try:
                    target = SimpleNamespace(parent_fd=parent_fd, name=name, rel=rel)
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise vault_fs.UnsafePath(f"Not a regular file (symlink or directory): {rel}")
                    cap_name, cap_bytes = _file_precondition_cap()
                    incumbent, over_cap = _read_incumbent(target, rel, cap_bytes)
                    if incumbent is None and not over_cap:
                        raise FileNotFoundError(rel)
                    precondition_refusal = _precondition_error(
                        "delete_file", rel, incumbent, expected_hash,
                        over_cap=over_cap, cap_name=cap_name, cap_bytes=cap_bytes,
                    )
                    if precondition_refusal is not None:
                        return None
                    _check_trash()
                    # Keep the validated parent pinned through the destructive
                    # step. No second pathname walk may redirect the delete.
                    if permanent:
                        vault_fs.remove_at(parent_fd, name, label=rel)
                        return None
                    return vault_fs.soft_delete_at(parent_fd, name, root_fd, label=rel)
                finally:
                    vault_fs.close_quietly(parent_fd, f"source directory for {rel}")
            finally:
                vault_fs.close_quietly(root_fd, f"vault root for {rel}")
        _check_trash()

        root_fd = vault_fs.open_root(root)
        try:
            if permanent:
                vault_fs.remove(root_fd, rel)
                return None
            return vault_fs.soft_delete(root_fd, rel)
        finally:
            # Bare, this close raising `EIO` would discard the return value of
            # a delete that already happened and surface as a generic OSError.
            vault_fs.close_quietly(root_fd, f"vault root for {rel}")

    try:
        err, dest = await _confirmed_publication(uid, _delete)
        if err:
            return err
    except _TrashUnusable as e:
        return _body_refusal(str(e), "io_failure")
    except vault_fs.UnsupportedFilesystem as e:
        return _body_refusal(str(e), "unsupported_filesystem")
    except FileNotFoundError:
        return _body_refusal(f"File not found: {rel}", "not_found")
    except vault_fs.UnsafePath as e:
        # A symlink or a directory. Neither is something to delete on the
        # strength of a path an agent chose.
        return _body_refusal(str(e), "unsafe_path")
    except vault_fs.Conflict as e:
        return _body_refusal(f"{e}. Nothing was deleted.", "concurrent_write")
    except vault_fs.VaultFSError as e:
        return _path_refusal(e)
    except OSError as e:
        return _body_refusal(f"Failed to delete {rel}: {e}", "io_failure")
    # No change-feed event (#351): this tool refuses every `.md` path above,
    # so it never removes a note; `delete_note` records note deletions.
    if precondition_refusal is not None:
        return precondition_refusal
    if permanent:
        return f"Permanently deleted {rel}"
    return (
        f"Moved {rel} to {dest}. It is out of the vault's visible tree but still "
        "on disk; pass permanent=True to unlink instead."
    )


# ────────────────────────────────────────────────────────────────────────────
# move_file
# ────────────────────────────────────────────────────────────────────────────


@_tracked("move_file", ["from_path", "to_path", "expected_hash"], write_class=True)
async def move_file_impl(
    from_path: str, to_path: str, expected_hash: str | None = None
) -> str:
    """Move (rename or relocate) a non-markdown vault file.

    The raw-file peer of `move_note`, and its commit is the same one: both
    endpoints anchored by `open_mutable`, the source inode pinned, one
    `move_file_no_clobber` and `_verify_the_moved_inode` (with its rollback),
    all inside one confirmed step (#88). What it leaves out is everything
    `move_note` does because the file is a note: non-markdown files are not
    indexed, so there are no metadata rows to update, no title to re-derive and
    no `note_links` rows keyed on the path. Links in notes that embed the file
    are **not** rewritten, and the docstring of the tool says so.

    Markdown is refused at either endpoint, on the canonical name
    `open_mutable` resolved rather than the caller's string (the reasoning in
    `delete_file_impl`): moving a note here would leave its index rows and
    backlinks behind, and moving a file *to* a `.md` name would turn an
    attachment into a note behind the indexer's back.

    `expected_hash` binds `from_path`'s bytes, compared before the rename. The
    rename moves the inode without rewriting it, so the caller's hash still
    describes the file at `to_path` and success reports none.
    """
    if err := _precondition_syntax_error("move_file", expected_hash, path=from_path):
        return err
    if err := _require_write():
        return err
    uid = current_user_id.get()

    targets: list = []
    try:
        try:
            src_target = open_mutable(from_path, user_id=uid)
            targets.append(src_target)
            dst_target = open_mutable(to_path, user_id=uid)
            targets.append(dst_target)
        except ValueError as e:
            return _path_refusal(e)
        except OSError as e:
            return _body_refusal(f"Could not open {from_path} or {to_path}: {e}", "io_failure")

        from_rel = src_target.rel
        to_rel = dst_target.rel
        for rel in (from_rel, to_rel):
            if PurePosixPath(rel).name.lower().endswith(".md"):
                return _body_refusal(
                    f"{rel} is a markdown note. Use `move_note` for notes, because it is "
                    "the tool that knows about the index and about backlinks. "
                    "`move_file` handles everything else, at both ends.",
                    "invalid_argument",
                )

        if err := _leaf_state_error(
            src_target, from_path, missing=f"File not found: {from_path}"
        ):
            return err

        if expected_hash is not None or settings.write_precondition_required:
            cap_name, cap_bytes = _file_precondition_cap()
            try:
                incumbent, over_cap = _read_incumbent(src_target, from_rel, cap_bytes)
            except OSError as e:
                return _body_refusal(f"Failed to read {from_rel}: {e}", "io_failure")
            if incumbent is None and not over_cap:
                return _body_refusal(f"File not found: {from_path}", "not_found")
            if err := _precondition_error(
                "move_file", from_rel, incumbent, expected_hash,
                over_cap=over_cap, cap_name=cap_name, cap_bytes=cap_bytes,
                action="move", outcome=_NOTHING_MOVED,
            ):
                return err

        # The same commit as `move_note`'s `_commit_the_move`: confirmation,
        # rename and verification (with any rollback) in one synchronous step.
        def _commit_the_move(confirmation):
            with _pin_source_inode(src_target) as moved_inode:
                permit = move_file_no_clobber(
                    src_target, dst_target, confirmation=confirmation
                )
                return _verify_the_moved_inode(
                    src_target, dst_target, moved_inode, from_path, to_rel,
                    permit=permit,
                )

        try:
            err, verify_error = await _confirmed_publication(uid, _commit_the_move)
        except FileExistsError:
            return _leaf_state_error(dst_target, to_path) or _body_refusal(
                f"Destination already exists: {to_path}", "already_exists"
            )
        except FileNotFoundError:
            return _body_refusal(f"File not found: {from_path}", "not_found")
        except vault_fs.UnsupportedFilesystem as e:
            return _body_refusal(f"Move failed: {e}", "unsupported_filesystem")
        except (ValueError, vault_fs.VaultFSError) as e:
            return _body_refusal(f"Move failed: {e}", "validation_failed")
        except OSError as e:
            return _body_refusal(f"Move failed: {e}", "io_failure")
        if err:
            return err
        if verify_error:
            return verify_error
        return (
            f"Moved {from_rel} to {to_rel}. Links to it in notes were not "
            "rewritten, and the file's bytes are unchanged, so a content_hash read "
            "before the move still binds it."
        )
    finally:
        for opened in targets:
            opened.close()


# ────────────────────────────────────────────────────────────────────────────
# delete_folder
# ────────────────────────────────────────────────────────────────────────────


@_tracked("delete_folder", ["path"], write_class=True)
async def delete_folder_impl(path: str) -> str:
    """Remove an empty vault folder.

    The one tool that acts on a directory, and it removes only an **empty**
    one, with `remove_empty_folder_at`: a single `rmdir` against the parent
    descriptor `open_mutable` anchored, inside one confirmed step (#88). The
    kernel decides emptiness at the instant of the call, so a file that lands
    in the folder meanwhile is never removed with it, and nothing lists the
    folder first. There is no recursive mode: a subtree is emptied with the
    tools that know what they delete (`delete_note`, `delete_file`), each of
    which soft-deletes into `.trash/`.

    Not soft itself: an empty folder holds nothing to recover, and a `.trash`
    entry for it would only be clutter. Folders are not indexed, so no database
    work follows. A trailing `/` is accepted, since that is how callers write a
    folder; everything else is `open_mutable`'s path policy (hidden
    components, traversal, a symlinked final component, the vault root).
    """
    if err := _require_write():
        return err
    uid = current_user_id.get()
    try:
        target = open_mutable(path.rstrip("/"), user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    except OSError as e:
        return _body_refusal(f"Could not open {path}: {e}", "io_failure")

    not_a_folder = (
        f"{target.rel} is a file, not a folder. Use `delete_note` for notes and "
        "`delete_file` for other files."
    )
    try:
        info = target.lstat()
        if info is None:
            return _body_refusal(f"Folder not found: {path}", "not_found")
        if not stat.S_ISDIR(info.st_mode):
            return _body_refusal(not_a_folder, "invalid_argument")

        def _remove(confirmation):
            remove_empty_folder_at(target, confirmation=confirmation)

        try:
            err, _ = await _confirmed_publication(uid, _remove)
        except FileNotFoundError:
            return _body_refusal(f"Folder not found: {path}", "not_found")
        except NotADirectoryError:
            # Replaced by a file between the `lstat` and the `rmdir`.
            return _body_refusal(not_a_folder, "invalid_argument")
        except OSError as e:
            if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return _body_refusal(
                    f"Folder is not empty: {target.rel}. Only an empty folder "
                    "can be deleted, so delete what it holds first, notes with "
                    "`delete_note` and other files with `delete_file`. Hidden "
                    "entries (names starting with `.`) count too, though `list_files` "
                    "does not show them and these tools cannot remove them.",
                    "folder_not_empty",
                )
            return _body_refusal(f"Delete failed: {e}", "io_failure")
        if err:
            return err
        return f"Deleted empty folder {target.rel}"
    finally:
        target.close()


# ══════════════════════════════════════════════════════════════════════════
# Task tools (fork): the Tasks plugin's emoji format, read and written
# ══════════════════════════════════════════════════════════════════════════
#
# `list_tasks`, `create_task`, `edit_task` and `set_task_status` answer and
# write as the owner's Obsidian Tasks plugin would. The format is ported in
# `src/services/fork_tasks/format.py`; which lines count, in `fork_tasks/scan.py`; the
# filters, in `fork_tasks/query.py`; the text operations, in `fork_tasks/ops.py`; the
# index rows, in `fork_tasks/index.py`. See docs/architecture/tasks.md.

from src.mcp_server.task_result import (  # noqa: E402
    StaleTask,
    TaskItem,
    TaskListResult,
    TaskProblem,
    TaskWriteResult,
)
from src.services.fork_tasks import format as _tf, index as _task_index, ops as _task_ops  # noqa: E402
from src.services import ledger_citations as _ledger_citations, ledger_tasks as _ledger_tasks  # noqa: E402
from src.services.fork_tasks import area_lookup as _area_lookup, ids as _task_ids, query as _tq  # noqa: E402
from dataclasses import replace as _dc_replace  # noqa: E402
from src.services.fork_tasks import scan as _task_scan  # noqa: E402
from src.services.fork_tasks.scan import split_lines as _task_split_lines  # noqa: E402
from src.services.fork_tasks.settings import TasksSettingsError, read_settings as _read_task_settings  # noqa: E402

_TYPED_OUTCOME_RESULTS = (*_TYPED_OUTCOME_RESULTS, TaskListResult, TaskWriteResult)

#: `list_tasks` returns at most this many tasks per call (`limit`).
TASK_LIST_MAX_LIMIT = 500
#: Problem lines returned per call; `problems_total` counts them all.
TASK_LIST_MAX_PROBLEMS = 50


def _task_list_refusal(message: str) -> TaskListResult:
    """The admission gate's refusal in `list_tasks`' declared shape."""
    return TaskListResult(error=message)


def _task_write_refusal(message: str) -> TaskWriteResult:
    """The admission gate's refusal in the task write tools' declared shape."""
    return TaskWriteResult(error=message)


def _task_failed(result_cls, outcome: BodyOutcome):
    result = result_cls(error=str(outcome))
    result._body_outcome = outcome
    return result


#: Within one task write (`_one_task_call`): `{uid: (settings, registry, today)}`; None outside one.
_task_call_context: ContextVar[dict | None] = ContextVar("task_call_context", default=None)


def _one_task_call(fn):
    """One task tool call reads the Tasks settings once and scans each text once.

    The write tools reach `_task_context` up to four times and scan the same
    note up to ten times; within the call the first answer stands for the
    others (`fork_tasks.scan.one_call`). A refusal is not kept: the next read
    refuses the same way.
    """
    @wraps(fn)
    async def wrapper(*args, **kwargs):
        token = _task_call_context.set({})
        try:
            with _task_scan.one_call():
                return await fn(*args, **kwargs)
        finally:
            _task_call_context.reset(token)

    return wrapper


async def _task_context(uid: int | None):
    """`(settings, registry, today)` for this caller, or `TaskOpError`.

    Read once per task write (`_one_task_call`), on every call otherwise.
    """
    memo = _task_call_context.get()
    if memo is not None and uid in memo:
        return memo[uid]
    try:
        root = _vault_root(uid)
        task_settings = await asyncio.to_thread(
            _read_task_settings, root, settings.tasks_plugin_settings_path
        )
    except TasksSettingsError as exc:
        raise _task_ops.TaskOpError(
            "task_settings_invalid",
            f"The Tasks plugin settings in this vault cannot be applied: {exc}. The task tools "
            "follow those settings and will not guess them. Nothing was read or written.",
        ) from None
    registry = _tf.StatusRegistry.from_settings(task_settings)
    today = _task_ops.owner_today(settings.tasks_timezone)
    if memo is not None:
        memo[uid] = (task_settings, registry, today)
    return task_settings, registry, today


#: What a task write can do while the index hasn't caught up with a new area's main note. Not `areas=[]`
#: for edit_task: it removes every area tag, the one just written in the description included.
_CREATE_AREA_TAG_WORKAROUND = "pass areas=[] and write #area/<slug> in the description meanwhile"
_EDIT_AREA_TAG_WORKAROUND = "leave areas out and write #area/<slug> in the description meanwhile"


async def _area_index(uid: int | None) -> _tq.AreaIndex:
    """Every `area_tag` the caller's indexed notes declare."""
    from sqlalchemy import select

    from src.models.db import NoteMetadata

    async with async_session() as session:
        rows = (await session.execute(
            select(NoteMetadata.file_path, NoteMetadata.frontmatter).where(
                _note_owner_predicate(uid), NoteMetadata.frontmatter.has_key("area_tag")
            )
        )).all()
    return _tq.AreaIndex.from_rows([(r.file_path, r.frontmatter) for r in rows])


async def _task_ids_in_index(uid: int | None, exclude_path: str, task_settings, registry,
                             needles: set[str] | None = None) -> list:
    """`[("path:line", id, depends_on, done), …]`: every indexed task of the
    caller's notes but `exclude_path` (whose current text the caller reads
    itself) that carries 🆔 or ⛔.

    With `needles`, only the tasks whose line holds one of those ids, which
    takes in every task carrying one or waiting for one: the database filters
    the lines, so the thousands of other tasks with an id are not parsed."""
    from sqlalchemy import or_, select

    from src.models.db import ForkNoteTask, NoteMetadata

    if needles is not None and not needles:
        return []
    where = [_note_owner_predicate(uid), ForkNoteTask.kind == "task",
             or_(ForkNoteTask.line.contains("🆔"), ForkNoteTask.line.contains("⛔")),
             NoteMetadata.file_path != exclude_path]
    if needles is not None:
        where.append(or_(*[ForkNoteTask.line.contains(n, autoescape=True) for n in sorted(needles)]))
    async with async_session() as session:
        rows = (await session.execute(
            select(NoteMetadata.file_path, ForkNoteTask.line_number, ForkNoteTask.line)
            .join(NoteMetadata, NoteMetadata.id == ForkNoteTask.note_id)
            .where(*where)
        )).all()
    out = []
    for row in rows:
        task = _task_ops.parse_line(row.line, row.file_path, task_settings, registry)
        if task is not None and (task.id or task.depends_on):
            out.append((f"{row.file_path}:{row.line_number}", task.id, task.depends_on, task.is_done))
    return out


async def _check_task_ids(uid, before, after, path: str, note_text: str, task_settings, registry,
                          except_line: int | None) -> list[str]:
    """`check_task_ids` against the vault: other notes from the index, this
    note from the text just read; its notes for the result. Only when the
    write sets, changes or removes an id or adds a dependency, so other
    writes never touch the index."""
    notes = _task_ops.dropped_dependency_notes(before, after)
    id_changed = after.id != (before.id if before is not None else "")
    new_deps = set(after.depends_on) - set(before.depends_on if before is not None else ())
    if not (id_changed or new_deps):
        return notes
    # `check_task_ids` looks other tasks up by the ids this write sets, drops
    # or adds, except for the walk looking for a cycle, which follows any
    # chain: other notes' tasks naming those ids are enough without one.
    new_id = bool(after.id) and (before is None or after.id != before.id)
    walks = bool(after.id) and not after.is_done and bool(set(after.depends_on) if new_id else new_deps)
    needles = None if walks else {after.id, before.id if before is not None else "", *new_deps} - {""}
    links = await _task_ids_in_index(uid, path, task_settings, registry, needles)
    links += _task_ops.task_links_in_note(note_text, path, task_settings, registry, except_line=except_line)
    return _task_ops.check_task_ids(before, after, links) + notes


class _TaskIdMaker:
    """New ids no task of the caller's vault uses: this note's from the text
    just read, other notes' looked up in the index for each id drawn (one
    small query), rather than listing and parsing every id the vault holds.
    Nothing is read until an id is asked for."""

    def __init__(self, uid, path: str, note_text: str, task_settings, registry):
        self.uid, self.path, self.note_text = uid, path, note_text
        self.task_settings, self.registry = task_settings, registry
        self.written: set[str] = set()

    def add(self, task_id: str) -> None:
        """`task_id` is taken from now on (one this call is writing)."""
        self.written.add(task_id)

    async def new(self) -> str:
        taken = {link[1] for link in _task_ops.task_links_in_note(
            self.note_text, self.path, self.task_settings, self.registry) if link[1]} | self.written
        for _ in range(_task_ids.MAX_ATTEMPTS):
            candidate = _task_ids.new_id(taken)
            if not any(link[1] == candidate for link in await _task_ids_in_index(
                    self.uid, self.path, self.task_settings, self.registry, {candidate})):
                return candidate
            taken.add(candidate)
        raise _task_ids.no_free_id()


async def _task_paths_with_id(uid, task_id: str, task_settings, registry) -> list[str]:
    """The caller's indexed notes holding a task whose 🆔 is `task_id`."""
    from sqlalchemy import select

    from src.models.db import ForkNoteTask, NoteMetadata

    async with async_session() as session:
        rows = (await session.execute(
            select(NoteMetadata.file_path, ForkNoteTask.line)
            .join(NoteMetadata, NoteMetadata.id == ForkNoteTask.note_id)
            .where(_note_owner_predicate(uid), ForkNoteTask.kind == "task",
                   ForkNoteTask.line.contains("🆔"), ForkNoteTask.line.contains(task_id))
        )).all()
    paths: list[str] = []
    for row in rows:
        task = _task_ops.parse_line(row.line, row.file_path, task_settings, registry)
        if task is not None and task.id == task_id and row.file_path not in paths:
            paths.append(row.file_path)
    return sorted(paths)


def _task_id_unread(task_id: str, unread: list[str]) -> BodyOutcome:
    """The refusal when 🆔 `task_id` was found nowhere, but notes that may hold it could not be read: calling the
    task absent would have an agent write it again."""
    return _body_refusal(
        f"🆔 {task_id} may be in {', '.join(unread[:5])}"
        + (f" and {len(unread) - 5} more notes" if len(unread) > 5 else "")
        + ", which could not be read (too large, not UTF-8, or refused by the disk), and is in no note that could. "
        "Nothing was written. Don't create the task again: tell the owner the note can't be read.", "io_failure")


#: Notes read from disk at most when resolving one id (each holding it, per the index).
_TASK_ID_NOTES_READ_MAX = 20


async def _resolve_task_id(uid, task_id: str, path: str | None):
    """`(err, path, line, line_text)` of the one task whose 🆔 is `task_id`.

    The index says which notes hold it; each is then read from disk, where the
    task's line is found as the note reads now, so a line moved since the
    last pass is still found. `path` narrows the search to one note, and is
    read even when the index does not list it (a note new since the last pass).
    """
    try:
        task_id = _task_ops._id_arg(task_id)
        task_settings, registry, _today = await _task_context(uid)
    except _task_ops.TaskOpError as exc:
        return _body_refusal(str(exc), exc.code), None, None, None
    paths = await _task_paths_with_id(uid, task_id, task_settings, registry)
    if path is not None:
        if not path.endswith(".md"):
            path += ".md"
        try:
            await asyncio.to_thread(validate_visible_path, path, uid)
        except ValueError as exc:
            return _body_refusal(f"{exc}. Nothing was written.", "validation_failed"), None, None, None
        paths = [path]
    found, unread = await _task_copies(uid, task_id, paths, task_settings, registry)
    if unread and not found:
        return _task_id_unread(task_id, unread), None, None, None
    if unread:
        return _body_refusal(
            f"🆔 {task_id} is in {', '.join(f'{p}:{n}' for p, n, _ in found[:5])}, but the index also lists it in "
            f"{len(unread)} note(s) that could not be read ({', '.join(unread[:5])}), so whether it is unique "
            "cannot be told. Nothing was written. Give `path` to name the note.", "task_id_ambiguous"), \
            None, None, None
    if not found:
        where = f" in {path}" if path is not None else ""
        return _body_refusal(
            f"No task carries 🆔 {task_id}{where}. Nothing was written. Check the id with list_tasks, but a task "
            "added by hand in the last minutes, or in a note new since the last index pass, is found only "
            "once indexed, or by giving its path.", "task_id_not_found"), None, None, None
    if len(found) > 1:
        refs = ", ".join(f"{p}:{n}" for p, n, _ in found[:10])
        # Two identical lines in two notes are what a `move_task` stopped between its writes leaves.
        half_moved = (len(found) == 2 and found[0][0] != found[1][0] and found[0][2].strip() == found[1][2].strip())
        return _body_refusal(
            f"{len(found)} tasks carry 🆔 {task_id} ({refs}), and since ids are meant to be unique, none was chosen. "
            "Nothing was written. Give `path` to choose between notes, or, to make them unique, give one of them "
            "a new id with edit_task(path=…, line=…, expected_line=…, expected_hash=…, new_id=…), with the line, "
            "text and content_hash list_tasks returns for it."
            + (_HALF_MOVED if half_moved else ""), "task_id_ambiguous"), None, None, None
    return None, *found[0]


async def _task_address(tool: str, uid, id: str | None, path: str | None, line: int | None,
                        expected_line: str | None, expected_hash: str | None):
    """`(err, path, line, expected_line)`: the task a write names, by id or by line.

    By id, the line and its text are what the note holds now; `expected_hash`
    stays optional. By line, all of `path`, `line`, `expected_line` and
    `expected_hash` are needed, as before ids.
    """
    if id is not None:
        if line is not None or expected_line is not None:
            return _body_refusal(
                f"{tool} names a task by `id`, or by `path` + `line` + `expected_line`, not both (`path` may "
                "come with `id`, to choose a note). Nothing was written.", "invalid_argument"), None, None, None
        return await _resolve_task_id(uid, id, path)
    missing = [name for name, value in (("path", path), ("line", line), ("expected_line", expected_line),
                                        ("expected_hash", expected_hash)) if value is None]
    if missing:
        return _body_refusal(
            f"{tool} needs the task's `id` (from list_tasks), or else all of path, line, expected_line and "
            f"expected_hash, and this call lacks {', '.join(missing)}. Nothing was written.", "invalid_argument"), \
            None, None, None
    return None, path, line, expected_line


def _private_by_id(result: TaskWriteResult, by_line: bool, named_path: str | None) -> TaskWriteResult:
    """A task found by id alone in a private folder: its result without the
    line's text (P98). An agent that named the note (`path`) or its line
    chose it, as with every other write tool, and keeps the text."""
    if by_line or named_path is not None or result.path is None or not private_folders.is_private(result.path):
        return result
    if result.open_url is not None:
        result.open_url = _open_note_url.open_task_url(result.path, result.text, result.id, private=True)
    if result.next_occurrence_open_url is not None:
        result.next_occurrence_open_url = _open_note_url.open_task_url(
            result.path, result.next_occurrence, result.next_occurrence_id, private=True)
    result.text = result.previous_text = result.next_occurrence = None
    result.notes = (result.notes or []) + [
        "The task is in a private folder, so its text is left out, but giving `path` too shows it."]
    return result


async def _refuse_line_address(uid, located, path: str, task_settings, registry):
    """With `TASKS_ALWAYS_ID`, a task reached by line that has an id of its
    own is to be named by it: the refusal, or None. A shared id is let
    through, since only a line can pick one of its holders."""
    task_id = located.task.id
    if not settings.tasks_always_id or not task_id:
        return None
    in_note = _task_ids.lines_with_id(located.text, path, task_id, task_settings, registry)
    elsewhere = [p for p in await _task_paths_with_id(uid, task_id, task_settings, registry) if p != path]
    if len(in_note) > 1 or elsewhere:
        return None
    return _body_refusal(
        f"This task has 🆔 {task_id}, so name it by id (id=\"{task_id}\"), not by line. Nothing was written.",
        "task_has_id")


def _task_item(entry: _tq.Entry, content_hash: str, today) -> TaskItem:
    task = entry.task

    def text(d):
        return d.text if d is not None else None

    return TaskItem(
        ref=f"{entry.path}:{entry.line_number}",
        path=entry.path,
        line=entry.line_number,
        open_url=_open_note_url.open_line_url(entry.path, entry.text),
        text=entry.text,
        status_symbol=task.status.symbol,
        status_name=task.status.name,
        status_type=task.status.type,
        description=task.description,
        tags=list(task.tags),
        priority=_tf.PRIORITY_NAME_OF[task.priority],
        created=text(task.created),
        start=text(task.start),
        scheduled=text(task.scheduled),
        scheduled_from_filename=True if task.scheduled_inferred else None,
        due=text(task.due),
        done=text(task.done),
        cancelled=text(task.cancelled),
        recurrence=task.recurrence,
        on_completion=task.on_completion or None,
        id=task.id or None,
        depends_on=list(task.depends_on) or None,
        urgency=round(_tf.urgency(task, today), 3),
        warnings=list(task.warnings) or None,
        content_hash=content_hash,
    )


def _task_private_hidden(note_path: str, include_private: bool) -> bool:
    """A task line in a private folder, to list by location only (F63, P98).

    The private-folder rule keeps such notes' content out of what agents
    come across. A call with `include_private` asked for it, so its tasks come
    with their text; any other call lists them as `path:line` only. Nothing
    is private unless `PRIVATE_FOLDER_NAMES` is set.
    """
    return not include_private and private_folders.is_private(note_path)


def _read_current_note(path: str, uid: int | None) -> tuple[str | None, list | None, str]:
    """`(content_hash, lines, reason)` for a note as it is on disk now."""
    try:
        data = read_bytes(path, user_id=uid, max_bytes=MAX_NOTE_BYTES)
    except FileNotFoundError:
        return None, None, "the note no longer exists"
    except (ValueError, OSError) as exc:
        return None, None, f"the note could not be read ({type(exc).__name__})"
    try:
        lines = _task_split_lines(data.decode("utf-8"))
    except UnicodeDecodeError:
        return None, None, "the note is not UTF-8"
    return content_hash_for_bytes(data), lines, ""
# ════════════════════════════════════════════════════════════════════════════
# list_tasks and task_agenda: the #350 row helpers (#428 wiring below)
# ════════════════════════════════════════════════════════════════════════════
#
# The query and the page renderer moved to `src/services/task_query.py` and
# `src/mcp_server/task_render.py` (#428, D12/D13). What stays here are the
# #350 row and header helpers `task_render` builds on (it imports this module
# lazily, at call time): every note-controlled field goes through `_one_line`
# and the path through `_escape_task_path`, so a note cannot forge a
# server-authored line (#344, Codex C-2).

#: The retired #350 cursor version. `list_tasks` refuses it since #428 (D12:
#: a deliberate one-time break); `encode_task_cursor` is kept so the tests
#: can mint one and see it refused.
LIST_TASKS_CURSOR_VERSION = 1
#: Fixed bounds of D7, each pinned by `tests/test_list_tasks_render.py`.
LIST_TASKS_HEADER_MAX = 480
LIST_TASKS_FOOTER_MAX = 200
LIST_TASKS_ABBREVIATED_STRUCTURE_MAX = 120
LIST_TASKS_ECHO_MAX = 64
#: The path of an abbreviated row may use the room left for path and text
#: minus this much, so some text always shows.
_ABBREVIATED_TEXT_RESERVE = 40

_PATH_ESCAPE_RE = re.compile(r"[^\S ]|[\\`]")


def _task_owner_discriminator(uid: int | None) -> str:
    """`o`: bound to the owner scope, never to a credential, and no raw id."""
    scope = "owner:null" if uid is None else f"owner:{uid}"
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]


def _task_path_hash(path: str) -> str:
    """`h`: the first 32 hex of SHA-256 over the path's UTF-8 bytes — the
    same expression the compact-cursor resolution evaluates in SQL."""
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def encode_task_cursor(*, owner: str, filters: str, due_key: str, path: str,
                       line: int, compact: bool) -> str:
    """The retired version-1 `next` token (#350 D8), which `list_tasks` now
    refuses (#428 D12). Kept for the tests that prove the refusal."""
    payload: dict = {"v": LIST_TASKS_CURSOR_VERSION, "o": owner, "f": filters,
                     "d": due_key}
    if compact:
        payload["h"] = _task_path_hash(path)
    else:
        payload["p"] = path
    payload["l"] = line
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _b64url(raw.encode("utf-8"))


def _escape_task_path(path: str) -> str:
    """The path, exact and on one line: every whitespace character other than
    U+0020 — each one `_one_line` would collapse — is shown as an escape, and
    a literal backslash is doubled, so the rendering is injective: `a\\nb.md`
    (backslash, n) and `a<LF>b.md` never look alike (Codex round 1).

    A backtick is escaped too, as the generic `\\u0060` (#428 Codex round
    2): every task tool prints the path inside a backtick-delimited field,
    and since #428 that row is the handle the write tools act on, so NO
    backtick character from a path may reach the output — not even an
    escaped one a reader could skim past. Unescaping: a doubled backslash →
    a backslash; `\\n` / `\\r` / `\\t`; `\\uXXXX` → that character. The
    result is the original path, which is what the write tools take."""
    def _esc(m: re.Match) -> str:
        ch = m.group(0)
        return {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(
            ch, f"\\u{ord(ch):04x}"
        )

    return _PATH_ESCAPE_RE.sub(_esc, path)


def _echo_path(path: str, limit: int = LIST_TASKS_ECHO_MAX) -> str:
    """A path echo (a header or query-line value) at most `limit` characters:
    escaped like a row's path, cut around `…` without splitting an escape."""
    escaped = _escape_task_path(path)
    return escaped if len(escaped) <= limit else _cut_escaped_path(path, limit)


def _cut_escaped_path(path: str, room: int) -> str:
    """First and last characters of the escaped path around `…`, at most
    `room` characters, never splitting an escape."""
    pieces = [_escape_task_path(ch) for ch in path]
    budget = max(room - 1, 2)
    head: list[str] = []
    tail: list[str] = []
    used = 0
    i, j = 0, len(pieces) - 1
    take_head = True
    while i <= j:
        piece = pieces[i] if take_head else pieces[j]
        if used + len(piece) > budget:
            break
        used += len(piece)
        if take_head:
            head.append(piece)
            i += 1
        else:
            tail.append(piece)
            j -= 1
        take_head = not take_head
    return "".join(head) + "…" + "".join(reversed(tail))


def _echo(value: str) -> str:
    shown = _one_line(value)
    if len(shown) > LIST_TASKS_ECHO_MAX:
        shown = shown[: LIST_TASKS_ECHO_MAX - 1] + "…"
    return shown


def render_task_header(*, status: str, folder: str | None, due_by: str | None,
                       scheduled_by: str | None, tags: list[str] | None,
                       shown: int, more: bool, not_scanned: int, failed: int,
                       capped: int, cut_tags: int | None) -> str:
    parts = [f"Tasks — status: {status}"]
    if folder:
        parts.append(f"folder: {_echo_path(folder)}")
    if due_by:
        parts.append(f"due by: {_echo(due_by)}")
    if scheduled_by:
        parts.append(f"scheduled by: {_echo(scheduled_by)}")
    if tags:
        parts.append(f"tags: {_echo(' '.join('#' + t for t in tags))}")
    parts += [
        f"shown: {shown}",
        f"more: {'yes' if more else 'no'}",
        f"not yet scanned for tasks: {not_scanned} notes",
        f"tasks could not be indexed: {failed} notes",
        f"over the task cap: {capped} notes",
    ]
    if cut_tags is not None:
        parts.append(f"tasks with cut tags: {cut_tags}")
    return " — ".join(parts)


def render_incomplete_notice(not_scanned: int, failed: int) -> str | None:
    """The closing notice when the list is known to be incomplete."""
    reasons = []
    if not_scanned:
        reasons.append("notes not yet scanned for tasks")
    if failed:
        reasons.append("tasks that could not be indexed")
    if not reasons:
        return None
    # Short on purpose: it is reserved before any row at the 1,000 minimum
    # cap (design D7); the counts are in the header.
    return "Incomplete list: " + " and ".join(reasons) + "."


def _task_fields(row) -> list[str]:
    fields = []
    for label, value in (("due", row["due"]), ("scheduled", row["scheduled"]),
                         ("start", row["start"]), ("done", row["done_on"])):
        if value is not None:
            fields.append(f"{label} {value.isoformat()}")
    if row["priority"]:
        fields.append(f"priority {row['priority']}")
    return fields


def render_task_row(row) -> str:
    """One server-authored line for one task (design D7)."""
    head = f"- [{row['status_char']}] `{_escape_task_path(row['file_path'])}`:{row['line']}"
    parts = [head, *_task_fields(row)]
    if row["tags"]:
        parts.append("tags " + " ".join("#" + _one_line(t) for t in row["tags"]))
    if row["tags_cut"]:
        parts.append("tags cut")
    if row["heading_path"]:
        parts.append(f"under: {_one_line(row['heading_path'])}")
    label = (f"text (cut at {TASK_TEXT_MAX_CHARS} chars):" if row["text_cut"]
             else "text:")
    parts.append(f"{label} {_one_line(row['text'])}")
    return " — ".join(parts)


def render_abbreviated_task_row(row, room: int) -> str:
    """A first row that does not fit in full (design D7): dates and priority
    kept, tags and heading dropped with a note, text cut to the room, the path
    cut around `…` only when it alone cannot fit. Ends `— abbreviated`."""
    notes = []
    if row["tags"] or row["tags_cut"]:
        notes.append("tags omitted")
    if row["tags_cut"]:
        # Never let an abbreviated row hide that the stored tags are
        # incomplete (Codex round 1).
        notes.append("tags cut")
    if row["heading_path"]:
        notes.append("heading omitted")
    escaped = _escape_task_path(row["file_path"])
    marker = f"- [{row['status_char']}] "
    line_part = f"`:{row['line']}"
    fields = _task_fields(row)

    def assemble(path_shown: str, path_cut: bool, text_shown: str, text_cut: bool) -> str:
        parts = [marker + "`" + path_shown + line_part, *fields, *notes]
        if path_cut:
            parts.append("path cut")
        label = "text (cut):" if text_cut else "text:"
        parts.append(f"{label} {text_shown}")
        parts.append("abbreviated")
        return " — ".join(parts)

    text = _one_line(row["text"])
    skeleton = len(assemble("", True, "", True))
    path_and_text = max(room - skeleton, 0)
    path_cut = len(escaped) > path_and_text - _ABBREVIATED_TEXT_RESERVE
    path_shown = (_cut_escaped_path(row["file_path"], max(path_and_text - _ABBREVIATED_TEXT_RESERVE, 3))
                  if path_cut else escaped)
    text_room = max(room - len(assemble(path_shown, path_cut, "", True)), 0)
    text_cut = bool(row["text_cut"]) or len(text) > text_room
    return assemble(path_shown, path_cut, text[:text_room], text_cut)


# ════════════════════════════════════════════════════════════════════════════
# The task tools (#428): list_tasks, task_agenda, complete_task, update_task,
# add_task
# ════════════════════════════════════════════════════════════════════════════
#
# Thin wiring. The two read tools delegate to `task_query` (validation, one
# `REPEATABLE READ, READ ONLY` snapshot) and `task_render` (the bounded page).
# The three write tools run `edit_note`'s safety envelope piece by piece, in
# the normative order of design D2, around the pure planners of `task_write`:
# the id is re-resolved from the bytes read through the anchored descriptor,
# the plan is verified, and publication is bound to exactly those bytes
# (`write_file_at(expected=existing_bytes)`). After a confirmed publication the
# note's task rows are refreshed (`task_index`, D10) and then the change-feed
# event is recorded. Usage params never carry task text, description or
# context (D17).

#: D2: attempts in total when publication meets an in-call conflict and the
#: caller supplied no `expected_hash`. Nothing is carried between attempts.
TASK_WRITE_MAX_ATTEMPTS = 3
#: Longest id the grammar admits is 23 characters (`<12 hex>.9999of9999`);
#: anything longer is refused pre-body like any over-long argument.
TASK_ID_ARG_MAX_CHARS = 64
#: Note-controlled text quoted in a refusal or a similar-task listing.
_TASK_QUOTE_MAX = 120
_TASK_STATUSES_WRITABLE = ("open", "in_progress", "cancelled")
_TASK_CLEARABLE = ("due", "scheduled", "start", "priority", "recurrence")


def _task_now():
    """The clock the task tools resolve "today" against: `None` is the real
    clock. A test replaces this function to pin a date (D19)."""
    return None


def _task_clock() -> datetime:
    """ONE clock reading per call (D19): every relative date, "today", the
    validation and the query of a call all see the same instant, so no check
    can disagree with the query across midnight."""
    return _task_now() or datetime.now(timezone.utc)


async def _effective_task_settings(uid: int | None):
    """The caller's `EffectiveTaskSettings`, read once per call (D14)."""
    async with async_session() as session:
        return await task_settings_service.effective(session, uid)


def _query_refusal(refusal: "task_query.QueryRefusal") -> BodyOutcome:
    """A `task_query` / `task_render` refusal, one to one (nothing written:
    a read)."""
    return _body_refusal(refusal.prose, refusal.code)


@_tracked(
    "list_tasks",
    ["path", "status", "status_types", "tags", "exclude_tags", "area", "due", "scheduled",
     "starts", "happens", "priority", "text", "sort", "limit", "include_private"],
    refusal_result=_task_list_refusal,
)
async def fork_list_tasks_impl(
    path: str | None = None,
    status: str = "not_done",
    status_types: list[str] | None = None,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    area: str | None = None,
    due: str | None = None,
    scheduled: str | None = None,
    starts: str | None = None,
    happens: str | None = None,
    priority: str | None = None,
    text: str | None = None,
    sort: str = "default",
    limit: int = 50,
    include_private: bool = False,
) -> TaskListResult:
    """Tasks matching a Tasks query, from the index, verified against the disk.

    Mirrors Obsidian CLI `tasks` (`path=`, `todo`/`done`/`status=`, `verbose`,
    `format=json`); every other parameter is the Tasks query line it equals
    (`task_query.query_lines`), and the result's `query` field is that block.
    The index finds the candidates; each returned task's line is then checked
    on disk and its note's current `content_hash` read, so a write based on
    this answer is checked against the bytes it describes.
    """
    from sqlalchemy import select

    from src.models.db import NoteMetadata, ForkNoteTask

    def fail(prose, code="invalid_argument"):
        return _task_failed(TaskListResult, _body_refusal(prose, code))

    if not 1 <= limit <= TASK_LIST_MAX_LIMIT:
        return fail(f"limit must be between 1 and {TASK_LIST_MAX_LIMIT} (got {limit}).")
    if sort not in _tq.SORTS:
        return fail(f"sort must be one of {', '.join(_tq.SORTS)} (got {sort!r}).")
    uid = current_user_id.get()
    try:
        task_settings, registry, today = await _task_context(uid)
        area_tag = None
        if area is not None:
            areas_index = await _area_index(uid)
            resolved = await _area_lookup.lookup(
                areas_index, area, uid, workaround="pass tags=[\"#area/<slug>\"] instead of area meanwhile")
            area_tag = "#" + resolved
        lines = _tq.query_lines(
            path=path, status=status, status_types=status_types, tags=tags, exclude_tags=exclude_tags,
            area_tag=area_tag, due=due, scheduled=scheduled, starts=starts, happens=happens,
            priority=priority, text=text,
        )
        gf = task_settings.global_filter
        filters = _tq.parse_global_query(task_settings.global_query, today, global_filter=gf)
        filters += [_tq.parse_filter_line(line, today, global_filter=gf) for line in lines]
    except _task_ops.TaskOpError as exc:
        return fail(str(exc), exc.code)
    except _tq.QueryError as exc:
        return fail(f"{exc}. Nothing was listed.")

    async with async_session() as session:
        rows = (await session.execute(
            select(NoteMetadata.file_path, ForkNoteTask.line_number, ForkNoteTask.kind, ForkNoteTask.line, ForkNoteTask.reason)
            .join(NoteMetadata, NoteMetadata.id == ForkNoteTask.note_id)
            .where(_note_owner_predicate(uid))
        )).all()

    def evaluate():
        entries, problems = [], []
        for row in rows:
            if row.kind == "problem":
                # Problems are reported within the `path` filter's scope only:
                # they are not tasks, so no other filter can apply to them.
                if not path or path.lower() in row.file_path.lower():
                    problems.append(row)
                continue
            parsed = _task_ops.parse_line(row.line, row.file_path, task_settings, registry)
            if parsed is not None:
                entries.append(_tq.Entry(row.file_path, row.line_number, parsed, row.line))
        page, total = _tq.run_query(
            entries, filters, sort=sort, limit=limit, today=today, rng=random.SystemRandom()
        )
        problems.sort(key=lambda r: (r.file_path, r.line_number))
        return page, total, problems, _tq.tag_overlaps(entries, filters, len(lines))

    try:
        page, total, problems, overlaps = await asyncio.to_thread(evaluate)
    except _task_ops.TaskOpError as exc:
        return fail(str(exc), exc.code)

    current: dict[str, tuple] = {}
    for entry_path in sorted({e.path for e in page}):
        current[entry_path] = await asyncio.to_thread(_read_current_note, entry_path, uid)
    tasks, stale = [], []
    for entry in page:
        content_hash, note_lines, reason = current[entry.path]
        on_disk = (
            note_lines[entry.line_number - 1][0]
            if note_lines is not None and entry.line_number <= len(note_lines) else None
        )
        hidden = _task_private_hidden(entry.path, include_private)
        if content_hash is None or on_disk != entry.text:
            stale.append(StaleTask(
                ref=f"{entry.path}:{entry.line_number}", path=entry.path, line=entry.line_number,
                indexed_text=None if hidden else entry.text,
                reason=reason or "the line changed since the index read it, and it is re-indexed at the next pass",
            ))
            continue
        if hidden:
            tasks.append(TaskItem(ref=f"{entry.path}:{entry.line_number}", path=entry.path,
                                  line=entry.line_number, private=True, status_type=entry.task.status.type,
                                  id=entry.task.id or None,
                                  open_url=_open_note_url.open_task_url(entry.path, entry.text, entry.task.id,
                                                                         private=True)))
            continue
        tasks.append(_task_item(entry, content_hash, today))

    query = "\n".join(
        ["```tasks", *lines]
        + ([f"sort by {sort}"] if sort != "default" else [])
        + [f"limit {limit}", "```"]
    )
    notes = []
    notes += [_tag_overlap_note(o, area_tag) for o in overlaps]
    if task_settings.global_query.strip():
        notes.append("The plugin's global query was applied as well, as Obsidian applies it to every query.")
    if sort == "random":
        notes.append("random order is this server's own shuffle, so Obsidian's `sort by random` orders differently.")
    # A private note's tasks and problems are listed by location only, unless
    # the call sets `include_private`, as ledger_get and ledger_update do (F63, P98).
    problem_items = [
        TaskProblem(ref=f"{r.file_path}:{r.line_number}", path=r.file_path, line=r.line_number,
                    text=None if _task_private_hidden(r.file_path, include_private) else r.line,
                    reason=r.reason or "unknown")
        for r in problems[:TASK_LIST_MAX_PROBLEMS]
    ]
    if (any(t.private for t in tasks) or any(p.text is None for p in problem_items)
            or any(st.indexed_text is None for st in stale)):
        notes.append("A task or problem listed by location only is in a private folder, so mention it to the owner "
                     "only as being in a private folder. If the owner asked for it, or a protocol the owner set up "
                     "does, call again with include_private=true.")
    return TaskListResult(
        tasks=tasks,
        total_matched=total,
        truncated=total > len(page),
        query=query,
        problems=problem_items,
        problems_total=len(problems),
        stale=stale or None,
        today=today.isoformat(),
        settings=task_settings.describe(),
        notes=notes or None,
    )


#: How many of the other tags a tag filter matched a tag-overlap note names.
TAG_OVERLAP_TAGS_SHOWN = 5


def _tag_overlap_note(o: "_tq.TagOverlap", area_tag: str | None) -> str:
    """Says which tasks a substring tag filter decided on only through other tags, and the exact form (F544)."""
    named = "#" + o.needle.lstrip("#")
    shown = ", ".join(o.tags[:TAG_OVERLAP_TAGS_SHOWN]) + (
        f" and {len(o.tags) - TAG_OVERLAP_TAGS_SHOWN} more" if len(o.tags) > TAG_OVERLAP_TAGS_SHOWN else "")
    tasks = "1 task" if o.count == 1 else f"{o.count} tasks"
    if o.excluded:
        return (f"`tags do not include {o.needle}` is a substring match, as in Obsidian, so it also left out {tasks} "
                f"that carry no {named} and match it only through {shown}. To leave out {named} alone (and its nested tags), give "
                f"`{o.exact_regex()}` in exclude_tags instead.")
    where = "in tags instead of area" if o.needle == area_tag else "in tags instead"
    return (f"`tags include {o.needle}` is a substring match, as in Obsidian, so {tasks} it matched carry no "
            f"{named} and match it only through {shown}. To match {named} alone (and its nested tags), give `{o.exact_regex()}` {where}.")


def _task_write_parameters(tool: str, expected_hash: str | None, path: str):
    """The checks every task write runs first: permission, hash syntax."""
    if err := _require_write():
        return err
    if err := _precondition_syntax_error(tool, expected_hash, path=path):
        return err
    return None


def _line_count(text: str) -> int:
    return text.count("\n") + text.count("\r") - text.count("\r\n")


async def _publish_task_text(uid, target, path: str, new_text: str, existing: bytes | None):
    """Publish `new_text`, stamped, over `existing` (no-clobber create when it
    is None). Returns `(err, published_text, line_shift)`.

    The agent-edit stamp lives in the frontmatter, above every task line, so
    the lines it adds (3 for a new block, 1 for a new property) move every task
    line by the same `line_shift`; the caller reports its line moved by that.
    """
    stamped = ai_edit_stamp.stamp(new_text, target.rel)
    shift = _line_count(stamped) - _line_count(new_text)
    err = await _publish_task_text_unstamped(uid, target, path, stamped, existing)
    return err, stamped, shift


async def _publish_task_text_unstamped(uid, target, path: str, new_text: str, existing: bytes | None):
    """Publish `new_text` over `existing` (no-clobber create when it is None).

    After a confirmed publication, the change feed's event and the #432 task
    refresh of upstream's rows, as every other note writer does: both are
    silent and never change the result.
    """
    if err := _note_size_error(new_text):
        return err
    try:
        err, _ = await _confirmed_publication(
            uid,
            lambda c: write_file_at(
                target, new_text, overwrite=existing is not None, expected=existing, confirmation=c
            ),
        )
        if err is None:
            published = new_text.encode("utf-8")
            await _record_note_events(
                uid, [_content_event("created" if existing is None else "modified", target.rel, published)]
            )
            await _refresh_after_write(uid, target, replaced=existing, published=published)
        return err
    except FileExistsError:
        return _leaf_state_error(target, path) or _body_refusal(
            f"{path} appeared while the task was being added. Nothing was written, so call again.",
            "already_exists",
        )
    except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
        if _is_in_call_conflict(e):
            return _concurrent_write_refusal(str(e), path)
        return _path_refusal(e)
    except OSError as e:
        return _body_refusal(f"Failed to write {path}: {e}", "io_failure")


async def _read_task_note(tool: str, target, path: str, expected_hash: str | None, *, enforceable: bool = True):
    """`(err, existing_bytes, text)` for the note behind `target`, hash-checked.

    `enforceable=False` exempts the read from `WRITE_PRECONDITION_REQUIRED`: for a note the caller never named,
    such as the note `move_task` finds a task in by its id, which the id binds instead.
    """
    cap_name, cap_bytes = _note_precondition_cap()
    try:
        existing = read_bytes_at(target, max_bytes=cap_bytes, label=path)
    except ValueError:
        return (_precondition_error(tool, path, None, expected_hash, cap_name=cap_name,
                                    cap_bytes=cap_bytes, over_cap=True, enforceable=enforceable)
                or _body_refusal(f"{path} is larger than {cap_name} ({cap_bytes:,} bytes). "
                                 "Nothing was written.", "size_limit")), None, None
    except OSError as e:
        return _body_refusal(f"Failed to read {path}: {e}", "io_failure"), None, None
    if err := _precondition_error(tool, path, existing, expected_hash, cap_name=cap_name, cap_bytes=cap_bytes,
                                  enforceable=enforceable):
        return err, None, None
    try:
        text_ = existing.decode("utf-8")
    except UnicodeDecodeError:
        return _body_refusal(f"{path} is not UTF-8 text. Nothing was written.", "content_unsafe"), None, None
    return None, existing, text_


async def _task_ledger_refs(uid, line_text: str, note_path: str, note_text: str, task_settings,
                            registry) -> tuple[list[dict], list[str]]:
    """The ledger citations in a line a task tool just wrote (see `ledger_tasks`).

    The written note counts as published (`note_text`, scanned here), the
    other notes as indexed, so the citing tasks' state includes this write
    even when the immediate re-index could not run. A failure here does not
    undo the write: it is said in a note.
    """
    if not _ledger_citations.bracketed(line_text) and not _ledger_citations.bare(line_text):
        return [], []
    try:
        from src.services.fork_tasks.scan import scan_note

        normalised = note_text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
        scanned = await asyncio.to_thread(lambda: scan_note(normalised).lines)
        async with async_session() as session:
            return await _ledger_tasks.refs_on_line(
                session, uid, line_text,
                lambda line, path: _task_ops.parse_line(line, path, task_settings, registry),
                note_path=note_path, note_rows=_ledger_tasks.rows_of_note(note_path, scanned), day=_ledger_day)
    except Exception as exc:  # noqa: BLE001 — the write already happened; the note says so, the write stands
        return [], [f"The task was written, but its ledger citations could not be checked ({type(exc).__name__})."]


async def _task_written(uid, target, line_number, previous, written, new_text, today, *, task_settings=None,
                        registry=None, **extra):
    """The success result, after re-indexing the note's task rows.

    With `task_settings` and `registry`, also the ledger entries the written
    line cites (the removed line's, when `🏁 delete` removed it).
    """
    indexed, note = await _task_index.reindex_note_tasks_now(uid, target.rel, new_text)
    refs, notes = ([], [])
    if task_settings is not None and registry is not None:
        refs, notes = await _task_ledger_refs(uid, written or previous or "", target.rel, new_text,
                                              task_settings, registry)
        if refs:
            notes = notes + _task_closing_notes(
                refs, _task_status_type(previous, target.rel, task_settings, registry),
                "DONE" if extra.get("removed") else _task_status_type(written, target.rel, task_settings, registry),
                removed=bool(extra.get("removed")))
    if refs or notes:
        extra = {**extra, "ledger_refs": [{k: v for k, v in r.items() if v is not None} for r in refs] or None,
                 "notes": notes or None}
    if task_settings is not None and registry is not None and "id" not in extra:
        shown = (written or previous or "").split("\n", 1)[0]
        task = _task_ops.parse_line(shown, target.rel, task_settings, registry) if shown else None
        extra = {**extra, "id": (task.id or None) if task is not None else None}
    if extra.get("next_occurrence"):
        extra = {**extra, "next_occurrence_open_url": _open_note_url.open_line_url(target.rel,
                                                                                    extra["next_occurrence"])}
    return TaskWriteResult(
        path=target.rel,
        ref=f"{target.rel}:{line_number}",
        line=line_number,
        open_url=_open_note_url.open_line_url(target.rel, written) if written else _open_note_url.open_note_url(
            target.rel),
        previous_text=previous,
        text=written,
        content_hash=content_hash_for_bytes(new_text.encode("utf-8")),
        indexed=indexed,
        index_note=note,
        today=today.isoformat(),
        **extra,
    )


#: Task status types that close a task.
_TASK_CLOSED_TYPES = ("DONE", "CANCELLED")


def _task_status_type(line: str | None, path: str, task_settings, registry) -> str | None:
    """The status type of a task line (its first line), or None when there is none."""
    if not line:
        return None
    task = _task_ops.parse_line(line.split("\n", 1)[0], path, task_settings, registry)
    return task.status.type if task is not None else None


def _task_closing_notes(refs: list[dict], before: str | None, after: str | None, *,
                        removed: bool = False) -> list[str]:
    """What this write's closing of a task means for the ledger entries it cites (ledger F51).

    Only when this write closed the task or changed how it closed (open or
    new → done or cancelled, done ↔ cancelled), and only from the entries'
    task state after it, as the task index has it: feedback whose citing
    tasks are now all done is ready to close as `handled`; all cancelled,
    no decision on it stands. A task `🏁 delete` removed counts as done: it
    no longer cites the entry, so without it the entry would have no task
    and read as undecided. For a current quirk or a proposal, its citing
    tasks being all closed means nothing is pending on it any more. Nothing
    is closed for the agent.
    """
    if after not in _TASK_CLOSED_TYPES or before == after:
        return []
    notes = []
    for ref in refs:
        state, kind = ref.get("tasks"), ref.get("kind")
        if removed and state in (None, "cancelled"):
            state = "done"   # the removed line was done; done and cancelled together read as done
        if kind == "feedback" and ref.get("status") in ("open", "to_triage"):
            if state == "done":
                gone = (" (the task you ticked was removed by 🏁 delete, so no task cites it any more)"
                        if removed and ref.get("tasks") is None else "")
                notes.append(
                    f"{ref['ref']}'s tasks are now all done{gone}, so close it with ledger_update(ref=\"{ref['ref']}\", "
                    "status=\"handled\", handled_account=…) saying what was done, unless part of it is still to "
                    "do (a lead not built yet, say), in which case tell the owner instead of closing it. Then say so "
                    "to the owner. The task state is the index's, so a task added by hand in the last minutes may "
                    "not count yet.")
            elif state == "cancelled":
                notes.append(
                    f"{ref['ref']}'s tasks are now all cancelled, so no decision on it stands any more, and it stays "
                    "open, waiting for the owner's call. Say so to the owner if they don't know.")
        elif state in ("done", "cancelled") and (
                kind == "proposal" or (kind in ("quirk", "case") and ref.get("status") == "current")):
            notes.append(f"{ref['ref']} has no open citing task any more, so nothing is pending on it now, but the "
                         f"{kind} itself stays as it is.")
    return notes


def _task_refused(exc: "_task_ops.TaskOpError") -> TaskWriteResult:
    return _task_failed(TaskWriteResult, _body_refusal(str(exc), exc.code))


@_tracked(
    "create_task",
    ["path", "heading", "areas", "status", "priority", "created", "start", "scheduled", "due",
     "on_completion", "recurrence", "id", "depends_on", "details", "expected_hash"],
    refusal_result=_task_write_refusal,
    write_class=True,
)
@_one_task_call
async def create_task_impl(
    description: str,
    path: str | None = None,
    heading: str | None = None,
    areas: list[str] | None = None,
    status: str | None = None,
    priority: str | None = None,
    created: str | None = None,
    start: str | None = None,
    scheduled: str | None = None,
    due: str | None = None,
    on_completion: str | None = None,
    recurrence: str | None = None,
    id: str | None = None,
    depends_on: list[str] | None = None,
    expected_hash: str | None = None,
    details: list[str] | None = None,
) -> TaskWriteResult:
    """Add one task line, as the plugin's `createTaskLineModal()` dialog writes it, and its `details` as indented
    lines under it.

    `expected_hash` is optional: the call only adds a line, and the in-call
    compare already refuses when the note changes between this tool's read and
    its write. A missing note is created only when it is the inbox
    (`TASKS_INBOX_PATH`) and no heading is named.
    """
    path_given = path
    if path is None:
        path = settings.tasks_inbox_path
    if not path.endswith(".md"):
        path += ".md"
    if err := _task_write_parameters("create_task", expected_hash, path):
        return _task_failed(TaskWriteResult, err)
    uid = current_user_id.get()
    try:
        task_settings, registry, today = await _task_context(uid)
        areas_index = await _area_index(uid)
        if areas is not None:
            area_tags = [await _area_lookup.lookup(areas_index, a, uid, workaround=_CREATE_AREA_TAG_WORKAROUND)
                         for a in areas]
        else:
            # The inbox holds tasks whose place nobody knows yet, so even inside an area's folder its tasks get
            # no tag from the folder (as `move_task` gives none there).
            inferred = None if path == _inbox_rel() else areas_index.area_for_path(path)
            area_tags = [inferred] if inferred else []
        new_status = _task_ops.resolve_status(registry, status, None) if status is not None else None
        task = _task_ops.new_task(
            description=description, settings=task_settings, registry=registry, today=today,
            area_tags=area_tags, status=new_status, priority=priority, on_completion=on_completion,
            dates={"created": created, "start": start, "scheduled": scheduled, "due": due},
            recurrence=recurrence, id=id, depends_on=depends_on,
        )
        under = _task_ops.detail_lines(details)
    except _task_ops.TaskOpError as exc:
        return _task_refused(exc)
    except _tq.QueryError as exc:
        return _task_failed(TaskWriteResult, _body_refusal(f"{exc}. Nothing was written.", "invalid_argument"))
    new_line = _tf.to_file_line(task)

    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _task_failed(TaskWriteResult, _path_refusal(e))
    with target:
        if err := _leaf_state_error(target, path):
            return _task_failed(TaskWriteResult, err)
        inbox = _inbox_rel()
        # The areas the task carries: given, inferred from the named note's folder, or tagged in its description.
        place_areas = await _line_areas(uid, task, areas_index)
        refused, plugin_errors = await _task_place_check(_plugins.TaskPlace(
            "create_task", path_given, place_areas, uid, in_inbox=target.rel == inbox, areas_added=place_areas))
        if refused is not None:
            return _task_failed(TaskWriteResult, refused)
        if not target.exists():
            if target.rel != inbox or heading is not None:
                return _task_failed(TaskWriteResult, _body_refusal(
                    f"Note not found: {path}. create_task creates only the inbox ({inbox}), and only "
                    "without a heading, so create the note first. Nothing was written.", "not_found"))
            if err := _precondition_error("create_task", path, None, expected_hash,
                                          no_incumbent=True, enforceable=False):
                return _task_failed(TaskWriteResult, err)
            existing, old_text = None, ""
        else:
            err, existing, old_text = await _read_task_note("create_task", target, path, expected_hash)
            if err:
                return _task_failed(TaskWriteResult, err)
        if settings.tasks_always_id and not task.id:
            try:
                task = _dc_replace(task, id=await _TaskIdMaker(
                    uid, target.rel, old_text, task_settings, registry).new())
            except _task_ops.TaskOpError as exc:
                return _task_refused(exc)
            new_line = _tf.to_file_line(task)
        if settings.tasks_block_id:
            task = _task_ops.with_block_id(task, others=_task_ops.note_block_ids(old_text))
            new_line = _tf.to_file_line(task)
        if existing is None:
            new_text, number = "".join(line + "\n" for line in [new_line, *under]), 1
        else:
            try:
                _task_ops.refuse_unsafe_note(old_text, path)
                new_text, number = _task_ops.insert_lines(old_text, [new_line, *under], heading, path)
            except _task_ops.TaskOpError as exc:
                return _task_refused(exc)
        try:
            link_notes = await _check_task_ids(uid, None, task, target.rel, old_text, task_settings, registry,
                                               except_line=None)
        except _task_ops.TaskOpError as exc:
            return _task_refused(exc)
        try:
            _task_ops.verify_written(new_text, number, task, path, task_settings, registry, allow_field_text=False)
            _task_ops.verify_detail_lines(new_text, number + 1, len(under), path)
            if existing is not None:
                _task_ops.verify_other_lines(old_text, new_text, number, 1 + len(under), path)
        except _task_ops.TaskOpError as exc:
            return _task_refused(exc)
        err, new_text, shift = await _publish_task_text(uid, target, path, new_text, existing)
        if err:
            return _task_failed(TaskWriteResult, err)
        return _with_notes(await _task_written(uid, target, number + shift, None, new_line, new_text, today,
                                               task_settings=task_settings, registry=registry, changed=True,
                                               created_note=True if existing is None else None),
                           link_notes + ([plugin_errors.strip()] if plugin_errors else [])
                           + await _task_notes(uid, "create_task", target.rel, [new_line], task_settings, registry))


async def _existing_task(tool, uid, target, path, line, expected_line, expected_hash, task_id=None, *,
                         enforceable: bool = True):
    """`(err, existing_bytes, located, settings, registry, today)` for a task write.

    With `task_id`, the task is found by its id in the bytes read here, the
    ones the publish compares against (`line` and `expected_line` only said
    which note); the line found is `located.index + 1`.
    """
    if err := _leaf_state_error(target, path, missing=f"Note not found: {path}"):
        return err, None, None, None, None, None
    err, existing, text_ = await _read_task_note(tool, target, path, expected_hash, enforceable=enforceable)
    if err:
        return err, None, None, None, None, None
    try:
        task_settings, registry, today = await _task_context(uid)
        if task_id is not None:
            matches = _task_ids.lines_with_id(text_, path, task_id, task_settings, registry)
            if len(matches) != 1:
                code = "task_id_not_found" if not matches else "task_id_ambiguous"
                return _body_refusal(
                    f"{path} changed while this call ran, and it now holds {len(matches)} task(s) with 🆔 {task_id}. "
                    "Nothing was written, so call again.", code), None, None, None, None, None
            line, expected_line = matches[0]
        located = _task_ops.locate(text_, path, line, expected_line, task_settings, registry)
    except _task_ops.TaskOpError as exc:
        return _body_refusal(str(exc), exc.code), None, None, None, None, None
    return None, existing, located, task_settings, registry, today


@_tracked(
    "edit_task",
    ["id", "path", "line", "description", "priority", "created", "start", "scheduled", "due",
     "on_completion", "recurrence", "new_id", "depends_on", "clear", "areas", "expected_hash"],
    refusal_result=_task_write_refusal,
    write_class=True,
)
@_one_task_call
async def edit_task_impl(
    path: str | None = None,
    line: int | None = None,
    expected_line: str | None = None,
    expected_hash: str | None = None,
    description: str | None = None,
    priority: str | None = None,
    created: str | None = None,
    start: str | None = None,
    scheduled: str | None = None,
    due: str | None = None,
    on_completion: str | None = None,
    recurrence: str | None = None,
    new_id: str | None = None,
    depends_on: list[str] | None = None,
    clear: list[str] | None = None,
    id: str | None = None,
    areas: list[str] | None = None,
) -> TaskWriteResult:
    """Change one task's description or fields, as `editTaskLineModal(line)` returns it.

    The task is named by `id`, or by `path` + `line` + `expected_line` +
    `expected_hash` (`_task_address`); `new_id` sets or changes its 🆔.
    """
    if err := _require_write():
        return _task_failed(TaskWriteResult, err)
    if all(v is None for v in (description, priority, created, start, scheduled, due, on_completion,
                               recurrence, new_id, depends_on, areas)) and not clear:
        return _task_failed(TaskWriteResult, _body_refusal(
            "edit_task was given nothing to change. Nothing was written.", "invalid_argument"))
    if settings.tasks_always_id and clear and "id" in clear:
        return _task_failed(TaskWriteResult, _body_refusal(
            "every task in this vault carries an id, so it cannot be cleared, but new_id changes it. "
            "Nothing was written.", "invalid_argument"))
    uid = current_user_id.get()
    by_line = id is None
    named_path = path
    err, path, line, expected_line = await _task_address("edit_task", uid, id, path, line, expected_line,
                                                         expected_hash)
    if err:
        return _task_failed(TaskWriteResult, err)
    if err := _task_write_parameters("edit_task", expected_hash, path):
        return _task_failed(TaskWriteResult, err)
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _task_failed(TaskWriteResult, _path_refusal(e))
    with target:
        err, existing, located, task_settings, registry, today = await _existing_task(
            "edit_task", uid, target, path, line, expected_line, expected_hash, task_id=id)
        if err:
            return _task_failed(TaskWriteResult, err)
        line, expected_line = located.index + 1, located.lines[located.index][0]
        old = located.task
        if by_line and (err := await _refuse_line_address(uid, located, target.rel, task_settings, registry)):
            return _task_failed(TaskWriteResult, err)
        try:
            if settings.tasks_always_id and not old.id and new_id is None:
                new_id = await _TaskIdMaker(uid, target.rel, located.text, task_settings, registry).new()
            area_tags = None
            if areas is not None:
                areas_index = await _area_index(uid)
                area_tags = [await _area_lookup.lookup(areas_index, a, uid, workaround=_EDIT_AREA_TAG_WORKAROUND)
                             for a in areas]
            updated = _task_ops.apply_fields(
                old, today=today,
                description=_task_ops.with_area_tags(
                    old, _task_ops.edited_description(old, description, task_settings), area_tags,
                    task_settings),
                priority=priority, on_completion=on_completion,
                dates={"created": created, "start": start, "scheduled": scheduled, "due": due},
                clear=clear, recurrence=recurrence, id=new_id, depends_on=depends_on, settings=task_settings,
            )
            if settings.tasks_block_id:
                updated = _task_ops.with_block_id(updated, old.id, _task_ops.note_block_ids(located.text, (line,)))
            link_notes = await _check_task_ids(uid, old, updated, target.rel, located.text, task_settings, registry,
                                               except_line=line)
            if description is not None:
                link_notes = _task_ops.dropped_tag_notes(old, updated, task_settings) + link_notes
            plugin_errors = ""
            if target.rel == _inbox_rel():
                had = set(_task_ops.area_tags_of(old.description))
                areas_now = await _line_areas(uid, updated, refresh=False)
                refused, plugin_errors = await _task_place_check(_plugins.TaskPlace(
                    "edit_task", target.rel, areas_now, uid, in_inbox=True,
                    areas_added=tuple(a for a in areas_now if "#" + a.tag not in had)))
                if refused is not None:
                    return _task_failed(TaskWriteResult, refused)
            new_line = _tf.to_file_line(updated)
            if new_line == expected_line:
                return _private_by_id(_with_notes(TaskWriteResult(
                    id=updated.id or None,
                    path=target.rel, ref=f"{target.rel}:{line}", line=line,
                    open_url=_open_note_url.open_line_url(target.rel, expected_line), previous_text=expected_line,
                    text=new_line, changed=False, content_hash=content_hash_for_bytes(existing),
                    today=today.isoformat(),
                ), await _task_notes(uid, "edit_task", target.rel, [new_line], task_settings, registry)),
                    by_line, named_path)
            new_text = _task_ops.splice(located.lines, located.index, [new_line])
            _task_ops.verify_written(new_text, line, updated, path, task_settings, registry,
                                     allow_field_text="field_in_description" in old.warnings)
            _task_ops.verify_other_lines(located.text, new_text, line, 0, path)
        except _task_ops.TaskOpError as exc:
            return _task_refused(exc)
        except _tq.QueryError as exc:
            return _task_failed(TaskWriteResult, _body_refusal(f"{exc}. Nothing was written.", "invalid_argument"))
        err, new_text, shift = await _publish_task_text(uid, target, path, new_text, existing)
        if err:
            return _task_failed(TaskWriteResult, err)
        result = await _task_written(uid, target, line + shift, expected_line, new_line, new_text, today,
                                     task_settings=task_settings, registry=registry, changed=True)
        if recurrence is None and old.recurrence not in (None, updated.recurrence) and updated.recurrence:
            result.notes = (result.notes or []) + [
                f"The 🔁 rule was rewritten in the Tasks plugin's own wording (from {old.recurrence!r} to "
                f"{updated.recurrence!r}), as the plugin does whenever it saves the line, and it means the same."]
        return _private_by_id(_with_notes(
            result, link_notes + ([plugin_errors.strip()] if plugin_errors else [])
            + await _task_notes(uid, "edit_task", target.rel, [new_line], task_settings, registry)),
            by_line, named_path)


async def _task_areas(areas_index, tags: list[str], uid, *, refresh: bool = True) -> tuple:
    """The plugins' view of a new task's areas: each tag with its main note's path (`TaskArea`).

    An area just declared on disk, which the index does not know yet, is
    looked up again in the notes changed lately (`area_lookup.refreshed`),
    unless `refresh` is False: after a write, where a missing main note only
    makes a reminder less precise, the walk is not worth its cost.
    """
    if not tags:
        return ()
    mains = {tag: path for tag, path, _ in areas_index.described()}
    if refresh and any(t not in mains for t in tags):
        try:
            mains.update({tag: path for tag, path, _ in (await _area_lookup.refreshed(areas_index, uid)).described()})
        except OSError:
            pass   # the vault could not be walked: those areas go without a main note
    return tuple(_plugins.TaskArea(t, mains.get(t)) for t in tags)


def _inbox_rel() -> str:
    """The tasks inbox's vault path (`TASKS_INBOX_PATH`), `.md` included."""
    inbox = settings.tasks_inbox_path
    return inbox if inbox.endswith(".md") else inbox + ".md"


async def _line_areas(uid, task, areas_index=None, *, refresh: bool = True) -> tuple:
    """The areas a task's tags name (`TaskArea`), in the order of its tags; `()` when it carries none."""
    tags = [t[1:] for t in _task_ops.area_tags_of(task.description)]
    if not tags:
        return ()
    return await _task_areas(areas_index if areas_index is not None else await _area_index(uid), tags, uid,
                             refresh=refresh)


async def _task_place_check(place) -> tuple[BodyOutcome | None, str]:
    """`(the plugins' refusal as the tool's outcome, or None; their plugin_error lines)` for `place`."""
    refusal, plugin_errors = await _plugins.check_task(place)
    if refusal is not None:
        return _body_refusal(refusal.message, refusal.code), ""
    return None, plugin_errors


async def _task_notes(uid, tool: str, rel: str, lines, task_settings, registry) -> list[str]:
    """The plugins' `task_note` lines for each task line a result names in `rel`, in order.

    Nothing is looked up when no plugin has the hook. A line that is not a
    task (a removed one's empty text) is skipped. Never raises, since the
    write already happened: a failure gathering what the hook is given is
    logged, and the notes stop there.
    """
    if not _plugins.has_task_note():
        return []
    notes: list[str] = []
    areas_index = None
    try:
        tasks = [_task_ops.parse_line(line, rel, task_settings, registry) if line else None for line in lines]
        # Two lines only from `set_task_status`: the ticked line (empty when `🏁 delete` removed it), then its next
        # occurrence (empty when none was written). The roles go by position, so a next occurrence is one alone too.
        roles = ("ticked", "next") if len(tasks) == 2 and tasks[1] is not None else ("",) * len(tasks)
        for task, role in zip(tasks, roles):
            if task is None:
                continue
            if areas_index is None and _task_ops.area_tags_of(task.description):
                areas_index = await _area_index(uid)
            areas = await _line_areas(uid, task, areas_index, refresh=False)
            notes += await _plugins.task_notes(_plugins.TaskWritten(
                tool, rel, rel == _inbox_rel(), task.id, task.is_done, areas, uid, occurrence=role))
    except Exception as exc:  # noqa: BLE001 - the write already happened; a missing reminder must not fail it
        security_events.emit("task_post_write_failed", subject=_security_subject(), tool=tool,
                             reason="task_notes_failed", error_type=type(exc).__name__)
    return notes


def _with_notes(result: TaskWriteResult, notes: list[str]) -> TaskWriteResult:
    """`result` with `notes` added after its own."""
    if notes:
        result.notes = (result.notes or []) + notes
    return result


@_tracked(
    "set_task_status",
    ["id", "path", "line", "status", "symbol", "expected_hash"],
    refusal_result=_task_write_refusal,
    write_class=True,
)
@_one_task_call
async def set_task_status_impl(
    path: str | None = None,
    line: int | None = None,
    expected_line: str | None = None,
    expected_hash: str | None = None,
    status: str | None = None,
    symbol: str | None = None,
    id: str | None = None,
) -> TaskWriteResult:
    """Set one task's status, as the plugin's status change (`handleNewStatus`) does.

    The task is named by `id`, or by `path` + `line` + `expected_line` +
    `expected_hash` (`_task_address`).
    """
    if err := _require_write():
        return _task_failed(TaskWriteResult, err)
    uid = current_user_id.get()
    by_line = id is None
    named_path = path
    err, path, line, expected_line = await _task_address("set_task_status", uid, id, path, line, expected_line,
                                                         expected_hash)
    if err:
        return _task_failed(TaskWriteResult, err)
    if err := _task_write_parameters("set_task_status", expected_hash, path):
        return _task_failed(TaskWriteResult, err)
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _task_failed(TaskWriteResult, _path_refusal(e))
    with target:
        err, existing, located, task_settings, registry, today = await _existing_task(
            "set_task_status", uid, target, path, line, expected_line, expected_hash, task_id=id)
        if err:
            return _task_failed(TaskWriteResult, err)
        line, expected_line = located.index + 1, located.lines[located.index][0]
        if by_line and (err := await _refuse_line_address(uid, located, target.rel, task_settings, registry)):
            return _task_failed(TaskWriteResult, err)
        try:
            new_status = _task_ops.resolve_status(registry, status, symbol)
            change = _task_ops.new_status_tasks(located.task, new_status, today, task_settings, registry)
            if change is None:
                unchanged = TaskWriteResult(
                    id=located.task.id or None,
                    path=target.rel, ref=f"{target.rel}:{line}", line=line,
                    open_url=_open_note_url.open_line_url(target.rel, expected_line), previous_text=expected_line,
                    text=expected_line, changed=False, content_hash=content_hash_for_bytes(existing),
                    today=today.isoformat(),
                )
                if located.task.recurrence is not None and located.task.status.type == "DONE":
                    unchanged.notes = [
                        "This is a recurring task's occurrence that is already done, so nothing changed. When it "
                        "was ticked, its next occurrence was written as a separate task with its own id, which "
                        "list_tasks finds (by its text), and that is the one to tick now."]
                return _private_by_id(_with_notes(unchanged, await _task_notes(
                    uid, "set_task_status", target.rel, [expected_line], task_settings, registry)),
                    by_line, named_path)
            result = list(change.tasks)
            under = _task_ops.lines_under_end(located.lines, located.index) - located.index - 1
            if not result and (under or _task_ops.goes_on_below(located.lines, located.index)):
                raise _task_ops.delete_with_lines_under(line, under or 1)
            if settings.tasks_always_id and result:
                # Every task carries an id. A recurring task ticked done hands
                # its id to its next occurrence, so the id keeps naming the
                # task still to do, and the done line gets a new one (owner,
                # 2026-11-16; the plugin writes the next occurrence with none).
                # Otherwise the task keeps its own, or gets one if it has none.
                ids = _TaskIdMaker(uid, target.rel, located.text, task_settings, registry)
                own = located.task.id or None
                if change.next_index is not None:
                    own = own or await ids.new()
                    ids.add(own)
                for i, t in enumerate(result):
                    if change.next_index is not None:
                        t = _dc_replace(t, id=own if i == change.next_index else await ids.new())
                    elif not t.id:
                        own = own or await ids.new()
                        t = _dc_replace(t, id=own)
                    ids.add(t.id)
                    result[i] = t
            if settings.tasks_block_id:
                others = _task_ops.note_block_ids(located.text, (line,))
                result = [_task_ops.with_block_id(t, located.task.id, others) for t in result]
                if len(result) == 2 and result[0].block_link and result[0].block_link == result[1].block_link:
                    raise _task_ops.TaskOpError("content_unsafe", "both lines would carry one block id")
            new_lines = [_tf.to_file_line(t) for t in result]
            new_text = _task_ops.splice(located.lines, located.index, new_lines)
            for offset, written_task in enumerate(result):
                _task_ops.verify_written(new_text, line + offset, written_task, path, task_settings, registry,
                                         allow_field_text=True)
            _task_ops.verify_other_lines(located.text, new_text, line, len(result) - 1, path,
                                         replaced=len(result) == 2)
        except _task_ops.TaskOpError as exc:
            return _task_refused(exc)
        err, new_text, shift = await _publish_task_text(uid, target, path, new_text, existing)
        if err:
            return _task_failed(TaskWriteResult, err)
        # A completed instance `🏁 delete` removed: none written with the new status.
        removed = located.task.on_completion == "delete" and not any(t.status == new_status for t in result)
        extra: dict = {}
        reported_line, reported_text = line + shift, "\n".join(new_lines)
        if change.next_index is not None:
            next_line = line + shift + change.next_index
            extra = {"next_occurrence": new_lines[change.next_index], "next_occurrence_line": next_line,
                     "next_occurrence_id": result[change.next_index].id or None}
            # `line`, `ref` and `text` stay the ticked task's: where it is now,
            # or nothing when `🏁 delete` left only its next occurrence.
            if len(result) == 2:
                done_index = 1 - change.next_index
                reported_line, reported_text = line + shift + done_index, new_lines[done_index]
            else:
                reported_text = ""
        written = await _task_written(
            uid, target, reported_line, expected_line, reported_text, new_text, today,
            task_settings=task_settings, registry=registry,
            changed=True, removed=True if removed else None, **extra,
        )
        if change.next_index is not None:
            if len(result) == 2:
                where = "below it" if change.next_index > 0 else "above it"
                tail = (f" The task you ticked is now at line {reported_line} (`line`, `text`). Lines below "
                        "moved down by one.")
            else:
                where, tail = "in its place", " 🏁 delete removed the task you ticked."
            written.notes = (written.notes or []) + [
                f"This task repeats, so its next occurrence was written at line {next_line} ({where}), as the "
                f"Tasks plugin writes it.{tail}"]
            if under and len(result) == 2 and change.next_index == 0:
                # The plugin's placement, kept, so the task still to do has lost its context unless the agent is told.
                first_under = reported_line + 1
                at = f"line {first_under}" if under == 1 else f"lines {first_under}-{first_under + under - 1}"
                written.notes.append(
                    f"The {under} line{'s' if under > 1 else ''} indented under the task stayed under the done one, at "
                    f"{at}, as the Tasks plugin leaves them, so the next occurrence has none. What it still needs "
                    f"(its context, its subtasks), move right under line {next_line} unchanged, in one edit_note call covering both places: removed "
                    "first in an edit of its own, a subtask's line may be refused when you add it back.")
            upcoming = result[change.next_index]
            ticked = located.task
            if settings.tasks_always_id:
                done_id = next((t.id for i, t in enumerate(result) if i != change.next_index), None)
                moved = (f"The id {upcoming.id} moved to the next occurrence, so it still names the task to do"
                         + (f", and the done line now has 🆔 {done_id}." if done_id else "."))
                if ticked.depends_on:
                    moved += (f" As the Tasks plugin does, the next occurrence does not carry ⛔ "
                              f"{','.join(ticked.depends_on)} (it waits for nothing), so to keep it, give it its "
                              f"depends_on again (edit_task(id=\"{upcoming.id}\", depends_on=…)).")
                written.notes = (written.notes or []) + [moved]
            elif ticked.id or ticked.depends_on:
                # The plugin drops 🆔 and ⛔ from a next occurrence; a chain
                # through this series ends here unless the agent moves it.
                lost = []
                if ticked.id:
                    lost.append(f"🆔 {ticked.id} (tasks waiting for it no longer wait for this series)")
                if ticked.depends_on:
                    lost.append(f"⛔ {','.join(ticked.depends_on)} (the new occurrence waits for nothing)")
                if ticked.id and settings.tasks_always_id:
                    how = (f" To keep the chain, first give the done line another id (edit_task(id=\"{ticked.id}\", "
                           f"new_id=…), since a done task's id blocks no one), then give {ticked.id} to the new occurrence "
                           f"(edit_task(id=\"{upcoming.id}\", new_id=\"{ticked.id}\"))")
                elif ticked.id:
                    how = (" To keep the chain, first clear the id on the done line (edit_task(…, clear=[\"id\"]), since a "
                           "done task's id blocks no one), then give it to the new occurrence (edit_task(…, "
                           f"new_id=\"{ticked.id}\"))")
                else:
                    how = " To keep it, give the new occurrence its depends_on again (edit_task(…, depends_on=…))"
                written.notes = (written.notes or []) + [
                    f"As the Tasks plugin does, the next occurrence does not carry {' and '.join(lost)}.{how}"
                    + (", and its depends_on likewise." if ticked.id and ticked.depends_on else ".")]
            first = next((d for d in (upcoming.due, upcoming.scheduled, upcoming.start) if d is not None), None)
            if first is not None and first.value is not None and first.value < today:
                written.notes.append(
                    f"Its next occurrence's date, {first.text}, is already past, because the Tasks plugin counts it from "
                    "the task's old date, not from today (a rule ending in `when done` would). Tell the owner "
                    "rather than ticking it again to catch up.")
        elif located.task.recurrence is not None and located.task.status.type == "DONE" and new_status.type != "DONE":
            written.notes = (written.notes or []) + [
                "This task repeats, so if its next occurrence was written when it was ticked done, that line is "
                "still in the note. If the tick was a mistake, it may need removing, so ask the owner."]
        # The ticked task (none when `🏁 delete` removed it), then its next occurrence, each with its own note.
        named = [reported_text, extra.get("next_occurrence", "")]
        return _private_by_id(_with_notes(written, await _task_notes(
            uid, "set_task_status", target.rel, named, task_settings, registry)), by_line, named_path)


#: Why a task stays where it is: only a top-level task moves, with the lines indented under it.
_MOVE_NESTED = ("move_task moves only a top-level task, and this one is indented (a subtask, or inside a callout "
                "or quote), so tell the owner, who can move it in Obsidian. Nothing was written.")
#: A task in a private folder, found by its id, asked to go to a note outside one.
_MOVE_PRIVATE = ("This task is in a private folder ({src}), and {dest} is outside one, so moving it would show its "
                 "text to every agent that reads {dest}. Tell the owner, who can move it in Obsidian. Nothing was "
                 "written.")
#: Added to `edit_task`'s and `set_task_status`'s duplicate-id refusal when the two lines are the same.
_HALF_MOVED = (" The two lines are the same, so a move_task may have stopped between its two writes. Call "
               "move_task with this id and the note the task belongs in, which finishes the move and gives no "
               "second id.")
#: The destination and the note the task was found in are one file under two names.
_MOVE_SAME_FILE = ("{dest} and {src}, where the task is, are the same file under two names (other capitals, or a "
                   "link), so name the note as {src}. Nothing was written.")
#: The id in the destination and once elsewhere, but not as moving the other would write it.
_MOVE_TWO_COPIES = ("🆔 {id} is in both {dest} and {src}, and the line in {dest_note} is not what moving the other "
                    "would write, so neither was chosen and nothing was written. If one of them is the copy left by "
                    "a move_task that stopped halfway, delete that line (edit_note) and call move_task again. If "
                    "they are two different tasks, give one of them a new id with edit_task first.")
#: A call finishing a stopped move, with a heading the task is not under.
_MOVE_MISPLACED = ("The task is at {ref}, which is not under {heading!r}, where this call would have put it. To "
                   "put it there, call move_task again, with this result's content_hash as expected_hash.")
#: A task with a block id moved to another note, and the index knows notes linking to it there.
_MOVE_BLOCK_LINKED = ("The task's block id ^{block} moved with it. {notes} link to it through the old note "
                      "([[{link}#^{block}]]), and those links no longer reach the task, so point them at {dest}.")
#: A moved line (the task's own, or one under it) with a link that names no note, which resolves in the note it is in.
_MOVE_SAME_NOTE_LINKS = ("What moved links to a heading or block of {src} without naming the note ([[#…]] or "
                         "[…](#…)), and such a link now looks in {dest}, so make it name {src}.")
#: The same as `_MOVE_BLOCK_LINKED` when the index could not be asked.
_MOVE_BLOCK_LINKS = ("The task's block id ^{block} moved with it. A link made before the move still names the old "
                     "note ([[{link}#^{block}]]) and no longer reaches the task, so find those links with "
                     "get_backlinks on {src} and point them at {dest}.")


def _moved_task(located, dest_rel: str, areas_index, today, task_settings):
    """`(task, line, added_tag)`: the task as `move_task` writes it at `dest_rel`.

    The line moves byte for byte, its 🆔 and block id included. The one change: a task with no area tag that
    moves into an area's folder gets that area's tag, as `create_task` gives one to a task written there, since
    a task's area is its tag (`list_tasks(area=…)` never counts the folder). Only the description changes, so a
    `🔁` rule stays in its own wording, even one the tools cannot follow; the line is re-serialized, so its
    fields come in the plugin's order. The inbox gets no tag even inside an area's folder, as with `create_task`,
    since a task with an area doesn't go there.
    """
    task, line = located.task, located.lines[located.index][0]
    tag = None if dest_rel == _inbox_rel() else areas_index.area_for_path(dest_rel)
    if tag is None or _task_ops.area_tags_of(task.description):
        return task, line, None
    description = _task_ops.with_area_tags(task, None, [tag], task_settings)
    updated = _dc_replace(task, description=description, tags=_tf.extract_hashtags(description))
    return updated, _tf.to_file_line(updated), tag


async def _task_copies(uid, task_id: str, notes: list[str], task_settings, registry):
    """`(found, unread)`: the tasks carrying 🆔 `task_id` in `notes`, read from disk, as `(path, line, text)`, and
    the notes that could not be read (they may hold it)."""
    found: list[tuple[str, int, str]] = []
    unread = notes[_TASK_ID_NOTES_READ_MAX:]
    for note_path in notes[:_TASK_ID_NOTES_READ_MAX]:
        try:
            text_ = (await asyncio.to_thread(read_bytes, note_path, uid, MAX_NOTE_BYTES)).decode("utf-8")
        except FileNotFoundError:
            continue  # gone since the index saw it
        except (ValueError, OSError, UnicodeDecodeError):
            unread.append(note_path)
            continue
        found += [(note_path, n, t) for n, t in _task_ids.lines_with_id(text_, note_path, task_id,
                                                                         task_settings, registry)]
    return found, unread


#: At most this many notes linking to a moved block id are named.
_BLOCK_LINK_NOTES_MAX = 10


async def _block_link_holders(uid, src_rel: str, block: str) -> list[str] | None:
    """The notes whose indexed links reach block `block` of `src_rel` (`[[src#^block]]`), at most
    `_BLOCK_LINK_NOTES_MAX`; None when the index could not be asked.

    One query on `note_links`, whose `link_text` keeps each link as written, anchor included. A link added since
    the last index pass is not seen. Never raises: the move already happened.
    """
    from sqlalchemy import and_, select
    from sqlalchemy.orm import aliased

    from src.models.db import NoteLink, NoteMetadata

    target = aliased(NoteMetadata)
    anchor = re.compile(rf"#\^{re.escape(block)}(?![A-Za-z0-9-])")
    try:
        async with async_session() as session:
            rows = (await session.execute(
                select(NoteMetadata.file_path, NoteLink.link_text)
                .join(NoteLink, and_(NoteLink.source_note_id == NoteMetadata.id,
                                     _owner_predicate_for(NoteMetadata, uid)))
                .join(target, NoteLink.target_note_id == target.id)
                .where(target.file_path == src_rel, _owner_predicate_for(target, uid),
                       NoteLink.link_text.contains(f"#^{block}", autoescape=True))
                .order_by(NoteMetadata.file_path)
                .limit(200))).all()
    except Exception as exc:  # noqa: BLE001 - the move already happened; the result says what it can
        security_events.emit("task_post_write_failed", subject=_security_subject(), tool="move_task",
                             reason="block_links_lookup_failed", error_type=type(exc).__name__)
        return None
    holders: list[str] = []
    for path_, link_text in rows:
        if anchor.search(link_text or "") and path_ not in holders:
            holders.append(path_)
    return holders[:_BLOCK_LINK_NOTES_MAX]


@_tracked(
    "move_task",
    ["id", "path", "heading", "expected_hash"],
    refusal_result=_task_write_refusal,
    write_class=True,
)
@_one_task_call
async def fork_move_task_impl(
    id: str,
    path: str,
    heading: str | None = None,
    expected_hash: str | None = None,
) -> TaskWriteResult:
    """Move one task, with the lines indented under it, to the note `path` (under `heading`), keeping its 🆔 and
    block id.

    Moving a task used to be a delete and a create, which gave it a new id and broke whatever named the old one
    (ledger F6, F383). The task is found by its id wherever it is, from the index's notes read from disk, as
    `edit_task` finds it. `expected_hash` binds the destination, the note the caller names, when this call writes
    it; the source is bound by the id, so it is exempt from `WRITE_PRECONDITION_REQUIRED`, as upstream's
    `move_task` exempts a bare id. A task found in a private folder doesn't leave for a note outside one.

    Two notes are written destination first, then the source: a stop between the two leaves the task in both,
    never in neither. A later call finding the id in the destination, as this move would write it, and once
    elsewhere, removes that other copy, so calling again finishes the move.
    """
    if err := _require_write():
        return _task_failed(TaskWriteResult, err)
    dest_path = path if path.endswith(".md") else path + ".md"
    if err := _precondition_syntax_error("move_task", expected_hash, path=dest_path):
        return _task_failed(TaskWriteResult, err)
    uid = current_user_id.get()
    try:
        task_id = _task_ops._id_arg(id)
        task_settings, registry, today = await _task_context(uid)
    except _task_ops.TaskOpError as exc:
        return _task_refused(exc)
    try:
        dest = open_mutable(dest_path, user_id=uid)
    except ValueError as e:
        return _task_failed(TaskWriteResult, _path_refusal(e))
    with dest:
        if err := _leaf_state_error(dest, dest_path, missing=(
                f"Note not found: {dest_path}. move_task moves a task into an existing note only, so create the "
                "note first. Nothing was written.")):
            return _task_failed(TaskWriteResult, err)
        # `expected_hash` is checked only once the destination is known to be written: a call finishing a
        # stopped move leaves it as it is, so the same arguments still work after the first call changed it.
        err, dest_existing, dest_text = await _read_task_note("move_task", dest, dest_path, None, enforceable=False)
        if err:
            return _task_failed(TaskWriteResult, err)

        def dest_stale():
            cap_name, cap_bytes = _note_precondition_cap()
            return _precondition_error("move_task", dest_path, dest_existing, expected_hash,
                                       cap_name=cap_name, cap_bytes=cap_bytes)

        in_dest = _task_ids.lines_with_id(dest_text, dest.rel, task_id, task_settings, registry)
        holders = [p for p in await _task_paths_with_id(uid, task_id, task_settings, registry) if p != dest.rel]
        elsewhere, unread = await _task_copies(uid, task_id, holders, task_settings, registry)
        everywhere = [(dest.rel, n, t) for n, t in in_dest] + elsewhere
        if unread and everywhere:
            return _task_failed(TaskWriteResult, _body_refusal(
                f"🆔 {task_id} is in {', '.join(f'{p}:{n}' for p, n, _ in everywhere[:5])}, but the index also lists "
                f"it in {len(unread)} note(s) that could not be read ({', '.join(unread[:5])}), so whether it is "
                "unique cannot be told. Nothing was written.", "task_id_ambiguous"))
        if unread:
            return _task_failed(TaskWriteResult, _task_id_unread(task_id, unread))
        if not everywhere:
            return _task_failed(TaskWriteResult, _body_refusal(
                f"No task carries 🆔 {task_id}. Nothing was written. Check the id with list_tasks, but a task added "
                "by hand in the last minutes, or in a note new since the last index pass, is found only once "
                "indexed.", "task_id_not_found"))
        if len(in_dest) > 1 or len(elsewhere) > 1:
            refs = ", ".join(f"{p}:{n}" for p, n, _ in everywhere[:10])
            return _task_failed(TaskWriteResult, _body_refusal(
                f"{len(everywhere)} tasks carry 🆔 {task_id} ({refs}), and since ids are meant to be unique, none "
                "was moved. Nothing was written. Give one of them a new id with edit_task first.",
                "task_id_ambiguous"))
        areas_index = await _area_index(uid)
        if not elsewhere:
            return await _move_within(uid, dest, dest_path, dest_existing, dest_text, in_dest[0], heading,
                                      areas_index, today, task_settings, registry, dest_stale)
        src_rel = elsewhere[0][0]
        try:
            src = open_mutable(src_rel, user_id=uid)
        except ValueError as e:
            return _task_failed(TaskWriteResult, _path_refusal(e))
        with src:
            # The same file under two names (other capitals on a case-insensitive filesystem, or a hard link)
            # would look like a stopped move, and its "source" copy is the only one.
            a, b = src.lstat(), dest.lstat()
            if a is not None and b is not None and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
                return _task_failed(TaskWriteResult, _body_refusal(
                    _MOVE_SAME_FILE.format(src=src_rel, dest=dest.rel), "invalid_argument"))
            if private_folders.is_private(src_rel) and not private_folders.is_private(dest.rel):
                # Found by its id alone, a private task's text is never shown (P98), so it is not carried into
                # a note every agent reads either.
                return _task_failed(TaskWriteResult, _body_refusal(
                    _MOVE_PRIVATE.format(src=src_rel, dest=dest.rel), "invalid_argument"))
            err, src_existing, located, *_ = await _existing_task(
                "move_task", uid, src, src_rel, None, None, None, task_id=task_id, enforceable=False)
            if err:
                return _task_failed(TaskWriteResult, err)
            line, src_line = located.index + 1, located.lines[located.index][0]
            try:
                moved, new_line, tag = _moved_task(located, dest.rel, areas_index, today, task_settings)
                block = [new_line, *_lines_under(located, src_rel)]
            except _task_ops.TaskOpError as exc:
                return _task_refused(exc)
            except _tq.QueryError as exc:
                return _task_failed(TaskWriteResult, _body_refusal(f"{exc}. Nothing was written.",
                                                                   "invalid_argument"))
            resume = bool(in_dest)
            if resume and [c for c, _ in _task_ops.split_lines(dest_text)[
                    in_dest[0][0] - 1:in_dest[0][0] - 1 + len(block)]] != block:
                return _task_failed(TaskWriteResult, _body_refusal(_MOVE_TWO_COPIES.format(
                    id=task_id, dest=f"{dest.rel}:{in_dest[0][0]}", src=f"{src.rel}:{line}", dest_note=dest.rel),
                    "task_id_ambiguous"))
            if not resume and (err := dest_stale()):
                return _task_failed(TaskWriteResult, err)
            areas_after = await _line_areas(uid, moved, areas_index, refresh=False)
            refused, plugin_errors = await _task_place_check(_plugins.TaskPlace(
                "move_task", dest.rel, areas_after, uid, in_inbox=dest.rel == _inbox_rel(), areas_added=areas_after))
            if refused is not None:
                return _task_failed(TaskWriteResult, refused)
            misplaced = False
            try:
                if resume:
                    dest_new, number = dest_text, in_dest[0][0]
                    if heading is not None:
                        # The destination stays as it is, but the heading is resolved as a move would resolve it,
                        # and the result says when the task is not among that section's own lines.
                        misplaced = not _task_ops.line_in_section(dest_text, number, heading, dest_path)
                else:
                    _task_ops.refuse_unsafe_note(dest_text, dest_path)
                    _refuse_block_id_clash(block, dest_text, dest.rel, "a line")
                    dest_new, number = _task_ops.insert_lines(dest_text, block, heading, dest_path)
                    _task_ops.verify_written(dest_new, number, moved, dest_path, task_settings, registry,
                                             allow_field_text=True)
                    _task_ops.verify_other_lines(dest_text, dest_new, number, len(block), dest_path)
                    _task_ops.verify_moved_lines(located.text, line, dest_new, number, len(block), dest.rel)
                src_new = _task_ops.splice(located.lines, located.index, [], len(block))
                _task_ops.verify_other_lines(located.text, src_new, line, -len(block), src_rel)
            except _task_ops.TaskOpError as exc:
                return _task_refused(exc)
            shift = 0
            if not resume:
                err, dest_new, shift = await _publish_task_text(uid, dest, dest_path, dest_new, dest_existing)
                if err:
                    return _task_failed(TaskWriteResult, err)
            err, src_new, _shift = await _publish_task_text(uid, src, src_rel, src_new, src_existing)
            if err:
                await _task_index.reindex_note_tasks_now(uid, dest.rel, dest_new)
                prose = getattr(err, "prose", str(err))
                return _task_failed(TaskWriteResult, _body_refusal(
                    f"The task was written to {dest.rel} at line {number + shift}, but it is still in "
                    f"{src.rel}:{line}, because removing it there failed: {prose} Call move_task again with the "
                    f"same arguments, which removes the copy left in {src.rel}.", "partial_completion",
                    disposition="partial"))
            await _task_index.reindex_note_tasks_now(uid, src.rel, src_new)
        result = await _task_written(uid, dest, number + shift, src_line, new_line, dest_new, today,
                                     task_settings=task_settings, registry=registry, changed=True,
                                     moved_from=f"{src_rel}:{line}")
        notes = []
        if resume:
            notes.append(f"The task was already in {dest.rel} from an earlier move, so this call only removed the "
                         f"copy left in {src_rel}.")
            if misplaced:
                notes.append(_MOVE_MISPLACED.format(ref=f"{dest.rel}:{number}", heading=heading))
        if tag is not None:
            notes.append(f"The task now carries #{tag}, the tag of the area whose folder it moved into.")
        if len(block) > 1:
            notes.append(_moved_under_note(block[1:], src_rel))
        if any("[[#" in moved_line or "](#" in moved_line for moved_line in block):
            notes.append(_MOVE_SAME_NOTE_LINKS.format(src=src_rel, dest=dest.rel))
        if moved.block_link:
            # With `TASKS_BLOCK_ID` every task has a block id and few have a link to it, so the note comes only
            # when the index knows one, or could not be asked.
            block_name = moved.block_link.strip()[1:]
            holders = await _block_link_holders(uid, src_rel, block_name)
            fields = {"block": block_name, "src": src_rel, "dest": dest.rel, "link": src_rel.removesuffix(".md")}
            if holders is None:
                notes.append(_MOVE_BLOCK_LINKS.format(**fields))
            elif holders:
                notes.append(_MOVE_BLOCK_LINKED.format(notes=", ".join(holders), **fields))
        return _with_notes(result, notes + ([plugin_errors.strip()] if plugin_errors else [])
                           + await _task_notes(uid, "move_task", dest.rel, [new_line], task_settings, registry))


def _lines_under(located, path: str) -> list[str]:
    """The lines `move_task` carries with a top-level task: those indented under it, as they are.

    A task's context lives in indented lines under it (ledger P656), and left behind they would end up under
    whatever item comes before, or become an indented code block. An indented task is refused: moved out of its
    parent it would need its indentation changed, which only the owner can judge.
    """
    if located.task.indentation:
        raise _task_ops.TaskOpError("invalid_argument", _MOVE_NESTED)
    end = _task_ops.task_block_end(located.lines, located.index, path)
    return [content for content, _ in located.lines[located.index + 1:end]]


def _refuse_block_id_clash(block: list[str], text_: str, note: str, which: str) -> None:
    """A note never gets two lines ending with one block id, so a block id among the moved lines that `text_`
    already ends a line with is refused."""
    clash = sorted(_task_ops.note_block_ids("\n".join(block)) & _task_ops.note_block_ids(text_))
    if clash:
        raise _task_ops.TaskOpError("content_unsafe", (
            f"{note} already has {which} ending with the block id ^{clash[0]}, which a line moving here ends with, "
            "and a note never gets two. Nothing was written."))


def _moved_under_note(under: list[str], src_rel: str | None = None) -> str:
    """Say how many lines under the task moved, and, for a move to another note, the block ids among them, since a
    link naming the old note no longer reaches them (the task's own block id has its own note)."""
    count = len(under)
    note = f"The {count} line{'s' if count > 1 else ''} indented under the task moved with it, unchanged."
    ids = sorted(_task_ops.note_block_ids("\n".join(under)))
    if src_rel is not None and ids:
        note += (f" Among them, the block id{'s' if len(ids) > 1 else ''} {', '.join('^' + i for i in ids)} moved "
                 f"too, so a link made before the move still names {src_rel} and no longer reaches "
                 f"{'them' if len(ids) > 1 else 'it'}: find those links with get_backlinks on {src_rel}.")
    return note


async def _move_within(uid, target, path: str, existing: bytes, text_: str, found, heading,
                       areas_index, today, task_settings, registry, stale) -> TaskWriteResult:
    """`move_task` within one note: the line leaves its place and goes under `heading`, in one write.

    A task already among the heading's own lines, or already last in the note without one, stays where it is
    (`changed: false`), so a call repeated after its answer was lost writes nothing. `stale()` is the
    destination's hash check, run only when the note is written.
    """
    line, expected_line = found
    try:
        located = _task_ops.locate(text_, path, line, expected_line, task_settings, registry)
        under = _lines_under(located, target.rel)
        moved, new_line, tag = _moved_task(located, target.rel, areas_index, today, task_settings)
        block = [new_line, *under]
        if new_line == expected_line and heading is not None and _task_ops.line_in_section(
                text_, line, heading, path):
            new_text = text_
        else:
            without = _task_ops.splice(located.lines, located.index, [], len(block))
            _task_ops.verify_other_lines(text_, without, line, -len(block), path)
            _refuse_block_id_clash(block, without, target.rel, "another line")
            new_text, number = _task_ops.insert_lines(without, block, heading, path)
            _task_ops.verify_written(new_text, number, moved, path, task_settings, registry, allow_field_text=True)
            _task_ops.verify_other_lines(without, new_text, number, len(block), path)
            _task_ops.verify_moved_lines(text_, line, new_text, number, len(block), target.rel)
    except _task_ops.TaskOpError as exc:
        return _task_refused(exc)
    except _tq.QueryError as exc:
        return _task_failed(TaskWriteResult, _body_refusal(f"{exc}. Nothing was written.", "invalid_argument"))
    areas_after = await _line_areas(uid, moved, areas_index, refresh=False)
    refused, plugin_errors = await _task_place_check(_plugins.TaskPlace(
        "move_task", target.rel, areas_after, uid, in_inbox=target.rel == _inbox_rel(), areas_added=()))
    if refused is not None:
        return _task_failed(TaskWriteResult, refused)
    later = [plugin_errors.strip()] if plugin_errors else []
    later += await _task_notes(uid, "move_task", target.rel, [new_line], task_settings, registry)
    if new_text == text_:
        return _with_notes(TaskWriteResult(
            id=moved.id or None, path=target.rel, ref=f"{target.rel}:{line}", line=line,
            open_url=_open_note_url.open_line_url(target.rel, expected_line), previous_text=expected_line,
            text=expected_line, changed=False, content_hash=content_hash_for_bytes(existing),
            today=today.isoformat()), ["The task is already where this move would put it."] + later)
    if err := stale():
        return _task_failed(TaskWriteResult, err)
    err, new_text, shift = await _publish_task_text(uid, target, path, new_text, existing)
    if err:
        return _task_failed(TaskWriteResult, err)
    result = await _task_written(uid, target, number + shift, expected_line, new_line, new_text, today,
                                 task_settings=task_settings, registry=registry, changed=True,
                                 moved_from=f"{target.rel}:{line}")
    if len(block) > 1:
        later.insert(0, _moved_under_note(block[1:]))
    if tag is not None:
        later.insert(0, f"The task now carries #{tag}, the tag of the area whose folder it is in.")
    return _with_notes(result, later)


# ── Agent ledger (fork) ─────────────────────────────────────────────────────
#
# Eight tools over the `ledger_*` tables (migration 1002): quirks, feedback,
# proposals and rule cases, with topics and summary
# views. Primary data, not derived from the vault. The rules live in
# `src/services/ledger.py` (entries), `ledger_views.py` (topics, views) and
# `ledger_embed.py` (vectors); these wrappers map arguments and results. See
# docs/architecture/agent-ledger.md.

from zoneinfo import ZoneInfo  # noqa: E402

from sqlalchemy.exc import DBAPIError as _LedgerDBAPIError, IntegrityError as _LedgerIntegrityError  # noqa: E402

from src.mcp_server.ledger_result import (  # noqa: E402
    EntrySummary,
    FlaggedLine,
    LedgerDigestEditResult,
    LedgerDigestResult,
    LedgerEntryFull,
    LedgerGetResult,
    LedgerSearchResult,
    LedgerTopicEditResult,
    LedgerTopicsResult,
    LedgerWriteResult,
)
from src.services import ledger as _ledger, ledger_embed as _ledger_embed, ledger_views as _ledger_views  # noqa: E402

_TYPED_OUTCOME_RESULTS = (
    *_TYPED_OUTCOME_RESULTS, LedgerSearchResult, LedgerGetResult, LedgerWriteResult, LedgerDigestResult,
    LedgerDigestEditResult, LedgerTopicsResult, LedgerTopicEditResult,
)

#: Search modes: two separate lists, or one of them. Never a merged ranking.
LEDGER_SEARCH_MODES = ("both", "words", "meaning")


def _ledger_gate(result_cls):
    """The admission gate's refusal in this tool's declared shape."""
    return lambda message: result_cls(error=message)


def _ledger_failed(result_cls, outcome: BodyOutcome, **extra):
    result = result_cls(error=str(outcome), **extra)
    result._body_outcome = outcome
    return result


def _ledger_refused(result_cls, exc: "_ledger.LedgerError"):
    return _ledger_failed(
        result_cls, _body_refusal(str(exc), exc.code), allowed=exc.allowed, current_revision=exc.current_revision,
        problems=exc.problems,
    )


def _ledger_integrity(result_cls, exc: _LedgerIntegrityError):
    """A change the database itself refused (a constraint, the no-delete trigger)."""
    constraint = getattr(getattr(exc, "orig", None), "__cause__", None)
    name = getattr(constraint, "constraint_name", None) or "a ledger constraint"
    return _ledger_failed(result_cls, _body_refusal(
        f"The database refused this change ({name}), because the ledger's structure does not allow it. Nothing was "
        "written.", "validation_failed"))


#: Deadlock, serialization failure, lock not available: another call held
#: the rows. Retryable; nothing was written (the transaction rolled back).
_LEDGER_CONFLICT_SQLSTATES = frozenset({"40P01", "40001", "55P03"})


def _ledger_sqlstate(exc: BaseException) -> str | None:
    seen = 0
    while exc is not None and seen < 4:
        state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if state:
            return str(state)
        exc = getattr(exc, "orig", None) or exc.__cause__
        seen += 1
    return None


def _ledger_conflict(result_cls, exc: _LedgerDBAPIError):
    """A call that met another one holding the same rows: refused, retryable.

    Re-raised when it is anything else, so a real database fault still
    surfaces as one.
    """
    if _ledger_sqlstate(exc) not in _LEDGER_CONFLICT_SQLSTATES:
        raise exc
    return _ledger_failed(result_cls, _body_refusal(
        "Another call was changing the same ledger rows at the same moment, so this one was stopped. Nothing "
        "was written. Read the entry again (its revision may have moved) and retry.", "concurrent_write"))


def _ledger_day(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo(settings.tasks_timezone)).date().isoformat()
    return value.isoformat()


def _ledger_summary(row, **extra) -> EntrySummary:
    return EntrySummary(
        ref=row.ref, kind=row.kind, status=row.status, title=row.title, revision=row.revision,
        area=row.area_tag, date=_ledger_day(row.updated_at), origin=row.origin if row.origin != "agent" else None,
        seen=row.seen, outcome=getattr(row, "outcome", None), **extra,
    )


#: `ledger_search(tasks=…)`: the task states (see `ledger_tasks.task_state`).
LEDGER_TASK_STATES = ("open", "done", "cancelled")


async def _ledger_task_links(session, uid):
    """`(links, None)`: the vault tasks citing ledger entries, by ref (`F12`); `(None, why)` when they can't be read.

    Statuses are read with the owner's Tasks plugin settings, as `list_tasks`
    reads them, from the task index.
    """
    try:
        task_settings, registry, _today = await _task_context(uid)
    except _task_ops.TaskOpError as exc:
        return None, f"The vault tasks citing these entries could not be read: {exc}"
    except Exception as exc:  # noqa: BLE001 — a vault read error must not break a ledger read; the note says it
        return None, f"The vault tasks citing these entries could not be read ({type(exc).__name__})"
    rows = await _ledger_tasks.citing_rows(session, uid)
    return _ledger_tasks.link(rows, lambda line, path: _task_ops.parse_line(line, path, task_settings, registry)), None


async def _ledger_listed(session, uid, filters, limit: int):
    """`(rows, truncated, via_topic by entry id)`: the filtered entries, newest change first.

    `ledger_search` without a query, and `open_area`'s entries.
    """
    from sqlalchemy import select

    from src.models.db import LedgerEntry

    rows = (await session.execute(
        select(*_ledger_summary_columns()).where(*filters.where(uid))
        .order_by(LedgerEntry.updated_at.desc(), LedgerEntry.id.desc()).limit(limit + 1)
    )).all()
    return rows[:limit], len(rows) > limit, await _ledger.via_topics(session, filters, rows[:limit])


def _ledger_flagged(flagged) -> list[FlaggedLine] | None:
    return [FlaggedLine(line=f.line_id, view=f.digest, text=f.text, reason=f.reason) for f in flagged] or None


def _ledger_summary_columns():
    from src.models.db import LedgerEntry

    return (LedgerEntry.id, LedgerEntry.ref, LedgerEntry.kind, LedgerEntry.status, LedgerEntry.title,
            LedgerEntry.revision, LedgerEntry.area_tag, LedgerEntry.updated_at, LedgerEntry.origin,
            LedgerEntry.seen, LedgerEntry.outcome)


@_tracked(
    "ledger_search",
    ["query", "mode", "kinds", "area", "topics", "status", "origin", "unseen", "since", "tasks", "rule", "limit"],
    refusal_result=_ledger_gate(LedgerSearchResult),
    arg_char_caps={"query": MAX_SEARCH_QUERY_CHARS},
)
async def ledger_search_impl(
    query: str | None = None,
    mode: str = "both",
    kinds: list[str] | None = None,
    area: str | None = None,
    topics: list[str] | None = None,
    status: str | list[str] = "active",
    origin: str | None = None,
    unseen: bool = False,
    since: str | None = None,
    tasks: str | None = None,
    limit: int = _ledger.SEARCH_DEFAULT_LIMIT,
    rule: str | None = None,
) -> LedgerSearchResult:
    from sqlalchemy import select

    from src.models.db import LedgerEntry

    uid = current_user_id.get()
    if not 1 <= limit <= _ledger.SEARCH_MAX_LIMIT:
        return _ledger_refused(LedgerSearchResult, _ledger.invalid(
            f"limit must be between 1 and {_ledger.SEARCH_MAX_LIMIT} (got {limit})."))
    if mode not in LEDGER_SEARCH_MODES:
        return _ledger_refused(LedgerSearchResult, _ledger.invalid(
            f"mode is both, words or meaning (got {mode!r}).", allowed=[{"name": m} for m in LEDGER_SEARCH_MODES]))
    if tasks is not None and tasks not in LEDGER_TASK_STATES:
        return _ledger_refused(LedgerSearchResult, _ledger.invalid(
            f"tasks is open, done or cancelled (got {tasks!r}).", allowed=[{"name": t} for t in LEDGER_TASK_STATES]))
    query = (query or "").strip() or None
    # The query's embedding starts once the arguments are accepted and runs
    # while the words list is read: the provider is the slow part.
    vector_task: asyncio.Task | None = None

    async def run() -> LedgerSearchResult:
        nonlocal vector_task
        async with async_session() as session:
            try:
                filters = await _ledger.build_filters(
                    session, uid, kinds=kinds, area=area, topics=topics, status=status, origin=origin,
                    unseen=unseen, since=since, rule=rule)
            except _ledger.LedgerError as exc:
                return _ledger_refused(LedgerSearchResult, exc)
            links, links_note = await _ledger_task_links(session, uid)
            vocabulary = await _ledger.names(session, uid)
            task_states = _ledger_tasks.states(links) if links is not None else {}
            if tasks is not None:
                if links is None:
                    return _ledger_failed(LedgerSearchResult, _body_refusal(
                        f"{links_note}. The tasks filter needs them. Nothing was listed.", "task_settings_invalid"))
                filters.feedback_numbers = tuple(sorted(
                    int(ref[1:]) for ref, state in task_states.items() if ref[0] == "F" and state == tasks))
            if query is not None and mode in ("both", "meaning"):
                vector_task = asyncio.create_task(_ledger_embed.query_vector(query))
            described = {"status": status, "kinds": kinds,
                         "area": filters.area or ("none" if filters.no_area else None),
                         "topics": topics, "origin": origin, "unseen": unseen or None, "since": since, "tasks": tasks,
                         "rule": rule}
            described = {k: v for k, v in described.items() if v is not None}
            notes = [links_note] if links_note else []

            via: dict[int, str] = {}

            def summary(row, **extra):
                return _ledger_summary(row, tasks=task_states.get(_ledger_tasks.canonical(row.ref)),
                                       via_topic=via.get(row.id), **extra)

            clauses = filters.where(uid)
            if query is None:
                rows, truncated, found_via = await _ledger_listed(session, uid, filters, limit)
                via.update(found_via)
                return LedgerSearchResult(entries=[summary(r) for r in rows],
                                          truncated=truncated, filters=described, notes=notes or None,
                                          areas_and_topics=vocabulary)

            words: list = []
            if mode in ("both", "words"):
                exact = None
                try:
                    kind, number = _ledger.parse_ref(query)
                    exact = (await session.execute(select(*_ledger_summary_columns()).where(
                        LedgerEntry.owner_key == _ledger.owner_key(uid), LedgerEntry.kind == kind,
                        LedgerEntry.number == number))).first()
                except _ledger.LedgerError:
                    pass

                left_out: list[str] = []

                async def by_words_query(any_word: bool):
                    started = time.perf_counter()
                    asked = query
                    if any_word:
                        asked = await _ledger.telling_words(session, query)
                        left_out.extend(_ledger.words_left_out(query, asked))
                    rows = (await session.execute(_ledger.words_hits(
                        _ledger_summary_columns(), clauses, _ledger.tsquery_for(asked, any_word=any_word), limit + 1,
                    ))).all()
                    timing.add_ms("words_ms", time.perf_counter() - started)
                    return rows

                ranked = await by_words_query(any_word=False)
                if not ranked and exact is None and len(re.findall(r"\w{3,}", query)) > 1:
                    # An agent checking for a duplicate writes several words; an
                    # entry holding all of them is a strong sign, one sharing some
                    # is still worth seeing (ledger F34's agent test).
                    ranked = await by_words_query(any_word=True)
                    if ranked:
                        notes.append("No entry within the filters holds every word of the query, so by_words lists "
                                     "entries sharing any of them"
                                     + (f" (common words aside: {', '.join(left_out)})" if left_out else "")
                                     + ", best first, which is a weaker sign of a duplicate.")
                    others = (await session.execute(_ledger.words_hits(
                        _ledger_summary_columns(), dataclasses.replace(filters, statuses=_ledger.ALL_STATUSES).where(uid),
                        _ledger.tsquery_for(query), _ledger.SIMILAR_MAX))).all()
                    if others:
                        notes.append("Outside the status asked for, these hold every word: "
                                     + ", ".join(f"{r.ref} ({r.status})" for r in others)
                                     + ". Read them before logging the same thing again.")
                words = ([exact] if exact is not None else []) + [
                    r for r in ranked if exact is None or r.id != exact.id]
            meaning = None
            if mode in ("both", "meaning"):
                meaning = await _ledger_embed.meaning_search(session, uid, query, filters, limit, vector_task)
            via.update(await _ledger.via_topics(
                session, filters, words[:limit] + ([h["row"] for h in meaning.hits] if meaning else [])))
        by_words_ids = {r.id for r in words[:limit]}
        by_meaning_ids = {h["row"].id for h in meaning.hits} if meaning else set()
        both = mode == "both"
        result = LedgerSearchResult(filters=described, areas_and_topics=vocabulary)
        if mode in ("both", "words"):
            result.by_words = [summary(r, in_both_lists=(r.id in by_meaning_ids) if both else None)
                               for r in words[:limit]]
            result.truncated = len(words) > limit
        if meaning is not None:
            result.by_meaning = [summary(h["row"], similarity=h["similarity"],
                                         in_both_lists=(h["row"].id in by_words_ids) if both else None)
                                 for h in meaning.hits]
            result.meaning_unavailable = meaning.error
            result.not_embedded = meaning.not_embedded
            if meaning.not_embedded:
                notes.append(f"{meaning.not_embedded} entr{'y' if meaning.not_embedded == 1 else 'ies'} within the "
                             f"filters {'has' if meaning.not_embedded == 1 else 'have'} no vector yet (new or just "
                             "changed), so they can only turn up in by_words.")
        result.notes = notes or None
        return result

    try:
        return await run()
    finally:
        if vector_task is not None:
            # Retrieved whatever happens, so an unused result logs no "never retrieved".
            vector_task.add_done_callback(lambda task: task.cancelled() or task.exception())
            vector_task.cancel()


@_tracked("ledger_get", ["refs", "history", "include_private", "history_before"],
          refusal_result=_ledger_gate(LedgerGetResult))
async def ledger_get_impl(refs: list[str], history: bool = False, include_private: bool = False,
                          history_before: int | None = None) -> LedgerGetResult:
    return await _ledger_get_body(current_user_id.get(), refs, history=history or history_before is not None,
                                  include_private=include_private, history_before=history_before,
                                  view=await _ledger_view_claims(), cap=int(settings.max_read_response_chars))


async def _ledger_get_body(uid, refs: list[str], *, history: bool, include_private: bool,
                           view: "_ledger_view.Claims | None", cap: int | None,
                           history_before: int | None = None) -> LedgerGetResult:
    """`ledger_get`'s answer for owner `uid`, shared by the tool and the ledger page
    (`ledger_view_payload`), which has no MCP request around it and no `cap`."""
    try:
        refs = _ledger.bounded_list(refs, "refs")
        if not refs:
            raise _ledger.invalid("refs is empty, so give one or more refs, such as Q14 or F3.")
        async with async_session() as session:
            found, missing = await _ledger.find_entries(session, uid, refs)
            entries = list({e.id: e for e in found.values()}.values())
            ids = [e.id for e in entries]
            topics = await _ledger.entry_topics(session, ids) if ids else {}
            related = await _ledger.entry_related(session, ids) if ids else {}
            cited = await _ledger.lines_for_entries(session, ids) if ids else {}
            sup = await _ledger.superseding_refs(session, [e.superseded_by for e in entries])
            past = await _ledger.history(session, ids) if (history and ids) else {}
            rules = await _ledger.case_rules(session, [e.id for e in entries if e.kind == "case"])
            cases = await _ledger.rule_cases(session, [e.id for e in entries if e.kind == "proposal"])
            links, links_note = ({}, None)
            if entries:
                links, links_note = await _ledger_task_links(session, uid)
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerGetResult, exc)
    out, not_returned, used, notes = [], [], 0, ([links_note] if links_note else [])
    for entry in entries:
        citing = (links or {}).get(_ledger_tasks.canonical(entry.ref), [])
        tasks_state = _ledger_tasks.task_state(t.status_type for t in citing)
        if entry.kind != "feedback" and tasks_state == "open":
            open_count = sum(1 for t in citing if t.status_type not in ("DONE", "CANCELLED", "NON_TASK"))
            notes.append(f"{_ledger_tasks.canonical(entry.ref)}: {open_count} open vault task{'s' if open_count != 1 else ''} cite"
                         f"{'' if open_count != 1 else 's'} it (tasks), so something is pending on this "
                         f"{entry.kind}, such as a decision postponed until some event. Read "
                         f"{'them' if open_count != 1 else 'it'} before relying on the entry.")
        item = LedgerEntryFull(
            ref=entry.ref, kind=entry.kind, status=entry.status, revision=entry.revision, title=entry.title,
            body=entry.body, origin=entry.origin, observed_on=entry.observed_on.isoformat(),
            created_at=entry.created_at.isoformat(), updated_at=entry.updated_at.isoformat(),
            created_by=entry.created_by, area=entry.area_tag, topics=topics.get(entry.id) or None,
            related=related.get(entry.id) or None, details=_ledger.entry_fields(entry) or None, seen=entry.seen,
            superseded_by=sup.get(entry.superseded_by), handled_account=entry.handled_account,
            handled_at=entry.handled_at.isoformat() if entry.handled_at else None, author=entry.author,
            cited_by=cited.get(entry.id) or None, embedded=entry.embedded_hash == entry.content_hash,
            tasks=[_ledger_task_dict(t, include_private) for t in citing] or None,
            tasks_state=tasks_state,
            rules=[{k: v for k, v in r.items() if k != "id"} for r in rules.get(entry.id, ())] or None,
            cases=cases.get(entry.id, [])[:_ledger.GET_CASES_MAX] or None,
            cases_total=(len(cases[entry.id]) if len(cases.get(entry.id, ())) > _ledger.GET_CASES_MAX else None),
            view_url=_ledger_view.link(view, entry.ref),
        )
        size = _ledger.json_size(item.model_dump())
        if out and cap is not None and used + size > cap:
            not_returned.append(entry.ref)
            continue
        if history:
            versions = [v for v in past.get(entry.id, []) if history_before is None or v["revision"] < history_before]
            kept = list(versions)
            # Always one version, so that reading back with history_before gets through any history.
            while cap is not None and len(kept) > 1 and used + size + _ledger.json_size(kept) > cap:
                kept.pop(0)
            if len(kept) < len(versions):
                notes.append(f"{entry.ref}: the {len(versions) - len(kept)} oldest version(s) of its history were "
                             "left out to stay within the response cap, so read them with "
                             f"ledger_get([\"{entry.ref}\"], history_before={kept[0]['revision']}).")
            item.history = kept
            size += _ledger.json_size(kept)
        out.append(item)
        used += size
    if not_returned:
        notes.append("Some entries were left out to stay within the response cap, so read them in another call.")
    if any("text" not in task for item in out for task in (item.tasks or ())):
        notes.append(_LEDGER_PRIVATE_NOTE)
    return LedgerGetResult(entries=out, not_found=missing or None, not_returned=not_returned or None,
                           notes=notes or None)


def _ledger_write_gate():
    return _require_write()


@_tracked(
    "ledger_add",
    ["kind", "area", "topics", "origin", "status", "related", "observed_on", "seen", "challenges", "rules"],
    refusal_result=_ledger_gate(LedgerWriteResult),
    write_class=True,
)
async def ledger_add_impl(
    kind: str,
    title: str,
    body: str = "",
    area: str | None = None,
    topics: list[str] | None = None,
    details: dict | None = None,
    related: list[str] | None = None,
    origin: str = "agent",
    status: str | None = None,
    observed_on: str | None = None,
    seen: bool | None = None,
    author: str | None = None,
    challenges: list[int] | None = None,
    rules: list[str] | None = None,
) -> LedgerWriteResult:
    if err := _ledger_write_gate():
        return _ledger_failed(LedgerWriteResult, err)
    uid = current_user_id.get()
    try:
        async with async_session() as session:
            added = await _ledger.add_entry(
                session, uid, kind=kind, title=title, body=body, area=area, topics=topics, details=details,
                related=related, origin=origin, status=status, observed_on=observed_on, seen=seen, author=author,
                challenges=challenges, rules=rules)
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerWriteResult, exc)
    except _LedgerIntegrityError as exc:
        return _ledger_integrity(LedgerWriteResult, exc)
    except _LedgerDBAPIError as exc:
        return _ledger_conflict(LedgerWriteResult, exc)
    entry = added.entry
    _ledger_embed.enqueue(entry.id)
    notes = list(added.notes)
    cites = await _ledger_cites(uid, entry.ref, [title, body, *(v for v in (details or {}).values()
                                                                 if isinstance(v, str))], notes)
    if entry.status == "to_triage":
        notes.append(f"{entry.ref} has no area, so it is to_triage until one is set (ledger_update area=…).")
    elif entry.area_tag is None:
        notes.append(f"{entry.ref} has no area, so set one if it concerns an area (ledger_update area=…).")
    if added.similar == []:
        notes.append("No active entry shares words with the title, so no duplicate was found by words.")
    if not added.topics:
        counts: dict[str, int] = {}
        for item in added.similar or ():
            for slug in item.get("topics", ()):
                counts[slug] = counts.get(slug, 0) + 1
        suggested = sorted(counts, key=lambda s: (-counts[s], s))[:4]
        notes.append(
            f"{entry.ref} has no topics. "
            + (f"Similar entries carry: {', '.join(suggested)}. " if suggested else "")
            + "If one in areas_and_topics fits, add it now with "
            f"ledger_update(ref=\"{entry.ref}\", expected_revision={entry.revision}, reason=\"add topics\", "
            "topics_add=[…]), and if none fits, nothing to do.")
    if added.flagged:
        notes.append("Check each flagged summary-view line now, and replace it, or resolve it if it still holds "
                     "(ledger_digest_edit).")
    return LedgerWriteResult(
        ref=entry.ref, revision=entry.revision, status=entry.status, similar=added.similar or None,
        flagged_lines=_ledger_flagged(added.flagged), view_hints=added.hints or None, notes=notes or None,
        areas_and_topics=added.names, cites=cites, rules=added.rules or None,
        view_url=_ledger_view.link(await _ledger_view_claims(), entry.ref),
    )


async def _ledger_superseded_note(uid, entry_id: int) -> list[str]:
    """The current cases a proposal just superseded leaves behind (`ledger.superseded_rule_note`).
    The write has happened: a failure here is a note."""
    from src.models.db import LedgerEntry

    try:
        async with async_session() as session:
            entry = await session.get(LedgerEntry, entry_id)
            if entry is None:
                return []
            note = await _ledger.superseded_rule_note(session, entry)
            return [note] if note else []
    except Exception as exc:  # noqa: BLE001 — the write stands; the note says the check failed
        # debug, not warning: a caller drives this path (the D18 permit rule); the note tells the caller.
        logger.debug("ledger write: the superseded proposal's cases could not be checked", exc_info=True)
        return [f"The change was written, but the rule cases around it could not be checked ({type(exc).__name__}), "
                "so ledger_get the proposals involved to see them."]


@_tracked(
    "ledger_update",
    ["ref", "refs", "expected_revision", "status", "seen", "area", "topics_add", "topics_remove",
     "superseded_by", "related", "challenges", "include_private", "rules_add", "rules_remove"],
    refusal_result=_ledger_gate(LedgerWriteResult),
    write_class=True,
)
async def ledger_update_impl(
    ref: str | None = None,
    expected_revision: int | None = None,
    reason: str | None = None,
    title: str | None = None,
    body: str | None = None,
    append: str | None = None,
    status: str | None = None,
    area: str | None = None,
    topics_add: list[str] | None = None,
    topics_remove: list[str] | None = None,
    details: dict | None = None,
    superseded_by: str | None = None,
    handled_account: str | None = None,
    related: list[str] | None = None,
    observed_on: str | None = None,
    origin: str | None = None,
    author: str | None = None,
    challenges: list[int] | None = None,
    seen: bool | None = None,
    refs: list[str] | None = None,
    include_private: bool = False,
    rules_add: list[str] | None = None,
    rules_remove: list[str] | None = None,
) -> LedgerWriteResult:
    if err := _ledger_write_gate():
        return _ledger_failed(LedgerWriteResult, err)
    uid = current_user_id.get()
    changes = {
        "title": title, "body": body, "append": append, "status": status, "area": area, "topics_add": topics_add,
        "topics_remove": topics_remove, "details": details, "superseded_by": superseded_by,
        "handled_account": handled_account, "related": related, "observed_on": observed_on, "origin": origin,
        "challenges": challenges, "rules_add": rules_add, "rules_remove": rules_remove,
    }
    only_seen = all(v is None for v in changes.values())
    try:
        async with async_session() as session:
            if refs is not None or (only_seen and seen is True and ref is not None):
                if refs is not None and ref is not None:
                    raise _ledger.invalid("give ref (one entry) or refs (marking feedback seen), not both.")
                if seen is not True or not only_seen:
                    raise _ledger.invalid("refs is only for marking feedback seen, so give refs plus seen=true and nothing else.")
                if refs is not None and (not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)):
                    raise _ledger.invalid("refs must be a list of refs such as F3.")
                marked = await _ledger.mark_seen(session, uid, refs if refs is not None else [ref])
                return LedgerWriteResult(seen=marked)
            if ref is None:
                raise _ledger.invalid("ref, the entry to change, is required (or refs plus seen=true).")
            updated = await _ledger.update_entry(
                session, uid, ref=ref, expected_revision=expected_revision, reason=reason, author=author, seen=seen,
                **changes)
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerWriteResult, exc)
    except _LedgerIntegrityError as exc:
        return _ledger_integrity(LedgerWriteResult, exc)
    except _LedgerDBAPIError as exc:
        return _ledger_conflict(LedgerWriteResult, exc)
    entry = updated.entry
    if entry.embedded_hash != entry.content_hash:
        _ledger_embed.enqueue(entry.id)
    notes = list(updated.notes)
    if updated.flagged:
        notes.append("This change flagged summary-view lines that cite the entry, so check each one now, and "
                     "replace it or resolve it if it still holds (ledger_digest_edit).")
    changed = updated.changed or []
    written = [title if "title" in changed else None, append if append is not None else body,
               *(v for k, v in (details or {}).items() if isinstance(v, str) and k in changed),
               handled_account if ("handled_account" in changed
                                   or ("status" in changed and entry.status == "handled")) else None]
    cites = await _ledger_cites(uid, entry.ref, written, notes)
    dependants = None
    if any(_ledger.is_content_change(c) for c in changed):
        dependants = await _ledger_dependants(uid, entry, notes, include_private)
    if any(c.startswith("body") for c in changed) and "title" not in changed:
        notes.append(f"Does the title still hold? It reads: \"{entry.title}\". If not, change it (title=…).")
    if entry.kind == "proposal" and entry.status == "superseded" and (
            "status" in changed or "superseded_by" in changed):
        notes.extend(await _ledger_superseded_note(uid, entry.id))
    return LedgerWriteResult(ref=entry.ref, revision=entry.revision, status=entry.status,
                             changed=changed or None, flagged_lines=_ledger_flagged(updated.flagged),
                             notes=notes or None, cites=cites, cited_by=dependants,
                             view_url=_ledger_view.link(await _ledger_view_claims(), entry.ref))


#: How many of each kind of dependant `ledger_update` lists.
LEDGER_DEPENDANTS_MAX = 20
#: How many candidate notes it reads from disk to find bracketed citations.
LEDGER_DEPENDANT_NOTES_READ_MAX = 200


async def _ledger_cites(uid, own_ref: str, texts, notes: list[str]) -> list[dict] | None:
    """The entries the text just written cites, as they stand now; a note asks to check the wording.

    The write has happened: a failure here is a note, never a failed write.
    """
    refs = [r for t in texts if t for r in _ledger_citations.in_ledger_text(t)]
    if not refs:
        return None
    try:
        async with async_session() as session:
            cites = await _ledger_tasks.cited_states(session, uid, refs, own_ref=own_ref, day=_ledger_day)
    except Exception as exc:  # noqa: BLE001 — the write stands; the note says the check failed
        # debug, not warning: a caller drives this path (the D18 permit rule); the note tells the caller.
        logger.debug("ledger write: the entries its text cites could not be read", exc_info=True)
        notes.append(f"The entries your text cites could not be read ({type(exc).__name__}), so read them with "
                     "ledger_get and check your wording against them.")
        return None
    if not cites:
        return None
    notes.insert(0, "Entries your text cites, as they stand now, are in cites, so check your wording matches them."
                 + (" An unknown ref names no entry." if any(c["status"] == "unknown" for c in cites) else ""))
    return cites


#: How a note writer's result names the two lists (the results are text).
NOTE_CHANGED_REFS_LABEL = "changed_lines_cite"
NOTE_CITES_LABEL = "cites"
#: Entries listed in each; past it, "and N more".
NOTE_REFS_MAX = 30


#: After `changed_lines_cite`, when a listed proposal has current cases.
NOTE_CASES_LINE = ("Read those cases now (ledger_get), and if your change turns a case's expected behaviour around, "
                   "put the line back and take the change to the owner.")


def _ledger_case_part(part: dict, *, by_outcome: bool) -> str:
    """`3 (C3, C7, C12)`, or by outcome `2 slip, 1 good (C40, C41, C44)`; refs capped with `+N`;
    `none` when empty."""
    if not part["total"]:
        return "none"
    more = part["total"] - len(part["refs"])
    refs = ", ".join(part["refs"]) + (f", +{more}" if more > 0 else "")
    count = (", ".join(f"{n} {outcome}" for outcome, n in part["outcomes"].items()) if by_outcome
             else str(part["total"]))
    return f"{count} ({refs})"


def _ledger_state_line(state: dict) -> str:
    """One entry as it stands now, for a note writer's text result; a proposal's current cases after it,
    split into those from before the rule was adopted and those since (`ledger_tasks.case_when`)."""
    if state.get("status") == "unknown":
        return f"- {state['ref']}: no such ledger entry."
    facts = [state["kind"], state["status"]]
    for name in ("certainty", "outcome"):
        if state.get(name):
            facts.append(state[name])
    if state.get("updated"):
        facts.append(f"updated {state['updated']}")
    line = f"- {state['ref']} ({', '.join(facts)}): \"{state['title']}\""
    cases = state.get("cases")
    if cases:
        line += (f" — current cases: {cases['total']}; before it: {_ledger_case_part(cases['before'], by_outcome=False)}; "
                 f"since: {_ledger_case_part(cases['since'], by_outcome=True)}")
    return line


_EOL_RE = re.compile(r"\r\n|\r|\n")


def _dominant_eol(text: str) -> str:
    """The note's most common line ending (`\n` when it has none, or on a tie)."""
    crlf = text.count("\r\n")
    cr = text.count("\r") - crlf
    lf = text.count("\n") - crlf
    if crlf > lf and crlf >= cr:
        return "\r\n"
    if cr > lf and cr > crlf:
        return "\r"
    return "\n"


def _eol_insensitive(find: str) -> "re.Pattern[str]":
    """A pattern matching `find` with any line ending (CRLF, CR, LF) at each of its line breaks.

    A match never begins on the LF half of a CRLF (`(?<!\\r)` before a
    leading break), so a replacement never leaves a stray CR behind.
    """
    parts = _EOL_RE.split(find)
    pattern = r"(?:\r\n|\r|\n)".join(re.escape(p) for p in parts)
    if parts and parts[0] == "":
        pattern = r"(?<!\r)" + pattern
    return re.compile(pattern)


def _to_eol(text: str, eol: str) -> str:
    """`text` with every line ending (CRLF, CR, LF) written as `eol`."""
    return _EOL_RE.sub(eol, text) if ("\r" in text or (eol != "\n" and "\n" in text)) else text


async def _note_name_check(uid, tool: str, rel: str, from_rel: str | None = None):
    """`(refusal or None, blocks for the result)`: the plugins' `check_name` on a note's name.

    For `create_note` and `write_file` on a new `.md`, and `move_note`'s
    destination (`from_rel` its source). Only `.md` paths: names of other
    files are not note names.
    """
    if not rel.lower().endswith(".md"):
        return None, ""
    refusal, blocks = await _plugins.check_name(tool, rel, from_rel, uid)
    return (_body_refusal(refusal.message, refusal.code) if refusal is not None else None), blocks


async def _note_refs_report(uid, old: str | None, new: str | None, *, old_unread: bool = False) -> str:
    """What a note write's result adds about the ledger entries its lines cite.

    `changed_lines_cite`: the entries cited (`[P54, P80]`) on the lines this
    write removes or rewrites, as they stand now, so the agent reads what
    shaped those lines before undoing it. `cites`: the entries the new text
    cites that the note did not, as they stand now, so a stale one is caught
    at write time. Both come from `ledger_tasks.cited_states`, the function
    behind `ledger_add`'s and `ledger_update`'s `cites`.

    `old_unread`: the write replaced text this call could not read (over
    the note cap, not UTF-8), so the changed lines are unknown; said in a line.

    "" when neither has anything. Never fails the write: a failure is said in
    one line. The parse runs off the event loop.
    """
    changed, added = await asyncio.to_thread(_ledger_citations.changed_line_refs, old, new)
    unread = ("\n\nThe previous text could not be read, so the ledger refs on the lines this write replaced "
              "are not listed." if old_unread else "")
    if not changed and not added:
        return unread
    more = {"changed": max(0, len(changed) - NOTE_REFS_MAX), "added": max(0, len(added) - NOTE_REFS_MAX)}
    changed, added = changed[:NOTE_REFS_MAX], added[:NOTE_REFS_MAX]
    try:
        async with async_session() as session:
            changed_states = await _ledger_tasks.cited_states(session, uid, changed, own_ref=None, day=_ledger_day)
            added_states = await _ledger_tasks.cited_states(session, uid, added, own_ref=None, day=_ledger_day)
    except Exception as exc:  # noqa: BLE001 — the write stands; the result says the check failed
        # debug, not warning: a caller drives this path (the D18 permit rule); the result tells the caller.
        logger.debug("note write: the ledger entries its lines cite could not be read", exc_info=True)
        refs = ", ".join(str(r) for r in (*changed, *added))
        return (f"\n\nThe ledger entries this write's lines cite ({refs}) could not be read "
                f"({type(exc).__name__}), so read them with ledger_get before relying on the change." + unread)
    parts = []
    if changed_states:
        parts.append(f"{NOTE_CHANGED_REFS_LABEL}: the lines you changed or removed carry these refs, the entries "
                     "that shaped them. If you haven't read them, read them now with ledger_get and check your "
                     "change doesn't undo what they decided, which for an accepted or adjusted proposal is what went "
                     "in, and for a rejected or withdrawn one, what was turned down.\n"
                     + "\n".join(map(_ledger_state_line, changed_states))
                     + (f"\n- and {more['changed']} more" if more["changed"] else "")
                     + (f"\n{NOTE_CASES_LINE}" if any(s.get("cases") for s in changed_states) else ""))
    if added_states:
        parts.append(f"{NOTE_CITES_LABEL}: refs your new text adds, as they stand now, so check that what your text "
                     "says matches what they say.\n" + "\n".join(map(_ledger_state_line, added_states))
                     + (f"\n- and {more['added']} more" if more["added"] else ""))
    return "\n\n" + "\n\n".join(parts) + unread


async def _ledger_view_claims() -> "_ledger_view.Claims | None":
    """The calling credential's half of a ledger page link (`view_url`), or None.

    Never fails the call: an entry's link is a convenience, so a failure to
    build one leaves it out (debug-logged)."""
    try:
        async with async_session() as session:
            return await _ledger_view.principal_claims(
                session, key_id=current_api_key_id.get(), oauth_token_id=current_oauth_token_id.get(),
                user_id=current_user_id.get())
    except Exception:  # noqa: BLE001 - the result stands without the link
        logger.debug("ledger view link: could not be built", exc_info=True)
        return None


async def ledger_view_payload(claims: "_ledger_view.Claims") -> dict | None:
    """What the ledger page shows for a redeemed link (`/transfer/ledger/info`), or None
    when its entry is not the link owner's (any more).

    `ledger_get`'s own answer for the link's owner, with its whole history (no
    response cap) and without the text of tasks in private folders, so the page
    shows what an agent reads. Each ref the entry points to gets its own link (`links`), with the
    same credential and end as this one: following links never extends a link.
    `ledger_get`'s notes are left out: they are written for agents (call again
    with…, mention it to the owner only as…), and the page shows what they
    describe itself (a task in a private folder says so on its line).
    """
    result = await _ledger_get_body(claims.user_id, [claims.ref], history=True, include_private=False,
                                    view=None, cap=None)
    if not result.entries:
        return None
    entry = result.entries[0].model_dump(exclude_none=True)
    refs = {item["ref"] for key in ("related", "rules", "cases") for item in entry.get(key) or () if item.get("ref")}
    if entry.get("superseded_by"):
        refs.add(entry["superseded_by"])
    refs.discard(entry["ref"])
    return {
        "entry": entry,
        "links": {ref: _ledger_view.for_ref(claims, ref) for ref in sorted(refs)},
        "expires_at": claims.expires_at.isoformat(),
    }


def _ledger_task_dict(task, include_private: bool = False) -> dict:
    """A citing task for a result: its text left out when it sits in a private folder (P98)."""
    item = task.as_dict()
    path = task.ref.rsplit(":", 1)[0]
    hidden = not include_private and private_folders.is_private(path)
    if url := _open_note_url.open_task_url(path, task.text, task.id, private=hidden):
        item["open_url"] = url
    if hidden:
        del item["text"]
    return item


#: The note a ledger result carries when it listed a citing line without its text.
_LEDGER_PRIVATE_NOTE = ("A task or note line listed without its text is in a private folder, so mention it to the "
                        "owner only as being in a private folder. If the owner asked for it, or a protocol the owner "
                        "set up does, call again with include_private=true.")


async def _ledger_dependants(uid, entry, notes: list[str], include_private: bool = False) -> dict | None:
    """What cites `entry`, for `ledger_update` after a change to what it says.

    Other entries whose text cites it (bare or bracketed), vault tasks citing
    it and other vault notes citing it in brackets (paths and line numbers;
    the line's text too, except for notes in a private folder). Each list is
    capped at `LEDGER_DEPENDANTS_MAX`, with its total. The write has
    happened: a failure here is a note, never a failed write.
    """
    ref_str = _ledger_tasks.canonical(entry.ref)
    ref = _ledger_citations.Ref(ref_str[0], entry.number)
    out: dict = {}
    try:
        async with async_session() as session:
            entries, total = await _ledger_tasks.entries_citing(
                session, uid, entry, _ledger.text_columns(), _ledger.entry_texts, limit=LEDGER_DEPENDANTS_MAX,
                day=_ledger_day)
            if entries:
                out["entries"] = entries
                if total > len(entries):
                    out["entries_total"] = total
            links, links_note = await _ledger_task_links(session, uid)
            if links_note:
                notes.append(links_note)
            citing = (links or {}).get(ref_str, [])
            if citing:
                out["tasks"] = [_ledger_task_dict(t, include_private) for t in citing[:LEDGER_DEPENDANTS_MAX]]
                if len(citing) > LEDGER_DEPENDANTS_MAX:
                    out["tasks_total"] = len(citing)
            candidates = await _ledger_tasks.note_candidates(session, uid, ref)
        task_lines = {t.ref for t in citing}
        found, unread = [], max(0, len(candidates) - LEDGER_DEPENDANT_NOTES_READ_MAX)
        for path in candidates[:LEDGER_DEPENDANT_NOTES_READ_MAX]:
            try:
                data = await asyncio.to_thread(read_bytes, path, uid, MAX_NOTE_BYTES)
                text_ = data.decode("utf-8")
            except (FileNotFoundError, ValueError, OSError, UnicodeDecodeError):
                continue  # gone or unreadable since the index saw it: nothing to check there
            text_lines = text_.split("\n")  # as `lines_citing` numbers them
            lines = [n for n in _ledger_citations.lines_citing(text_, ref) if f"{path}:{n}" not in task_lines]
            if not lines:
                continue
            private = not include_private and private_folders.is_private(path)
            for n in lines:
                item = {"ref": f"{path}:{n}"}
                if not private:
                    item["text"] = text_lines[n - 1].strip()[:300]
                found.append(item)
        if found:
            out["notes"] = found[:LEDGER_DEPENDANTS_MAX]
            if len(found) > LEDGER_DEPENDANTS_MAX:
                out["notes_total"] = len(found)
        if unread:
            notes.append(f"{unread} more note(s) may cite {ref_str} but were not read (the limit is "
                         f"{LEDGER_DEPENDANT_NOTES_READ_MAX}), but keyword_search \"{ref_str}\" finds them.")
    except Exception as exc:  # noqa: BLE001 — the write stands; the note says the check failed
        # debug, not warning: a caller drives this path (the D18 permit rule); the note tells the caller.
        logger.debug("ledger_update: what cites %s could not be read", ref_str, exc_info=True)
        notes.append(f"What cites {ref_str} could not be read ({type(exc).__name__}), so search for it before "
                     "relying on your change being the whole story.")
        return out or None
    if not out:
        return None
    truncated = any(k.endswith("_total") for k in out)
    private = any("text" not in item for key in ("tasks", "notes") for item in out.get(key, ()))
    notes.insert(0, f"These cite {ref_str} (cited_by), so check each still holds after your change."
                 + (f" Each list shows at most {LEDGER_DEPENDANTS_MAX}, and its _total says how many there are."
                    if truncated else "")
                 + (" " + _LEDGER_PRIVATE_NOTE if private else ""))
    return out


@_tracked("ledger_digest", ["slug", "with_ids"], refusal_result=_ledger_gate(LedgerDigestResult))
async def ledger_digest_impl(slug: str | None = None, with_ids: bool = False) -> LedgerDigestResult:
    uid = current_user_id.get()
    try:
        async with async_session() as session:
            if slug is None:
                return LedgerDigestResult(views=await _ledger_views.list_digests(session, uid))
            return LedgerDigestResult(**await _ledger_views.read_digest(
                session, uid, slug, with_ids=with_ids, cap=int(settings.max_read_response_chars)))
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerDigestResult, exc)


@_tracked(
    "ledger_digest_edit", ["slug"], refusal_result=_ledger_gate(LedgerDigestEditResult), write_class=True,
)
async def ledger_digest_edit_impl(
    slug: str, reason: str, operations: list[dict], author: str | None = None,
) -> LedgerDigestEditResult:
    if err := _ledger_write_gate():
        return _ledger_failed(LedgerDigestEditResult, err)
    uid = current_user_id.get()
    try:
        async with async_session() as session:
            done = await _ledger_views.edit_digest(session, uid, slug=slug, reason=reason, operations=operations,
                                                   author=author)
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerDigestEditResult, exc)
    except _LedgerIntegrityError as exc:
        return _ledger_integrity(LedgerDigestEditResult, exc)
    except _LedgerDBAPIError as exc:
        return _ledger_conflict(LedgerDigestEditResult, exc)
    notes = ["Tell the owner in your reply that you created this summary view, and what it is for."] if done.created else None
    return LedgerDigestEditResult(slug=done.slug, created=done.created, applied=done.applied, notes=notes)


@_tracked("ledger_topics", [], refusal_result=_ledger_gate(LedgerTopicsResult))
async def ledger_topics_impl() -> LedgerTopicsResult:
    uid = current_user_id.get()
    async with async_session() as session:
        listed = await _ledger_views.list_topics(session, uid)
    return LedgerTopicsResult(
        areas=listed["areas"], topics=listed["topics"], entries_without_area=listed["entries_without_area"],
        areas_no_longer_declared=listed["areas_no_longer_declared"] or None, view_hints=listed["hints"] or None,
    )


@_tracked(
    "ledger_topic_edit", ["action", "slug", "kind", "area", "into", "expected_revision"],
    refusal_result=_ledger_gate(LedgerTopicEditResult), write_class=True,
)
async def ledger_topic_edit_impl(
    action: str,
    slug: str,
    reason: str,
    kind: str | None = None,
    description: str | None = None,
    area: str | None = None,
    into: str | None = None,
    expected_revision: int | None = None,
    author: str | None = None,
) -> LedgerTopicEditResult:
    if err := _ledger_write_gate():
        return _ledger_failed(LedgerTopicEditResult, err)
    uid = current_user_id.get()
    try:
        async with async_session() as session:
            done = await _ledger_views.edit_topic(
                session, uid, action=action, slug=slug, reason=reason, kind=kind, description=description, area=area,
                into=into, expected_revision=expected_revision, author=author)
    except _ledger.LedgerError as exc:
        return _ledger_refused(LedgerTopicEditResult, exc)
    except _LedgerIntegrityError as exc:
        return _ledger_integrity(LedgerTopicEditResult, exc)
    except _LedgerDBAPIError as exc:
        return _ledger_conflict(LedgerTopicEditResult, exc)
    verb = {"create": "created", "describe": "redescribed", "merge": "merged"}[action]
    return LedgerTopicEditResult(topic=done.topic, moved=done.moved or None, notes=[
        f"Tell the owner in your reply that you {verb} topic {done.topic['name']}, so they can follow the structure."])


# ── Plugin tools ────────────────────────────────────────────────────────────


def plugin_tool_impls(loaded: tuple | None = None) -> list[tuple[_plugins.PluginTool, object]]:
    """Each loaded plugin's tools, each wrapped in `_tracked` like every core tool's body.

    The server registers what this returns (`src/mcp_server/server.py`), so a
    plugin's tool passes the same gates as a core tool (vault root, rate
    buckets, quota, concurrency admission, usage rows). Its typed result, when
    it has one, joins the results whose `_body_outcome` decides the usage
    outcome. (`plugins.load` has checked that each tool's name has a class
    in `concurrency.TOOL_CLASSES`.) `loaded`: the plugins, `plugins.active()`
    when None (tests pass their own).
    """
    global _TYPED_OUTCOME_RESULTS
    out = []
    for plugin in _plugins.active() if loaded is None else loaded:
        for spec in plugin.tools:
            if spec.result_type is not None and spec.result_type not in _TYPED_OUTCOME_RESULTS:
                _TYPED_OUTCOME_RESULTS = (*_TYPED_OUTCOME_RESULTS, spec.result_type)
            tracked = _tracked(spec.name, list(spec.logged_args), refusal_result=spec.refusal_result,
                               write_class=spec.write_class)(spec.fn)
            # FastMCP names the arguments model after the function: the tool's name, as for a core tool.
            tracked.__name__ = tracked.__qualname__ = spec.name
            out.append((spec, tracked))
    return out


# ── index_status ────────────────────────────────────────────────────────────

from dataclasses import asdict as _asdict  # noqa: E402

from src.mcp_server.index_status_result import (  # noqa: E402
    CallTimes as _ISCallTimes,
    Health as _ISHealth,
    IndexStatusResult,
    LedgerCounts as _ISLedgerCounts,
    NoteCounts as _ISNoteCounts,
    Progress as _ISProgress,
    ToolCallTime as _ISToolCallTime,
)
from src.services import indexer_health as _indexer_health  # noqa: E402
from src.services import usage_stats as _usage_stats  # noqa: E402


def _index_status_refusal(message: str) -> IndexStatusResult:
    return IndexStatusResult(error=message)


def _duration_words(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _index_status_summary(vault: _ISNoteCounts, ledger_: _ISLedgerCounts, progress: _ISProgress,
                          health: _ISHealth | None = None) -> str:
    never = vault.excluded + vault.no_text
    parts = [f"{vault.notes:,} notes indexed, of which {vault.embedded:,} are embedded, {vault.pending:,} pending"]
    if never:
        parts.append(f", {never:,} never embedded (excluded or empty)")
    text_ = "".join(parts) + "."
    if health is not None and health.index_trouble:
        text_ += f" The index may be behind the vault, because {health.index_trouble}."
    if vault.pending:
        if progress.paused:
            text_ += " Indexing is paused."
        elif progress.estimated_minutes_left is None:
            text_ += " Nothing was embedded in the last hour."
        else:
            text_ += (f" {progress.embedded_last_hour:,} embedded in the last hour, so about "
                      f"{_duration_words(progress.estimated_minutes_left)} to go at that rate.")
    elif health is None or not health.index_trouble:
        text_ += " Every note that can be embedded is up to date."
    if ledger_.pending:
        text_ += f" {ledger_.pending:,} of {ledger_.entries:,} agent-ledger entries are pending."
    if health is not None and (health.embedding_failing or health.embedding_stuck):
        text_ += " Embedding is failing."
    return text_


def _index_status_notes(vault: _ISNoteCounts, progress: _ISProgress, health: _ISHealth,
                        stuck_minutes: int = 0) -> list[str]:
    notes: list[str] = []
    if progress.paused:
        notes.append("Indexing is paused from the control panel, so nothing is indexed or embedded until someone with "
                     "access to the panel resumes it. Tell the owner.")
    if not health.task_running and health.status != "disabled":
        notes.append("The indexer's background task is not running, so nothing is indexed or embedded until the "
                     "server restarts. Tell the owner.")
    if health.index_trouble and health.task_running and not health.index_stalled:
        notes.append(f"The index may be behind the vault, because {health.index_trouble}, so searches, listings, links "
                     "and these counts may miss new and edited notes, or still show deleted ones. "
                     + ("Call again in a few minutes, and if it still says so, tell the owner."
                        if health.index_trouble == _indexer_health.NO_PASS_YET else "Tell the owner."))
    if health.embedding_failing:
        notes.append("Embedding is failing, because the embedding server has failed repeatedly (for this vault or "
                     "another on this server) and may be down. Tell the owner.")
    if health.embedding_stuck:
        notes.append(f"Embedding is failing, since notes have been pending for {_duration_words(max(1, stuck_minutes))} "
                     "and no embedding stage has embedded one (for this vault or another on this server). "
                     "Tell the owner.")
    if (not health.embedding_failing and not health.embedding_stuck and vault.pending
            and progress.estimated_minutes_left is None and not progress.paused):
        notes.append("Notes are pending but none was embedded in the last hour, so the embedding server may be down "
                     "or very slow, or the embedding stage has not run yet. Call again in a few minutes, and if it "
                     "still doesn't move, tell the owner.")
    if health.embedding_stalled:
        notes.append("No embedding stage has finished for a long time (embedding_stalled). Tell the owner.")
    if health.index_stalled:
        notes.append("No indexing stage has finished for a long time (index_stalled), so new and edited notes are "
                     "not picked up. Tell the owner.")
    if health.quarantined_notes:
        notes.append(f"{health.quarantined_notes} note(s) are left out of the index because the database refused "
                     "them, and the control panel's health page names them (an administrator's view).")
    if vault.pending:
        notes.append("Pending notes are found by keyword_search and read_note as usual, but only semantic_search and "
                     "find_related miss them, or match them on what they said before their last change.")
    return notes


@_tracked("index_status", ["folder"], refusal_result=_index_status_refusal)
async def index_status_impl(folder: str | None = None) -> IndexStatusResult:
    from src.services import indexer as _indexer

    uid = current_user_id.get()
    prefix = (folder or "").strip().strip("/")
    async with async_session() as session:
        vault = await _index_status.note_counts(session, uid)
        under = await _index_status.note_counts(session, uid, folder=prefix + "/") if prefix else None
        private = (await _index_status.note_counts(session, uid, private_only=True)
                   if private_folders.enabled() and not prefix else None)
        ledger_ = await _index_status.ledger_counts(session, uid)
        activity = await _index_status.embed_activity(session, uid)
        times = await _usage_stats.call_times(session, uid)
        await session.rollback()

    progress = _ISProgress(
        embedded_last_hour=activity.embedded_last_hour,
        estimated_minutes_left=_index_status.minutes_left(vault.pending, activity.embedded_last_hour),
        last_embedded_at=activity.last_embedded_at.isoformat() if activity.last_embedded_at else None,
        embedding_now=_indexer.embed_pass_lock.locked(),
        paused=_indexer._is_paused(),
        embed_interval_seconds=int(settings.embed_interval_seconds),
    )
    snap = _indexer_health.snapshot()
    health = _ISHealth(
        status=snap["status"], task_running=snap["task_running"],
        embedding_failing=snap["embedding_failing_scopes"] > 0, embedding_stalled=snap["embedding_stalled"],
        index_stalled=snap["index_stalled"], quarantined_notes=snap["quarantined_notes"],
        embedding_stuck=snap["embedding_stuck_scopes"] > 0,
        index_trouble=_indexer_health.index_trouble() if snap["status"] != "disabled" else None,
    )
    vault_counts = _ISNoteCounts(**_asdict(vault))
    ledger_counts = _ISLedgerCounts(**_asdict(ledger_))
    notes = _index_status_notes(vault_counts, progress, health, snap["seconds_embedding_stuck"] // 60)
    if settings.read_only_paths and not settings.multi_user_mode:
        if gaps := await asyncio.to_thread(read_only_paths.unprotected, _vault_root(uid)):
            notes.append("READ_ONLY_PATHS, the server's list of what no tool may write, protects less than it says: "
                         f"{'; '.join(gaps)}. Tell the owner, since those files may be open to writes.")
    if under is not None and under.notes == 0:
        notes.insert(0, f"No indexed note is under {prefix}/, so check the folder's path (vault-relative, as list_notes "
                        "shows it).")
    return IndexStatusResult(
        summary=_index_status_summary(vault_counts, ledger_counts, progress, health),
        vault=vault_counts,
        folder=prefix + "/" if prefix else None,
        folder_counts=_ISNoteCounts(**_asdict(under)) if under is not None else None,
        private_folders=_ISNoteCounts(**_asdict(private)) if private is not None else None,
        ledger=ledger_counts, progress=progress, health=health,
        call_times=_ISCallTimes(
            start=times.start.astimezone(timezone.utc).isoformat(timespec="seconds"),
            end=times.end.astimezone(timezone.utc).isoformat(timespec="seconds"),
            tools=[_ISToolCallTime(**_asdict(t)) for t in times.tools],
        ),
        notes=notes or None,
        checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


@_tracked(
    "upstream_list_tasks",
    ["folder", "status", "due_by", "scheduled_by", "tags", "limit", "cursor",
     "due_from", "scheduled_from", "done_from", "done_by", "undated", "has_due",
     "text", "priority", "recurring", "exclude_tags", "path", "order_by",
     "detail", "context", "scope"],
    arg_char_caps={
        "cursor": task_query.CURSOR_MAX_CHARS,
        "folder": MAX_PATH_CHARS,
        "path": MAX_PATH_CHARS,
        "text": task_query.TEXT_MAX_CHARS,
    },
)
async def list_tasks_impl(
    folder: str | None = None,
    status: str = "open",
    due_by: str | None = None,
    scheduled_by: str | None = None,
    tags: list[str] | None = None,
    limit: int = task_query.DEFAULT_LIMIT,
    cursor: str | None = None,
    due_from: str | None = None,
    scheduled_from: str | None = None,
    done_from: str | None = None,
    done_by: str | None = None,
    undated: bool | None = None,
    has_due: bool | None = None,
    text: str | None = None,
    priority: list[str] | None = None,
    recurring: bool | None = None,
    exclude_tags: list[str] | None = None,
    path: str | None = None,
    order_by: str = "due",
    detail: str = "full",
    context: bool = False,
    scope: str = "default",
) -> str:
    """Checkbox tasks from the index (#350, #428 D12). See `server.list_tasks`.

    `text` is logged like `keyword_search`'s `query` (the caller's search
    terms, not note content; D17).
    """
    args = task_query.ListTasksArgs(
        folder=folder, status=status, due_by=due_by, scheduled_by=scheduled_by,
        tags=tags, limit=limit, cursor=cursor, due_from=due_from,
        scheduled_from=scheduled_from, done_from=done_from, done_by=done_by,
        undated=undated, has_due=has_due, text=text, priority=priority,
        recurring=recurring, exclude_tags=exclude_tags, path=path,
        order_by=order_by, detail=detail, context=context, scope=scope,
    )
    now = _task_clock()
    # Every argument is validated against the caller's EFFECTIVE settings and
    # this call's one clock reading — the zone decides what `today` is, so a
    # date-order check under any other zone could refuse a valid query
    # (verifier, #428). The settings read is the only statement before it.
    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    pre = task_query.normalise_list_args(args, effective, now=now)
    if isinstance(pre, task_query.QueryRefusal):
        return _query_refusal(pre)
    page = await task_query.list_tasks_query(
        uid, args, effective, now=now, session_factory=async_session
    )
    if isinstance(page, task_query.QueryRefusal):
        return _query_refusal(page)
    out = task_render.render_list_tasks(page, budget=settings.max_read_response_chars)
    if isinstance(out, task_query.QueryRefusal):
        return _query_refusal(out)
    return out


@_tracked(
    "task_agenda",
    ["date", "days", "folder", "tags", "exclude_tags", "scope"],
    arg_char_caps={"folder": MAX_PATH_CHARS},
)
async def task_agenda_impl(
    date: str = "today",
    days: int = 7,
    folder: str | None = None,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    scope: str = "default",
) -> str:
    """The dated overview of open tasks (#428 D13). See `server.task_agenda`."""
    budget = settings.max_read_response_chars
    if budget < task_render.AGENDA_MIN_BUDGET:
        # Decided by configuration alone: refused before any statement.
        return _query_refusal(task_render.cap_refusal(
            budget, task_render.AGENDA_MIN_BUDGET, what="task_agenda"))
    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    page = await task_query.task_agenda_query(
        uid,
        task_query.AgendaArgs(date=date, days=days, folder=folder, tags=tags,
                              exclude_tags=exclude_tags, scope=scope),
        effective, now=_task_clock(), session_factory=async_session,
    )
    if isinstance(page, task_query.QueryRefusal):
        return _query_refusal(page)
    out = task_render.render_task_agenda(page, budget=budget)
    if isinstance(out, task_query.QueryRefusal):
        return _query_refusal(out)
    return out


# ── the write envelope (D2, D3, D16) ────────────────────────────────────────


def _task_refusal(prose: str, code: str, path: str | None) -> BodyOutcome:
    """A typed task-tool refusal: `nothing_written: true` and the path (D16)."""
    return BodyOutcome(
        prose,
        refusals.Refusal(code=code, path=_precondition_path(path), nothing_written=True),
    )


def _task_quote(value: str | None, limit: int = _TASK_QUOTE_MAX) -> str:
    """Note-controlled text on one line, cut at `limit` with `…`."""
    shown = _one_line(value or "")
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


def _task_ref_line(ref, *, with_path: bool) -> str:
    """One `TaskRef` as a listing line: `path:line id — text`."""
    where = f"`{_escape_task_path(ref.path)}`:{ref.line}" if with_path and ref.path else f"line {ref.line}"
    return f"- {where} id {ref.id or 'pending'} — {_task_quote(ref.text, 80)}"


def _task_write_refusal(tool: str, path: str, r: "task_write.TaskWriteRefusal") -> BodyOutcome:
    """A planner refusal, one to one onto its code (D16). The section-write
    defects reuse `edit_note`'s messages (same shapes, same repair)."""
    if r.code == "content_unsafe" and isinstance(r.detail, tuple) and r.detail:
        if r.detail[0] == "frontmatter_defect":
            return _frontmatter_defect_error(tool, path, r.detail[1])
        if r.detail[0] == "unmatched_fence":
            err = _unmatched_fence_error(path, r.detail[1], r.detail[2])
            if err is not None:
                return err.with_prose(err.prose.replace("edit_note:", f"{tool}:", 1))
    reason = r.reason.rstrip(".")
    if r.code == refusals.PRECONDITION_REQUIRED:
        return _precondition_refusal(
            f"{tool}: {reason}. Nothing was written.", refusals.PRECONDITION_REQUIRED, path=path)
    prose = f"{tool}: `{_escape_task_path(path)}`: {reason}. Nothing was written."
    if r.matches:
        with_path = r.code == "duplicate_task"
        prose += "\n" + "\n".join(_task_ref_line(m, with_path=with_path) for m in r.matches)
    return _task_refusal(prose, r.code, path)


def _task_id_error(tool: str, task_id, expected_hash, path: str) -> BodyOutcome | None:
    """D2 step 2 for `complete_task` / `update_task`: the id grammar, and a
    suffixed id without `expected_hash` refused at entry, before any read
    (D1/D3: in every deployment mode)."""
    parsed = task_line.parse_id(task_id)
    if parsed is None:
        return _task_refusal(
            f"{tool}: id is not a task id. An id is 12 lowercase hex characters, "
            "optionally followed by `.<i>of<n>`, exactly as a `list_tasks` or "
            "`task_agenda` row prints it. Nothing was written.",
            "invalid_argument", path,
        )
    if parsed.suffixed and expected_hash is None:
        return _precondition_refusal(
            f"{tool}: the id `{task_id}` names one of several identical task lines "
            "by position, so it is accepted only together with expected_hash. "
            "Call read_note on the note and pass its content_hash as "
            "expected_hash. Nothing was written.",
            refusals.PRECONDITION_REQUIRED, path=path,
        )
    return None


class _TaskDates:
    """D19: every date argument of one call, resolved once in the caller's
    task timezone, with what was relative recorded for the response echo."""

    def __init__(self, tool: str, path: str, effective, now):
        self.tool = tool
        self.path = path
        self.effective = effective
        self.now = now
        self.today = task_dates.today(effective.timezone, now=now)
        self.echo: list[str] = []
        self.used_today = False

    def resolve(self, name: str, value, *, default_today: bool = False):
        """`(date | None, refusal | None)`."""
        if value is None and not default_today:
            return None, None
        given = "today" if value is None else value
        got = task_dates.resolve(given, self.effective.timezone, now=self.now)
        if isinstance(got, task_dates.InvalidDate):
            return None, _task_refusal(
                f"{self.tool}: {name} must be YYYY-MM-DD, today, tomorrow, "
                f"yesterday, +Nd or -Nd ({got.reason}). Nothing was written.",
                "invalid_argument", self.path,
            )
        if value is None or task_dates.is_relative(given):
            self.used_today = True
            self.echo.append(f"{name}: {_task_quote(str(given), 16)}={got.isoformat()}")
        return got, None

    def line(self) -> str | None:
        """The D16 dates line, when a relative date or "today" was used."""
        if not self.used_today:
            return None
        zone = self.effective.timezone
        if self.effective.timezone_fallback:
            zone += " (configured zone unavailable)"
        parts = [f"timezone: {zone}", f"today: {self.today.isoformat()}", *self.echo]
        return "dates — " + " — ".join(parts)


def _task_tags_error(tool: str, name: str, value, path: str):
    """`(tuple of tags, refusal | None)` for a tag-list argument."""
    if value is None:
        return (), None
    if not isinstance(value, list) or len(value) > task_line.MAX_NEW_TASK_TAGS:
        return (), _task_refusal(
            f"{tool}: {name} accepts a list of at most {task_line.MAX_NEW_TASK_TAGS} "
            "tags. Nothing was written.", "invalid_argument", path)
    for tag in value:
        bare = tag[1:] if isinstance(tag, str) and tag.startswith("#") else tag
        if not task_line.valid_tag(bare):
            return (), _task_refusal(
                f"{tool}: every {name} entry must be an inline tag — a letter, then "
                "letters, digits, `_`, `/` or `-`, at most 128 characters, a "
                "leading `#` optional. Nothing was written.", "invalid_argument", path)
    return tuple(value), None


def _task_text_error(tool: str, name: str, value, path: str) -> BodyOutcome | None:
    if value is None:
        return None
    got = task_line.validate_description(value)
    if isinstance(got, task_line.TaskLineRefusal):
        return _task_refusal(
            f"{tool}: {name}: {got.reason}. It must be one line of 1–1,000 "
            "characters with no Tasks-plugin field emoji and no `^block` suffix. "
            "Nothing was written.", "invalid_argument", path)
    return None


def _task_priority_error(tool: str, value, path: str) -> BodyOutcome | None:
    if value is None or value in task_line.PRIORITY_SYMBOLS:
        return None
    return _task_refusal(
        f"{tool}: priority must be highest, high, medium, low or lowest. "
        "Nothing was written.", "invalid_argument", path)


def _task_recurrence_error(tool: str, value, path: str) -> BodyOutcome | None:
    if value is None:
        return None
    rule = task_recurrence.parse_rule(value) if isinstance(value, str) else None
    if isinstance(rule, task_recurrence.Rule):
        return None
    return _task_refusal(
        f"{tool}: the recurrence rule is outside the supported grammar (every "
        "day / N days / weekday / week / N weeks / week on <weekday>[, …] / "
        "<weekday>[, …] / month / N months / month on the <Nth> / month on the "
        "last / year / N years / <month> on the <Nth>, optionally `when done`). "
        "Nothing was written.", "recurrence_unsupported", path)


async def _refresh_task_rows(uid: int | None, target, published: bytes):
    """D10 R1, after a confirmed publication. Never raises; a refresh that
    cannot run leaves the write standing (`index: may lag (<code>)`)."""
    try:
        root = _vault_root(uid)
    except Exception:  # noqa: BLE001 - the write stands; the pass converges
        return task_index.RefreshResult(task_index.LAGGED, task_index.LAG_ROOT_CHANGED)
    return await task_index.refresh_note_tasks(
        uid=uid, root=root, target=target, rel=target.rel, published=published
    )


async def _run_task_write(
    *,
    tool: str,
    path: str,
    expected_hash: str | None,
    dry_run: bool,
    plan_fn,
    describe,
    after_plan=None,
):
    """D2 steps 3–16 for one task write. `plan_fn(text)` is a pure planner
    (run off the event loop); `describe(plan, rel, extra, dry_run)` renders
    the D16 lines — in a dry run its heading says what *would* happen, so no
    line of a dry run asserts a write; `after_plan(plan, rel)` (add_task's
    index-side duplicate scan) may return a refusal, else its result is passed
    to `describe` as `extra`.

    **The bounded retry (D2).** When publication reports an in-call conflict
    and the caller supplied no `expected_hash`, the whole sequence repeats from
    the read — re-read, re-resolve, re-plan, re-verify, publish — at most
    `TASK_WRITE_MAX_ATTEMPTS` times in total; nothing is carried between
    attempts. With `expected_hash` there is no retry. All attempts run inside
    the one `_tracked` call, so the gates, the quota, the usage row and the
    change-feed event happen once.
    """
    uid = current_user_id.get()
    # D2 step 3: ahead of `open_mutable` and every read.
    if err := _precondition_syntax_error(tool, expected_hash, path=path):
        return err
    try:
        target = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with target:
        if err := _leaf_state_error(
            target, path,
            missing=f"Note not found: `{_escape_task_path(path)}`. {tool} never creates a note; "
            "use create_note to create it.",
        ):
            return err
        rel = target.rel
        cap_name, cap_bytes = _note_precondition_cap()
        may_retry = expected_hash is None
        for attempt in range(1, TASK_WRITE_MAX_ATTEMPTS + 1):
            try:
                existing_bytes = read_bytes_at(target, max_bytes=cap_bytes, label=path)
            except ValueError as e:
                # D3: the (path, id) pair satisfies required mode for these
                # tools (add_task is exempt), so the ladder runs unenforced;
                # a supplied hash is still compared.
                if err := _precondition_error(
                    tool, path, None, expected_hash, cap_name=cap_name,
                    cap_bytes=cap_bytes, over_cap=True, enforceable=False,
                ):
                    return err
                return _body_refusal(f"Failed to read {path}: {e}", "size_limit")
            except Exception as e:  # noqa: BLE001 - ELOOP and friends: a refusal
                return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

            if err := _precondition_error(
                tool, path, existing_bytes, expected_hash,
                cap_name=cap_name, cap_bytes=cap_bytes, enforceable=False,
            ):
                return err
            try:
                existing = existing_bytes.decode("utf-8")
            except Exception as e:  # noqa: BLE001
                return _body_refusal(f"Failed to read {path}: {e}", "io_failure")

            # D2 steps 8–10: resolve the id from THESE bytes, plan, verify.
            # About a second for a 5,000-task note, so off the event loop.
            plan = await asyncio.to_thread(plan_fn, existing)
            if isinstance(plan, task_write.TaskWriteRefusal):
                return _task_write_refusal(tool, rel, plan)
            extra = None
            if after_plan is not None:
                extra = await after_plan(plan, rel)
                if isinstance(extra, BodyOutcome):
                    return extra
            if not plan.changed:
                timing.record("task_refresh", "skipped")
                return f"No changes for `{_escape_task_path(rel)}` — nothing was written."
            if err := _note_size_error(plan.new_text):
                return err
            new_text = plan.new_text
            new_bytes = new_text.encode("utf-8")
            if dry_run:
                timing.record("task_refresh", "skipped")
                lines = ["Dry run — nothing was written.",
                         *describe(plan, rel, extra, True)]
                lines.append("diff:")
                # The diff BODY is note content (prefixed `+`/`-`/` `, so no
                # line of it can start a row); only its header names the path.
                lines.append(_note_diff(_escape_task_path(rel), existing, new_text))
                return "\n".join(lines)
            try:
                err, _ = await _confirmed_publication(
                    uid,
                    lambda c: write_file_at(
                        target, new_text, expected=existing_bytes, confirmation=c
                    ),
                )
                if err:
                    return err
            except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
                if _is_in_call_conflict(e):
                    if may_retry and attempt < TASK_WRITE_MAX_ATTEMPTS:
                        continue
                    if may_retry:
                        timing.record("task_write_attempts", attempt)
                        return _concurrent_write_refusal(
                            f"{e} — {attempt} attempts, each re-reading the note and "
                            "re-resolving the task, met a concurrent change. Nothing "
                            "was written; call again.", path)
                    return _concurrent_write_refusal(str(e), path)
                return _path_refusal(e)
            except OSError as e:
                return _body_refusal(f"Failed to write {path}: {e}", "io_failure")
            if attempt > 1:
                timing.record("task_write_attempts", attempt)
            # D10: publish → refresh → change-feed event.
            refresh = await _refresh_task_rows(uid, target, new_bytes)
            timing.record("task_refresh", refresh.usage)
            await _record_note_events(uid, [_content_event("modified", rel, new_bytes)])
            lines = describe(plan, rel, extra, False)
            lines.append(f"content_hash: {content_hash_for_bytes(new_bytes)}")
            lines.append(refresh.line)
            return "\n".join(lines)
    raise AssertionError("unreachable: every attempt returns or continues")  # pragma: no cover


def _plan_line(plan, kind: str) -> str | None:
    for nl in plan.new_lines:
        if nl.kind == kind:
            return nl
    return None


def _target_lines(plan) -> list[str]:
    nl = _plan_line(plan, "target")
    out = []
    if nl is not None:
        out.append(f"line {nl.line}: {_one_line(nl.text)}")
    out.append(f"id: {plan.new_ids.get('target') or 'none (the line no longer parses as a task)'}")
    return out


def _task_rule_note(plan, line: int, effective) -> str | None:
    """#434 D7: the statement that the line a task write wrote (or would
    write, in a dry run) is not a task under the caller's effective rule, so
    default listings will not show it. Decided by `task_rule.extracted_is_task`
    over the written bytes' own extraction (`tasks.tasks_from_note_text`,
    via the planner's memo). None under `all`, for a task, or when the line
    no longer parses as a task. Never changes the write or its outcome."""
    if not task_rule.in_force(effective):
        return None
    task = task_write.extracted_task_at(plan.new_text, line)
    if task is None or task_rule.extracted_is_task(task, effective):
        return None
    return task_rule.not_task_note(effective)


def _context_lines(plan) -> list[str]:
    return [f"context line {nl.line}: {_one_line(nl.text)}"
            for nl in plan.new_lines if nl.kind == "context"]


@_tracked(
    "complete_task",
    ["path", "id", "done_on", "dry_run", "expected_hash"],
    transforms={"expected_hash": lambda v: v is not None},
    write_class=True,
    arg_char_caps={"path": MAX_PATH_CHARS, "id": TASK_ID_ARG_MAX_CHARS},
)
async def complete_task_impl(
    path: str,
    id: str,
    done_on: str | None = None,
    dry_run: bool = False,
    expected_hash: str | None = None,
) -> str:
    """Mark one task done; a recurring task's next occurrence is written in
    the same publication or the call is refused (#428 D6/D7). See
    `server.complete_task`."""
    tool = "complete_task"
    if err := _require_write():
        return err
    if err := _task_id_error(tool, id, expected_hash, path):
        return err
    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    dates = _TaskDates(tool, path, effective, _task_clock())
    done, err = dates.resolve("done_on", done_on, default_today=True)
    if err:
        return err
    if effective.set_created_date:
        dates.used_today = True  # a next occurrence would carry ➕ today
    args = task_write.CompleteArgs(id=id, done_on=done, hash_supplied=expected_hash is not None)
    today = dates.today

    def describe(plan, rel, _extra, dry_run):
        verb = "Would complete" if dry_run else "Completed"
        lines = [f"{verb} task in `{_escape_task_path(rel)}`", *_target_lines(plan)]
        if plan.replaced_status not in (None, " "):
            lines.append(f"replaced marker: `{_one_line(plan.replaced_status)}`")
        nxt = _plan_line(plan, "next")
        if nxt is not None:
            lines.append(f"next occurrence, line {nxt.line} ({plan.position}): {_one_line(nxt.text)}")
            lines.append(f"next id: {plan.new_ids.get('next') or 'none'}")
        if (dl := dates.line()) is not None:
            lines.append(dl)
        return lines

    return await _run_task_write(
        tool=tool, path=path, expected_hash=expected_hash, dry_run=dry_run,
        plan_fn=lambda text: task_write.plan_complete(text, args, effective, today),
        describe=describe,
    )


@_tracked(
    "update_task",
    ["path", "id", "status", "clear", "dry_run", "expected_hash"],
    transforms={"expected_hash": lambda v: v is not None},
    write_class=True,
    arg_char_caps={"path": MAX_PATH_CHARS, "id": TASK_ID_ARG_MAX_CHARS},
)
async def update_task_impl(
    path: str,
    id: str,
    due: str | None = None,
    scheduled: str | None = None,
    start: str | None = None,
    priority: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    recurrence: str | None = None,
    status: str | None = None,
    text: str | None = None,
    append_context: str | None = None,
    clear: list[str] | None = None,
    dry_run: bool = False,
    expected_hash: str | None = None,
) -> str:
    """Change fields, status, description or context of one task; never
    complete it (#428 D4/D6/D8). See `server.update_task`. The usage row
    records the NAMES of the fields set, never their text (D17)."""
    tool = "update_task"
    if err := _require_write():
        return err
    if err := _task_id_error(tool, id, expected_hash, path):
        return err
    if status == "done":
        return _task_refusal(
            f"{tool}: status=\"done\" is not an update: use complete_task, which "
            "also writes a recurring task's next occurrence. Nothing was written.",
            "invalid_argument", path)
    if status is not None and status not in _TASK_STATUSES_WRITABLE:
        return _task_refusal(
            f"{tool}: status must be open, in_progress or cancelled. Nothing was written.",
            "invalid_argument", path)
    if clear is not None and (not isinstance(clear, list)
                              or any(c not in _TASK_CLEARABLE for c in clear)):
        return _task_refusal(
            f"{tool}: clear accepts a list drawn from {', '.join(_TASK_CLEARABLE)}. "
            "Nothing was written.", "invalid_argument", path)
    cleared = frozenset(clear or ())
    supplied = {"due": due, "scheduled": scheduled, "start": start,
                "priority": priority, "recurrence": recurrence}
    for name, value in supplied.items():
        if value is not None and name in cleared:
            return _task_refusal(
                f"{tool}: {name} is both set and cleared. Nothing was written.",
                "invalid_argument", path)
    if err := _task_priority_error(tool, priority, path):
        return err
    added, err = _task_tags_error(tool, "add_tags", add_tags, path)
    if err:
        return err
    removed, err = _task_tags_error(tool, "remove_tags", remove_tags, path)
    if err:
        return err
    if err := _task_recurrence_error(tool, recurrence, path):
        return err
    if err := _task_text_error(tool, "text", text, path):
        return err
    if err := _task_text_error(tool, "append_context", append_context, path):
        return err
    fields_set = sorted(
        [n for n, v in supplied.items() if v is not None]
        + (["text"] if text is not None else [])
        + (["add_tags"] if added else []) + (["remove_tags"] if removed else [])
        + (["append_context"] if append_context is not None else [])
    )
    if not (fields_set or cleared or status is not None):
        return _task_refusal(
            f"{tool}: name at least one change (a date, priority, tags, recurrence, "
            "status, text, append_context or clear). Nothing was written.",
            "invalid_argument", path)
    timing.record("fields", fields_set)

    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    dates = _TaskDates(tool, path, effective, _task_clock())
    resolved = {}
    for name in ("due", "scheduled", "start"):
        resolved[name], err = dates.resolve(name, supplied[name])
        if err:
            return err
    if status == "cancelled" and effective.set_cancelled_date:
        dates.used_today = True  # ❌ today
    args = task_write.UpdateArgs(
        id=id, hash_supplied=expected_hash is not None,
        due=resolved["due"], scheduled=resolved["scheduled"], start=resolved["start"],
        priority=priority, add_tags=added, remove_tags=removed, recurrence=recurrence,
        status=status, text=text, append_context=append_context, clear=cleared,
    )
    today = dates.today

    def describe(plan, rel, _extra, dry_run):
        changed = ", ".join(plan.fields_changed) or "none"
        target = _target_lines(plan)
        nl = _plan_line(plan, "target")
        if nl is not None and (note := _task_rule_note(plan, nl.line, effective)):
            target.insert(1, note)
        verb = "Would update" if dry_run else "Updated"
        lines = [f"{verb} task in `{_escape_task_path(rel)}` — fields changed: {changed}",
                 *target, *_context_lines(plan)]
        if (dl := dates.line()) is not None:
            lines.append(dl)
        return lines

    return await _run_task_write(
        tool=tool, path=path, expected_hash=expected_hash, dry_run=dry_run,
        plan_fn=lambda body: task_write.plan_update(body, args, effective, today),
        describe=describe,
    )


@_tracked(
    "add_task",
    ["path", "section", "dry_run", "allow_duplicate"],
    write_class=True,
    arg_char_caps={"path": MAX_PATH_CHARS},
)
async def add_task_impl(
    path: str,
    text: str,
    section: str | None = None,
    due: str | None = None,
    scheduled: str | None = None,
    start: str | None = None,
    priority: str | None = None,
    tags: list[str] | None = None,
    recurrence: str | None = None,
    context: str | None = None,
    allow_duplicate: bool = False,
    dry_run: bool = False,
    expected_hash: str | None = None,
) -> str:
    """Insert one task line into an existing note (#428 D8/D9). See
    `server.add_task`. Never logs `text` or `context` (D17)."""
    tool = "add_task"
    if err := _require_write():
        return err
    if err := _task_text_error(tool, "text", text, path):
        return err
    if err := _task_text_error(tool, "context", context, path):
        return err
    if err := _task_priority_error(tool, priority, path):
        return err
    tag_list, err = _task_tags_error(tool, "tags", tags, path)
    if err:
        return err
    if err := _task_recurrence_error(tool, recurrence, path):
        return err
    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    dates = _TaskDates(tool, path, effective, _task_clock())
    resolved = {}
    for name, value in (("due", due), ("scheduled", scheduled), ("start", start)):
        resolved[name], err = dates.resolve(name, value)
        if err:
            return err
    if effective.set_created_date:
        dates.used_today = True  # ➕ today
    args = task_write.AddArgs(
        text=text, section=section, due=resolved["due"], scheduled=resolved["scheduled"],
        start=resolved["start"], priority=priority, tags=tag_list, recurrence=recurrence,
        context=context, allow_duplicate=bool(allow_duplicate),
    )
    today = dates.today

    async def scan(plan, rel):
        """D9 (b): the index side, owner- and default-scope-scoped; the target
        note itself was checked against its current bytes by the planner."""
        async with async_session() as session:
            # `extra_norms` (#434 D7) only under a `filter` rule, so every other
            # call is the #428 call exactly.
            extra = {"extra_norms": plan.dup_norms} if plan.dup_norms else {}
            exact, similar, stopped = await task_write.duplicate_scan(
                session, uid, effective, plan.norm or "", plan.terms, exclude_path=rel,
                **extra)
        if exact and not allow_duplicate:
            return _task_refusal(
                f"{tool}: `{_escape_task_path(rel)}`: an open task with the same description already "
                "exists; pass allow_duplicate=true to add it anyway. Nothing was "
                "written.\n" + "\n".join(_task_ref_line(m, with_path=True) for m in exact),
                "duplicate_task", rel)
        timing.record("similar_count", len(similar))
        return similar, stopped

    def describe(plan, rel, extra, dry_run):
        similar, stopped = extra if extra is not None else ((), False)
        verb = "Would add" if dry_run else "Added"
        lines = [f"{verb} task to `{_escape_task_path(rel)}`"]
        nl = _plan_line(plan, "task")
        if nl is not None:
            lines.append(f"line {nl.line}: {_one_line(nl.text)}")
            if plan.filter_added:
                lines.append(f"global filter added: {task_rule.quote(plan.filter_added)}")
            if note := _task_rule_note(plan, nl.line, effective):
                lines.append(note)
        lines.append(f"id: {plan.new_ids.get('task') or 'none'}")
        lines.extend(_context_lines(plan))
        if similar:
            lines.append("similar open tasks:")
            lines.extend(_task_ref_line(s, with_path=True) for s in similar)
        else:
            lines.append("similar open tasks: none")
        if stopped:
            lines.append(f"similar-task scan stopped at {TASK_SIMILAR_SCAN_MAX} candidates")
        if (dl := dates.line()) is not None:
            lines.append(dl)
        return lines

    return await _run_task_write(
        tool=tool, path=path, expected_hash=expected_hash, dry_run=dry_run,
        plan_fn=lambda body: task_write.plan_add(body, args, effective, today),
        describe=describe, after_plan=scan,
    )


# ── move_task (#430, design D1–D18) ─────────────────────────────────────────
#
# A two-note write, destination first (D10). Phase 1 reads both notes through
# their anchored descriptors, plans and verifies both (off the loop) and
# publishes the destination insert, retried from the read on an in-call
# conflict when `to_expected_hash` is absent (row 4). The destination is then
# refreshed and its event recorded. Phase 2 publishes the source removal in
# ONE confirmed publication whose synchronous callback first re-reads the
# destination and requires the moved lines still at their position (6(b)) —
# no `await` between that check and the source write — and on an in-call
# conflict without `expected_hash` re-locates the block (rows 9–12). Every
# stop after the destination publication is `task_move_incomplete`, a partial
# outcome that states only what this call verified (D11). A move within one
# note is the ordinary single-note envelope (`_run_task_write`) around
# `plan_move_within` (D13).


class _DestinationCheckFailed(Exception):
    """D10 6(b) failed inside the source publication's callback, before the
    source write: nothing was written to the source. ``state`` is
    ``changed`` or ``unverified``."""

    def __init__(self, state: str, detail: str | None = None):
        super().__init__(state)
        self.state = state
        self.detail = detail


def _move_error_text(exc: BaseException) -> str:
    code = getattr(exc, "errno", None)
    label = errno.errorcode.get(code) if isinstance(code, int) else None
    name = type(exc).__name__ + (f" {label}" if label else "")
    return _task_quote(f"{name}: {exc}", 160)


def _destination_presence(target, k: int, moved, cap_bytes: int) -> tuple[str, str | None]:
    """D10 6(b), synchronous: ``holds``, ``changed`` (read, or no file at the
    name, and the lines are absent or different at line ``k``) or
    ``unverified`` (the read itself failed: no claim about the contents)."""
    try:
        data = read_bytes_at(target, max_bytes=cap_bytes, label=target.rel)
    except FileNotFoundError:
        return "changed", None
    except Exception as exc:  # noqa: BLE001 - EACCES, ELOOP, not regular, over the cap
        return "unverified", _move_error_text(exc)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        # Read, but not text this server can compare: nothing is claimed
        # about where the moved lines are (implementation review r1).
        return "unverified", "its bytes are not valid UTF-8"
    # The moved lines at their position AND still the moved task under the
    # pass's own extraction (review r2: an unclosed fence opened above them
    # keeps the bytes but hides the task).
    if task_write.destination_still_holds_task(text, k, moved):
        return "holds", None
    if task_write.destination_still_holds(text, k, moved.lines):
        # The bytes are in place but no longer read as the task (review r3).
        return "not_a_task", None
    return "changed", None


def _move_arg(value: str) -> str:
    """A string argument of a `complete with:` call: ASCII-only JSON, so no
    path character can break the line or the call."""
    return json.dumps(value, ensure_ascii=True)


def _move_call(path: str, task_id: str, to_path: str, *, resume: bool = False,
               allow_duplicate: bool = False, expected_hash: str | None = None) -> str:
    parts = [f"path={_move_arg(path)}", f"id={task_id if task_id.startswith('<') else _move_arg(task_id)}",
             f"to_path={_move_arg(to_path)}"]
    if allow_duplicate:
        parts.append("allow_duplicate=true")
    if resume:
        parts.append("resume=true")
    if expected_hash is not None:
        parts.append(f"expected_hash={expected_hash if expected_hash.startswith('<') else _move_arg(expected_hash)}")
    return "move_task(" + ", ".join(parts) + ")"


def _fresh_source_hash(src_rel: str) -> str:
    return f"<the content_hash that read_note(path={_move_arg(src_rel)}) returns>"


def _completing_call(src_rel: str, task_id: str, dst_rel: str, *, resume: bool = False,
                     allow_duplicate: bool = False) -> str:
    """The ONE renderer of every `complete with:` call (implementation
    review r1, r2). No completing call ever carries the original call's
    `expected_hash` (a concurrent source edit makes it stale). The id it
    names decides the hash: a concrete bare id needs none; a concrete
    suffixed id, or the `<key>.<i>of<n>` placeholder, needs the source's
    fresh `content_hash`, named as the value a `read_note` of the source
    returns; a placeholder id the caller will take from a current listing
    (`<its new id>`, `<its current id>`) may be suffixed, so the call says to
    add that hash when it is."""
    parsed = task_line.parse_id(task_id)
    fresh = _fresh_source_hash(src_rel)
    if parsed is not None:
        return _move_call(src_rel, task_id, dst_rel, resume=resume, allow_duplicate=allow_duplicate,
                          expected_hash=fresh if parsed.suffixed else None)
    if ".<i>of<n>" in task_id:
        return _move_call(src_rel, task_id, dst_rel, resume=resume, allow_duplicate=allow_duplicate,
                          expected_hash=fresh)
    return (_move_call(src_rel, task_id, dst_rel, resume=resume, allow_duplicate=allow_duplicate)
            + f" (adding expected_hash={fresh} if that id carries a .<i>of<n> suffix)")


def _index_line(label: str, refresh) -> str:
    if refresh is None:
        return f"index ({label}): unchanged"
    return f"index ({label}): " + refresh.line[len("index: "):]


def _move_incomplete(
    *, reason: str, src_rel: str, dst_rel: str, task_id: str, dest_line: int,
    dest_id: str | None, expected_hash: str | None, to_hash_supplied: bool,
    dest_published: bool, dest_hash: str | None, dest_refresh, detail: str | None = None,
    current_id: str | None = None,
) -> BodyOutcome:
    """D11: `task_move_incomplete`, rendered partial. Each line states only
    what this call verified; `complete with:` names the exact call."""
    P, D = _escape_task_path(src_rel), _escape_task_path(dst_rel)
    J = dest_id or "none"
    # Every sentence below states only what this call verified (review r4).
    if dest_published:
        holds = (f"holds the task at line {dest_line}, id {J} (re-checked before the source "
                 "write)")
        written = (f"this call wrote the task at line {dest_line}, id {J}; it was not re-checked "
                   "after that")
    else:
        holds = (f"held the task at line {dest_line}, id {J} (re-checked before the source "
                 "write)")
        written = f"held the task at line {dest_line}, id {J} when this call read it"
    unchanged = "this call did not change it"
    plain = _completing_call(src_rel, task_id, dst_rel)
    resume = _completing_call(src_rel, task_id, dst_rel, resume=True)
    edited = _completing_call(src_rel, "<its new id>", dst_rel, allow_duplicate=True)
    if reason == "concurrent_write":
        dest = holds
        src = ("another writer changed it during this call; this call did not remove the "
               "task; re-read it to choose the completing call")
        complete = (
            f"read_note(path={_move_arg(src_rel)}), then: if id {task_id} still resolves to a "
            "block byte-identical to the moved one, "
            + resume
            + "; if the key resolves once with a different block, "
            + _completing_call(src_rel, "<its current id>", dst_rel, allow_duplicate=True)
            + "; if it is absent, nothing (it was removed or moved), or if its text was "
            f"edited, list_tasks(path={_move_arg(src_rel)}) for its new id and {edited}"
        )
    elif reason == "source_missing":
        dest = holds
        src = (f"a re-read during this call found no task with id {task_id}; this call did not "
               "change it")
        complete = (f"nothing, if it was removed or moved elsewhere; if its text was edited, "
                    f"list_tasks(path={_move_arg(src_rel)}) gives its new id and {edited} "
                    "moves the edited copy beside the earlier one")
    elif reason == "source_changed":
        dest = holds
        src = (f"a re-read during this call found the task's text once with a different block, "
               f"id {current_id}; this call did not remove it, so that version is kept")
        complete = _completing_call(src_rel, current_id or "<its current id>", dst_rel,
                                    allow_duplicate=True)
    elif reason == "source_ambiguous":
        dest = holds
        src = ("a re-read during this call found several tasks with this text; this call "
               "removed none")
        complete = (f"read_note(path={_move_arg(src_rel)}), then "
                    + _completing_call(src_rel, "<key>.<i>of<n>", dst_rel, resume=True)
                    + " naming the copy to remove")
    elif reason == "destination_changed":
        when = "this call wrote it" if dest_published else "this call read it"
        dest = (f"did not hold the moved lines at line {dest_line} when re-read before the "
                f"source write (the note changed, or was gone, after {when})")
        src = unchanged
        complete = (f"{plain}; if that is refused duplicate_task because the copy is still "
                    f"elsewhere in `{D}`, {resume}")
    elif reason == "destination_not_a_task":
        dest = (f"held the moved lines at line {dest_line} when re-read before the source "
                "write, but they no longer read as a task there (for example, they are inside "
                "an unclosed code fence)")
        src = unchanged
        complete = (f"repair `{D}` so the lines read as a task again (for example, close the "
                    f"fence), then {resume}; or, after read_note(path={_move_arg(src_rel)}) "
                    f"confirms the source still holds the task, remove the copy in `{D}` by hand "
                    "with edit_note")
    elif reason == "destination_unverified":
        dest = (f"could not be read to check that it still holds the moved lines ({detail}); "
                "its contents are unverified")
        src = unchanged
        complete = (f"once `{D}` is readable, read_note(path={_move_arg(dst_rel)}): if it holds "
                    f"exactly one byte-identical copy, {resume}; otherwise {plain} (a "
                    f"duplicate_task refusal then names any copy elsewhere in `{D}`)")
    elif reason == "permissions_not_applied":
        dest = holds
        src = (f"this call did not change it: its file permissions could not be applied "
               f"({detail}), so nothing was published")
        complete = f"{resume} once the permission problem is fixed"
    elif reason == "io_failure":
        dest = holds
        src = "unknown: the removal failed part-way; read the note"
        complete = (f"read_note(path={_move_arg(src_rel)}); if it still holds the task, "
                    + resume
                    + "; otherwise the move is complete")
    else:  # the three confirmation markers: refused before the presence check
        dest = written
        src = unchanged
        complete = f"{resume} once the vault assignment is restored"
    if to_hash_supplied and dest_published:
        complete += (" (omit to_expected_hash, or pass the destination's fresh content_hash: "
                     "the one this call sent is stale)")
    lines = [
        f"move_task: the move of task {task_id} from `{P}` to `{D}` did not complete ({reason}).",
        f"destination: {dest}",
        f"source: {src}",
        f"complete with: {complete}",
    ]
    if dest_published and dest_hash is not None:
        lines.append(f"destination content_hash: {dest_hash}")
    lines.append(_index_line("destination", dest_refresh))
    timing.record("move_outcome", f"incomplete:{reason}")
    return BodyOutcome(
        "\n".join(lines),
        refusals.Refusal(
            code=refusals.TASK_MOVE_INCOMPLETE,
            path=_precondition_path(src_rel),
            destination_path=_precondition_path(dst_rel),
            source_id=task_id,
            destination_id=(None if reason in ("destination_changed", "destination_unverified",
                                               "destination_not_a_task")
                            else dest_id),
            reason=reason,
        ),
        disposition="partial",
    )


def _move_read(tool: str, target, path: str, expected_hash: str | None, cap_name: str, cap_bytes: int):
    """One note's read and precondition ladder, exactly as `_run_task_write`
    runs them (D12: a bare id satisfies required mode for the source, and the
    destination is exempt; a supplied hash is still compared)."""
    try:
        data = read_bytes_at(target, max_bytes=cap_bytes, label=path)
    except ValueError as e:
        if err := _precondition_error(
            tool, path, None, expected_hash, cap_name=cap_name,
            cap_bytes=cap_bytes, over_cap=True, enforceable=False,
        ):
            return err
        return _body_refusal(f"Failed to read {path}: {e}", "size_limit")
    except Exception as e:  # noqa: BLE001 - ELOOP and friends: a refusal
        return _body_refusal(f"Failed to read {path}: {e}", "io_failure")
    if err := _precondition_error(
        tool, path, data, expected_hash, cap_name=cap_name, cap_bytes=cap_bytes, enforceable=False,
    ):
        return err
    try:
        return data, data.decode("utf-8")
    except Exception as e:  # noqa: BLE001
        return _body_refusal(f"Failed to read {path}: {e}", "io_failure")


def _move_planner_refusal(tool: str, src_rel: str, dst_rel: str, r) -> BodyOutcome:
    rel = dst_rel if r.note == "destination" else src_rel
    if r.matches:
        r = dataclasses.replace(r, matches=tuple(dataclasses.replace(m, path=rel) for m in r.matches))
    return _task_write_refusal(tool, rel, r)


def _in_excluded_folder(path: str, effective) -> bool:
    """D16: the `folder_prefix_clause` semantics (a plain prefix match)."""
    return any(path.startswith(f) for f in (getattr(effective, "excluded_folders", ()) or ()))


_EXCLUDED_SCOPE_NOTE = (
    "note: the destination is in a folder your default task scope excludes, so default "
    'listings will not show this task; list_tasks(scope="all") will.'
)


def _moved_summary(lines_n: int, tasks_n: int, moved_ids) -> list[str]:
    subs = tasks_n - 1
    out = [f"moved: {lines_n} line{'s' if lines_n != 1 else ''}, {tasks_n} task"
           f"{'s' if tasks_n != 1 else ''}" + (f" ({subs} sub-task{'s' if subs != 1 else ''})" if subs else "")]
    for line, sid in list(moved_ids[1:])[:10]:
        out.append(f"sub-task line {line}: id {sid or 'none'}")
    if subs > 10:
        out.append(f"+{subs - 10} more sub-tasks")
    return out


def _removed_line(removed) -> str:
    t, e = removed
    return f"source: removed line {t + 1}" if e - t == 1 else f"source: removed lines {t + 1}–{e}"


def _block_ids_line(block_ids, src_rel: str) -> str | None:
    if not block_ids:
        return None
    shown = ", ".join("^" + b for b in block_ids)
    return f"block ids moved: {shown} (links to `{_escape_task_path(src_rel)}`#^{block_ids[0]} no longer resolve)"


@_tracked(
    "upstream_move_task",
    ["path", "id", "to_path", "to_section", "dry_run", "allow_duplicate", "resume",
     "expected_hash", "to_expected_hash"],
    transforms={"expected_hash": lambda v: v is not None,
                "to_expected_hash": lambda v: v is not None},
    write_class=True,
    arg_char_caps={"path": MAX_PATH_CHARS, "to_path": MAX_PATH_CHARS, "id": TASK_ID_ARG_MAX_CHARS},
)
async def move_task_impl(
    path: str,
    id: str,
    to_path: str,
    to_section: str | None = None,
    allow_duplicate: bool = False,
    resume: bool = False,
    dry_run: bool = False,
    expected_hash: str | None = None,
    to_expected_hash: str | None = None,
) -> str:
    """Move one top-level task, with its whole continuation block, to another
    note or another place in its note (#430). See `server.move_task`. The
    usage row records the arguments' presence and the outcome, never task
    text (D15)."""
    tool = "move_task"
    if err := _require_write():
        return err
    if err := _task_id_error(tool, id, expected_hash, path):
        return err
    if resume and allow_duplicate:
        return _task_refusal(
            f"{tool}: resume=true (insert nothing, remove the source copy) and "
            "allow_duplicate=true (insert a further copy) cannot be combined. Nothing was written.",
            "invalid_argument", path)
    if resume and to_section is not None:
        return _task_refusal(
            f"{tool}: resume=true inserts nothing, so to_section cannot be given with it. "
            "Nothing was written.", "invalid_argument", path)
    if err := _precondition_syntax_error(tool, expected_hash, path=path):
        return err
    if err := _precondition_syntax_error(tool, to_expected_hash, path=to_path):
        return err.with_prose(err.prose.replace(f"{tool}: expected_hash", f"{tool}: to_expected_hash", 1))
    uid = current_user_id.get()
    effective = await _effective_task_settings(uid)
    args = task_write.MoveArgs(
        id=id, hash_supplied=expected_hash is not None, to_section=to_section,
        allow_duplicate=bool(allow_duplicate), resume=bool(resume),
    )
    try:
        src = open_mutable(path, user_id=uid)
    except ValueError as e:
        return _path_refusal(e)
    with src:
        if err := _leaf_state_error(
            src, path,
            missing=f"Note not found: `{_escape_task_path(path)}`. Nothing was written.",
        ):
            return err
        try:
            dst = open_mutable(to_path, user_id=uid)
        except ValueError as e:
            return _path_refusal(e)
        with dst:
            if err := _leaf_state_error(
                dst, to_path,
                missing=f"Note not found: `{_escape_task_path(to_path)}`. {tool} never creates a "
                "note; use create_note to create it. Nothing was written.",
            ):
                return err
            same = src.rel == dst.rel
            if not same:
                a, b = src.lstat(), dst.lstat()
                if a is not None and b is not None and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
                    return _task_refusal(
                        f"{tool}: `path` and `to_path` name the same file through two different "
                        "paths (a hard link or an aliased folder), so it cannot be moved as if "
                        "it were two notes. Nothing was written.", "invalid_argument", path)
                return await _move_between(
                    tool=tool, uid=uid, src=src, dst=dst, path=path, to_path=to_path, task_id=id,
                    args=args, effective=effective, dry_run=dry_run,
                    expected_hash=expected_hash, to_expected_hash=to_expected_hash,
                )
    # D13: the same note.
    if resume:
        return _task_refusal(
            f"{tool}: `path` and `to_path` name the same note, and a move within one note has "
            "no partial outcome to resume. Nothing was written.", "invalid_argument", path)
    if to_expected_hash is not None and to_expected_hash != expected_hash:
        return _task_refusal(
            f"{tool}: `path` and `to_path` name the same note, so to_expected_hash must be "
            "omitted or equal to expected_hash. Nothing was written.", "invalid_argument", path)

    def describe(plan, rel, _extra, dry_run):
        verb = "Would move" if dry_run else "Moved"
        k, task_id_new = plan.moved_ids[0] if plan.moved_ids else (None, None)
        lines = [f"{verb} task within `{_escape_task_path(rel)}`"]
        if k is not None:
            nl = _plan_line(plan, "task")
            lines.append(f"line {k}: {_one_line(nl.text if nl is not None else '')}")
            if note := _task_rule_note(plan, k, effective):
                lines.append(note)
        lines.append(f"id: {task_id_new or 'none'}")
        t, e = plan.removed
        lines.extend(_moved_summary(e - t, len(plan.moved_ids), plan.moved_ids))
        if plan.renumbered:
            lines.append("ids renumbered: tasks sharing a moved key now carry new .<i>of<n> "
                         f"suffixes in `{_escape_task_path(rel)}`")
        if not dry_run:
            timing.record("move_outcome", "moved_within")
        return lines

    out = await _run_task_write(
        tool=tool, path=path, expected_hash=expected_hash, dry_run=dry_run,
        plan_fn=lambda text: task_write.plan_move_within(text, args, effective),
        describe=describe,
    )
    if not isinstance(out, BodyOutcome) and out.startswith("No changes for "):
        timing.record("move_outcome", "no_change")
    return out


async def _move_between(*, tool, uid, src, dst, path, to_path, task_id, args, effective, dry_run,
                        expected_hash, to_expected_hash):
    """D10 for two notes. Both targets are open and anchored."""
    src_rel, dst_rel = src.rel, dst.rel
    cap_name, cap_bytes = _note_precondition_cap()
    p1 = p2 = 1
    plan = None
    for attempt in range(1, TASK_WRITE_MAX_ATTEMPTS + 1):
        p1 = attempt
        got = _move_read(tool, src, path, expected_hash, cap_name, cap_bytes)
        if isinstance(got, str):
            return got
        src_bytes, src_text = got
        got = _move_read(tool, dst, to_path, to_expected_hash, cap_name, cap_bytes)
        if isinstance(got, str):
            return got
        dst_bytes, dst_text = got
        plan = await asyncio.to_thread(task_write.plan_move, src_text, dst_text, args, effective)
        if isinstance(plan, task_write.TaskWriteRefusal):
            return _move_planner_refusal(tool, src_rel, dst_rel, plan)
        if plan.insert is not None and (err := _note_size_error(plan.insert.new_text)):
            return err
        if err := _note_size_error(plan.removal.new_text):
            return err
        if dry_run:
            timing.record("task_refresh", "skipped")
            timing.record("task_refresh_to", "skipped")
            return _move_dry_run(plan, src_rel, dst_rel, src_text, dst_text, effective)
        if plan.insert is None:
            break  # resume: the destination already holds the block (D9)
        new_d = plan.insert.new_text
        try:
            err, _ = await _confirmed_publication(
                uid, lambda c, t=dst, b=new_d, o=dst_bytes: write_file_at(t, b, expected=o, confirmation=c),
            )
            if err:
                return err
        except vault_fs.PermissionsNotApplied as e:
            # Row 6a: raised before anything was published.
            return _body_refusal(
                f"Failed to write {to_path}: {e}. Neither note was changed.", "io_failure")
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as e:
            if _is_in_call_conflict(e):
                if to_expected_hash is None and attempt < TASK_WRITE_MAX_ATTEMPTS:
                    continue
                if to_expected_hash is None:
                    timing.record("task_write_attempts", f"{attempt}/0")
                    return _concurrent_write_refusal(
                        f"{e} — {attempt} attempts, each re-reading both notes, met a concurrent "
                        "change to the destination. Nothing was written; call again.", to_path)
                return _concurrent_write_refusal(str(e), to_path)
            return _path_refusal(e)
        except OSError as e:
            # Row 6: the rename may or may not have happened.
            timing.record("move_outcome", "uncertain")
            P, D = _escape_task_path(src_rel), _escape_task_path(dst_rel)
            return BodyOutcome(
                f"{tool}: the write of `{D}` failed part-way ({_move_error_text(e)}), so it may "
                f"or may not hold the task. This call did not change `{P}`.\n"
                f"complete with: read_note(path={_move_arg(dst_rel)}); if it holds the moved "
                f"lines, {_completing_call(src_rel, task_id, dst_rel, resume=True)}, "
                f"otherwise {_completing_call(src_rel, task_id, dst_rel)}",
                refusals.Refusal(code="publication_uncertain", path=_precondition_path(dst_rel)),
                disposition="partial",
            )
        break
    else:  # pragma: no cover - every attempt returns, continues or breaks
        raise AssertionError("unreachable")

    dest_line, n = plan.dest_lines
    dest_id = plan.dest_ids[0][1] if plan.dest_ids else None
    dest_published = plan.insert is not None
    dest_refresh = None
    dest_hash = None
    if dest_published:
        new_d_bytes = plan.insert.new_text.encode("utf-8")
        dest_hash = content_hash_for_bytes(new_d_bytes)
        # D10 steps 4–5, before the source removal is attempted.
        dest_refresh = await _refresh_task_rows(uid, dst, new_d_bytes)
        timing.record("task_refresh_to", dest_refresh.usage)
        await _record_note_events(uid, [_content_event("modified", dst_rel, new_d_bytes)])
    else:
        timing.record("task_refresh_to", "skipped")

    def incomplete(reason: str, **kw) -> BodyOutcome:
        if p1 > 1 or p2 > 1:
            timing.record("task_write_attempts", f"{p1}/{p2}")
        timing.record("task_refresh", "skipped")
        return _move_incomplete(
            reason=reason, src_rel=src_rel, dst_rel=dst_rel, task_id=task_id,
            dest_line=dest_line, dest_id=dest_id, expected_hash=expected_hash,
            to_hash_supplied=to_expected_hash is not None, dest_published=dest_published,
            dest_hash=dest_hash, dest_refresh=dest_refresh, **kw,
        )

    removal = plan.removal
    moved = plan.moved
    for attempt in range(1, TASK_WRITE_MAX_ATTEMPTS + 1):
        p2 = attempt

        def publish_source(c, r=removal, o=src_bytes):
            # D10 6(b) then 6(c), synchronously: no suspension point between
            # the presence check and the source write.
            state, detail = _destination_presence(dst, dest_line, moved, cap_bytes)
            if state != "holds":
                raise _DestinationCheckFailed(state, detail)
            return write_file_at(src, r.new_text, expected=o, confirmation=c)

        try:
            err, _ = await _confirmed_publication(uid, publish_source)
        except _DestinationCheckFailed as exc:
            reason = {"changed": "destination_changed",
                      "not_a_task": "destination_not_a_task"}.get(exc.state, "destination_unverified")
            return incomplete(reason, detail=exc.detail)
        except VaultConfirmationUnavailable:
            return incomplete(_CONFIRMATION_UNAVAILABLE_MARKER)
        except UnconfirmedPublication:
            raise
        except vault_fs.PermissionsNotApplied as exc:
            # Row 14a: nothing was published; not retried.
            label = errno.errorcode.get(exc.code, str(exc.code))
            return incomplete("permissions_not_applied", detail=f"{exc.step}: {label}")
        except (ValueError, RuntimeError, vault_fs.VaultFSError) as exc:
            if not _is_in_call_conflict(exc):
                return incomplete("io_failure")
            if expected_hash is not None or attempt >= TASK_WRITE_MAX_ATTEMPTS:
                return incomplete("concurrent_write")
            # Rows 9–12: re-read and re-locate; nothing from the first read is trusted.
            try:
                fresh = read_bytes_at(src, max_bytes=cap_bytes, label=path)
            except FileNotFoundError:
                return incomplete("source_missing")
            except Exception:  # noqa: BLE001
                return incomplete("concurrent_write")
            try:
                fresh_text = fresh.decode("utf-8")
            except UnicodeDecodeError:
                return incomplete("concurrent_write")
            again = await asyncio.to_thread(task_write.plan_relocated_removal, fresh_text, moved)
            if isinstance(again, task_write.TaskWriteRefusal):
                if again.code == refusals.TASK_MOVE_INCOMPLETE and isinstance(again.detail, tuple):
                    return incomplete(again.detail[0], current_id=again.detail[1])
                return incomplete("concurrent_write")
            removal, src_bytes = again, fresh
            continue
        except OSError:
            return incomplete("io_failure")
        if err:
            return incomplete(err.marker)
        break

    if p1 > 1 or p2 > 1:
        timing.record("task_write_attempts", f"{p1}/{p2}")
    new_s_bytes = removal.new_text.encode("utf-8")
    src_refresh = await _refresh_task_rows(uid, src, new_s_bytes)
    timing.record("task_refresh", src_refresh.usage)
    await _record_note_events(uid, [_content_event("modified", src_rel, new_s_bytes)])
    timing.record("move_outcome", "moved" if dest_published else "resumed")
    lines = _move_lines(plan, removal, src_rel, dst_rel, dst_text, effective, dry_run=False)
    if dest_published:
        lines.append(f"destination content_hash: {dest_hash}")
    lines.append(f"source content_hash: {content_hash_for_bytes(new_s_bytes)}")
    lines.append(_index_line("destination", dest_refresh))
    lines.append(_index_line("source", src_refresh))
    return "\n".join(lines)


def _move_lines(plan, removal, src_rel: str, dst_rel: str, dst_text: str, effective, *, dry_run: bool) -> list[str]:
    """The D18 body shared by the success and the dry run."""
    P, D = _escape_task_path(src_rel), _escape_task_path(dst_rel)
    moved = plan.moved
    k = plan.dest_lines[0]
    dest_id = (plan.dest_ids[0][1] if plan.dest_ids else None) or "none"
    if plan.insert is None:
        if dry_run:
            lines = [f"Would resume move: the destination already holds this task at line {k}, id "
                     f"{dest_id}; nothing would be inserted, and the source copy would be removed"]
        else:
            lines = [f"Resumed move: the destination already held this task at line {k}, id "
                     f"{dest_id}; nothing was inserted, and the source copy was removed"]
        rule_plan = SimpleNamespace(new_text=dst_text)
    else:
        verb = "Would move" if dry_run else "Moved"
        lines = [f"{verb} task from `{P}` to `{D}`", f"line {k}: {_one_line(moved.lines[0])}"]
        rule_plan = plan.insert
    if note := _task_rule_note(rule_plan, k, effective):
        lines.append(note)
    if plan.insert is not None:
        lines.append(f"id: {dest_id}")
        lines.extend(_moved_summary(len(moved.lines), len(moved.tasks), plan.dest_ids))
    lines.append(_removed_line(removal.removed))
    renumbered = [f"`{name}`" for name, flag in (
        (P, removal.renumbered), (D, plan.insert is not None and plan.insert.renumbered)) if flag]
    if renumbered:
        lines.append("ids renumbered: tasks sharing a moved key now carry new .<i>of<n> suffixes in "
                     + " and ".join(renumbered))
    if plan.insert is not None and (bl := _block_ids_line(moved.block_ids, src_rel)):
        lines.append(bl)
    if _in_excluded_folder(dst_rel, effective) and not _in_excluded_folder(src_rel, effective):
        lines.append(_EXCLUDED_SCOPE_NOTE)
    return lines


def _move_dry_run(plan, src_rel: str, dst_rel: str, src_text: str, dst_text: str, effective) -> str:
    lines = ["Dry run — nothing was written.",
             *_move_lines(plan, plan.removal, src_rel, dst_rel, dst_text, effective, dry_run=True)]
    if plan.insert is not None:
        lines.append("destination diff:")
        lines.append(_note_diff(_escape_task_path(dst_rel), dst_text, plan.insert.new_text))
    lines.append("source diff:")
    lines.append(_note_diff(_escape_task_path(src_rel), src_text, plan.removal.new_text))
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════════════════
# get_changes (#351, design D6–D7)
# ════════════════════════════════════════════════════════════════════════════
#
# Reads `note_events` under the total owner mapping, in one
# `REPEATABLE READ, READ ONLY` snapshot that also yields the scope's
# `last_seq` and retention watermark: computed from two snapshots, a commit
# between them could move `next_since` past an event the page never held.
# Every note- or user-controlled string is a JSON string literal
# (`change_feed.quote`), so a filename cannot forge a line.

GET_CHANGES_DEFAULT_LIMIT = 50


@_tracked(
    "get_changes",
    ["since", "folder", "kinds", "by", "limit"],
    arg_char_caps={"since": change_feed.MAX_BOUND_CHARS, "folder": MAX_PATH_CHARS},
)
async def get_changes_impl(
    since: str,
    folder: str | None = None,
    kinds: list[str] | None = None,
    by: str = "any",
    limit: int = GET_CHANGES_DEFAULT_LIMIT,
) -> str:
    """The caller's change feed after a cursor or a UTC date/datetime."""
    from sqlalchemy import and_, or_, select
    from src.models.db import NoteEvent, NoteEventScope
    from src.services.filters import _escape_like

    try:
        start = change_feed.parse_since(since)
    except change_feed.BoundError as e:
        return _body_refusal(str(e), "invalid_argument")
    if kinds is not None:
        unknown = [k for k in kinds if k not in change_feed.NOTE_KINDS]
        if unknown:
            return _body_refusal(
                "get_changes: `kinds` must be a subset of "
                f"{', '.join(change_feed.NOTE_KINDS)}; got {str(unknown[0])[:32]!r}.",
                "invalid_argument",
            )
    if by not in change_feed.BY_VALUES:
        return _body_refusal(
            f"get_changes: `by` must be one of {', '.join(change_feed.BY_VALUES)}; "
            f"got {str(by)[:32]!r}.",
            "invalid_argument",
        )
    principal = current_principal.get()
    if by == "me" and principal is None:
        return _body_refusal(
            "get_changes: `by=\"me\"` needs a calling credential, and this call "
            "has none.",
            "invalid_argument",
        )
    limit = _clamp_limit(limit)
    uid = current_user_id.get()
    owner = NoteEvent.user_id.is_(None) if uid is None else NoteEvent.user_id == uid
    scope_owner = (NoteEventScope.user_id.is_(None) if uid is None
                   else NoteEventScope.user_id == uid)

    note_filter = []
    if kinds is not None:
        note_filter.append(NoteEvent.kind.in_(list(kinds)))
    if folder:
        pattern = f"{_escape_like(folder)}%"
        note_filter.append(or_(
            NoteEvent.path.like(pattern, escape="\\"),
            NoteEvent.from_path.like(pattern, escape="\\"),
        ))
    if by == "agents":
        note_filter.append(NoteEvent.source == change_feed.SOURCE_MCP)
    elif by == "human":
        note_filter.append(NoteEvent.source == change_feed.SOURCE_INDEX)
    elif by == "me":
        note_filter.append(and_(
            NoteEvent.source == change_feed.SOURCE_MCP,
            NoteEvent.principal_kind == str(principal[0]),
            NoteEvent.principal_ref == str(principal[1])[:64],
        ))

    async with async_session() as session:
        await session.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        scope = (await session.execute(
            select(NoteEventScope.last_seq, NoteEventScope.pruned_through_seq,
                   NoteEventScope.pruned_at).where(scope_owner)
        )).first()
        last_seq = scope.last_seq if scope else 0
        pruned_through = scope.pruned_through_seq if scope else 0
        pruned_at = scope.pruned_at if scope else None
        if isinstance(start, int) and start > last_seq:
            await session.rollback()
            return _body_refusal(
                f"get_changes: cursor ev:{start} is not from this vault's feed "
                "(it is ahead of every event here — another vault's cursor, "
                "another deployment's, or a restore rolled the feed back). "
                "Start again from a date with `since=\"YYYY-MM-DD\"`.",
                "invalid_argument",
            )
        stmt = select(
            NoteEvent.seq, NoteEvent.occurred_at, NoteEvent.kind, NoteEvent.path,
            NoteEvent.from_path, NoteEvent.source, NoteEvent.tool,
            NoteEvent.actor_kind, NoteEvent.actor_label, NoteEvent.principal_kind,
            NoteEvent.principal_ref, NoteEvent.gap_reason, NoteEvent.gap_count,
            NoteEvent.reason,
        ).where(owner)
        if isinstance(start, int):
            stmt = stmt.where(NoteEvent.seq > start)
        else:
            stmt = stmt.where(NoteEvent.occurred_at >= start)
        if note_filter:
            # `gap` and `reset` say how complete the view is; no filter hides them.
            stmt = stmt.where(or_(
                NoteEvent.kind.in_(change_feed.META_KINDS), and_(*note_filter)
            ))
        stmt = stmt.order_by(NoteEvent.seq).limit(limit + 1)
        rows = (await session.execute(stmt)).all()
        await session.rollback()

    if isinstance(start, int):
        label = f"ev:{start}"
        truncated = start < pruned_through
        floor = start
    else:
        label = change_feed.format_time(start)
        truncated = pruned_through > 0 and (pruned_at is None or start <= pruned_at)
        floor = 0
    page = change_feed.ChangesPage(since_label=label, truncated_history=truncated,
                                   next_since=max(last_seq, floor))
    last = change_feed.fit_lines(
        page, rows, principal, settings.max_read_response_chars, limit
    )
    if page.more:
        page.next_since = last if last is not None else floor
    return change_feed.render_changes(page)
