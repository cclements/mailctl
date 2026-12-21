"""Shared list contracts across ordinary reads and category views."""
import sqlite3
import plistlib

import pytest

from mailctl.engine.dispatch import execute_hosted
from tests.unit.conftest import ACCOUNT_UUID, LOCAL_UUID


def run(command, *args):
    return execute_hosted([command, *args])


@pytest.mark.parametrize("command", ["recent", "inbox"])
def test_thread_pages_keep_conversations_whole(mail_env, command):
    with sqlite3.connect(mail_env / "MailData/Envelope Index") as conn:
        conn.execute("UPDATE messages SET deleted = 1 WHERE ROWID NOT IN (1, 2, 9865)")
        conn.execute("UPDATE messages SET conversation_id = 70, date_received = ROWID + 30000 WHERE ROWID IN (1, 2)")
    first = run(command, "--threads", "--limit", "1")
    assert first["count"] == 2
    assert first["meta"]["returned"] == 1
    thread = first["threads"][0]
    # Invoice 9865 has the newest date in the fixture.
    assert {m["id"] for m in thread["messages"]} == {9865}
    second = run(command, "--threads", "--limit", "1", "--offset", "1")
    thread = second["threads"][0]
    assert {m["id"] for m in thread["messages"]} == {1, 2}
    assert thread["latest"]["id"] == 2
    assert run("thread", "conv:70")["latest"]["id"] == 2


@pytest.mark.parametrize("command", ["inbox", "urgent", "follow-up", "high-impact", "send-later"])
def test_account_filter_applies_to_all_mailboxes(mail_env, command):
    with sqlite3.connect(mail_env / "MailData/Envelope Index") as conn:
        box = conn.execute("SELECT ROWID FROM mailboxes WHERE url LIKE ? LIMIT 1", (f"%{LOCAL_UUID}%",)).fetchone()[0]
        conn.execute("UPDATE messages SET mailbox = ? WHERE ROWID = 1", (box,))
        conn.execute("DELETE FROM labels WHERE message_id = 1")
        # Every message is a follow-up and a scheduled send, so only the filter can narrow them.
        conn.execute("UPDATE message_global_data SET follow_up_start_date = 1700000000, send_later_date = 1700000000")
    result = run(command, "--all-mailboxes", "--account", LOCAL_UUID)
    assert all(m["mailbox"]["account"] == LOCAL_UUID for m in result["messages"])
    if command in {"inbox", "follow-up", "send-later"}:
        assert {m["id"] for m in result["messages"]} == {1}
    if command in {"urgent", "high-impact"}:
        assert result["count"] == 0


def test_category_counts_respect_explicit_scope(mail_env):
    inbox = run("inbox", "--all-mailboxes", "--account", LOCAL_UUID)
    counts = run("categories", "--all-mailboxes", "--account", LOCAL_UUID)
    assert counts["total"] == inbox["count"]
    mailbox = run("inbox", "--all-mailboxes", "--mailbox", "sent", "--account", ACCOUNT_UUID)
    counts = run("categories", "--all-mailboxes", "--mailbox", "sent", "--account", ACCOUNT_UUID)
    assert counts["total"] == mailbox["count"]
    assert run("categories", "--unread")["total"] == run("inbox", "--unread")["count"]
    assert run("categories", "--since", "2099-01-01")["total"] == 0


def test_display_sort_and_full_fields_match_across_views(mail_env):
    with sqlite3.connect(mail_env / "MailData/Envelope Index") as conn:
        conn.execute("UPDATE messages SET display_date = 9999999999 WHERE ROWID = 1")
    ordinary = run("recent", "--mailbox", "inbox", "--sort", "display", "--fields", "full")
    category = run("inbox", "--sort", "display", "--fields", "full")
    assert [m["id"] for m in category["messages"]] == [m["id"] for m in ordinary["messages"]]
    for expected, actual in zip(ordinary["messages"], category["messages"]):
        for key, value in expected.items():
            assert actual[key] == value, key


def test_vip_search_uses_the_list_reported_by_vips(mail_env):
    (mail_env / "MailData/VIPs.plist").write_bytes(plistlib.dumps({"sender@example.test": {"name": "Sender"}}))
    assert run("vips")["vips"][0]["email"] == "sender@example.test"
    result = run("search", "is:vip")
    assert result["messages"]
    assert all(m["from"]["address"] == "sender@example.test" for m in result["messages"])
    result = run("search", "--", "-is:vip")
    assert all(m["from"]["address"] != "sender@example.test" for m in result["messages"])


def test_empty_vip_list_has_no_matches_and_negation_keeps_messages(mail_env):
    assert run("search", "is:vip")["count"] == 0
    assert run("search", "--", "-is:vip")["count"] == run("recent")["count"]


def test_reminder_totals_and_account_scope_apply_before_paging(mail_env):
    with sqlite3.connect(mail_env / "MailData/Envelope Index") as conn:
        conn.execute("UPDATE message_global_data SET read_later_date = 1790000000 WHERE ROWID IN (SELECT global_message_id FROM messages WHERE ROWID IN (1, 2))")
    page = run("remind-me", "--limit", "1")
    assert page["count"] == 2
    assert len(page["reminders"]) == 1
    assert run("remind-me", "--limit", "0")["count"] == 2
    assert run("remind-me", "--account", LOCAL_UUID)["count"] == 0
    assert run("summaries", "--account", LOCAL_UUID)["count"] == 0
