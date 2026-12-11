"""The `mail` plugin's settings, read from the environment (and `.env`) like the core's.

They are read on a mail tool's first call, not at startup, and kept until the
server restarts (`current`): a missing or wrong setting makes every mail tool
refuse with `mail_not_configured`, naming what to fix, while the rest of the
server keeps running. Mail that is not set up yet endangers
nothing.

Each account's password is a `SecretStr`: it reaches only the IMAP and SMTP
logins, never a result, a log line or an error. On a bridge such as hydroxide
it is the bridge password, which opens the whole mailbox, so what agents may
do with it is held only by what the tools do (docs/architecture/mail.md).
"""

from __future__ import annotations

import functools
import ipaddress
import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from src.config import settings as core_settings


class Account(BaseModel):
    """One mailbox: its IMAP and SMTP login, and the addresses it sends from."""

    #: The login on the mail server; agents name the account by it or by one of its addresses.
    login: str
    password: SecretStr
    #: The addresses this account sends from, the first being the default From of a new draft. Empty: the
    #: login, when it is an address.
    addresses: list[str] = []

    def sends_from(self) -> list[str]:
        """The account's addresses, the default first: `addresses`, else the login when it is an address."""
        given = [a.strip() for a in self.addresses if a.strip()]
        return given or ([self.login.strip()] if "@" in self.login else [])


class MailSettings(BaseSettings):
    """`MAIL_*` settings. `MAIL_IMAP_HOST` and `MAIL_ACCOUNTS` are required."""

    # `extra="ignore"`: the shared `.env` holds every other setting of the server.
    # A refused value is never echoed back, as for the core's settings.
    model_config = SettingsConfigDict(env_prefix="MAIL_", env_file=".env", extra="ignore",
                                      hide_input_in_errors=True)

    imap_host: str = ""
    imap_port: int = Field(993, ge=1, le=65535)
    #: Empty: `imap_host`.
    smtp_host: str = ""
    smtp_port: int = Field(465, ge=1, le=65535)
    #: How both connections are protected: `tls` (TLS from the start), `starttls`, or `none`, which is
    #: allowed only to this machine or to a host on a private network (see `problems`).
    security: Literal["tls", "starttls", "none"] = "tls"
    #: A JSON list of accounts: `[{"login": "...", "password": "...", "addresses": ["..."]}]`.
    accounts: Annotated[list[Account], NoDecode] = []
    #: How long one tool call may wait on the mail server, all its commands together.
    timeout_seconds: float = Field(60.0, gt=0, le=120)

    @field_validator("accounts", mode="before")
    @classmethod
    def _parse(cls, value):
        """A JSON list; an empty string is no account."""
        if isinstance(value, str):
            text = value.strip()
            return json.loads(text) if text else []
        return value

    def smtp(self) -> str:
        return self.smtp_host.strip() or self.imap_host.strip()


@functools.cache
def current() -> MailSettings:
    """The deployment's settings, read once per process (tests clear the cache).

    Raises:
        pydantic.ValidationError: a value of the wrong type or shape (`MAIL_ACCOUNTS` not a JSON list of
            accounts); the message never holds the value.
    """
    return MailSettings()


def _private_host(host: str) -> bool:
    """Whether a connection to `host` stays off the internet: this machine, a private or link-local
    address, or a name without a dot, which on a container network is another container (hydroxide's
    container, say)."""
    if host == "localhost" or ("." not in host and ":" not in host and host):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def problems(cfg: MailSettings) -> list[str]:
    """What keeps the mail tools from working, one sentence each; empty when nothing does."""
    found = []
    if not cfg.imap_host.strip():
        found.append("MAIL_IMAP_HOST is not set")
    if not cfg.accounts:
        found.append("MAIL_ACCOUNTS names no account")
    logins = [a.login.strip().casefold() for a in cfg.accounts]
    if any(not login for login in logins):
        found.append("an account in MAIL_ACCOUNTS has no login")
    if len(set(logins)) != len(logins):
        found.append("MAIL_ACCOUNTS names the same login twice")
    if any(not a.password.get_secret_value() for a in cfg.accounts):
        found.append("an account in MAIL_ACCOUNTS has no password")
    if any(not a.sends_from() for a in cfg.accounts):
        found.append("an account whose login is not an address needs its `addresses` in MAIL_ACCOUNTS, for drafts' "
                     "From")
    if cfg.security == "none":
        hosts = {h for h in (cfg.imap_host.strip(), cfg.smtp()) if h}
        if any(not _private_host(h) for h in hosts):
            found.append("MAIL_SECURITY=none is allowed only to this machine or a host on a private network, because "
                         "the password and every email travel in clear")
    if core_settings.multi_user_mode:
        found.append("the mail tools serve a single-user deployment only, because with MULTI_USER_MODE on, every "
                     "user would read one person's mail")
    return found
