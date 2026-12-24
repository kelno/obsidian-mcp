"""The email work of the mail tools, pure: headers, the parts of an email, its text, a new draft.

An email is read part by part: its structure (`BODYSTRUCTURE`) says where its
text is and which parts are attachments, so opening it fetches only its text,
and an attachment is fetched only when asked for. hydroxide builds every email
it serves the same way, a `multipart/mixed` of the text (part 1) and the
attachments, but nothing here relies on that.
"""

from __future__ import annotations

import base64
import binascii
import email.errors
import email.header
import email.policy
import email.utils
import quopri
import unicodedata
from dataclasses import dataclass, replace
from email.message import EmailMessage
from email.parser import HeaderParser

from src.plugins.mail import imap
from src.services import page_text


def _parse(raw: bytes):
    """A header block, parsed. As UTF-8: some senders write names raw, and a byte kept as a surrogate would make the
    whole result impossible to send to the agent."""
    return HeaderParser(policy=email.policy.default).parsestr(raw.decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class Headers:
    """The headers the tools show and use, decoded."""

    sender: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    reply_to: list[str]
    subject: str
    date: str
    message_id: str
    in_reply_to: str
    references: str


def _plain(parsed, name: str) -> str:
    """Header `name` as one line of text, encoded words decoded, its structure not read; "" without one."""
    value = next((str(v) for k, v in parsed.raw_items() if k.casefold() == name.casefold()), "")
    return " ".join(_decoded(value).split())


def _one(parsed, name: str) -> str:
    try:
        value = parsed.get(name)
    except Exception:  # noqa: BLE001 - see `_addresses`
        return _plain(parsed, name)
    return " ".join(str(value).split()) if value is not None else ""


def _addresses(parsed, name: str) -> list[str]:
    """The addresses in header `name`; its whole text as the only one when they cannot be told apart.

    Python's parser raises several kinds of error on headers spam really carries (a line break in an encoded name),
    and one such email must not hide the rest of its folder. Of a name with an unquoted comma or bracket
    (`Doe, Jane <jane@…>`), it makes entries without an address: the text whole still shows who wrote.
    """
    try:
        header = parsed.get(name)
        found = [str(a) for a in header.addresses] if header is not None else []
    except Exception:  # noqa: BLE001
        found = [""]
    return found if all("@" in a for a in found) else [_plain(parsed, name)]


def headers(raw: bytes) -> Headers:
    """The headers of `raw` (a header block), with encoded words decoded. Never raises, whatever they hold."""
    parsed = _parse(raw)
    return Headers(sender=next(iter(_addresses(parsed, "From")), "") or _plain(parsed, "From"),
                   to=_addresses(parsed, "To"), cc=_addresses(parsed, "Cc"), bcc=_addresses(parsed, "Bcc"),
                   reply_to=_addresses(parsed, "Reply-To"), subject=_one(parsed, "Subject"),
                   date=_one(parsed, "Date"), message_id=_one(parsed, "Message-ID"),
                   in_reply_to=_one(parsed, "In-Reply-To"), references=_one(parsed, "References"))


def bare_address(address: str) -> str:
    """`Name <a@b>` → `a@b`, lower-cased."""
    return email.utils.parseaddr(address)[1].casefold()


# ── The parts of an email ───────────────────────────────────────────────


@dataclass(frozen=True)
class Part:
    """One leaf of an email's structure: its section (`1`, `2.1`), type, transfer encoding, size, and name."""

    section: str
    mime_type: str
    charset: str | None
    encoding: str
    size: int
    filename: str | None
    attachment: bool
    #: The section of the outermost `multipart/alternative` it is in: the same content in several forms.
    alternative: str | None = None


def _params(value: object) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    return {imap.text(value[k]).casefold(): _decoded(imap.text(value[k + 1])) for k in range(0, len(value) - 1, 2)}


def _decoded(value: str) -> str:
    """A header or parameter value with RFC 2047 encoded words decoded (servers encode non-ASCII file names so)."""
    if "=?" not in value:
        return value
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except (ValueError, LookupError, email.errors.HeaderParseError):
        return value


def _disposition(fields: list) -> tuple[str | None, dict[str, str]]:
    """The disposition among a part's extension fields: `("attachment", {"filename": ...})`, or `(None, {})`."""
    for field in fields:
        if isinstance(field, list) and len(field) >= 1 and isinstance(field[0], bytes) \
                and imap.text(field[0]).casefold() in ("attachment", "inline"):
            return imap.text(field[0]).casefold(), _params(field[1] if len(field) > 1 else None)
    return None, {}


def parts(structure: object) -> list[Part]:
    """The leaves of a BODYSTRUCTURE, in order. A message attached to an email is one leaf (an attachment)."""
    out: list[Part] = []

    def walk(node: object, section: str, alternative: str | None) -> None:
        if not isinstance(node, list) or not node:
            return
        if isinstance(node[0], list):   # multipart: its parts, then its subtype and extension data
            children = []
            for child in node:
                if not isinstance(child, list):
                    break
                children.append(child)
            subtype = imap.text(node[len(children)]).casefold() if len(node) > len(children) else ""
            if alternative is None and subtype == "alternative":
                alternative = section
            for i, child in enumerate(children, start=1):
                walk(child, f"{section}.{i}" if section else str(i), alternative)
            return
        kind = f"{imap.text(node[0])}/{imap.text(node[1])}".casefold() if len(node) > 1 else "application/octet-stream"
        params = _params(node[2] if len(node) > 2 else None)
        encoding = imap.text(node[5]).casefold() if len(node) > 5 else "7bit"
        try:
            size = int(imap.text(node[6])) if len(node) > 6 else 0
        except ValueError:
            size = 0
        disposition, dparams = _disposition(node[7:])
        filename = dparams.get("filename") or params.get("name")
        attachment = disposition == "attachment" or kind == "message/rfc822" or \
            (bool(filename) and not kind.startswith("text/"))
        out.append(Part(section or "1", kind, params.get("charset"), encoding, size, filename, attachment,
                        alternative))

    walk(structure, "", None)
    return out


def mime_section(part: Part) -> str:
    """The section naming `part`'s own MIME header (`1.MIME`)."""
    return f"{part.section}.MIME"


def as_served(part: Part, mime_header: bytes | None) -> Part:
    """`part` with the type, charset and transfer encoding its own MIME header gives, when it gives them.

    The header is what the part's bytes come with, while BODYSTRUCTURE may guess: hydroxide calls a plain-text email
    without attachments `text/html` there, since its cached copy of an email has no MIME type, but builds the part's
    header from the full email.
    """
    if not mime_header or not mime_header.strip():
        return part
    head = _parse(mime_header)
    if head.get("Content-Type") is None:
        return part
    charset = head.get_content_charset() or part.charset
    encoding = (head.get("Content-Transfer-Encoding") or part.encoding).strip().casefold()
    return replace(part, mime_type=head.get_content_type(), charset=charset, encoding=encoding)


#: What an email's own text comes as, the first preferred.
_TEXT_TYPES = ("text/plain", "text/html")


def text_parts(all_parts: list[Part]) -> list[Part]:
    """The parts that may hold an email's text, the first preferred: its first plain-text part, then its first HTML
    one, for an email whose plain text is blank."""
    found = (next((p for p in all_parts if p.mime_type == kind and not p.attachment), None) for kind in _TEXT_TYPES)
    return [p for p in found if p is not None]


def attachments(all_parts: list[Part]) -> list[Part]:
    """The parts an agent may open as attachments: every leaf but the email's text and the same text in its other form
    (its HTML). A second text, an inline `notes.txt` or an invitation is one of them, or the email would read as
    complete without it. From the structure alone, so a number names the same part in every call."""
    body = next(iter(text_parts(all_parts)), None)

    def shown(part: Part) -> bool:
        return body is not None and (part.section == body.section or (
            not part.attachment and part.mime_type in _TEXT_TYPES
            and part.alternative is not None and part.alternative == body.alternative))

    return [p for p in all_parts if not shown(p)]


def decode_part(data: bytes, part: Part) -> bytes:
    """A part's bytes with its transfer encoding undone."""
    if part.encoding == "base64":
        try:
            return base64.b64decode(data, validate=False)
        except (binascii.Error, ValueError):
            return data
    if part.encoding == "quoted-printable":
        return quopri.decodestring(data)
    return data


def part_text(data: bytes, part: Part) -> tuple[str, bool]:
    """A text part as the server sent it, as text: see `text_of`."""
    return text_of(decode_part(data, part), part)


def text_of(data: bytes, part: Part) -> tuple[str, bool]:
    """A text part's bytes, transfer encoding already undone, as text: decoded, HTML turned into Markdown. Also
    whether bytes were invalid in its charset."""
    content_type = part.mime_type + (f"; charset={part.charset}" if part.charset else "; charset=utf-8")
    decoded, lossy = page_text.decode(data, content_type)
    if part.mime_type == "text/html":
        decoded, _title = page_text.html_to_markdown(decoded, page_url="", keep_links=False)
    return decoded.replace("\r\n", "\n"), lossy


def searchable(value: str) -> str:
    """`value` as a text search compares it: any case, either Unicode form of an accent, and any run of spaces, line
    breaks and non-breaking spaces as one space, or a phrase the email wraps on two lines would never be found."""
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def body_text(msg: EmailMessage) -> str | None:
    """The text of a whole email (its plain-text part, else its HTML one as Markdown), or None without one."""
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is None:
        return None
    data = body.get_payload(decode=True) or b""
    part = Part("1", body.get_content_type(), body.get_content_charset(), "8bit", len(data), None, False)
    return text_of(data, part)[0]


# ── A new draft ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Draft:
    """What `save_mail_draft` writes."""

    sender: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body: str
    in_reply_to: str = ""
    references: str = ""


# Lines up to RFC 5322's 998, not 78: Python cannot fold a Message-ID of 78 characters or more, so under the default
# limit it writes one as RFC 2047 encoded words, which hydroxide (go-message) does not decode in In-Reply-To or
# References, and the reply loses its thread. Outlook's ids are about 80 characters, hydroxide's own about 105.
DRAFT_POLICY = email.policy.SMTP.clone(max_line_length=998)
# Reading a draft back to send it: its headers stay as they were written, never refolded (and so never encoded).
SEND_POLICY = email.policy.SMTP.clone(refold_source="none", max_line_length=998)


def build(draft: Draft) -> bytes:
    """The draft as an email: plain text in UTF-8, with the headers that keep a reply in its thread.

    Raises:
        ValueError: an address that is not one.
    """
    # Built under the usual 78 so the body is encoded in lines RFC 2045 allows (76); only the headers are written
    # with DRAFT_POLICY's 998, below.
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = draft.sender
    for name, values in (("To", draft.to), ("Cc", draft.cc), ("Bcc", draft.bcc)):
        if values:
            msg[name] = ", ".join(values)
    msg["Subject"] = draft.subject
    msg["Date"] = email.utils.formatdate(localtime=False)
    msg["Message-ID"] = email.utils.make_msgid(domain=draft.sender.rpartition("@")[2].strip("> ") or None)
    if draft.in_reply_to:
        msg["In-Reply-To"] = draft.in_reply_to
    if draft.references:
        msg["References"] = draft.references
    msg.set_content(draft.body, charset="utf-8")
    return msg.as_bytes(policy=DRAFT_POLICY)


def has_line_break(value: str) -> bool:
    """Whether `value` holds any line separator Python knows (CR, LF, and also form feed, vertical tab, U+0085,
    U+2028, U+2029, which text copied from a web page brings), none of which a header may hold."""
    return value.splitlines() not in ([], [value])


def check_addresses(values: list[str], what: str) -> list[str]:
    """`values` stripped, each checked to hold one address.

    Raises:
        ValueError: one that holds no address, or several, naming `what`.
    """
    out = []
    for value in values:
        value = value.strip()
        if not value:
            continue
        if has_line_break(value):
            raise ValueError(f"{what} holds {value!r}, which has a line break; give each address on its own.")
        found = email.utils.getaddresses([value])
        if len(found) != 1 or "@" not in found[0][1]:
            raise ValueError(f"{what} holds {value!r}, which is not one email address; give each address apart.")
        out.append(value)
    return out


def reply_subject(subject: str) -> str:
    """`Re: <subject>`, unless it already starts so."""
    return subject if subject[:3].casefold() == "re:" else f"Re: {subject}"


def references_for(parent: Headers) -> str:
    """A reply's References: the parent's, then the parent's own Message-ID (RFC 5322 §3.6.4)."""
    chain = parent.references.split() if parent.references else (
        [parent.in_reply_to] if parent.in_reply_to else [])
    if parent.message_id:
        chain.append(parent.message_id)
    return " ".join(chain)
