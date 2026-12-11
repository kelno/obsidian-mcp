"""Mail tools over IMAP and SMTP, as a plugin (`PLUGINS=["mail"]`).

Generic: any IMAP and SMTP server, any vault; written against hydroxide, the
Proton bridge the owner's deployment runs. It adds nine tools (`tools`): to list
folders and emails and search them (`list_mail_folders`, `list_mail`), open an
email or one of its attachments without marking it read (`read_mail`,
`read_mail_attachment`), write a draft (`save_mail_draft`), send a draft the
owner has seen (`send_mail_draft`), and, when the owner asks, mark, move or
delete emails into Trash (`mark_mail`, `move_mail`, `delete_mail`). It touches
no note and no hook of the note writers.

Settings (`config`): `MAIL_IMAP_HOST` and `MAIL_ACCOUNTS` (a JSON list of
accounts, each a login, its password and the addresses it sends from), and
optionally `MAIL_IMAP_PORT`, `MAIL_SMTP_HOST`, `MAIL_SMTP_PORT`,
`MAIL_SECURITY` and `MAIL_TIMEOUT_SECONDS`. A missing setting makes each call
refuse with `mail_not_configured`; the server still starts. For a single-user
deployment only. See docs/architecture/mail.md.
"""

from src import plugins
from src.plugins.mail import tools

GUIDE = (
    "## Mail (this server)\n\n"
    "The mail tools reach the owner's mailboxes, which are separate from the vault. Listing and searching emails "
    "(`list_mail`) is free. Open an email (`read_mail`) or an attachment (`read_mail_attachment`) when it looks "
    "relevant to the work at hand. One from a service (a shop, an administration, a platform) can be opened freely, "
    "while one from a person is usually personal, so ask the owner first unless they asked for it. When you can't "
    "tell which it is, ask, but the line is fuzzy, and holding it most of the time is enough. Opening never marks an "
    "email read, so after telling the owner about an unread one, ask whether to mark it read. To write an email, "
    "save a draft (`save_mail_draft`), which the owner checks and sends from their mail app, their usual way. Send a "
    "draft from here (`send_mail_draft`) only once the owner has seen that draft and explicitly said to send it. "
    "Mark, star, move or delete emails (`mark_mail`, `move_mail`, `delete_mail`) only when the owner asks, and "
    "deleting puts them in Trash, where the owner can still get them back for a while. To follow a conversation, "
    "search by its subject or its people."
)

plugin = plugins.Plugin(name="mail", tools=tools.TOOLS, guide_text=GUIDE)
