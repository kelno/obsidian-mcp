"""A small IMAP client over the standard library's `imaplib`, for the mail tools.

Every call of a mail tool opens its own connection, logs in, does its few
commands and logs out, all in one worker thread (`run`), so no wait on the mail
server ever blocks the event loop. `imaplib` is synchronous and leaves the
parsing of answers to its caller: `parse` turns its raw answer into values.

Reads never change an email: folders are opened read-only (EXAMINE), and every
body is fetched with `BODY.PEEK`, which a server must not count as reading. A
bridge that ignores PEEK still marks nothing read on its own (hydroxide: see
docs/architecture/mail.md, "Opening never marks read").
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import imaplib
import logging
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from src.plugins.mail import config

logger = logging.getLogger(__name__)

T = TypeVar("T")


class MailError(Exception):
    """A refusal from the mail layer: its refusal code and the message for the agent."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ── Answers ──────────────────────────────────────────────────────────────


class Literal(bytes):
    """A literal (`{n}` then n bytes) in an answer, kept apart from atoms so `NIL` in a body stays text."""


class Atom(bytes):
    """An atom in an answer (`FLAGS`, `\\Seen`, `BODY[HEADER]`, a number)."""


_SPECIAL = b"()\" \r\n"


def _tokens(chunks: list[bytes | Literal]) -> list[object]:
    """The tokens of an answer whose literals `imaplib` handed over apart: `(`, `)`, Atom, bytes, Literal, None."""
    out: list[object] = []
    for chunk in chunks:
        if isinstance(chunk, Literal):
            out.append(chunk)
            continue
        i, n = 0, len(chunk)
        while i < n:
            c = chunk[i:i + 1]
            if c in (b" ", b"\r", b"\n"):
                i += 1
            elif c in (b"(", b")"):
                out.append(c.decode())
                i += 1
            elif c == b'"':
                i += 1
                text = bytearray()
                while i < n and chunk[i:i + 1] != b'"':
                    if chunk[i:i + 1] == b"\\" and i + 1 < n:
                        i += 1
                    text += chunk[i:i + 1]
                    i += 1
                i += 1
                out.append(bytes(text))
            elif c == b"{" and chunk.rstrip().endswith(b"}") and re.fullmatch(rb"\{\d+\}", chunk[i:].rstrip()):
                # The `{n}` announcing the literal that follows as its own chunk.
                i = n
            else:
                start = i
                depth = 0
                while i < n:
                    ch = chunk[i:i + 1]
                    if ch == b"[":
                        depth += 1
                    elif ch == b"]":
                        depth -= 1
                    elif depth == 0 and ch in (b"(", b")", b" ", b"\r", b"\n"):
                        break
                    i += 1
                atom = chunk[start:i]
                out.append(None if atom.upper() == b"NIL" else Atom(atom))
    return out


def _chunks(data: list) -> list[bytes | Literal]:
    """`imaplib`'s answer data, its `(prefix, literal)` pairs flattened in order."""
    out: list[bytes | Literal] = []
    for item in data:
        if isinstance(item, tuple):
            out.append(item[0])
            out.append(Literal(item[1]))
        elif isinstance(item, bytes):
            out.append(item)
    return out


def parse(data: list) -> list[object]:
    """Every value of an answer in order: a parenthesised list becomes a Python list."""
    tokens = _tokens(_chunks(data))
    pos = 0

    def value():
        nonlocal pos
        token = tokens[pos]
        pos += 1
        if token == "(":
            items = []
            while pos < len(tokens) and tokens[pos] != ")":
                items.append(value())
            pos += 1
            return items
        return token

    values = []
    while pos < len(tokens):
        if tokens[pos] == ")":   # an unbalanced closer, from a truncated answer: skipped
            pos += 1
            continue
        values.append(value())
    return values


def text(value: object) -> str:
    """An answer's string, atom or literal as text (UTF-8, undecodable bytes replaced); None as ""."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


@dataclass
class Fetched:
    """One message of a FETCH answer: its items by name (`UID`, `FLAGS`, `BODY[1]`…), names upper-cased."""

    items: dict[str, object]

    @property
    def uid(self) -> int:
        return int(text(self.items.get("UID")) or 0)

    @property
    def flags(self) -> set[str]:
        return {text(f) for f in (self.items.get("FLAGS") or [])}

    def body(self, section: str) -> bytes | None:
        """The body section answered for `section` (as asked, without PEEK), or None."""
        wanted = _section_key(section)
        for key, value in self.items.items():
            if key.startswith("BODY[") and _section_key(key[len("BODY"):]) == wanted:
                return bytes(value) if value is not None else b""
        return None


def _section_key(section: str) -> str:
    """`[HEADER.FIELDS (From Subject)]` and `[HEADER.FIELDS (FROM SUBJECT)]<0>` alike: the bracket, upper-cased,
    spaces collapsed, without a partial range."""
    inner = section[section.find("[") + 1: section.rfind("]")]
    return " ".join(inner.upper().split())


def fetched(data: list) -> list[Fetched]:
    """The messages of a FETCH answer, each `<seq> (<name> <value> …)`."""
    out = []
    values = parse(data)
    for i, value in enumerate(values):
        if isinstance(value, list) and i > 0 and isinstance(values[i - 1], bytes):
            items = {}
            for k in range(0, len(value) - 1, 2):
                items[text(value[k]).upper()] = value[k + 1]
            out.append(Fetched(items))
    return out


# ── Mailbox names (RFC 3501 §5.1.3, modified UTF-7) ─────────────────────


def encode_mailbox(name: str) -> str:
    """A folder name as IMAP spells it: printable ASCII as is, `&` as `&-`, the rest as modified base64."""
    out, run = [], []

    def flush():
        if run:
            raw = "".join(run).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            run.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            run.append(ch)
    flush()
    return "".join(out)


def decode_mailbox(name: str) -> str:
    """The inverse of `encode_mailbox`; a name that is not valid modified UTF-7 is returned as is."""

    def piece(match: re.Match) -> str:
        body = match.group(1)
        if not body:
            return "&"
        raw = body.replace(",", "/")
        try:
            return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return match.group(0)

    return re.sub(r"&([A-Za-z0-9+,]*)-", piece, name)


def quote(value: str) -> str:
    """A quoted string for a command (`imaplib` sends its arguments as they are). A control character would let the
    value end the command line, so it is refused: callers send such a value as a literal (`search`)."""
    if any(ch < " " or ch == "\x7f" for ch in value):
        raise ValueError("a control character cannot go in a quoted IMAP string")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ── The session ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Folder:
    """A folder as the server lists it: its name, delimiter, and attributes (`\\Drafts`, `\\Trash`…)."""

    name: str
    attributes: frozenset[str]

    def has(self, attribute: str) -> bool:
        return attribute.casefold() in {a.casefold() for a in self.attributes}

    @property
    def selectable(self) -> bool:
        return not self.has("\\Noselect") and not self.has("\\NonExistent")


@dataclass(frozen=True)
class Opened:
    """A folder opened for the rest of the session: its name, UIDVALIDITY, and whether changes are allowed."""

    name: str
    uidvalidity: int
    writable: bool


_APPENDUID = re.compile(rb"\[APPENDUID (\d+) (\d+)\]", re.IGNORECASE)


class Session:
    """One logged-in IMAP connection, for the commands of one tool call. Synchronous: used inside `run`."""

    def __init__(self, cfg: config.MailSettings, account: config.Account, deadline: float):
        self._cfg = cfg
        self._account = account
        self._deadline = deadline
        self.opened: Opened | None = None
        self._imap = self._connect()

    def _connect(self) -> imaplib.IMAP4:
        host, port, timeout = self._cfg.imap_host.strip(), self._cfg.imap_port, self._remaining()
        try:
            if self._cfg.security == "tls":
                imap = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=timeout)
            else:
                imap = imaplib.IMAP4(host, port, timeout=timeout)
                if self._cfg.security == "starttls":
                    imap.starttls(ssl_context=ssl.create_default_context())
        except (OSError, imaplib.IMAP4.error) as exc:
            raise MailError("mail_unavailable", f"The mail server ({host}:{port}) could not be reached: "
                            f"{type(exc).__name__}. Try again later, and tell the owner if it lasts.") from exc
        try:
            imap.login(self._account.login, self._account.password.get_secret_value())
        except imaplib.IMAP4.abort as exc:
            raise MailError("mail_unavailable", "The mail server closed the connection during the login. Try again "
                            "later.") from exc
        except imaplib.IMAP4.error as exc:
            # The server's own words may name the login, never the password: not echoed all the same.
            raise MailError("mail_not_configured", f"The mail server refused the login of the account "
                            f"{self._account.login!r}, so its password in MAIL_ACCOUNTS is wrong or no longer valid "
                            "(a bridge gives a new one after each new sign-in). Tell the owner; nothing was read or "
                            "written.") from exc
        # A server may announce more once logged in (UIDPLUS, MOVE); `imaplib` keeps only what it heard before.
        try:
            typ, data = imap.capability()
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailError("mail_unavailable", f"The connection to the mail server broke after the login "
                            f"({type(exc).__name__}). Try again later.") from exc
        if typ == "OK" and data and data[-1]:
            imap.capabilities = tuple(text(data[-1]).upper().split())
        return imap

    def _remaining(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise MailError("mail_unavailable", f"The mail server took longer than {self._cfg.timeout_seconds:g} s, so "
                            "the call stopped. A change asked for may still have been made: look before trying again.")
        return left

    def _call(self, what: str, fn: Callable[[], tuple]) -> list:
        """Run one command; its answer's data, or a `MailError` for a NO, a BAD or a broken connection."""
        sock = getattr(self._imap, "sock", None)
        if sock is not None:
            sock.settimeout(self._remaining())
        try:
            typ, data = fn()
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise MailError("mail_unavailable", f"The connection to the mail server broke during {what} "
                            f"({type(exc).__name__}). Try again later; a change asked for may still have been made, "
                            "so look before trying again.") from exc
        except imaplib.IMAP4.error as exc:
            raise MailError("mail_unavailable", f"The mail server refused {what}: {exc}") from exc
        if typ != "OK":
            raise MailError("mail_unavailable", f"The mail server refused {what}: {text(data[0]) if data else typ}")
        return data

    def close(self) -> None:
        try:
            self._imap.logout()
        except (imaplib.IMAP4.error, OSError):
            logger.debug("mail: logout failed; the connection is dropped", exc_info=True)

    # Folders

    def folders(self) -> list[Folder]:
        data = self._call("listing the folders", lambda: self._imap.list())
        out = []
        for line in data:
            if line is None:
                continue
            values = parse([line])
            if len(values) < 3 or not isinstance(values[0], list):
                continue
            out.append(Folder(decode_mailbox(text(values[2])), frozenset(text(a) for a in values[0])))
        return out

    def status(self, folder: str) -> dict[str, int]:
        data = self._call(f"counting {folder!r}", lambda: self._imap.status(
            quote(encode_mailbox(folder)), "(MESSAGES UNSEEN UIDVALIDITY)"))
        values = parse(data)
        items = next((v for v in values if isinstance(v, list)), [])
        return {text(items[k]).upper(): int(text(items[k + 1])) for k in range(0, len(items) - 1, 2)}

    def open(self, folder: str, *, writable: bool = False) -> Opened:
        """Open `folder` (EXAMINE, or SELECT when `writable`), unless it already is."""
        if self.opened and self.opened.name == folder and (self.opened.writable or not writable):
            return self.opened
        self._call(f"opening {folder!r}", lambda: self._imap.select(quote(encode_mailbox(folder)),
                                                                     readonly=not writable))
        codes = self._imap.untagged_responses.get("UIDVALIDITY") or [b"0"]
        self.opened = Opened(folder, int(text(codes[-1]) or 0), writable)
        return self.opened

    # Messages of the opened folder

    def search(self, criteria: list[str], literal: str | None = None) -> list[int]:
        """`UID SEARCH` with `criteria`, plus one UTF-8 criterion whose value goes as a literal (`literal`): the last
        criterion then names the field it searches, as in `["FROM"]` with literal "Hélène"."""
        if literal is not None:
            self._imap.literal = literal.encode("utf-8")
            args = ["CHARSET", "UTF-8", *criteria]
        else:
            args = criteria or ["ALL"]
        data = self._call("a search", lambda: self._imap.uid("SEARCH", *args))
        return sorted({int(n) for line in data if line for n in text(line).split()})

    def fetch(self, uids: list[int], items: str) -> list[Fetched]:
        """The emails among `uids` that are there, with `items`. Only those asked for: `imaplib` also hands back the
        FETCH lines a server sends unasked when another client changes a flag (hydroxide's carry no UID), and an
        email in them was not named by the caller."""
        if not uids:
            return []
        asked = set(uids)
        # One entry per email, its lines merged: an unasked flag update may also name an email asked for.
        by_uid: dict[int, Fetched] = {}
        # In groups, so a command line stays short whatever the UIDs.
        for start in range(0, len(uids), 500):
            group = ",".join(str(u) for u in uids[start:start + 500])
            data = self._call("reading emails", lambda group=group: self._imap.uid("FETCH", group, items))
            for f in fetched(data):
                if f.uid in asked:
                    by_uid.setdefault(f.uid, Fetched({})).items.update(f.items)
        return list(by_uid.values())

    def store(self, uids: list[int], change: str, flags: str) -> None:
        self._call("changing flags", lambda: self._imap.uid("STORE", ",".join(map(str, uids)), change, flags))

    def has(self, capability: str) -> bool:
        return capability.upper() in {c.upper() for c in self._imap.capabilities}

    def expunge(self, uids: list[int]) -> None:
        """Remove exactly `uids` from the opened folder (UIDPLUS's UID EXPUNGE): what a mail app does with a draft it
        sent or replaced. hydroxide moves them to Trash; a plain IMAP server removes them for good."""
        self.store(uids, "+FLAGS.SILENT", "(\\Deleted)")
        self._call("removing emails", lambda: self._imap.uid("EXPUNGE", ",".join(map(str, uids))))

    def move(self, uids: list[int], folder: str) -> None:
        self._call(f"moving to {folder!r}", lambda: self._imap.uid("MOVE", ",".join(map(str, uids)),
                                                                   quote(encode_mailbox(folder))))

    def append(self, folder: str, flags: str, message: bytes) -> tuple[int, int] | None:
        """Add `message` to `folder`; `(UIDVALIDITY, UID)` when the server says them (UIDPLUS), else None."""
        data = self._call(f"saving into {folder!r}", lambda: self._imap.append(
            quote(encode_mailbox(folder)), flags, imaplib.Time2Internaldate(time.time()), message))
        match = _APPENDUID.search(b" ".join(d for d in data if isinstance(d, bytes)))
        return (int(match.group(1)), int(match.group(2))) if match else None


def imap_date(day: dt.date) -> str:
    """A date as SEARCH takes it: `1-Feb-2026`."""
    return f"{day.day}-{('Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec')[day.month - 1]}-{day.year}"


def internal_date(value: object) -> dt.datetime | None:
    """An INTERNALDATE (`"17-Jul-1996 02:44:25 -0700"`) as an aware time, or None."""
    try:
        return dt.datetime.strptime(text(value), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


# ── Running a session off the event loop ────────────────────────────────


async def run(cfg: config.MailSettings, account: config.Account, work: Callable[[Session], T]) -> T:
    """Log in to `account`, run `work` with the session in a worker thread, log out.

    The call's deadline (`MAIL_TIMEOUT_SECONDS`) bounds the connection, the login and every command together.

    Raises:
        MailError: the server could not be reached, refused the login or a command, or took too long.
    """
    deadline = time.monotonic() + cfg.timeout_seconds

    def in_thread() -> T:
        session = Session(cfg, account, deadline)
        try:
            return work(session)
        finally:
            session.close()

    try:
        # A little past the deadline: the thread's own socket timeouts end it first, with a clearer refusal.
        return await asyncio.wait_for(asyncio.to_thread(in_thread), cfg.timeout_seconds + 5)
    except (TimeoutError, socket.timeout) as exc:
        raise MailError("mail_unavailable", f"The mail server took longer than {cfg.timeout_seconds:g} s, so the call "
                        "stopped. A change asked for may still have been made: look before trying again.") from exc
