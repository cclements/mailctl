from __future__ import annotations

import pytest

from mailctl.engine.accounts import (
    heuristic_role,
    load_accounts_db,
    load_directory,
    match_account,
    match_mailboxes,
    unarchive_keyed,
)
from mailctl.engine.store import EnvelopeStore
from tests.unit.conftest import (
    ACCOUNT_UUID,
    GOOGLE_IMAP_UUID,
    GOOGLE_PARENT_UUID,
    ICLOUD_IMAP_UUID,
    ICLOUD_PARENT_UUID,
    LOCAL_UUID,
)


def test_accounts_from_accounts4(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, mailboxes, warnings = load_directory(store, mail_root=mail_env)
        ids = {account.id for account in accounts}
        assert ACCOUNT_UUID in ids
        assert LOCAL_UUID in ids
        imap = next(account for account in accounts if account.id == ACCOUNT_UUID)
        assert imap.role_source == "accounts"
        assert imap.roles["drafts"] == "Drafts"
        assert imap.gmail_label_stores is True
        assert "sender@example.test" in imap.addresses
        inbox = next(box for box in mailboxes if box.role == "inbox")
        assert inbox.account_id == ACCOUNT_UUID
        all_mail = next(box for box in mailboxes if box.role == "all-mail")
        assert "All Mail" in all_mail.path
        send_later = next(box for box in mailboxes if box.role == "send-later")
        assert send_later.account_id == LOCAL_UUID
    finally:
        store.close()


def test_heuristic_roles():
    assert heuristic_role("INBOX", "INBOX") == "inbox"
    assert heuristic_role("[Gmail]/All Mail", "All Mail") == "all-mail"
    assert heuristic_role("Sent Messages", "Sent Messages") == "sent"
    assert heuristic_role("Deleted Messages", "Trash") == "trash"
    assert heuristic_role("SendLater", "SendLater") == "send-later"


def test_accounts_db_override_and_heuristic_fallback(mail_env, tmp_path, monkeypatch):
    monkeypatch.setenv("MAILCTL_ACCOUNTS_DB", str(tmp_path / "missing.sqlite"))
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, mailboxes, warnings = load_directory(
            store, accounts_db=tmp_path / "missing.sqlite", mail_root=mail_env
        )
        assert accounts
        assert all(account.role_source == "heuristic" for account in accounts)
        assert any(box.role == "inbox" for box in mailboxes)
        assert "accounts_unreadable" in warnings
    finally:
        store.close()


def test_match_account_and_mailbox(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, mailboxes, _warnings = load_directory(store, mail_root=mail_env)
        assert match_account(accounts, "widget imap") is not None
        assert match_account(accounts, ACCOUNT_UUID) is not None
        assert match_account(accounts, "sender@example.test") is not None
        assert match_account(accounts, "icloud").id == ICLOUD_IMAP_UUID
        assert match_account(accounts, "ada@icloud.example.test").id == ICLOUD_IMAP_UUID
        assert match_account(accounts, ICLOUD_IMAP_UUID).id == ICLOUD_IMAP_UUID
        assert match_account(accounts, "work").id == GOOGLE_IMAP_UUID
        assert match_account(accounts, "ada@work.example.test").id == GOOGLE_IMAP_UUID
        assert match_mailboxes(mailboxes, "inbox")
        assert match_mailboxes(mailboxes, "2")[0].id == 2
    finally:
        store.close()


def test_child_imap_inherits_parent_name_and_addresses(mail_env, tmp_path):
    accounts, warnings = load_accounts_db(tmp_path / "Accounts4.sqlite")
    assert "accounts_unreadable" not in warnings
    icloud = next(account for account in accounts if account.id == ICLOUD_IMAP_UUID)
    google = next(account for account in accounts if account.id == GOOGLE_IMAP_UUID)
    local = next(account for account in accounts if account.id == LOCAL_UUID)
    assert icloud.name == "iCloud"
    assert icloud.type == "com.apple.account.IMAP"
    assert "ada@icloud.example.test" in icloud.addresses
    assert "fed@icloud.example.test" in icloud.addresses
    assert icloud.parent_id == ICLOUD_PARENT_UUID
    assert icloud.parent_name == "iCloud"
    assert icloud.parent_type == "com.apple.account.AppleAccount"
    payload = icloud.to_json()
    assert payload["id"] == ICLOUD_IMAP_UUID
    assert payload["name"] == "iCloud"
    assert payload["type"] == "com.apple.account.IMAP"
    assert payload["parent"] == {
        "id": ICLOUD_PARENT_UUID,
        "name": "iCloud",
        "type": "com.apple.account.AppleAccount",
    }
    assert google.name == "Work"
    assert google.type == "com.apple.account.IMAP"
    assert google.addresses == ["ada@work.example.test"]
    assert google.parent_id == GOOGLE_PARENT_UUID
    assert google.parent_name == "Work"
    assert google.parent_type == "com.apple.account.Google"
    assert local.name == "On My Mac"
    assert local.type == "com.apple.account.OnMyDevice"
    assert local.parent_id is None
    assert "parent" not in local.to_json()
    assert match_account(accounts, "icloud") is icloud
    assert match_account(accounts, "ada@icloud.example.test") is icloud
    assert match_account(accounts, ICLOUD_IMAP_UUID) is icloud
    assert match_account(accounts, "work") is google


def test_icloud_special_mailboxes_use_folder_heuristics(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, _mailboxes, _warnings = load_directory(store, mail_root=mail_env)
        icloud = next(account for account in accounts if account.id == ICLOUD_IMAP_UUID)
        assert icloud.role_source == "heuristic"
        assert icloud.roles["inbox"] == "INBOX"
        assert icloud.roles["drafts"] == "Drafts"
        assert icloud.roles["sent"] == "Sent Messages"
        assert icloud.roles["trash"] == "Deleted Messages"
        assert icloud.roles["junk"] == "Junk"
        assert icloud.roles["archive"] == "Archive"
        widget = next(account for account in accounts if account.id == ACCOUNT_UUID)
        assert widget.role_source == "accounts"
        assert widget.roles["drafts"] == "Drafts"
        parent_ids = {account.id for account in accounts}
        assert ICLOUD_PARENT_UUID not in parent_ids
        assert GOOGLE_PARENT_UUID not in parent_ids
    finally:
        store.close()


def test_unarchive_roundtrip():
    from tests.fixtures.builders import make_keyed_archive

    blob = make_keyed_archive({"com.apple.Dataclass.Mail": {"DraftsMailboxName": "Drafts", "flag": True}})
    decoded = unarchive_keyed(blob)
    assert decoded["com.apple.Dataclass.Mail"]["DraftsMailboxName"] == "Drafts"
    assert decoded["com.apple.Dataclass.Mail"]["flag"] is True


def test_a_gmail_mailbox_marks_only_its_own_account_without_accounts4(mail_env, tmp_path):
    """Mail stores `[Gmail]` as `%5BGmail%5D` in the URL, so the fallback never matched."""
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, _mailboxes, _warnings = load_directory(
            store, accounts_db=tmp_path / "missing.sqlite", mail_root=mail_env
        )
    finally:
        store.close()
    flagged = {account.id for account in accounts if account.gmail_label_stores}
    assert flagged == {ACCOUNT_UUID}


def test_orphaned_account_properties_are_skipped(mail_env, tmp_path):
    # Real Accounts4 databases can hold property rows whose owner was deleted (ZOWNER NULL).
    import sqlite3

    db = tmp_path / "Accounts4.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO ZACCOUNTPROPERTY(ZOWNER, ZKEY, ZVALUE) VALUES (NULL, 'Orphan', NULL)")
    conn.commit()
    conn.close()
    accounts, warnings = load_accounts_db(db)
    assert warnings == []
    imap = next(account for account in accounts if account.id == ACCOUNT_UUID)
    assert "sender@example.test" in imap.addresses


def _add_mailboxes(mail_env, urls: list[str]) -> None:
    import sqlite3

    with sqlite3.connect(mail_env / "MailData" / "Envelope Index") as conn:
        for url in urls:
            conn.execute("INSERT INTO mailboxes(url) VALUES (?)", (url,))


def _directory(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        accounts, mailboxes, _warnings = load_directory(store, mail_root=mail_env)
    finally:
        store.close()
    return accounts, mailboxes


def _set_mail_props(mail_env, sql: str, props: dict, *args) -> None:
    import sqlite3

    from tests.fixtures.builders import make_keyed_archive

    with sqlite3.connect(mail_env.parent / "Accounts4.sqlite") as conn:
        conn.execute(sql, (*args, make_keyed_archive({"com.apple.Dataclass.Mail": props})))


def test_blank_or_url_fragment_names_no_mailbox(mail_env):
    """A scheme, a UUID fragment, or `%20` is part of a URL, not of a mailbox name."""
    accounts, mailboxes = _directory(mail_env)
    for token in ("", "  ", "imap", "20", "aaaa"):
        assert match_mailboxes(mailboxes, token) == [], token
    assert [box.id for box in match_mailboxes(mailboxes, f"imap://{ACCOUNT_UUID}/Sent%20Messages")] == [4]
    assert match_account(accounts, " ") is None


def test_exchange_and_uk_gmail_mailboxes_get_their_roles(mail_env):
    exchange = "11111111-2222-4333-8444-555555555555"
    uk_gmail = "22222222-3333-4444-8555-666666666666"
    _add_mailboxes(mail_env, [
        f"ews://{exchange}/Sent%20Items",
        f"ews://{exchange}/Deleted%20Items",
        f"ews://{exchange}/Junk%20Email",
        f"ews://{exchange}/Presentations",
        f"imap://{uk_gmail}/%5BGoogle%20Mail%5D/All%20Mail",
        f"imap://{uk_gmail}/%5BGoogle%20Mail%5D/Bin",
    ])
    accounts, mailboxes = _directory(mail_env)
    roles = {(box.account_id, box.path): box.role for box in mailboxes}
    assert roles[(exchange, "Sent Items")] == "sent"
    assert roles[(exchange, "Deleted Items")] == "trash"
    assert roles[(exchange, "Junk Email")] == "junk"
    assert roles[(exchange, "Presentations")] is None
    assert heuristic_role("Junk E-mail", "Junk E-mail") == "junk"
    assert roles[(uk_gmail, "[Google Mail]/All Mail")] == "all-mail"
    assert roles[(uk_gmail, "[Google Mail]/Bin")] == "trash"
    assert next(account for account in accounts if account.id == uk_gmail).gmail_label_stores is True


def test_folders_inside_user_folders_get_no_role(mail_env):
    """`Projects/Inbox` is a user's folder; `[Gmail]/Sent Mail` and `INBOX/Sent` are the server's."""
    _add_mailboxes(mail_env, [
        f"imap://{ACCOUNT_UUID}/Projects/Inbox",
        f"imap://{ACCOUNT_UUID}/Clients/Archive",
        f"imap://{ACCOUNT_UUID}/Work/Drafts",
        f"imap://{ACCOUNT_UUID}/Old/Trash",
        f"imap://{ACCOUNT_UUID}/%5BGmail%5D/Sent%20Mail",
        f"imap://{ACCOUNT_UUID}/INBOX/Sent",
    ])
    _accounts, mailboxes = _directory(mail_env)
    roles = {box.path: box.role for box in mailboxes if box.account_id == ACCOUNT_UUID}
    for path in ("Projects/Inbox", "Clients/Archive", "Work/Drafts", "Old/Trash"):
        assert roles[path] is None, path
    assert roles["[Gmail]/Sent Mail"] == "sent"
    assert roles["INBOX/Sent"] == "sent"


def test_heuristics_fill_the_roles_accounts4_leaves_out(mail_env):
    """Accounts4 can name the drafts and leave the archive to the server."""
    partial = "44444444-5555-4666-8777-888888888888"
    _add_mailboxes(mail_env, [f"imap://{partial}/{name}" for name in ("INBOX", "Drafts", "Archive", "Sent%20Messages")])
    _set_mail_props(
        mail_env,
        "INSERT INTO ZACCOUNT(Z_PK, ZACCOUNTTYPE, ZACCOUNTDESCRIPTION, ZIDENTIFIER, ZDATACLASSPROPERTIES) "
        "VALUES (20, 1, 'Partial IMAP', ?, ?)",
        {"DraftsMailboxName": "Drafts", "HasServerDefinedArchiveMailbox": True},
        partial,
    )
    accounts, _mailboxes = _directory(mail_env)
    account = next(item for item in accounts if item.id == partial)
    assert account.roles == {"drafts": "Drafts", "inbox": "INBOX", "archive": "Archive", "sent": "Sent Messages"}
    assert account.role_source == "accounts"


@pytest.mark.parametrize("archive_name", ["[Gmail]/All Mail", None])
def test_gmail_all_mail_answers_to_archive_and_all_mail(mail_env, archive_name):
    """Accounts4 may name `[Gmail]/All Mail` as the archive, or name no archive at all."""
    import sqlite3

    with sqlite3.connect(mail_env / "MailData" / "Envelope Index") as conn:
        conn.execute("DELETE FROM mailboxes WHERE ROWID = 8")  # the fixture's own Archive
    props = {"ShouldUseGmailLabelStores": True, "HasServerDefinedAllMailMailbox": True}
    if archive_name:
        props["ArchiveMailboxName"] = archive_name
    _set_mail_props(mail_env, "UPDATE ZACCOUNT SET ZDATACLASSPROPERTIES = ? WHERE Z_PK = 1", props)
    _accounts, mailboxes = _directory(mail_env)
    for role in ("all-mail", "archive"):
        assert [box.id for box in match_mailboxes(mailboxes, role, account_id=ACCOUNT_UUID)] == [5], role


def test_one_name_for_two_accounts_is_ambiguous():
    """Internet Accounts names every Gmail account `Google`."""
    import pytest

    from mailctl.engine.accounts import Account
    from mailctl.engine.errors import UsageError

    first = Account(id="G1", name="Google", type="com.apple.account.IMAP", addresses=["one@example.test"])
    second = Account(id="G2", name="Google", type="com.apple.account.IMAP", addresses=["two@example.test"])
    with pytest.raises(UsageError) as exc:
        match_account([first, second], "google")
    assert exc.value.code == "account_ambiguous"
    assert "G1" in str(exc.value) and "G2" in str(exc.value)
    assert match_account([first, second], "G2") is second


DUTCH = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
DUTCH_ROLES = {
    "inbox": "Postvak IN", "drafts": "Concepten", "sent": "Verzonden items", "junk": "Ongewenste e-mail",
    "trash": "Verwijderde items", "archive": "Archiveren",
}


def _add_dutch_exchange(mail_env, names, props=None) -> None:
    """A Dutch Exchange account, holding the folders named, with Accounts4's `props` for it."""
    from urllib.parse import quote

    _add_mailboxes(mail_env, [f"ews://{DUTCH}/{quote(name)}" for name in names])
    _set_mail_props(
        mail_env,
        "INSERT INTO ZACCOUNT(Z_PK, ZACCOUNTTYPE, ZACCOUNTDESCRIPTION, ZIDENTIFIER, ZDATACLASSPROPERTIES) "
        "VALUES (30, 1, 'Werk', ?, ?)",
        props or {},
        DUTCH,
    )


def _dutch_roles(mail_env) -> tuple[dict, dict]:
    accounts, mailboxes = _directory(mail_env)
    account = next(item for item in accounts if item.id == DUTCH)
    return account.roles, {box.path: box.role for box in mailboxes if box.account_id == DUTCH and box.role}


@pytest.mark.parametrize("props", [
    {},  # Mail saved nothing: go by the language of the inbox
    {f"{key}MailboxName": DUTCH_ROLES[role] for key, role in (
        ("Inbox", "inbox"), ("Drafts", "drafts"), ("SentMessages", "sent"),
        ("Junk", "junk"), ("Trash", "trash"), ("Archive", "archive"))},
])
def test_localized_exchange_folders_beat_their_english_duplicates(mail_env, props):
    _add_dutch_exchange(mail_env, ["Archive", "Drafts", "Junk", *DUTCH_ROLES.values()], props)
    special, by_path = _dutch_roles(mail_env)
    assert special == DUTCH_ROLES
    assert by_path == {path: role for role, path in DUTCH_ROLES.items()}


def test_english_names_fill_what_the_accounts_language_leaves_open(mail_env):
    _add_dutch_exchange(mail_env, ["Postvak IN", "Archive"])
    assert _dutch_roles(mail_env)[0] == {"inbox": "Postvak IN", "archive": "Archive"}


def test_one_folder_is_the_archive_when_two_names_could_be(mail_env):
    _add_dutch_exchange(mail_env, ["Archief", "Postvak IN", "Archiveren"])
    assert _dutch_roles(mail_env) == (
        {"inbox": "Postvak IN", "archive": "Archiveren"}, {"Postvak IN": "inbox", "Archiveren": "archive"})


@pytest.mark.parametrize(("language", "inbox", "trash"), [
    ("French", "Boîte de réception", "Éléments supprimés"),
    ("Slovak, whose inbox is also Czech's", "Doručená pošta", "Odstránené položky"),
    ("Brazilian Portuguese", "Caixa de entrada", "Itens Excluídos"),
    ("Japanese", "受信トレイ", "削除済みアイテム"),
])
def test_other_languages(mail_env, language, inbox, trash):
    """Mail stores accents apart in some mailbox URLs, so these arrive decomposed."""
    import unicodedata

    _add_dutch_exchange(mail_env, [unicodedata.normalize("NFD", name) for name in (inbox, trash)])
    roles = {role: unicodedata.normalize("NFC", path) for role, path in _dutch_roles(mail_env)[0].items()}
    assert roles == {"inbox": inbox, "trash": trash}


def test_a_folder_named_like_a_translated_inbox_is_not_one_on_imap(mail_env):
    imap = "33333333-4444-4555-8666-777777777777"
    _add_mailboxes(mail_env, [f"imap://{imap}/{name}" for name in ("INBOX", "Postvak%20IN", "Archive", "Archiveren")])
    _accounts, mailboxes = _directory(mail_env)
    roles = {box.path: box.role for box in mailboxes if box.account_id == imap}
    assert roles == {"INBOX": "inbox", "Postvak IN": None, "Archive": "archive", "Archiveren": None}
