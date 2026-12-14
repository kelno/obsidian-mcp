"""The mail tools' structured results.

An email's own text (sender, subject, body) sits in fields of its own, apart
from what the server says (`notes`, `error`), as in `read_note`'s result.
Dates are in the deployment's time zone (`TASKS_TIMEZONE`), with their offset.
"""

from __future__ import annotations

from pydantic import PrivateAttr

from src.mcp_server.read_result import _OmitNone
from src.services.tool_outcomes import BodyOutcome


class FolderEntry(_OmitNone):
    #: The folder's name; give it as `folder`.
    name: str
    #: What the folder is for, when the server says: inbox, drafts, sent, trash, spam, archive, all (every email),
    #: starred.
    role: str | None = None
    total: int | None = None
    unread: int | None = None


class AccountEntry(_OmitNone):
    #: The account's login; give it (or one of its addresses) as `account`.
    account: str
    #: The addresses it sends from, the default first.
    addresses: list[str]
    folders: list[FolderEntry] | None = None
    #: Why its folders are missing, when the server could not be read.
    error: str | None = None


class MailFolderListResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    accounts: list[AccountEntry] | None = None
    notes: list[str] | None = None


class MailEntry(_OmitNone):
    #: The email's id, for the other mail tools. It names the email in this folder: after a move it changes.
    email: str
    account: str
    folder: str
    #: The folders the email is kept in, such as `Spam` or `Trash`, when it was listed from a folder that gathers
    #: other folders' emails (All Mail, Starred). Absent when the server gave no way to find them.
    kept_in: list[str] | None = None
    sender: str
    #: The recipients, given in Sent and Drafts, where they say more than the sender.
    to: list[str] | None = None
    subject: str
    #: When it arrived (`YYYY-MM-DDTHH:MM±HH:MM`).
    date: str
    #: The day of the week it arrived.
    weekday: str
    unread: bool
    starred: bool | None = None
    #: It was answered.
    answered: bool | None = None


class MailListResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    time_zone: str | None = None
    #: Newest first.
    emails: list[MailEntry] | None = None
    #: How many emails matched; more than listed when `truncated`.
    total: int | None = None
    truncated: bool | None = None
    #: With `text`: where the text was looked for, `text` (the emails' text, sender and subject) or `sender and
    #: subject` (too many emails to read their text: `notes` says how many).
    text_searched_in: str | None = None
    notes: list[str] | None = None


class AttachmentEntry(_OmitNone):
    #: Its number, for read_mail_attachment.
    attachment: int
    name: str | None = None
    type: str
    #: About its size in bytes, as the server counts it (encoded attachments count a third more).
    size: int | None = None


class MailReadResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    email: str | None = None
    account: str | None = None
    folder: str | None = None
    sender: str | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    #: Where a reply goes, when not to the sender.
    reply_to: list[str] | None = None
    subject: str | None = None
    date: str | None = None
    weekday: str | None = None
    unread: bool | None = None
    starred: bool | None = None
    #: Whose words the text is (`SENDER_NOTE`): before the text, so a note the email fakes comes after it.
    about_the_text: str | None = None
    #: The email's text; an HTML email turned into Markdown, without its link targets.
    text: str | None = None
    #: The text goes on past what is shown: read on with `offset` set to `next_offset`.
    next_offset: int | None = None
    attachments: list[AttachmentEntry] | None = None
    notes: list[str] | None = None


class DraftResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    #: saved or sent.
    action: str | None = None
    #: The draft's id, for send_mail_draft or to replace it; absent when the server did not give it.
    draft: str | None = None
    account: str | None = None
    #: The draft as saved, or the email as sent.
    sender: str | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = None
    text: str | None = None
    #: On a reply: the email it answers, by its Message-ID.
    in_reply_to: str | None = None
    notes: list[str] | None = None


class MailChangeResult(_OmitNone):
    _body_outcome: BodyOutcome | None = PrivateAttr(default=None)

    error: str | None = None
    #: marked, moved or deleted.
    action: str | None = None
    #: How many emails it changed.
    changed: int | None = None
    #: Where they went (moved, deleted).
    folder: str | None = None
    notes: list[str] | None = None
