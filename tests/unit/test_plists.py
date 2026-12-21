"""Plist readers. Synthetic files only; empty VIP is a required case."""

from __future__ import annotations

import plistlib
from pathlib import Path

from mailctl.engine import plists
from mailctl.engine.plists import (
    BIOME_ABSENT,
    BIOME_PRESENT,
    apply_flag_names,
    biome_schema_status,
    decode_flag_mailboxes,
    decode_rules,
    decode_signatures,
    decode_smart_mailboxes,
    decode_vips,
    decode_vip_mailboxes,
    mailbox_category_last_seen,
    read_plist,
    unwrap_ubiquitous,
)


def test_empty_vip_dict():
    assert decode_vips({}) == {"vips": [], "count": 0}
    assert decode_vips(None) == {"vips": [], "count": 0}


def test_empty_vip_plist_file(tmp_path: Path):
    path = tmp_path / "VIPs.plist"
    path.write_bytes(plistlib.dumps({}))
    assert decode_vips(read_plist(path))["vips"] == []


def test_populated_vip_and_mailboxes():
    decoded = decode_vips({"vip.user@example.test": "Synthetic VIP"})
    assert decoded["count"] == 1
    assert decoded["vips"][0]["email"] == "vip.user@example.test"
    mailboxes = decode_vip_mailboxes(
        {"AAAA-BBBB-CCCC-DDDD": {"MailboxUnreadCount": 3}}
    )
    assert mailboxes == [{"mailbox": "AAAA-BBBB-CCCC-DDDD", "unreadCount": 3}]


def test_every_address_mail_lists_for_a_vip_counts(monkeypatch):
    """Mail keeps a VIP's addresses in a list, `EmailAddresses`. `is:vip` used to match nothing."""
    saved = {"id-1": {"Name": "Ada", "EmailAddresses": ["ada@example.test", "ada@work.example.test"]}}
    monkeypatch.setattr(plists, "read_plist_if_present", lambda path: saved)
    assert plists.vip_addresses() == ["ada@example.test", "ada@work.example.test"]
    vip = decode_vips(saved)["vips"][0]
    assert (vip["name"], vip["email"], vip["emails"]) == ("Ada", "ada@example.test", saved["id-1"]["EmailAddresses"])


def test_mailbox_categories_last_seen_and_display():
    plist = {
        "data": {
            "mailbox-category-h://synthetic": {
                "value": {
                    "category": 0,
                    "mailbox": "x-apple-mail-mailbox://synthetic-inbox",
                    "ls": 1_746_000_000,
                    "lsd": 1_746_000_100,
                }
            },
            "mailbox-category-h://promo": {
                "value": {
                    "category": 3,
                    "mailbox": "x-apple-mail-mailbox://synthetic-inbox",
                    "ls": 1_746_000_200,
                    "lsd": 1_746_000_300,
                }
            },
        }
    }
    items = mailbox_category_last_seen(plist)
    assert len(items) == 2
    by_cat = {item["category"]: item for item in items}
    assert by_cat["primary"]["mailbox"] == "x-apple-mail-mailbox://synthetic-inbox"
    assert by_cat["primary"]["lastSeen"].endswith("Z")
    assert by_cat["primary"]["lastSeenDisplay"].endswith("Z")
    assert by_cat["promotions"]["categoryCode"] == 3


def test_unwrap_ubiquitous_and_flags():
    raw = {"data": {"flag-1": {"value": {"MailboxUnreadCount": 4}}}}
    assert unwrap_ubiquitous(raw)["flag-1"]["MailboxUnreadCount"] == 4
    flags = decode_flag_mailboxes(raw)
    assert flags[0]["id"] == 1
    assert flags[0]["unreadCount"] == 4
    named = apply_flag_names(flags, {"FlagNames": {1: "Work"}})
    assert named[0]["name"] == "Work"
    assert named[0]["nameSource"] == "prefs"
    unnamed = apply_flag_names(flags, {})
    assert "name" not in unnamed[0]
    nested = decode_flag_mailboxes(
        {"mailboxes": {"flag-0": {"MailboxUnreadCount": 0}, "flag-1": {"MailboxUnreadCount": 2}}}
    )
    assert {item["id"] for item in nested} == {0, 1}
    assert all(item["key"].startswith("flag-") for item in nested)


def test_smart_mailboxes_and_rules_are_definitions_only():
    smart = decode_smart_mailboxes(
        [{"MailboxName": "Unread from list", "MailboxID": "sm-1", "Criteria": [{"Name": "read"}]}],
        {"sm-1": {"expanded": True}},
    )
    assert smart[0]["name"] == "Unread from list"
    assert smart[0]["evaluated"] is False
    live_shaped = decode_smart_mailboxes(
        [
            {
                "MailboxName": "Today",
                "MailboxID": "sm-today",
                "MailboxAllCriteriaMustBeSatisfied": True,
                "MailboxCriteria": [{"Header": "DateLastViewed", "Name": "today"}],
            }
        ]
    )
    assert live_shaped[0]["criteria"][0]["Name"] == "today"
    assert live_shaped[0]["allCriteriaMustBeSatisfied"] is True
    rules = decode_rules(
        [{"RuleName": "File receipts", "UniqueId": "r1", "Enabled": True}],
        [{"RuleName": "Local only", "UniqueId": "r2"}],
        {"r1": True, "r2": False},
    )
    assert {item["name"] for item in rules} == {"File receipts", "Local only"}
    by_id = {item["id"]: item for item in rules}
    assert by_id["r1"]["synced"] is True
    assert by_id["r1"]["active"] is True
    assert by_id["r2"]["synced"] is False
    assert by_id["r2"]["active"] is False
    live_rule = decode_rules(
        [{"RuleName": "News From Apple", "RuleId": "rule-apple", "Criteria": [{"Header": "From"}]}],
        None,
        {"rule-apple": False},
    )
    assert live_rule[0]["id"] == "rule-apple"
    assert live_rule[0]["active"] is False
    # Mail kept no on/off state for this rule: the field is left out, not null.
    assert "active" not in decode_rules([{"RuleName": "News From Apple", "RuleId": "rule-apple"}])[0]


def test_signatures_optional_body():
    catalog = {"sig-1": {"SignatureName": "Team", "UniqueId": "sig-1"}}
    files = [("sig-1.mailsignature", "Name: Team\n\nThanks,\nTeam")]
    listed = decode_signatures(catalog, files, include_body=False)
    assert listed[0]["name"] == "Team"
    assert "body" not in listed[0]
    with_body = decode_signatures(catalog, files, include_body=True)
    assert "Thanks," in with_body[0]["body"]


def test_biome_present_not_decoded(tmp_path: Path):
    assert biome_schema_status(tmp_path) == BIOME_ABSENT
    (tmp_path / "BiomeStream" / "mailIntelligence").mkdir(parents=True)
    assert biome_schema_status(tmp_path) == BIOME_PRESENT
    assert BIOME_PRESENT == "present, not_decoded"
    nested = tmp_path / "v10"
    (nested / "MailData" / "BiomeStream" / "mailIntelligence").mkdir(parents=True)
    assert biome_schema_status(nested) == BIOME_PRESENT


def test_plist_dates_print_as_utc_iso():
    """A smart mailbox or rule with a date criterion holds a datetime."""
    from datetime import datetime

    from mailctl.jsonutil import dumps

    loaded = plistlib.loads(plistlib.dumps([
        {"MailboxName": "This year", "MailboxID": "sm-date",
         "MailboxCriteria": [{"Header": "DateReceived", "DateValue": datetime(2026, 1, 1, 9, 30)}]},
    ]))
    assert '"DateValue":"2026-01-01T09:30:00Z"' in dumps(decode_smart_mailboxes(loaded), pretty=False)
