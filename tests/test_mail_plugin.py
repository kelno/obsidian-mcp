"""The `mail` plugin: mail tools over IMAP and SMTP, against a stand-in hydroxide.

The tools run as the server registers them (`plugin_tool_impls`, so through
`_tracked`), with `_log_usage` captured and no database. The mail server is
`tests/_imap_fake.py`, a real IMAP and SMTP server on localhost shaped on
hydroxide, so the plugin's own client, its parsing and `smtplib` all run
unchanged over sockets.

What matters most: reading never marks an email read; nothing is sent but a
draft read back from Drafts, with its thread kept; nothing is deleted for good;
a search by date finds what the owner's day holds despite hydroxide's rounding;
text search reads at most the threshold's emails and says so past it; the
passwords never appear in a result, a log line or a usage row.
"""

import datetime as dt
import email
import email.policy
import json
import logging
import os
import tempfile

os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("VAULT_PATH", "/tmp/test-vault")
os.chdir(tempfile.gettempdir())

import pytest  # noqa: E402
from mcp.server.fastmcp import Image  # noqa: E402

import src.mcp_server.tools as tools  # noqa: E402
from src import plugins  # noqa: E402
from src.mcp_server.auth import current_api_key_id, current_permission  # noqa: E402
from src.plugins.mail import config as mail_config  # noqa: E402
from src.plugins.mail import imap as mail_imap  # noqa: E402
from src.plugins.mail import message as mail_message  # noqa: E402
from src.plugins.mail import tools as mail_tools  # noqa: E402
from src.services import concurrency  # noqa: E402
from tests import _imap_fake as fake  # noqa: E402
from tests._imap_fake import PASSWORDS, Mail  # noqa: E402

TOOL_NAMES = ("list_mail_folders", "list_mail", "read_mail", "read_mail_attachment", "save_mail_draft",
              "send_mail_draft", "mark_mail", "move_mail", "delete_mail")
WRITERS = {"save_mail_draft", "send_mail_draft", "mark_mail", "move_mail", "delete_mail"}
TRACKED = {spec.name: fn for spec, fn in tools.plugin_tool_impls(plugins.load(("mail",)))}
OWNER = "owner@proton.me"
BRUSSELS = dt.timezone(dt.timedelta(hours=1))


def when(text: str) -> dt.datetime:
    """A Brussels winter time, `2026-12-10 08:00`."""
    return dt.datetime.fromisoformat(text).replace(tzinfo=BRUSSELS)


# ── Fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def usage_log(monkeypatch):
    entries = []

    async def _capture(tool, params, duration_ms, response_size):
        entries.append({"tool": tool, "params": params})
        return True

    monkeypatch.setattr(tools, "_log_usage", _capture)
    return entries


@pytest.fixture(autouse=True)
def readwrite():
    perm = current_permission.set("readwrite")
    try:
        yield
    finally:
        current_permission.reset(perm)


@pytest.fixture
def readonly():
    perm = current_permission.set("read")
    key = current_api_key_id.set(11)
    try:
        yield
    finally:
        current_permission.reset(perm)
        current_api_key_id.reset(key)


ACCOUNTS = [{"login": OWNER, "password": PASSWORDS[OWNER], "addresses": [OWNER, "owner@protonmail.com"]},
            {"login": "work", "password": PASSWORDS["work"], "addresses": ["work@proton.me"]}]


@pytest.fixture
def store(monkeypatch):
    """A configured plugin over a running stand-in; tests change one setting to see a refusal."""
    data = fake.Store()
    with fake.serving(data) as (imap_port, smtp_port):
        for name in list(os.environ):
            if name.startswith("MAIL_"):
                monkeypatch.delenv(name)
        monkeypatch.setenv("MAIL_IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("MAIL_IMAP_PORT", str(imap_port))
        monkeypatch.setenv("MAIL_SMTP_PORT", str(smtp_port))
        monkeypatch.setenv("MAIL_SECURITY", "none")
        monkeypatch.setenv("MAIL_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("MAIL_ACCOUNTS", json.dumps(ACCOUNTS))
        monkeypatch.setattr(mail_tools.core_settings, "tasks_timezone", "Europe/Brussels")
        mail_config.current.cache_clear()
        yield data
        mail_config.current.cache_clear()


def reconfigure(monkeypatch, **values):
    for key, value in values.items():
        name = "MAIL_" + key.upper()
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    mail_config.current.cache_clear()


def call(name):
    return TRACKED[name]


def code(result) -> str | None:
    return None if result._body_outcome is None else result._body_outcome.marker


def assert_no_password(*texts):
    for text in texts:
        for password in PASSWORDS.values():
            assert password not in str(text)


@pytest.fixture
def inbox(store):
    """The owner's mail: a shop's receipt, a friend's letter with an attachment, older and newer mail."""
    store.add(OWNER, Mail("INBOX", "IKEA <noreply@ikea.com>", [OWNER], "Your order 4471", "Thank you for your "
                          "order. Delivery on Friday.", when("2026-12-10 08:00")))
    store.add(OWNER, Mail("INBOX", "Hélène Dupont <helene@example.org>", ["Owner <owner@protonmail.com>"],
                          "Holiday photos", "Here are the photos from the coast.\nLove, Hélène",
                          when("2026-12-10 21:30"), reply_to=["Hélène <helene.d@example.net>"],
                          attachments=[("notes.txt", "text/plain", b"Ferry at 9.\n"),
                                       ("beach.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"\0" * 32),
                                       ("ticket.pdf", "application/pdf", b"%PDF-1.4 fake")]))
    store.add(OWNER, Mail("INBOX", "Bank <info@bank.example>", [OWNER], "Statement", "Your statement is ready.",
                          when("2026-12-09 23:30"), flags={"\\Seen"}))
    store.add(OWNER, Mail("INBOX", "UCM <news@ucm.example>", [OWNER], "Newsletter",
                          "Gym hours change in January.", when("2026-12-11 07:15"), mime="text/html"))
    store.add("work", Mail("INBOX", "Client <c@client.example>", ["work@proton.me"], "Invoice question",
                           "Can you resend the invoice?", when("2026-12-10 12:00")))
    return store


# ── The plugin itself ────────────────────────────────────────────────────


def test_the_plugin_adds_nine_tools_each_with_an_admission_class():
    (plugin,) = plugins.load(("mail",))
    assert tuple(t.name for t in plugin.tools) == TOOL_NAMES
    for spec in plugin.tools:
        assert concurrency.TOOL_CLASSES[spec.name] == "light"
        assert spec.annotations.destructiveHint is False and spec.annotations.openWorldHint is True
    assert {s.name for s in plugin.tools if s.write_class} == WRITERS
    assert "## Mail (this server)" in plugin.guide_text


def test_each_description_has_a_first_line_that_stands_alone():
    for spec in plugins.load(("mail",))[0].tools:
        first = spec.fn.__doc__.strip().split("\n")[0]
        assert first.endswith(".") and len(first) <= 110, first


def test_the_plugin_loads_without_settings(monkeypatch):
    reconfigure(monkeypatch, imap_host=None, accounts=None)
    assert plugins.load(("mail",))[0].name == "mail"


# ── Settings and the connection ──────────────────────────────────────────


async def test_missing_settings_are_named_and_nothing_is_reached(monkeypatch, store):
    reconfigure(monkeypatch, accounts=None)
    result = await call("list_mail")()
    assert code(result) == "mail_not_configured"
    assert "MAIL_ACCOUNTS" in result.error
    assert store.logins == []


async def test_a_malformed_account_list_is_refused_without_echoing_it(monkeypatch, store):
    reconfigure(monkeypatch, accounts='[{"login": "x", "password": "hunter2-secret"')
    result = await call("list_mail_folders")()
    assert code(result) == "mail_not_configured"
    assert "hunter2-secret" not in result.error


async def test_mail_in_clear_is_refused_to_a_host_on_the_internet(monkeypatch, store):
    reconfigure(monkeypatch, imap_host="mail.example.org")
    result = await call("list_mail")()
    assert code(result) == "mail_not_configured" and "MAIL_SECURITY=none" in result.error
    assert store.logins == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "protonbridge", "10.88.0.4", "::1"])
def test_mail_in_clear_is_allowed_to_this_machine_or_a_private_network(host):
    cfg = mail_config.MailSettings(_env_file=None, imap_host=host, security="none",
                                   accounts=[{"login": "a@b.c", "password": "p"}])
    assert mail_config.problems(cfg) == []


async def test_a_refused_login_says_to_check_the_password_without_it(monkeypatch, store, caplog):
    bad = [dict(ACCOUNTS[0], password="wrong-password-123")]
    reconfigure(monkeypatch, accounts=json.dumps(bad))
    with caplog.at_level(logging.DEBUG):
        result = await call("list_mail")()
    assert code(result) == "mail_not_configured"
    assert OWNER in result.error and "wrong-password-123" not in result.error + caplog.text


async def test_an_unreachable_server_is_mail_unavailable(monkeypatch, store):
    reconfigure(monkeypatch, imap_port="1")
    result = await call("list_mail")()
    assert code(result) == "mail_unavailable"


async def test_an_unknown_account_names_the_accounts(inbox):
    result = await call("list_mail")(account="nobody@example.org")
    assert code(result) == "not_found" and OWNER in result.error and "work" in result.error


# ── Folders ──────────────────────────────────────────────────────────────


async def test_list_mail_folders_gives_each_account_its_folders_roles_and_counts(inbox):
    result = await call("list_mail_folders")()
    assert [a.account for a in result.accounts] == [OWNER, "work"]
    owner = result.accounts[0]
    assert owner.addresses == [OWNER, "owner@protonmail.com"]
    by_name = {f.name: f for f in owner.folders}
    assert by_name["INBOX"].role == "inbox" and by_name["INBOX"].total == 4 and by_name["INBOX"].unread == 3
    assert {by_name[n].role for n in ("Drafts", "Sent", "Trash", "Spam", "Archive", "All Mail")} == \
        {"drafts", "sent", "trash", "spam", "archive", "all"}
    assert "Folders/Factures été" in by_name   # modified UTF-7 on the wire, decoded


async def test_a_folder_is_found_by_its_role_or_its_name_in_any_case(inbox):
    inbox.add(OWNER, Mail("Folders/Factures été", "Shop <s@shop.example>", [OWNER], "Facture", "x",
                          when("2026-12-01 10:00")))
    by_role = await call("list_mail")(account=OWNER, folder="archive")
    assert by_role.emails == [] and by_role.total == 0
    named = await call("list_mail")(account=OWNER, folder="folders/factures ÉTÉ")
    assert [e.subject for e in named.emails] == ["Facture"]
    missing = await call("list_mail")(account=OWNER, folder="Receipts")
    assert code(missing) == "not_found" and "Archive" in missing.error


# ── list_mail ────────────────────────────────────────────────────────────


async def test_list_mail_lists_the_inbox_newest_first_with_ids_and_the_access_line(inbox):
    result = await call("list_mail")(account=OWNER)
    assert [e.subject for e in result.emails] == ["Newsletter", "Holiday photos", "Your order 4471", "Statement"]
    first = result.emails[0]
    assert first.date == "2026-12-11T07:15+01:00" and first.weekday == "Friday" and first.unread is True
    assert first.email.startswith(f"{OWNER}/INBOX/")
    assert result.emails[3].unread is False
    assert mail_tools.ACCESS_NOTE in result.notes
    assert inbox.unpeeked_fetches == [] and inbox.body_fetches == 0


async def test_an_email_listed_from_all_mail_says_which_folder_keeps_it(inbox):
    inbox.add(OWNER, Mail("Spam", "Recruiter <r@jobs.example>", [OWNER], "Your application", "x",
                          when("2026-12-08 09:00")))
    inbox.add(OWNER, Mail("Trash", "Shop <s@shop.example>", [OWNER], "Old receipt", "x", when("2026-12-07 09:00")))
    # Message-IDs equal but for case, which the server's header search, in any case, matches both ways.
    inbox.add(OWNER, Mail("Archive", "Shop <s@shop.example>", [OWNER], "Upper id", "x", when("2026-12-06 09:00"),
                          message_id="<AB@example.org>"))
    inbox.add(OWNER, Mail("INBOX", "Shop <s@shop.example>", [OWNER], "Lower id", "x", when("2026-12-05 09:00"),
                          message_id="<ab@example.org>"))
    result = await call("list_mail")(account=OWNER, folder="all", since="2026-12-01", until="2026-12-08")
    kept = {e.subject: e.kept_in for e in result.emails}
    assert kept == {"Your application": ["Spam"], "Old receipt": ["Trash"], "Upper id": ["Archive"],
                    "Lower id": ["INBOX"]}
    assert all(e.folder == "All Mail" for e in result.emails)
    assert inbox.unpeeked_fetches == [] and inbox.body_fetches == 0


async def test_an_email_listed_from_starred_says_which_folder_keeps_it_and_other_folders_do_not(inbox):
    inbox.add(OWNER, Mail("Archive", "Shop <s@shop.example>", [OWNER], "Kept receipt", "x", when("2026-12-09 09:00"),
                          flags={"\\Flagged"}))
    starred = await call("list_mail")(account=OWNER, folder="starred")
    assert [(e.subject, e.kept_in) for e in starred.emails] == [("Kept receipt", ["Archive"])]
    archive = await call("list_mail")(account=OWNER, folder="archive")
    assert [(e.subject, e.kept_in) for e in archive.emails] == [("Kept receipt", None)]
    assert "kept_in" not in archive.emails[0].model_dump()


async def test_list_mail_without_account_merges_every_account(inbox):
    result = await call("list_mail")()
    assert {e.account for e in result.emails} == {OWNER, "work"}
    assert result.total == 5


async def test_list_mail_searches_sender_and_subject_any_case_and_accents(inbox):
    by_sender = await call("list_mail")(account=OWNER, sender="ikea")
    assert [e.subject for e in by_sender.emails] == ["Your order 4471"]
    accented = await call("list_mail")(account=OWNER, sender="Hélène")
    assert [e.subject for e in accented.emails] == ["Holiday photos"]
    both = await call("list_mail")(account=OWNER, sender="hélène", subject="PHOTOS")
    assert len(both.emails) == 1


async def test_dates_are_the_owners_days_despite_the_bridges_rounding(inbox):
    """hydroxide rounds to the nearest UTC midnight: 08:00 in Brussels on the 10th would miss SINCE 10-Dec, and
    23:30 on the 9th would pass it. The plugin asks a day wider and keeps the owner's own days."""
    result = await call("list_mail")(account=OWNER, since="2026-12-10", until="2026-12-10")
    assert [e.subject for e in result.emails] == ["Holiday photos", "Your order 4471"]
    bad = await call("list_mail")(account=OWNER, since="2026-12-11", until="2026-12-10")
    assert code(bad) == "invalid_argument"


async def test_unread_only_and_limit(inbox):
    result = await call("list_mail")(account=OWNER, unread_only=True, limit=2)
    assert [e.subject for e in result.emails] == ["Newsletter", "Holiday photos"]
    assert result.total == 3 and result.truncated is True
    assert any("Only the newest 2 of 3" in n for n in result.notes)


async def test_text_reads_the_emails_when_the_criteria_leave_few(inbox):
    result = await call("list_mail")(account=OWNER, text="delivery on friday")
    assert [e.subject for e in result.emails] == ["Your order 4471"]
    assert result.text_searched_in == "text"
    html = await call("list_mail")(account=OWNER, text="gym hours")
    assert [e.subject for e in html.emails] == ["Newsletter"]
    assert inbox.unpeeked_fetches == []
    assert all("\\Seen" not in m.flags for m in inbox.in_folder(OWNER, "INBOX") if m.subject != "Statement")


@pytest.mark.parametrize("phrase", ["cabinet médical", "12 janvier", "Cabinet  me\u0301dical"])
async def test_text_finds_a_phrase_the_email_wraps_or_spaces_otherwise(inbox, phrase):
    inbox.add(OWNER, Mail("INBOX", "Clinic <c@clinic.example>", [OWNER], "Rendez-vous",
                          "Bonjour,\nvotre rendez-vous est au cabinet\nmédical, le 12\u00a0janvier.",
                          when("2026-12-11 10:00")))
    result = await call("list_mail")(account=OWNER, text=phrase)
    assert [e.subject for e in result.emails] == ["Rendez-vous"] and result.text_searched_in == "text"


async def test_text_past_the_threshold_looks_only_in_sender_and_subject_and_says_why(inbox, monkeypatch):
    monkeypatch.setattr(mail_tools, "TEXT_SEARCH_MAX_EMAILS", 2)
    result = await call("list_mail")(account=OWNER, text="order")
    assert result.text_searched_in == "sender and subject"
    assert [e.subject for e in result.emails] == ["Your order 4471"]
    assert any("4 emails" in n and "more than the 2" in n for n in result.notes)
    assert inbox.body_fetches == 0
    in_body_only = await call("list_mail")(account=OWNER, text="coast")
    assert in_body_only.emails == []


# ── read_mail ────────────────────────────────────────────────────────────


async def _id_of(subject: str, account: str = OWNER, folder: str = "INBOX") -> str:
    result = await call("list_mail")(account=account, folder=folder, subject=subject)
    assert result.emails, result.error
    return result.emails[0].email


async def test_read_mail_gives_the_text_and_attachments_and_leaves_it_unread(inbox):
    eid = await _id_of("Holiday photos")
    result = await call("read_mail")(email=eid)
    assert result.text.startswith("Here are the photos from the coast.\nLove, Hélène")
    assert result.sender == "Hélène Dupont <helene@example.org>"
    assert result.reply_to == ["Hélène <helene.d@example.net>"]
    assert [(a.attachment, a.name, a.type) for a in result.attachments] == [
        (1, "notes.txt", "text/plain"), (2, "beach.png", "image/png"), (3, "ticket.pdf", "application/pdf")]
    assert result.unread is True and mail_tools.UNREAD_NOTE in result.notes
    # Whose words these are comes before the text, so a note the email fakes comes after it.
    dumped = result.model_dump_json()
    assert result.about_the_text == mail_tools.SENDER_NOTE.format(what="email")
    assert dumped.index('"about_the_text"') < dumped.index('"text"')
    mail = next(m for m in inbox.in_folder(OWNER, "INBOX") if m.subject == "Holiday photos")
    assert "\\Seen" not in mail.flags
    assert inbox.unpeeked_fetches == []


async def test_read_mail_turns_an_html_email_into_markdown(inbox):
    result = await call("read_mail")(email=await _id_of("Newsletter"))
    assert "Gym hours change in January." in result.text and "<" not in result.text


async def test_a_plain_email_is_read_as_plain_text_though_its_structure_says_html(inbox):
    # The stand-in, as hydroxide, calls the text of an email without attachments text/html in BODYSTRUCTURE.
    inbox.add(OWNER, Mail("INBOX", "Post <track@post.example>", [OWNER], "Your parcel",
                          "Hello Senna,\n\nYour parcel:\n- item A\n\nTrack it: <https://track.example/abc?id=1>\n",
                          when("2026-12-11 09:00")))
    result = await call("read_mail")(email=await _id_of("Your parcel"))
    assert result.text.startswith("Hello Senna,\n\nYour parcel:\n- item A\n\n")
    assert "<https://track.example/abc?id=1>" in result.text
    found = await call("list_mail")(account=OWNER, sender="post", text="track.example/abc")
    assert [e.subject for e in found.emails] == ["Your parcel"] and found.text_searched_in == "text"


async def test_a_line_break_in_a_search_value_never_ends_the_command(inbox):
    for value in ("x\r\nZZ1 SELECT Archive\r\nZZ2 UID MOVE 1:* Archive", "a\nb"):
        result = await call("list_mail")(account=OWNER, sender=value, subject=value)
        assert result.error is None and not result.emails
    assert len(inbox.in_folder(OWNER, "INBOX")) == 4 and inbox.in_folder(OWNER, "Archive") == []
    with pytest.raises(ValueError):
        mail_imap.quote("a\r\nb")


async def test_read_mail_pages_a_long_text(inbox, monkeypatch):
    monkeypatch.setattr(mail_tools, "TEXT_MAX_CHARS", 20)
    eid = await _id_of("Your order 4471")
    first = await call("read_mail")(email=eid)
    assert first.text == "Thank you for your o" and first.next_offset == 20
    rest = await call("read_mail")(email=eid, offset=20)
    assert rest.text == "rder. Delivery on Fr" and rest.next_offset == 40


async def test_an_id_from_a_renumbered_folder_is_not_found(inbox):
    eid = await _id_of("Your order 4471")
    inbox.validity["INBOX"] += 1
    result = await call("read_mail")(email=eid)
    assert code(result) == "not_found" and "list it again" in result.error


async def test_a_malformed_id_is_refused(inbox):
    result = await call("read_mail")(email="INBOX/12")
    assert code(result) == "invalid_argument"


# ── read_mail_attachment ─────────────────────────────────────────────────


async def test_attachments_come_as_text_image_or_base64(inbox):
    eid = await _id_of("Holiday photos")
    text = await call("read_mail_attachment")(email=eid, attachment=1)
    assert text == f"[{mail_tools.SENDER_NOTE.format(what='attachment')}]\n\nFerry at 9.\n"
    image = await call("read_mail_attachment")(email=eid, attachment=2)
    assert isinstance(image, Image)
    pdf = await call("read_mail_attachment")(email=eid, attachment=3)
    assert pdf.startswith("encoding: base64\nmime: application/pdf")
    missing = await call("read_mail_attachment")(email=eid, attachment=4)
    assert missing.marker == "not_found" and "1 to 3" in missing
    assert inbox.unpeeked_fetches == []


async def test_a_long_text_attachment_is_cut_without_pointing_to_the_vault(inbox, monkeypatch):
    monkeypatch.setattr(mail_tools.core_settings, "max_read_response_chars", 5)
    text = await call("read_mail_attachment")(email=await _id_of("Holiday photos"), attachment=1)
    assert text.endswith("]\n\nFerry\n\n[notes.txt is cut here: 7 more characters this tool can't show. Tell the "
                         "owner, who can open it in their mail app.]") and "read_file" not in text


async def test_an_attachment_over_the_cap_once_decoded_is_refused(inbox, monkeypatch):
    # hydroxide gives the png's own size, 40, which passes the check made on an encoded size (3/4 of 40 is 30), so
    # only the check on the decoded bytes finds it over a cap of 39.
    monkeypatch.setattr(mail_tools.core_settings, "max_file_read_bytes", 39)
    eid = await _id_of("Holiday photos")
    result = await call("read_mail_attachment")(email=eid, attachment=2)
    assert result.marker == "size_limit"


# ── save_mail_draft ──────────────────────────────────────────────────────


async def test_a_new_draft_lands_in_drafts_and_nothing_is_sent(inbox):
    result = await call("save_mail_draft")(account=OWNER, to=["shop@example.com"], subject="Return",
                                           text="Hello,\nI'd like to return item 3.\n")
    assert result.action == "saved" and result.draft.startswith(f"{OWNER}/Drafts/")
    assert result.sender == OWNER and mail_tools.DRAFT_NOTE in result.notes
    (draft,) = inbox.in_folder(OWNER, "Drafts")
    assert draft.subject == "Return" and draft.text.startswith("Hello,\nI'd like to return item 3.")
    assert inbox.sent == []


async def test_a_reply_draft_keeps_its_thread_and_answers_where_asked(inbox):
    parent = await _id_of("Holiday photos")
    original = next(m for m in inbox.in_folder(OWNER, "INBOX") if m.subject == "Holiday photos")
    result = await call("save_mail_draft")(reply_to=parent, text="Lovely, thanks!")
    assert result.subject == "Re: Holiday photos"
    assert result.to == ["Hélène <helene.d@example.net>"]          # its Reply-To
    assert result.sender == "owner@protonmail.com"                   # the address it was sent to
    assert result.in_reply_to == original.message_id
    (draft,) = inbox.in_folder(OWNER, "Drafts")
    assert draft.in_reply_to == original.message_id and original.message_id in draft.references


async def test_a_draft_replaces_an_earlier_one(inbox):
    first = await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject="Hi", text="v1")
    second = await call("save_mail_draft")(replaces=first.draft, to=["a@example.com"], subject="Hi", text="v2")
    assert [d.text.strip() for d in inbox.in_folder(OWNER, "Drafts")] == ["v2"]
    assert any(first.draft in n for n in second.notes)
    assert [m.text.strip() for m in inbox.in_folder(OWNER, "Trash")] == ["v1"]


async def test_a_replaced_draft_keeps_the_recipients_subject_and_thread_not_given(inbox):
    reply = await call("save_mail_draft")(reply_to=await _id_of("Holiday photos"), cc=["b@example.com"],
                                          bcc=["c@example.com"], text="Thansk.")
    second = await call("save_mail_draft")(replaces=reply.draft, text="Thanks.")
    assert (second.to, second.cc, second.bcc, second.subject, second.sender, second.in_reply_to) == \
        (reply.to, reply.cc, reply.bcc, reply.subject, reply.sender, reply.in_reply_to)
    (draft,) = inbox.in_folder(OWNER, "Drafts")
    assert draft.text.strip() == "Thanks." and draft.references and draft.in_reply_to == reply.in_reply_to
    third = await call("save_mail_draft")(replaces=second.draft, to=["d@example.com"], cc=[], text="Thanks.")
    assert third.to == ["d@example.com"] and third.cc is None and third.bcc == ["c@example.com"]
    again = await call("save_mail_draft")(replaces=third.draft, reply_to=await _id_of("Holiday photos"),
                                          subject="My own subject", text="Thanks!")
    assert (again.to, again.in_reply_to) == (third.to, reply.in_reply_to)
    again = await call("save_mail_draft")(replaces=again.draft, reply_to=await _id_of("Holiday photos"), text="Ta.")
    assert (again.to, again.subject) == (third.to, "My own subject")
    emptied = await call("save_mail_draft")(replaces=again.draft, to=[], text="Ta.")
    assert emptied.to is None and emptied.bcc == ["c@example.com"]


async def test_a_replaced_reply_keeps_the_address_the_owner_sends_it_from(inbox):
    parent = await _id_of("Holiday photos")
    inbox.add(OWNER, Mail("Drafts", OWNER, ["a@example.com"], "Re: Holiday photos", "Thansk.",
                          when("2026-12-11 10:00")))
    result = await call("save_mail_draft")(replaces=await _id_of("Re: Holiday photos", folder="Drafts"),
                                           reply_to=parent, text="Thanks.")
    assert result.sender == OWNER


async def test_a_draft_with_attachments_is_never_replaced(inbox):
    inbox.add(OWNER, Mail("Drafts", OWNER, ["a@example.com"], "File", "See atached.", when("2026-12-11 10:00"),
                          attachments=[("file.pdf", "application/pdf", b"%PDF-1.4")]))
    eid = await _id_of("File", folder="Drafts")
    result = await call("save_mail_draft")(replaces=eid, text="See attached.")
    assert code(result) == "invalid_argument" and "file.pdf" in result.error
    (draft,) = inbox.in_folder(OWNER, "Drafts")
    assert draft.attachments and inbox.in_folder(OWNER, "Trash") == []


async def test_a_reply_to_an_email_with_a_long_message_id_keeps_its_thread_through_the_send(inbox):
    # Outlook's ids run about 80 characters, hydroxide's own about 105: past 78, Python's default folding writes
    # them as encoded words, which hydroxide doesn't decode. The stand-in reads them as hydroxide does.
    long_id = "<" + "A1b2C3d4" * 12 + "@eur01.prod.outlook.example>"
    inbox.add(OWNER, Mail("INBOX", "Clerk <clerk@office.example>", [OWNER], "Your file", "See attached.",
                          when("2026-12-11 10:00"), message_id=long_id))
    saved = await call("save_mail_draft")(reply_to=await _id_of("Your file"), text="Thanks.")
    (draft,) = inbox.in_folder(OWNER, "Drafts")
    assert draft.in_reply_to == long_id and draft.references == long_id
    await call("send_mail_draft")(draft=saved.draft, owner_ok="go")
    ((_login, _recipients, data),) = inbox.sent
    assert fake.raw_msg_ids(data, "In-Reply-To") == long_id
    assert fake.raw_msg_ids(data, "References") == long_id


async def test_a_reply_to_an_email_the_owner_sent_goes_to_its_recipients(inbox):
    inbox.add(OWNER, Mail("Sent", "Owner <owner@protonmail.com>", ["Shop <shop@example.com>"], "Return",
                          "Can I return item 3?", when("2026-12-10 10:00")))
    parent = await _id_of("Return", folder="Sent")
    result = await call("save_mail_draft")(reply_to=parent, text="Any news?")
    assert result.to == ["Shop <shop@example.com>"] and result.sender == "owner@protonmail.com"


@pytest.mark.parametrize("separator", ["\r\n", " ", "\x0c", "\x85"])
async def test_a_line_break_in_the_subject_or_a_name_is_refused_and_nothing_is_saved(inbox, separator):
    result = await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject=f"Hi{separator}Bcc: x@y.z",
                                           text="x")
    assert code(result) == "invalid_argument" and "line break" in result.error
    named = await call("save_mail_draft")(account=OWNER, to=[f"Ann{separator}Lee <a@example.com>"], text="x")
    assert code(named) == "invalid_argument" and "line break" in named.error
    assert inbox.in_folder(OWNER, "Drafts") == []


async def test_an_empty_account_means_every_account(inbox):
    result = await call("list_mail")(account="")
    assert result.error is None and {e.account for e in result.emails} == {OWNER, "work"}
    folders = await call("list_mail_folders")(account=" ")
    assert folders.error is None and len(folders.accounts) == 2


async def test_a_draft_that_could_not_replace_the_earlier_one_is_still_given(inbox, monkeypatch):
    first = await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject="Hi", text="v1")

    def failing(_session, _folders, _eid):
        raise mail_imap.MailError("mail_unavailable", "The mail server refused removing emails: busy")

    monkeypatch.setattr(mail_tools, "_remove_draft", failing)
    second = await call("save_mail_draft")(replaces=first.draft, to=["a@example.com"], subject="Hi", text="v2")
    assert second.error is None and second.draft and second.draft != first.draft
    assert any("both are there" in n for n in second.notes)
    assert sorted(d.text.strip() for d in inbox.in_folder(OWNER, "Drafts")) == ["v1", "v2"]


async def test_a_draft_needs_an_account_when_several_are_set_up(inbox):
    result = await call("save_mail_draft")(to=["a@example.com"], text="x")
    assert code(result) == "invalid_argument" and "account" in result.error


async def test_a_bad_address_is_refused_before_anything_is_written(inbox):
    result = await call("save_mail_draft")(account=OWNER, to=["not an address"], text="x")
    assert code(result) == "invalid_argument"
    assert inbox.in_folder(OWNER, "Drafts") == []


async def test_writers_refuse_a_read_only_credential(inbox, readonly):
    eid = await _id_of("Your order 4471")
    for name, kwargs in (("save_mail_draft", {"account": OWNER, "text": "x"}),
                         ("send_mail_draft", {"draft": eid, "owner_ok": "yes"}),
                         ("mark_mail", {"emails": [eid], "read": True}),
                         ("move_mail", {"emails": [eid], "folder": "Archive"}),
                         ("delete_mail", {"emails": [eid]})):
        result = await call(name)(**kwargs)
        assert code(result) == "permission_denied", name
    assert inbox.in_folder(OWNER, "Drafts") == [] and len(inbox.in_folder(OWNER, "INBOX")) == 4


# ── send_mail_draft ──────────────────────────────────────────────────────


async def test_send_sends_the_draft_as_saved_in_its_thread_and_takes_it_out_of_drafts(inbox):
    parent = await _id_of("Holiday photos")
    original = next(m for m in inbox.in_folder(OWNER, "INBOX") if m.subject == "Holiday photos")
    saved = await call("save_mail_draft")(reply_to=parent, text="Lovely, thanks!", bcc=["me@example.org"])
    result = await call("send_mail_draft")(draft=saved.draft, owner_ok="yes, send it")
    assert result.action == "sent" and result.subject == "Re: Holiday photos"
    assert result.text.strip() == "Lovely, thanks!" and result.notes is None
    ((login, recipients, data),) = inbox.sent
    assert login == OWNER
    assert set(recipients) == {"helene.d@example.net", "me@example.org"}
    sent = email.message_from_bytes(data, policy=email.policy.default)
    assert sent["In-Reply-To"] == original.message_id
    assert sent.get("Bcc") is None
    assert "Lovely, thanks!" in sent.get_body(("plain",)).get_content()
    assert inbox.in_folder(OWNER, "Drafts") == []
    assert [m.subject for m in inbox.in_folder(OWNER, "Sent")] == ["Re: Holiday photos"]


async def test_only_a_draft_can_be_sent(inbox):
    eid = await _id_of("Your order 4471")
    result = await call("send_mail_draft")(draft=eid, owner_ok="send it")
    assert code(result) == "invalid_argument" and "Drafts" in result.error
    assert inbox.sent == []


async def test_sending_needs_the_owners_words(inbox):
    saved = await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject="Hi", text="x")
    result = await call("send_mail_draft")(draft=saved.draft, owner_ok="  ")
    assert code(result) == "invalid_argument" and inbox.sent == []


async def test_a_draft_gone_or_changed_since_is_not_sent(inbox):
    saved = await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject="Hi", text="x")
    await call("send_mail_draft")(draft=saved.draft, owner_ok="go")
    again = await call("send_mail_draft")(draft=saved.draft, owner_ok="go")
    assert code(again) == "not_found" and len(inbox.sent) == 1


async def test_recipients_the_server_refused_are_named(inbox):
    saved = await call("save_mail_draft")(account=OWNER, to=["a@example.com", "b@refused.example"], subject="Hi",
                                          text="x")
    result = await call("send_mail_draft")(draft=saved.draft, owner_ok="go")
    assert result.action == "sent" and any("b@refused.example" in n for n in result.notes)
    ((_login, recipients, _data),) = inbox.sent
    assert recipients == ["a@example.com"]


async def test_a_draft_without_recipient_is_not_sent(inbox):
    saved = await call("save_mail_draft")(account=OWNER, subject="Note to self", text="x")
    assert any("no recipient" in n for n in saved.notes)
    result = await call("send_mail_draft")(draft=saved.draft, owner_ok="go")
    assert code(result) == "invalid_argument" and inbox.sent == []


# ── mark, move, delete ───────────────────────────────────────────────────


async def test_mark_mail_reads_and_stars_on_request(inbox):
    eid = await _id_of("Your order 4471")
    result = await call("mark_mail")(emails=[eid], read=True, starred=True)
    assert result.changed == 1
    mail = next(m for m in inbox.in_folder(OWNER, "INBOX") if m.subject == "Your order 4471")
    assert {"\\Seen", "\\Flagged"} <= mail.flags
    await call("mark_mail")(emails=[eid], read=False)
    assert "\\Seen" not in mail.flags
    nothing = await call("mark_mail")(emails=[eid])
    assert code(nothing) == "invalid_argument"


async def test_move_mail_archives_and_refuses_trash_and_server_folders(inbox):
    eid = await _id_of("Statement")
    to_trash = await call("move_mail")(emails=[eid], folder="Trash")
    assert code(to_trash) == "invalid_argument" and "delete_mail" in to_trash.error
    to_sent = await call("move_mail")(emails=[eid], folder="Sent")
    assert code(to_sent) == "invalid_argument"
    moved = await call("move_mail")(emails=[eid], folder="archive")
    assert moved.changed == 1 and moved.folder == "Archive" and mail_tools.MOVED_NOTE in moved.notes
    assert [m.subject for m in inbox.in_folder(OWNER, "Archive")] == ["Statement"]
    stale = await call("move_mail")(emails=[eid], folder="Archive")
    assert stale.changed == 0 and "any more" in stale.notes[0]


async def test_delete_mail_puts_emails_in_trash_and_never_deletes_for_good(inbox):
    eid = await _id_of("Newsletter")
    result = await call("delete_mail")(emails=[eid])
    assert result.changed == 1 and result.folder == "Trash" and mail_tools.DELETED_NOTE in result.notes
    in_trash = await _id_of("Newsletter", folder="Trash")
    again = await call("delete_mail")(emails=[in_trash])
    assert code(again) == "invalid_argument" and "already in Trash" in again.error
    assert [m.subject for m in inbox.in_folder(OWNER, "Trash")] == ["Newsletter"]


async def test_an_update_another_client_sent_changes_no_email_not_named(inbox):
    newsletter = await _id_of("Newsletter")
    photos = next(m for m in inbox.in_folder(OWNER, "INBOX") if m.subject == "Holiday photos")
    # Sent unasked before each FETCH answer: one with a UID (a standard server), one without (hydroxide).
    inbox.unasked = [f"* 2 FETCH (UID {photos.uid} FLAGS (\\Seen))", "* 3 FETCH (FLAGS (\\Seen))"]
    result = await call("delete_mail")(emails=[newsletter, newsletter])
    assert result.changed == 1 and [n for n in result.notes if "no longer there" in n] == []
    assert [m.subject for m in inbox.in_folder(OWNER, "Trash")] == ["Newsletter"]
    assert photos.folder == "INBOX"


async def test_a_change_across_folders_is_checked_whole_before_anything_changes(inbox):
    newsletter = await _id_of("Newsletter")
    in_all_mail = await _id_of("Statement", folder="All Mail")
    result = await call("delete_mail")(emails=[newsletter, in_all_mail])
    assert code(result) == "invalid_argument" and "Nothing changed" in result.error
    assert inbox.in_folder(OWNER, "Trash") == [] and len(inbox.in_folder(OWNER, "INBOX")) == 4
    gone = newsletter.replace("/INBOX/", "/Gone/")
    unlisted = await call("mark_mail")(emails=[gone], read=True)
    assert code(unlisted) == "not_found"


async def test_a_change_cut_off_on_a_later_folder_never_says_its_emails_stayed(inbox, monkeypatch):
    # The connection may break after the server did it, so only the agent's look can tell.
    inbox.add(OWNER, Mail("Spam", "Shop <s@shop.example>", [OWNER], "Sale", "Now.", when("2026-12-11 10:00")))
    emails = [await _id_of("Statement"), await _id_of("Sale", folder="Spam")]
    move = mail_imap.Session.move

    def breaking(session, uids, folder):
        move(session, uids, folder)
        if session.opened.name == "Spam":
            raise mail_imap.MailError("mail_unavailable", "The connection broke; look before trying again.")

    monkeypatch.setattr(mail_imap.Session, "move", breaking)
    result = await call("move_mail")(emails=emails, folder="Archive")
    assert "1 email was already moved" in result.error and "look before trying again" in result.error
    assert "stayed" not in result.error


async def test_nothing_is_moved_or_deleted_from_a_folder_that_gathers_others(inbox):
    eid = await _id_of("Statement", folder="All Mail")
    result = await call("delete_mail")(emails=[eid])
    assert code(result) == "invalid_argument" and "own folder" in result.error
    assert len(inbox.in_folder(OWNER, "INBOX")) == 4


# ── What never leaks ─────────────────────────────────────────────────────


async def test_passwords_never_reach_a_result_a_log_or_a_usage_row(inbox, caplog, usage_log):
    with caplog.at_level(logging.DEBUG):
        results = [await call("list_mail_folders")(), await call("list_mail")(),
                   await call("save_mail_draft")(account=OWNER, to=["a@example.com"], subject="Hi", text="x")]
    assert_no_password(*(r.model_dump_json() for r in results), caplog.text, usage_log)


async def test_usage_rows_keep_no_sender_subject_or_text(inbox, usage_log):
    await call("list_mail")(account=OWNER, sender="Hélène", subject="photos", text="coast")
    params = json.dumps(usage_log, ensure_ascii=False)
    assert "Hélène" not in params and "photos" not in params and "coast" not in params


# ── Parsing, pure ────────────────────────────────────────────────────────


def test_a_draft_keeps_a_long_message_id_whole_and_its_body_in_short_lines():
    long_id = "<" + "x" * 120 + "@outlook.example>"
    draft = mail_message.Draft(sender=OWNER, to=["a@example.com"], cc=[], bcc=[], subject="Re: x",
                               body="word " * 400 + "\n", in_reply_to=long_id, references=long_id)
    raw = mail_message.build(draft)
    head, body = raw.split(b"\r\n\r\n", 1)
    assert f"In-Reply-To: {long_id}".encode() in head.split(b"\r\n")
    assert max(len(line) for line in body.split(b"\r\n")) <= 78


def test_mailbox_names_round_trip_through_modified_utf7():
    for name in ("INBOX", "Factures été", "A&B", "日本語", "Folders/Ünïcode & co"):
        assert mail_imap.decode_mailbox(mail_imap.encode_mailbox(name)) == name
    assert mail_imap.encode_mailbox("A&B") == "A&-B"


def test_a_nested_bodystructure_finds_the_plain_text_and_the_attachments():
    answer = (b'((("text" "plain" ("charset" "iso-8859-1") NIL NIL "quoted-printable" 10 1)'
              b'("text" "html" ("charset" "utf-8") NIL NIL "base64" 20 1) "alternative")'
              b'("application" "pdf" ("name" "=?utf-8?q?r=C3=A9sum=C3=A9.pdf?=") NIL NIL "base64" 30'
              b' NIL ("attachment" ("filename" "=?utf-8?q?r=C3=A9sum=C3=A9.pdf?=")) NIL NIL)'
              b' "mixed" ("boundary" "x") NIL NIL NIL)')
    structure = mail_imap.parse([answer])[0]
    parts = mail_message.parts(structure)
    body = mail_message.text_parts(parts)[0]
    assert (body.section, body.charset) == ("1.1", "iso-8859-1")
    (attachment,) = mail_message.attachments(parts)   # the HTML alternative is not an attachment
    assert attachment.filename == "résumé.pdf" and attachment.section == "2"


def test_a_text_part_not_shown_is_always_listed():
    # As Apple Mail writes a text around a picture, and an invitation or a text file sent inline.
    def leaf(kind, disposition="NIL"):
        return f'("text" "{kind}" ("charset" "utf-8") NIL NIL "7bit" 10 1 NIL {disposition} NIL NIL)'

    answer = (f'(({leaf("plain")}{leaf("html")}{leaf("calendar")} "alternative")'
              f'("image" "jpeg" NIL "<a>" NIL "base64" 30 NIL ("inline" ("filename" "a.jpg")) NIL NIL)'
              f'{leaf("plain")}{leaf("plain", '("inline" ("filename" "notes.txt"))')} "mixed" NIL NIL NIL NIL)')
    parts = mail_message.parts(mail_imap.parse([answer.encode()])[0])
    assert mail_message.text_parts(parts)[0].section == "1.1"
    assert [p.section for p in mail_message.attachments(parts)] == ["1.3", "2", "3", "4"]


async def test_an_email_whose_plain_text_is_blank_is_read_and_searched_in_its_html(inbox, monkeypatch):
    # The stand-in serves one text part per email, so this email's two are given here.
    def structure(_mail):
        return ('(("text" "plain" ("charset" "utf-8") NIL NIL "7bit" 2 1 NIL NIL NIL NIL)'
                '("text" "html" ("charset" "utf-8") NIL NIL "7bit" 40 1 NIL NIL NIL NIL)'
                ' "alternative" NIL NIL NIL NIL)')

    kinds = {1: "plain", 2: "html"}
    monkeypatch.setattr(fake, "bodystructure", structure)
    monkeypatch.setattr(fake, "part_header",
                        lambda _mail, n: f"Content-Type: text/{kinds[n]}; charset=utf-8\r\n\r\n".encode())
    monkeypatch.setattr(fake, "_part", lambda _mail, n: {1: b"\r\n", 2: b"<p>Your parcel is here.</p>"}[n])
    result = await call("read_mail")(email=await _id_of("Newsletter"))
    assert result.text == "Your parcel is here." and result.attachments is None and not any(
        "no text part" in n for n in result.notes)
    assert (await call("list_mail")(account=OWNER, subject="Newsletter", text="parcel")).total == 1


# ── Headers as senders really write them ─────────────────────────────────


@pytest.mark.parametrize("sender", ["=?utf-8?q?Free=0APrize?= <spam@example.com>", "undisclosed-recipients:;;", '"'])
async def test_an_email_with_a_malformed_header_never_hides_its_folder(inbox, sender):
    inbox.add(OWNER, Mail("INBOX", sender, [OWNER], "You won", "Click.", when("2026-12-11 10:00")))
    result = await call("list_mail")(account=OWNER)
    assert {"You won", "Your order 4471"} <= {e.subject for e in result.emails}


@pytest.mark.parametrize(("raw", "shown"), [
    ("From: Doe, Jane <jane@example.com>", "Doe, Jane <jane@example.com>"),
    ("From: [Forge] <noreply@example.com>", "[Forge] <noreply@example.com>"),
    ("From: Hélène <h@example.com>", "Hélène <h@example.com>"),
    ("From: =?utf-8?q?Free=0APrize?= <spam@example.com>", "Free Prize <spam@example.com>"),
    ("From: =?utf-8?q?H=C3=A9l=C3=A8ne?= <h@example.com>", "Hélène <h@example.com>"),
])
def test_a_sender_keeps_its_address_however_its_name_is_written(raw, shown):
    assert mail_message.headers(raw.encode() + b"\r\n\r\n").sender == shown


async def test_a_reply_to_an_unreadable_sender_asks_for_the_recipient(inbox):
    inbox.add(OWNER, Mail("INBOX", "Doe, Jane <jane@example.com>", [OWNER], "Question", "Coming?",
                          when("2026-12-11 10:00")))
    eid = await _id_of("Question")
    result = await call("save_mail_draft")(reply_to=eid, text="Yes.")
    assert code(result) == "invalid_argument" and "give `to`" in result.error and "jane@example.com" in result.error
    assert inbox.in_folder(OWNER, "Drafts") == []
    assert (await call("save_mail_draft")(reply_to=eid, to=["jane@example.com"], text="Yes.")).error is None
