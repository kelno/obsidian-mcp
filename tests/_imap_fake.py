"""A stand-in mail server for the `mail` plugin's tests: IMAP and SMTP on localhost, shaped on hydroxide.

It speaks enough IMAP4rev1 (with MOVE and UIDPLUS) and SMTP for the plugin's
own client to run unchanged over real sockets, and behaves as hydroxide does
where the plugin depends on it (read from hydroxide's `imap/` and `smtp/`):

- folders: hydroxide's system folders with their special-use attributes;
  All Mail holds every email, Spam and Trash included, as Proton's All Mail
  label does (its count is the sum of the other folders' on the live server);
- each email is served as hydroxide builds it: a `multipart/mixed` of the
  text (part 1, quoted-printable UTF-8) and the attachments (base64), under
  headers rebuilt from Proton's metadata (From, To, Cc, Bcc, Reply-To,
  Subject, Date, Message-Id), plus In-Reply-To and References for a draft
  that was saved with them; its BODYSTRUCTURE calls the text of an email
  without attachments `text/html`, whatever it is, while the part's own
  header (`BODY[1.MIME]`) gives its true type;
- SEARCH compares dates rounded to the nearest UTC midnight, and headers
  (FROM, SUBJECT, HEADER <field>) as substrings in any case, of their decoded values (hydroxide compared the
  encoded ones, so an accented name or subject matched nothing, until the
  fork's change of 2026-12-11); a body search matches nothing (Proton keeps
  bodies encrypted); OR joins two criteria;
- APPEND is accepted into Drafts only;
- EXPUNGE moves to Trash (deletes for good only in Trash); MOVE gives no
  COPYUID;
- SMTP sends: the email lands in Sent.

It also records what the plugin did that a test checks: every FETCH of a
body without PEEK (which a standard server counts as reading), every login.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import email
import email.policy
import email.utils
import itertools
import quopri
import re
import socketserver
import threading
from dataclasses import dataclass, field

PASSWORDS = {"owner@proton.me": "bridge-secret-1", "work": "bridge-secret-2"}

FOLDERS = [("INBOX", ()), ("All Mail", ("\\All",)), ("Archive", ("\\Archive",)), ("Drafts", ("\\Drafts",)),
           ("Starred", ("\\Flagged",)), ("Spam", ("\\Junk",)), ("Sent", ("\\Sent",)), ("Trash", ("\\Trash",)),
           ("Folders/Factures été", ())]
VIRTUAL = ("All Mail", "Starred")


@dataclass
class Mail:
    """One email as Proton holds it, for one account."""

    folder: str
    sender: str
    to: list[str]
    subject: str
    text: str
    when: dt.datetime
    mime: str = "text/plain"
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    reply_to: list[str] = field(default_factory=list)
    attachments: list[tuple[str, str, bytes]] = field(default_factory=list)
    flags: set[str] = field(default_factory=set)
    message_id: str = ""
    in_reply_to: str = ""
    references: str = ""
    uid: int = 0


class Store:
    """Every account's emails, and what the plugin did."""

    def __init__(self):
        self.lock = threading.RLock()
        self.mails: dict[str, list[Mail]] = {login: [] for login in PASSWORDS}
        self.uids = itertools.count(1)
        self.validity = {name: 1000 + i for i, (name, _a) in enumerate(FOLDERS)}
        self.unpeeked_fetches: list[str] = []
        self.logins: list[str] = []
        self.sent: list[tuple[str, list[str], bytes]] = []   # (login, recipients, data) received over SMTP
        self.body_fetches = 0
        self.unasked: list[str] = []   # untagged lines sent before each FETCH answer, as from another client

    def add(self, login: str, mail: Mail) -> Mail:
        with self.lock:
            mail.uid = next(self.uids)
            if not mail.message_id:
                mail.message_id = f"<{mail.uid}@example.org>"
            self.mails[login].append(mail)
            return mail

    def in_folder(self, login: str, folder: str) -> list[Mail]:
        with self.lock:
            if folder == "All Mail":
                return list(self.mails[login])
            if folder == "Starred":
                return [m for m in self.mails[login] if "\\Flagged" in m.flags]
            return [m for m in self.mails[login] if m.folder == folder]

    def find(self, login: str, uid: int) -> Mail | None:
        return next((m for m in self.mails[login] if m.uid == uid), None)


# ── How hydroxide serves an email ───────────────────────────────────────


def _address_list(values: list[str]) -> str:
    return ", ".join(values)


def header_block(mail: Mail) -> bytes:
    fields = [("Content-Type", f'multipart/mixed; boundary="b{mail.uid}"'),
              ("Date", email.utils.format_datetime(mail.when)), ("Subject", mail.subject), ("From", mail.sender)]
    for name, values in (("Reply-To", mail.reply_to), ("To", mail.to), ("Cc", mail.cc), ("Bcc", mail.bcc)):
        if values:
            fields.append((name, _address_list(values)))
    if mail.in_reply_to:
        fields.append(("In-Reply-To", mail.in_reply_to))
    if mail.references:
        fields.append(("References", mail.references))
    fields.append(("Message-Id", mail.message_id))
    # `fold_binary` encodes non-ASCII names and subjects as RFC 2047 encoded words, as hydroxide's go-message does,
    # and, with lines up to 998, leaves a long Message-ID whole on its line, as go-message does too.
    policy = email.policy.SMTP.clone(max_line_length=998)
    return b"".join(policy.fold_binary(name, value) for name, value in fields) + b"\r\n"


def _part_one(mail: Mail) -> bytes:
    return quopri.encodestring(mail.text.encode("utf-8").replace(b"\n", b"\r\n"))


def _part(mail: Mail, n: int) -> bytes:
    if n == 1:
        return _part_one(mail)
    return base64.encodebytes(mail.attachments[n - 2][2]).replace(b"\n", b"\r\n")


def whole(mail: Mail) -> bytes:
    boundary = f"b{mail.uid}".encode()
    out = header_block(mail)
    kind = mail.mime.encode()
    out += b"--" + boundary + b"\r\nContent-Type: " + kind + b"; charset=utf-8\r\nContent-Transfer-Encoding: " \
        b"quoted-printable\r\n\r\n" + _part_one(mail) + b"\r\n"
    for name, mime, _data in mail.attachments:
        out += (b"--" + boundary + b"\r\nContent-Type: " + mime.encode() + b"\r\nContent-Transfer-Encoding: base64"
                b"\r\nContent-Disposition: attachment; filename=\"" + name.encode() + b"\"\r\n\r\n")
        out += _part(mail, 2 + [a[0] for a in mail.attachments].index(name)) + b"\r\n"
    return out + b"--" + boundary + b"--\r\n"


def _q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def part_header(mail: Mail, n: int) -> bytes:
    """Part `n`'s own MIME header (`BODY[n.MIME]`), built from the full email as hydroxide does."""
    if n == 1:
        return (f"Content-Type: {mail.mime}; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n"
                .encode())
    name, mime, _data = mail.attachments[n - 2]
    return (f'Content-Type: {mime}\r\nContent-Transfer-Encoding: base64\r\nContent-Disposition: attachment; '
            f'filename="{name}"\r\n\r\n').encode()


def bodystructure(mail: Mail) -> str:
    # hydroxide's cached copy of an email has no MIME type, so without attachments (when it doesn't fetch the full
    # email) it calls the text `text/html` whatever it is; the part's own header (`part_header`) is right.
    kind, sub = mail.mime.split("/") if mail.attachments else ("text", "html")
    text = _part_one(mail)
    parts = [f'({_q(kind)} {_q(sub)} NIL NIL NIL "quoted-printable" {len(text)} {text.count(b"\n") + 1} NIL '
             f'("inline" NIL) NIL NIL)']
    for name, mime, data in mail.attachments:
        a_kind, a_sub = mime.split("/")
        size = len(data)   # hydroxide gives the file's own size (att.Size), not the encoded part's
        lines = f" {size // 76 + 1}" if a_kind == "text" else ""
        parts.append(f'({_q(a_kind)} {_q(a_sub)} NIL NIL NIL "base64" {size}{lines} NIL '
                     f'("attachment" ("filename" {_q(name)})) NIL NIL)')
    return "(" + "".join(parts) + f' "mixed" ("boundary" "b{mail.uid}") NIL NIL NIL)'


def _internal(when: dt.datetime) -> str:
    return when.strftime("%d-%b-%Y %H:%M:%S %z")


# ── Command parsing ─────────────────────────────────────────────────────


def _tokens(line: bytes, literals: list[bytes]) -> list:
    """A command's arguments: atoms (str, brackets kept whole), quoted strings (str), literals (bytes), lists."""
    out: list = []
    stack = [out]
    i, n = 0, len(line)
    lit = iter(literals)
    while i < n:
        c = line[i:i + 1]
        if c == b" ":
            i += 1
        elif c == b"(":
            stack.append([])
            i += 1
        elif c == b")":
            done = stack.pop()
            stack[-1].append(done)
            i += 1
        elif c == b'"':
            i += 1
            buf = bytearray()
            while line[i:i + 1] != b'"':
                if line[i:i + 1] == b"\\":
                    i += 1
                buf += line[i:i + 1]
                i += 1
            i += 1
            stack[-1].append(buf.decode("utf-8"))
        elif c == b"{":
            j = line.index(b"}", i)
            i = j + 1
            stack[-1].append(next(lit))
        else:
            j, depth = i, 0
            while j < n:
                ch = line[j:j + 1]
                if ch == b"[":
                    depth += 1
                elif ch == b"]":
                    depth -= 1
                elif depth == 0 and ch in (b" ", b"(", b")"):
                    break
                j += 1
            stack[-1].append(line[i:j].decode("utf-8"))
            i = j
    return out


def _uids(spec: str, mails: list[Mail]) -> list[Mail]:
    wanted: set[int] = set()
    top = max((m.uid for m in mails), default=0)
    for piece in spec.split(","):
        if ":" in piece:
            a, b = piece.split(":")
            lo, hi = int(a), (top if b == "*" else int(b))
            wanted |= set(range(min(lo, hi), max(lo, hi) + 1))
        else:
            wanted.add(int(piece))
    return [m for m in mails if m.uid in wanted]


def _date(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, "%d-%b-%Y").replace(tzinfo=dt.timezone.utc)


def _rounded(when: dt.datetime) -> dt.datetime:
    """hydroxide's `msg.Time.Round(24 * time.Hour)`: to the nearest UTC midnight."""
    utc = when.astimezone(dt.timezone.utc)
    midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + dt.timedelta(days=1) if utc - midnight >= dt.timedelta(hours=12) else midnight


def _header_values(mail: Mail, name: str) -> list[str]:
    parsed = email.message_from_bytes(header_block(mail), policy=email.policy.default)
    return [str(v) for v in parsed.get_all(name) or []]


def _matches(mail: Mail, args: list) -> bool:
    """Whether `mail` meets every criterion in `args` (SEARCH's arguments, ANDed)."""
    at = 0

    def text(value) -> str:
        return value.decode("utf-8") if isinstance(value, bytes) else value

    def one() -> bool:
        nonlocal at
        key = text(args[at]).upper()
        at += 1
        if key == "ALL":
            return True
        if key == "CHARSET":
            at += 1
            return True
        if key == "UNSEEN":
            return "\\Seen" not in mail.flags
        if key == "FLAGGED":
            return "\\Flagged" in mail.flags
        if key == "OR":
            first = one()
            second = one()
            return first or second
        if key == "HEADER":
            name, value = text(args[at]), text(args[at + 1])
            at += 2
            return any(value.casefold() in v.casefold() for v in _header_values(mail, name))
        value = text(args[at])
        at += 1
        if key == "SINCE":
            return _rounded(mail.when) > _date(value)
        if key == "BEFORE":
            return _rounded(mail.when) < _date(value)
        if key == "FROM":
            return value.casefold() in mail.sender.casefold()
        if key == "SUBJECT":
            return value.casefold() in mail.subject.casefold()
        if key in ("BODY", "TEXT"):
            return False
        raise ValueError(f"the stand-in server does not know the search key {key}")

    ok = True
    while at < len(args):
        ok = one() and ok
    return ok


# ── The IMAP server ─────────────────────────────────────────────────────


class _Imap(socketserver.StreamRequestHandler):
    store: Store

    def setup(self):
        super().setup()
        self.login: str | None = None
        self.folder: str | None = None
        self.readonly = True

    def send(self, data: bytes | str):
        self.wfile.write(data.encode("utf-8") if isinstance(data, str) else data)

    def read_command(self) -> tuple[bytes, list[bytes]] | None:
        line = self.rfile.readline()
        if not line:
            return None
        literals = []
        while True:
            m = re.search(rb"\{(\d+)\}\r\n$", line)
            if not m:
                return line.rstrip(b"\r\n"), literals
            self.send("+ go ahead\r\n")
            literals.append(self.rfile.read(int(m.group(1))))
            line = line[:m.start()] + b"{}" + self.rfile.readline()

    def handle(self):
        self.send("* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] hydroxide stand-in ready\r\n")
        while True:
            got = self.read_command()
            if got is None:
                return
            line, literals = got
            tag, _, rest = line.partition(b" ")
            cmd, _, rest = rest.partition(b" ")
            command = cmd.decode().upper()
            args = _tokens(rest, literals)
            if command == "UID":
                command = "UID " + args[0].upper()
                args = args[1:]
            with self.store.lock:
                reply = self.dispatch(command, args)
            if reply is None:
                self.send(f"{tag.decode()} OK done\r\n")
                if command == "LOGOUT":
                    return
            else:
                self.send(f"{tag.decode()} {reply}\r\n")

    def dispatch(self, command: str, args: list) -> str | None:
        store = self.store
        if command == "CAPABILITY":
            caps = "IMAP4rev1 MOVE UIDPLUS" if self.login else "IMAP4rev1 AUTH=PLAIN"
            self.send(f"* CAPABILITY {caps}\r\n")
            return None
        if command == "LOGOUT":
            self.send("* BYE\r\n")
            return None
        if command == "LOGIN":
            user, password = args
            if PASSWORDS.get(user) != password:
                return "NO invalid username or password"
            self.login = user
            store.logins.append(user)
            return None
        if self.login is None:
            return "BAD log in first"
        if command == "LIST":
            for name, attrs in FOLDERS:
                self.send(f'* LIST ({" ".join(("\\HasNoChildren",) + attrs)}) "/" {_q(_encode(name))}\r\n')
            return None
        if command == "STATUS":
            name = _decode(args[0])
            mails = store.in_folder(self.login, name)
            unseen = sum(1 for m in mails if "\\Seen" not in m.flags)
            self.send(f"* STATUS {_q(args[0])} (MESSAGES {len(mails)} UNSEEN {unseen} "
                      f"UIDVALIDITY {store.validity[name]})\r\n")
            return None
        if command in ("SELECT", "EXAMINE"):
            name = _decode(args[0])
            if name not in store.validity:
                return "NO no such mailbox"
            self.folder, self.readonly = name, command == "EXAMINE"
            self.send(f"* {len(store.in_folder(self.login, name))} EXISTS\r\n")
            self.send(f"* OK [UIDVALIDITY {store.validity[name]}] UIDs valid\r\n")
            return f"OK [{'READ-ONLY' if self.readonly else 'READ-WRITE'}] opened"
        if command == "APPEND":
            name = _decode(args[0])
            data = args[-1]
            if name != "Drafts":
                return "NO cannot create messages outside the Drafts and Sent mailboxes"
            mail = _from_bytes(data, "Drafts", {"\\Draft", "\\Seen"})
            store.add(self.login, mail)
            return f"OK [APPENDUID {store.validity['Drafts']} {mail.uid}] APPEND completed"
        if self.folder is None:
            return "BAD select a mailbox first"
        mails = store.in_folder(self.login, self.folder)
        if command == "UID SEARCH":
            found = [m.uid for m in mails if _matches(m, args)]
            self.send("* SEARCH" + "".join(f" {u}" for u in found) + "\r\n")
            return None
        if command == "UID FETCH":
            items = args[1] if isinstance(args[1], list) else [args[1]]
            # Updates another client caused, sent unasked before the answer (a test sets them).
            for line in store.unasked:
                self.send(line.encode() + b"\r\n")
            for seq, mail in enumerate(_uids(args[0], mails), start=1):
                self.send(f"* {seq} FETCH (".encode() + self.fetch_items(mail, items) + b")\r\n")
            return None
        if self.readonly:
            return "NO mailbox is read-only"
        if command == "UID STORE":
            targets = _uids(args[0], mails)
            change, flags = args[1].upper(), set(args[2] if isinstance(args[2], list) else [args[2]])
            for seq, mail in enumerate(targets, start=1):
                if change.startswith("+"):
                    mail.flags |= flags
                elif change.startswith("-"):
                    mail.flags -= flags
                if not change.endswith(".SILENT"):
                    self.send(f"* {seq} FETCH (UID {mail.uid} FLAGS ({' '.join(sorted(mail.flags))}))\r\n")
            return None
        if command == "UID MOVE":
            dest = _decode(args[1])
            if dest not in store.validity:
                return "NO no such mailbox"
            for mail in _uids(args[0], mails):
                if self.folder in VIRTUAL:
                    return "NO hydroxide would unlabel a virtual folder"
                mail.folder = dest
                mail.uid = next(store.uids)
            return None
        if command == "UID EXPUNGE":
            for mail in _uids(args[0], mails):
                if "\\Deleted" not in mail.flags:
                    continue
                mail.flags.discard("\\Deleted")
                if self.folder == "Trash":
                    store.mails[self.login].remove(mail)
                else:
                    mail.folder = "Trash"
                    mail.uid = next(store.uids)
            return None
        return f"BAD unknown command {command}"

    def fetch_items(self, mail: Mail, items: list) -> bytes:
        out: list[str] = []
        literal_parts: list[tuple[str, bytes]] = []
        for item in items:
            name = item.upper()
            if name == "UID":
                out.append(f"UID {mail.uid}")
            elif name == "FLAGS":
                out.append(f"FLAGS ({' '.join(sorted(mail.flags))})")
            elif name == "INTERNALDATE":
                out.append(f'INTERNALDATE "{_internal(mail.when)}"')
            elif name == "BODYSTRUCTURE":
                out.append("BODYSTRUCTURE " + bodystructure(mail))
            elif name.startswith("BODY"):
                peek = name.startswith("BODY.PEEK")
                section = name[name.index("[") + 1:name.rindex("]")]
                if not peek:
                    self.store.unpeeked_fetches.append(f"{mail.uid}:{section}")
                if section == "":
                    data = whole(mail)
                    self.store.body_fetches += 1
                elif section == "HEADER":
                    data = header_block(mail)
                elif section.startswith("HEADER.FIELDS"):
                    wanted = {f.upper() for f in section[section.index("(") + 1:-1].split()}
                    lines = [ln for ln in header_block(mail).split(b"\r\n")
                             if ln and ln.split(b":")[0].decode().upper() in wanted]
                    data = b"\r\n".join(lines) + b"\r\n\r\n"
                elif section.endswith(".MIME"):
                    data = part_header(mail, int(section[:-len(".MIME")]))
                else:
                    data = _part(mail, int(section))
                    self.store.body_fetches += 1
                key = "BODY[" + section + "]"
                literal_parts.append((key, data))
        # Literals are written inline: `BODY[...] {n}\r\n<bytes>`, their bytes exactly as counted.
        pieces = [item.encode() for item in out]
        pieces += [f"{key} {{{len(data)}}}\r\n".encode() + data for key, data in literal_parts]
        return b" ".join(pieces)


def _encode(name: str) -> str:
    from src.plugins.mail.imap import encode_mailbox
    return encode_mailbox(name)


def _decode(value) -> str:
    from src.plugins.mail.imap import decode_mailbox
    return decode_mailbox(value.decode("utf-8") if isinstance(value, bytes) else value)


def raw_msg_ids(data: bytes, name: str) -> str:
    """Header `name`'s Message-IDs as go-message reads them for hydroxide (`MsgIDList`): the raw value, unfolded,
    must be `<…>` tokens; an RFC 2047 encoded word is not decoded and fails, giving none."""
    raw = email.message_from_bytes(data, policy=email.policy.compat32).get(name)
    if raw is None:
        return ""
    value = " ".join(str(raw).split())
    return value if re.fullmatch(r"(<[^<>\s]+>\s*)+", value) else ""


def _from_bytes(data: bytes, folder: str, flags: set[str]) -> Mail:
    """An email as hydroxide keeps one it was given (APPEND, SMTP): its headers, its first text part, attachments."""
    parsed = email.message_from_bytes(data, policy=email.policy.default)
    body = parsed.get_body(preferencelist=("plain", "html"))
    attachments = [(a.get_filename() or "file", a.get_content_type(), a.get_payload(decode=True) or b"")
                   for a in parsed.iter_attachments()]

    def addresses(name):
        header = parsed.get(name)
        return [str(a) for a in header.addresses] if header is not None else []

    return Mail(folder=folder, sender=str(parsed.get("From", "")), to=addresses("To"), cc=addresses("Cc"),
                bcc=addresses("Bcc"), subject=str(parsed.get("Subject", "")),
                text=body.get_content().replace("\r\n", "\n") if body is not None else "",
                mime=body.get_content_type() if body is not None else "text/plain",
                when=dt.datetime.now(dt.timezone.utc).replace(microsecond=0), attachments=attachments,
                flags=set(flags), message_id=str(parsed.get("Message-ID", "")),
                in_reply_to=raw_msg_ids(data, "In-Reply-To"), references=raw_msg_ids(data, "References"))


# ── The SMTP server ─────────────────────────────────────────────────────


class _Smtp(socketserver.StreamRequestHandler):
    store: Store

    def send(self, line: str):
        self.wfile.write((line + "\r\n").encode())

    def handle(self):
        self.send("220 hydroxide stand-in")
        login, recipients = None, []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            verb = text.split(" ")[0].upper()
            if verb in ("EHLO", "HELO"):
                self.send("250-stand-in")
                self.send("250 AUTH PLAIN")
            elif verb == "AUTH":
                raw = base64.b64decode(text.split(" ")[2]).split(b"\0")
                user, password = raw[1].decode(), raw[2].decode()
                if PASSWORDS.get(user) != password:
                    self.send("535 invalid username or password")
                else:
                    login = user
                    self.send("235 ok")
            elif verb == "MAIL":
                if login is None:
                    self.send("530 log in first")
                else:
                    recipients = []
                    self.send("250 ok")
            elif verb == "RCPT":
                address = re.search(r"<(.*)>", text).group(1)
                if address.endswith("@refused.example"):   # a test's recipient the server won't take
                    self.send("550 no such recipient")
                else:
                    recipients.append(address)
                    self.send("250 ok")
            elif verb == "DATA":
                self.send("354 go ahead")
                data = bytearray()
                while True:
                    chunk = self.rfile.readline()
                    if chunk in (b".\r\n", b"."):
                        break
                    data += chunk[1:] if chunk.startswith(b"..") else chunk
                with self.store.lock:
                    self.store.sent.append((login, list(recipients), bytes(data)))
                    self.store.add(login, _from_bytes(bytes(data), "Sent", {"\\Seen"}))
                self.send("250 sent")
            elif verb == "QUIT":
                self.send("221 bye")
                return
            else:
                self.send("250 ok")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@contextlib.contextmanager
def serving(store: Store):
    """Run the IMAP and SMTP stand-ins on free localhost ports; yields `(imap_port, smtp_port)`."""
    imap_handler = type("ImapHandler", (_Imap,), {"store": store})
    smtp_handler = type("SmtpHandler", (_Smtp,), {"store": store})
    servers = [_Server(("127.0.0.1", 0), imap_handler), _Server(("127.0.0.1", 0), smtp_handler)]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for t in threads:
        t.start()
    try:
        yield servers[0].server_address[1], servers[1].server_address[1]
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
