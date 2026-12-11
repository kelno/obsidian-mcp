"""Sending one email over SMTP (the standard library's `smtplib`), off the event loop.

Only `send_mail_draft` sends, and only a draft read back from the account's
Drafts, so what leaves is what the owner could see there.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
import time
from email.message import EmailMessage

from src.plugins.mail import config
from src.plugins.mail.imap import MailError


_LOOK_FIRST = ("tell the owner, and send it again only if they say so after a look at Sent (a send through the bridge "
               "can take a minute to show there).")


def _send(cfg: config.MailSettings, account: config.Account, msg: EmailMessage, deadline: float) -> list[str]:
    """Send `msg`; the recipients the server refused while taking the others (it went to the others)."""
    host, port = cfg.smtp(), cfg.smtp_port
    timeout = max(deadline - time.monotonic(), 1.0)
    try:
        if cfg.security == "tls":
            client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(host, port, timeout=timeout)
    except OSError as exc:
        raise MailError("mail_unavailable", f"The mail server's sending side ({host}:{port}) could not be reached: "
                        f"{type(exc).__name__}. Nothing was sent; try again later.") from exc
    def bound() -> None:
        # Each step gets only what is left of the call's time, so the thread ends about when the call does, and
        # never sends after the tool answered.
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the call's time is up")
        if client.sock is not None:
            client.sock.settimeout(left)

    try:
        if cfg.security == "starttls":
            bound()
            client.starttls(context=ssl.create_default_context())
        try:
            bound()
            client.login(account.login, account.password.get_secret_value())
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("mail_not_configured", f"The mail server refused the sending login of the account "
                            f"{account.login!r}, so its password in MAIL_ACCOUNTS is wrong or no longer valid. Tell "
                            "the owner; nothing was sent.") from exc
        # `send_message` takes the recipients from To, Cc and Bcc, and leaves Bcc out of what it transmits.
        bound()
        refused = client.send_message(msg)
        return sorted(refused)
    except smtplib.SMTPNotSupportedError as exc:
        # Raised before any email data goes: no AUTH, no STARTTLS, or no SMTPUTF8 offered.
        raise MailError("mail_not_configured", f"The mail server's sending side doesn't offer what sending needs "
                        f"({exc}), so the settings don't match it (MAIL_SECURITY, MAIL_SMTP_PORT). Tell the owner; "
                        "nothing was sent.") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailError("mail_unavailable", f"The mail server refused every recipient ({', '.join(exc.recipients)}), "
                        "so nothing was sent.") from exc
    except smtplib.SMTPResponseException as exc:
        raise MailError("mail_unavailable", f"The mail server refused to send it ({exc.smtp_code}: "
                        f"{exc.smtp_error.decode('utf-8', errors='replace')}). Nothing was sent, as far as the server "
                        "said; check Sent before trying again.") from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError("mail_unavailable", f"The connection to the mail server broke while sending "
                        f"({type(exc).__name__}). It may or may not have been sent, and the draft is still in Drafts, "
                        f"so sending it again could send it twice: {_LOOK_FIRST}") from exc
    finally:
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            client.close()


async def send(cfg: config.MailSettings, account: config.Account, msg: EmailMessage) -> list[str]:
    """Send `msg` from `account`, within the call's deadline; the recipients the server refused while accepting
    the others, so the email went to the others only.

    Raises:
        MailError: the server could not be reached, refused the login or the email, or took too long.
    """
    deadline = time.monotonic() + cfg.timeout_seconds
    try:
        return await asyncio.wait_for(asyncio.to_thread(_send, cfg, account, msg, deadline), cfg.timeout_seconds + 5)
    except TimeoutError as exc:
        raise MailError("mail_unavailable", f"The mail server took longer than {cfg.timeout_seconds:g} s to send, so "
                        "the call stopped. It may or may not have been sent, and the draft is still in Drafts, so "
                        f"sending it again could send it twice: {_LOOK_FIRST}") from exc
