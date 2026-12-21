#!/usr/bin/env python3
"""Build a tiny synthetic Mail V10 tree for MailCTL unit tests.

No production engine logic. No real mail. Addresses and subjects are
fake (@example.test). The Envelope Index uses the reference store's
DDL from envelope_index_schema.sql (schema only, not rows).

    python3 tests/fixtures/make_store.py --out /tmp/mailctl-fixture

Point the engine at the tree with MAILCTL_MAIL_ROOT and
MAILCTL_CAPABILITY_HOST=direct.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import sqlite3
import sys
from pathlib import Path
from urllib.parse import unquote

SCHEMA_PATH = Path(__file__).with_name("envelope_index_schema.sql")

STORE_UUID = "33333333-3333-4333-8333-333333333333"
ACCOUNT_IMAP = "11111111-1111-4111-8111-111111111111"
ACCOUNT_LOCAL = "22222222-2222-4222-8222-222222222222"

# Stable Unix seconds in 2026 so dates are deterministic without matching
# the live reference-store census from 2026-09-18.
EPOCH = 1_776_398_400  # 2026-04-15T12:00:00Z


def emlx_digit_dirs(rowid: int) -> Path:
    """Reversed decimal digits of ROWID // 1000. Empty when ROWID < 1000."""
    n = rowid // 1000
    if n == 0:
        return Path()
    return Path(*reversed(str(n)))


def mbox_relative(url: str) -> Path:
    rest = url.split("://", 1)[1]
    _host, _, path = rest.partition("/")
    parts = [f"{unquote(part)}.mbox" for part in path.split("/") if part]
    return Path(*parts)


def account_uuid(url: str) -> str:
    rest = url.split("://", 1)[1]
    host, _, _path = rest.partition("/")
    return host


def emlx_path(root: Path, url: str, rowid: int, kind: str = "emlx") -> Path:
    digits = emlx_digit_dirs(rowid)
    return (
        root
        / account_uuid(url)
        / mbox_relative(url)
        / STORE_UUID
        / "Data"
        / digits
        / "Messages"
        / f"{rowid}.{kind}"
    )


def attachments_dir(root: Path, url: str, rowid: int, part_id: str) -> Path:
    digits = emlx_digit_dirs(rowid)
    return (
        root
        / account_uuid(url)
        / mbox_relative(url)
        / STORE_UUID
        / "Data"
        / digits
        / "Attachments"
        / str(rowid)
        / part_id
    )


def write_emlx(path: Path, rfc822: bytes, trailer: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = f"{len(rfc822):10d}\n".encode("ascii")
    trailer_bytes = plistlib.dumps(trailer, fmt=plistlib.FMT_XML)
    path.write_bytes(header + rfc822 + trailer_bytes)


def simple_rfc822(
    *,
    sender: str,
    to: str,
    subject: str,
    body: str,
    message_id: str,
    extra_headers: list[str] | None = None,
) -> bytes:
    lines = [
        f"From: {sender}",
        f"To: {to}",
        f"Subject: {subject}",
        f"Message-ID: {message_id}",
        "Date: Wed, 15 Apr 2026 12:00:00 +0000",
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
    ]
    if extra_headers:
        lines.extend(extra_headers)
    lines.append("")
    lines.append(body)
    if not body.endswith("\n"):
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def multipart_partial_rfc822() -> bytes:
    """text/plain + text/html kept; IMAGE/PNG cut with X-Apple-Content-Length."""
    return (
        "From: promo@example.test\n"
        "To: user@example.test\n"
        "Subject: Sale 40 percent\n"
        "Message-ID: <promo-103@example.test>\n"
        "Date: Wed, 15 Apr 2026 12:00:00 +0000\n"
        "MIME-Version: 1.0\n"
        "List-Unsubscribe: <mailto:unsub@example.test>, <https://example.test/unsub>\n"
        "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        "Content-Type: multipart/mixed; boundary=APPLE-MAIL-PART\n"
        "\n"
        "--APPLE-MAIL-PART\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        "40 percent off this week.\n"
        "--APPLE-MAIL-PART\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        "<p>40 percent off this week.</p>\n"
        "--APPLE-MAIL-PART\n"
        "Content-Type: IMAGE/PNG; name=\"receipt.png\"\n"
        "Content-Transfer-Encoding: 7bit\n"
        "Content-ID: <2.2>\n"
        "X-Apple-Content-Length: 128\n"
        "\n"
        "--APPLE-MAIL-PART--\n"
    ).encode("utf-8")


def minimal_png(size: int = 128) -> bytes:
    # Valid-looking PNG signature plus padding. Not a real image decode target.
    sig = b"\x89PNG\r\n\x1a\n"
    return (sig + b"\x00" * (size - len(sig)))[:size]


def generated_summary_archive(top_line: str, synopsis: str) -> bytes:
    """NSKeyedArchiver-shaped blob. $top keys resolve to strings via UIDs."""
    payload = {
        "$version": 100000,
        "$archiver": "NSKeyedArchiver",
        "$top": {
            "generatedSummary.topLine": plistlib.UID(1),
            "generatedSummary.synopsis": plistlib.UID(2),
        },
        "$objects": ["$null", top_line, synopsis],
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_BINARY)


def apply_schema(conn: sqlite3.Connection) -> None:
    if not SCHEMA_PATH.is_file():
        raise SystemExit(f"missing schema file: {SCHEMA_PATH}")
    sql = SCHEMA_PATH.read_text()
    # sqlite_sequence is created by AUTOINCREMENT; a second CREATE fails.
    filtered = "\n".join(
        line
        for line in sql.splitlines()
        if not line.startswith("CREATE TABLE sqlite_sequence")
    )
    conn.executescript(filtered)


def write_plist(path: Path, payload: object, *, fmt: int = plistlib.FMT_BINARY) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(payload, handle, fmt=fmt)


def persist_dict(path: Path, data: dict, version: int = 1) -> None:
    write_plist(path, {"data": data, "version": version}, fmt=plistlib.FMT_BINARY)


def write_mailbox_info(root: Path, url: str, mailbox_id: str, name: str) -> None:
    info = root / account_uuid(url) / mbox_relative(url) / "Info.plist"
    write_plist(info, {"MailboxID": mailbox_id, "MailboxName": name})


def populate_index(conn: sqlite3.Connection) -> dict:
    """Insert synthetic rows. Returns a manifest of ids and roles."""
    cur = conn.cursor()

    # --- properties (version 4 / minor 90006 / CategorizationVersion 3)
    properties = [
        ("version", "4"),
        ("minor_version", "90006"),
        ("UUID", STORE_UUID),
        ("CategorizationVersion", 3),
        ("feature2026_version", 1),
        ("last_write_version", "4"),
        ("last_write_minor_version", "90006"),
        ("last_write_framework_version", "3901.100.1.1.11"),
        ("WriteTransactionGeneration", 42),
    ]
    cur.executemany("INSERT INTO properties(key, value) VALUES (?, ?)", properties)

    # --- mailboxes
    # Gmail-style: All Mail is physical (source NULL); INBOX is a label
    # mailbox whose source is All Mail. One local physical INBOX too.
    imap = ACCOUNT_IMAP
    local = ACCOUNT_LOCAL
    url_all = f"imap://{imap}/%5BGmail%5D/All%20Mail"
    url_ginbox = f"imap://{imap}/INBOX"
    url_drafts = f"imap://{imap}/%5BGmail%5D/Drafts"
    url_sent = f"imap://{imap}/%5BGmail%5D/Sent%20Mail"
    url_spam = f"imap://{imap}/%5BGmail%5D/Spam"
    url_trash = f"imap://{imap}/%5BGmail%5D/Trash"
    url_pinbox = f"imap://{imap}/INBOX-physical-unused"
    url_linbox = f"local://{local}/INBOX"
    url_outbox = f"local://{local}/Outbox"
    url_later = f"local://{local}/SendLater"

    cur.execute(
        "INSERT INTO mailboxes(ROWID, url, source) VALUES (10, ?, NULL)",
        (url_all,),
    )
    cur.execute(
        "INSERT INTO mailboxes(ROWID, url, source) VALUES (9, ?, 10)",
        (url_ginbox,),
    )
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (11, ?, NULL)", (url_drafts,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (12, ?, NULL)", (url_sent,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (13, ?, NULL)", (url_spam,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (14, ?, NULL)", (url_trash,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (2, ?, NULL)", (url_linbox,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (15, ?, NULL)", (url_outbox,))
    cur.execute("INSERT INTO mailboxes(ROWID, url, source) VALUES (1, ?, NULL)", (url_later,))
    # Keep the unused name out of the tree; url_pinbox is not inserted.
    _ = url_pinbox

    # --- subjects / addresses / summaries
    subjects = {
        1: "Invoice 12",
        2: "Shipment 88",
        3: "News digest",
        4: "Sale 40 percent",
        5: "Hello there",
        6: "High impact notice",
        7: "Remind me later",
        8: "Quarterly statement",
        9: "Missing body",
        10: "Draft note",
        11: "Send this tomorrow",
        12: "Unexpected pairing",
        13: "Shipment 88 follow-up",
    }
    for rowid, text in subjects.items():
        cur.execute("INSERT INTO subjects(ROWID, subject) VALUES (?, ?)", (rowid, text))

    addresses = {
        1: ("sender@example.test", "Example Sender"),
        2: ("billing@example.test", "Example Billing"),
        3: ("news@example.test", "Example News"),
        4: ("promo@example.test", "Example Promo"),
        5: ("user@example.test", "Example User"),
        6: ("impact@example.test", "Example Impact"),
        7: ("drafts@example.test", "Example Drafts"),
    }
    for rowid, (address, comment) in addresses.items():
        cur.execute(
            "INSERT INTO addresses(ROWID, address, comment) VALUES (?, ?, ?)",
            (rowid, address, comment),
        )

    cur.execute(
        "INSERT INTO summaries(ROWID, summary) VALUES (1, ?)",
        ("Preview of Invoice 12 from Example Sender.",),
    )
    cur.execute(
        "INSERT INTO summaries(ROWID, summary) VALUES (2, ?)",
        ("Preview of a time-sensitive promotion.",),
    )

    # --- conversations
    for cid in (100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1100, 1200):
        cur.execute("INSERT INTO conversations(conversation_id, flags) VALUES (?, 0)", (cid,))

    # --- generated summaries
    cur.execute(
        "INSERT INTO generated_summaries(ROWID, summary, status) VALUES (1, ?, 0)",
        (generated_summary_archive("News digest ready", "Two headlines in this digest."),),
    )
    cur.execute(
        "INSERT INTO generated_summaries(ROWID, summary, status) VALUES (2, ?, 0)",
        (generated_summary_archive("Sale ends tonight", "40 percent off expires today."),),
    )

    # --- businesses / senders (user override on billing@example.test → primary)
    cur.execute(
        "INSERT INTO businesses(ROWID, address_comment, domain, brand_id, localized_brand_name) "
        "VALUES (1, 'billing@example.test', 'example.test', NULL, NULL)"
    )
    cur.execute("INSERT INTO business_categories(ROWID, business, category) VALUES (1, 1, 0)")
    cur.execute(
        "INSERT INTO business_addresses(ROWID, address, business, category, last_modified) "
        "VALUES (1, 2, 1, 0, ?)",
        (EPOCH,),
    )
    cur.execute(
        "INSERT INTO senders(ROWID, contact_identifier, bucket, user_initiated) "
        "VALUES (1, 'billing@example.test', 200, 1)"
    )
    cur.execute("INSERT INTO sender_addresses(address, sender) VALUES (2, 1)")
    cur.execute(
        "INSERT INTO senders(ROWID, contact_identifier, bucket, user_initiated) "
        "VALUES (2, 'promo@example.test', 50, 0)"
    )
    cur.execute("INSERT INTO sender_addresses(address, sender) VALUES (4, 2)")

    cur.execute(
        "INSERT INTO rich_links(ROWID, title, url, hash) VALUES (1, 'Example store', 'https://shop.example.test/sale', 'hash-sale')"
    )

    # message_global_data ROWID is messages.global_message_id
    # Columns: follow-up / read-later / send-later live here (not on messages).
    global_rows = [
        # gid, message_id hash, follow_up_start, follow_up_end, read_later, send_later,
        # model_category, model_subcategory, version, temporary, high_impact,
        # generated_summary, urgent, message_id_header
        (1, 9001, None, None, None, None, 0, 1, 3, None, 0, None, None, "<invoice-12@example.test>"),
        (2, 9002, EPOCH - 86400, EPOCH + 86400, None, None, 1, 4, 3, None, 0, None, None, "<ship-88@example.test>"),
        (3, 9003, None, None, None, None, 2, 5, 3, None, 0, 1, None, "<news-102@example.test>"),
        (4, 9004, None, None, None, None, 3, 2, 3, None, 0, 2, 1, "<promo-103@example.test>"),
        (5, 9005, None, None, None, None, None, None, None, None, 0, None, None, "<hello-104@example.test>"),
        (6, 9006, None, None, None, None, 2, 6, 3, None, 1, None, None, "<impact-105@example.test>"),
        (7, 4242424242424242, None, None, EPOCH + 3600, None, 0, 1, 3, None, 0, None, None, "<remind-106@example.test>"),
        (8, 9008, None, None, None, None, 1, 4, 3, None, 0, None, None, "<stmt-1234@example.test>"),
        (9, 9009, None, None, None, None, 0, 1, 3, None, 0, None, None, "<missing-109000@example.test>"),
        (10, 9010, None, None, None, None, None, None, None, None, 0, None, None, "<draft-42@example.test>"),
        (11, 9011, None, None, None, EPOCH + 7200, None, None, None, None, 0, None, None, "<later-7@example.test>"),
        (12, 9012, None, None, None, None, 1, 1, 3, None, 0, None, None, "<pair-108@example.test>"),
        (13, 9013, None, None, None, None, 1, 4, 3, None, 0, None, None, "<ship-88b@example.test>"),
    ]
    for row in global_rows:
        cur.execute(
            """
            INSERT INTO message_global_data(
                ROWID, message_id, follow_up_start_date, follow_up_end_date,
                read_later_date, send_later_date, validation_state,
                model_category, model_subcategory, category_model_version,
                category_is_temporary, model_high_impact, generated_summary,
                urgent, message_id_header
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row,
        )

    # messages: flags bit0=read, bit2=answered, bit4=flagged, bit6=draft,
    # bit8=forwarded, bit9=redirected; bits 10-15 attachment count (63=unknown)
    def flags(*, read=0, answered=0, flagged=0, draft=0, forwarded=0, attachments=63) -> int:
        value = 0
        if read:
            value |= 1 << 0
        if answered:
            value |= 1 << 2
        if flagged:
            value |= 1 << 4
        if draft:
            value |= 1 << 6
        if forwarded:
            value |= 1 << 8
        value |= (attachments & 0x3F) << 10
        return value

    # ROWID, message_id hash, gid, sender, subject, summary, mailbox, flags,
    # read, flagged, deleted, size, conversation_id, date_received, date_last_viewed,
    # unsubscribe_type, flag_color, type, is_urgent, remote_id, document_id
    messages = [
        # 12 — physical local INBOX, primary / personal, full emlx
        (12, 9001, 1, 1, 1, 1, 2, flags(read=0, attachments=0), 0, 0, 0, 1200, 100, EPOCH, 0, None, 0, 0, 0, 12, None),
        # 101 — All Mail + inbox label, transactions / transaction, follow-up
        (101, 9002, 2, 2, 2, None, 10, flags(read=1, attachments=0), 1, 0, 0, 2400, 200, EPOCH + 60, EPOCH + 100, None, 0, 0, 0, 101, None),
        # 102 — updates / news, generated summary
        (102, 9003, 3, 3, 3, None, 10, flags(read=1, attachments=0), 1, 0, 0, 1800, 300, EPOCH + 120, 0, None, 0, 0, 0, 102, None),
        # 103 — promotions / promotions, time-sensitive, partial.emlx + attachment
        (103, 9004, 4, 4, 4, 2, 10, flags(read=0, attachments=1), 0, 0, 0, 4096, 400, EPOCH + 180, 0, 7, 0, 0, 1, 103, None),
        # 104 — uncategorized inbox
        (104, 9005, 5, 1, 5, None, 10, flags(read=0, attachments=63), 0, 0, 0, 900, 500, EPOCH + 240, 0, None, 0, 0, 0, 104, None),
        # 105 — updates / others, high-impact
        (105, 9006, 6, 6, 6, None, 10, flags(read=1, attachments=0), 1, 0, 0, 1600, 600, EPOCH + 300, 0, None, 0, 0, 0, 105, None),
        # 106 — primary, flagged, remind-me hash 4242424242424242
        (106, 4242424242424242, 7, 1, 7, None, 10, flags(read=1, flagged=1, attachments=0), 1, 1, 0, 1100, 700, EPOCH + 360, 0, None, 1, 0, 0, 106, None),
        # 1234 — All Mail only (not inbox), four-digit locator, transactions
        (1234, 9008, 8, 2, 8, None, 10, flags(read=1, attachments=0), 1, 0, 0, 2200, 800, EPOCH + 420, 0, None, 0, 0, 0, 1234, None),
        # 109000 — categorized primary, inbox label, no emlx file
        (109000, 9009, 9, 1, 9, None, 10, flags(read=0, attachments=63), 0, 0, 0, 800, 900, EPOCH + 480, 0, None, 0, 0, 0, 109000, None),
        # 42 — drafts mailbox, draft bit
        (42, 9010, 10, 7, 10, None, 11, flags(read=0, draft=1, attachments=0), 0, 0, 0, 400, 1000, EPOCH + 540, 0, None, 0, 0, 0, 42, None),
        # 7 — SendLater mailbox
        (7, 9011, 11, 5, 11, None, 1, flags(read=1, attachments=0), 1, 0, 0, 500, 1100, EPOCH + 600, 0, None, 0, 0, 0, 7, None),
        # 108 — unexpected pairing (transactions + personal), not inbox
        (108, 9012, 12, 2, 12, None, 10, flags(read=1, attachments=0), 1, 0, 0, 700, 1200, EPOCH + 660, 0, None, 0, 0, 0, 108, None),
        # 107 — same conversation as 101 (thread)
        (107, 9013, 13, 2, 13, None, 10, flags(read=1, answered=0, attachments=0), 1, 0, 0, 1300, 200, EPOCH + 90, 0, None, 0, 0, 0, 107, None),
    ]
    insert_sql = """
        INSERT INTO messages(
            ROWID, message_id, global_message_id, sender, subject, summary,
            mailbox, flags, read, flagged, deleted, size, conversation_id,
            date_sent, date_received, date_last_viewed, display_date,
            unsubscribe_type, flag_color, type, is_urgent, remote_id, document_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    for row in messages:
        (
            rowid, mid, gid, sender, subject, summary, mailbox, fl, read, flagged,
            deleted, size, cid, received, viewed, unsub, flag_color, typ, urgent,
            remote_id, document_id,
        ) = row
        cur.execute(
            insert_sql,
            (
                rowid, mid, gid, sender, subject, summary, mailbox, fl, read, flagged,
                deleted, size, cid, received, received, viewed, received,
                unsub, flag_color, typ, urgent, remote_id, document_id,
            ),
        )

    # Recipients: type 0 to, 1 cc
    for message_id, address_id, rtype, position in (
        (12, 5, 0, 0),
        (101, 5, 0, 0),
        (102, 5, 0, 0),
        (103, 5, 0, 0),
        (103, 1, 1, 1),
        (104, 5, 0, 0),
        (105, 5, 0, 0),
        (106, 5, 0, 0),
        (107, 5, 0, 0),
        (1234, 5, 0, 0),
        (109000, 5, 0, 0),
        (42, 5, 0, 0),
        (7, 1, 0, 0),
        (108, 5, 0, 0),
    ):
        cur.execute(
            "INSERT INTO recipients(message, address, type, position) VALUES (?, ?, ?, ?)",
            (message_id, address_id, rtype, position),
        )

    # Gmail inbox membership through labels (plus physical INBOX row 12).
    for message_id in (101, 102, 103, 104, 105, 106, 107, 109000):
        cur.execute("INSERT INTO labels(message_id, mailbox_id) VALUES (?, 9)", (message_id,))

    # conversation_id_message_id uses the hash, not ROWID (NOTES K4).
    for cid, mid, sent in (
        (100, 9001, EPOCH),
        (200, 9002, EPOCH + 60),
        (200, 9013, EPOCH + 90),
        (300, 9003, EPOCH + 120),
        (400, 9004, EPOCH + 180),
        (500, 9005, EPOCH + 240),
        (600, 9006, EPOCH + 300),
        (700, 4242424242424242, EPOCH + 360),
        (800, 9008, EPOCH + 420),
        (900, 9009, EPOCH + 480),
        (1000, 9010, EPOCH + 540),
        (1100, 9011, EPOCH + 600),
        (1200, 9012, EPOCH + 660),
    ):
        cur.execute(
            "INSERT INTO conversation_id_message_id(conversation_id, message_id, date_sent) VALUES (?, ?, ?)",
            (cid, mid, sent),
        )

    cur.execute(
        "INSERT INTO attachments(ROWID, message, attachment_id, name) VALUES (1, 103, '2.2', 'receipt.png')"
    )
    cur.execute(
        "INSERT INTO message_rich_links(global_message_id, rich_link) VALUES (4, 1)"
    )
    cur.execute(
        """
        INSERT INTO events(
            ROWID, message_id, start_date, end_date, location, is_all_day, ical_uid
        ) VALUES (1, 101, ?, ?, 'Example Dock', 0, 'evt-ship-88@example.test')
        """,
        (EPOCH + 86_400, EPOCH + 90_000),
    )
    cur.execute(
        """
        INSERT INTO server_messages(
            ROWID, message, mailbox, sequence_identifier, read, deleted, replied,
            flagged, draft, forwarded, redirected, junk_level_set_by_user,
            junk_level, flag_color, remote_id
        ) VALUES (1, 103, 10, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 103)
        """
    )
    cur.execute(
        """
        INSERT INTO searchable_messages(message_id, message, transaction_id, message_body_indexed, reindex_type)
        VALUES (1, 12, 1, 1, 0)
        """
    )

    conn.commit()
    return {
        "storeUUID": STORE_UUID,
        "accounts": {"imap": ACCOUNT_IMAP, "local": ACCOUNT_LOCAL},
        "mailboxes": {
            "allMail": 10,
            "gmailInbox": 9,
            "localInbox": 2,
            "drafts": 11,
            "sent": 12,
            "sendLater": 1,
        },
        "messages": {
            "primaryPhysicalInbox": 12,
            "transactionsFollowUp": 101,
            "threadSibling": 107,
            "updatesSummary": 102,
            "urgentPromotion": 103,
            "uncategorizedInbox": 104,
            "highImpact": 105,
            "remindMe": 106,
            "fourDigit": 1234,
            "missingEmlx": 109000,
            "draft": 42,
            "sendLater": 7,
            "unexpectedPairing": 108,
        },
        "hashes": {"remindMe": 4242424242424242},
        "urls": {
            "allMail": url_all,
            "gmailInbox": url_ginbox,
            "localInbox": url_linbox,
            "drafts": url_drafts,
            "sendLater": url_later,
        },
    }


def write_files(root: Path, manifest: dict) -> None:
    urls = manifest["urls"]
    write_mailbox_info(root, urls["allMail"], "mbx-all-mail", "[Gmail]/All Mail")
    write_mailbox_info(root, urls["gmailInbox"], "mbx-gmail-inbox", "INBOX")
    write_mailbox_info(root, urls["localInbox"], "mbx-local-inbox", "INBOX")
    write_mailbox_info(root, urls["drafts"], "mbx-drafts", "[Gmail]/Drafts")
    write_mailbox_info(root, urls["sendLater"], "mbx-send-later", "SendLater")

    def trailer(rowid: int, cid: int, remote_id: int, flags: int) -> dict:
        return {
            "conversation-id": cid,
            "date-last-viewed": 0,
            "date-received": EPOCH,
            "flags": flags,
            "remote-id": remote_id,
        }

    # 12 — full emlx, N < 1000, physical local INBOX
    write_emlx(
        emlx_path(root, urls["localInbox"], 12),
        simple_rfc822(
            sender="Example Sender <sender@example.test>",
            to="Example User <user@example.test>",
            subject="Invoice 12",
            body="Please pay Invoice 12 by Friday.\n",
            message_id="<invoice-12@example.test>",
        ),
        trailer(12, 100, 12, 0),
    )
    # 101
    write_emlx(
        emlx_path(root, urls["allMail"], 101),
        simple_rfc822(
            sender="Example Billing <billing@example.test>",
            to="Example User <user@example.test>",
            subject="Shipment 88",
            body="Shipment 88 left the warehouse.\nBEGIN:VCALENDAR\nEND:VCALENDAR\n",
            message_id="<ship-88@example.test>",
            extra_headers=["Content-Type: text/plain; charset=utf-8"],
        ),
        trailer(101, 200, 101, 1),
    )
    # 102
    write_emlx(
        emlx_path(root, urls["allMail"], 102),
        simple_rfc822(
            sender="Example News <news@example.test>",
            to="Example User <user@example.test>",
            subject="News digest",
            body="Two headlines in this digest.\n",
            message_id="<news-102@example.test>",
        ),
        trailer(102, 300, 102, 1),
    )
    # 103 — partial.emlx + Attachments/103/2.2/receipt.png
    write_emlx(
        emlx_path(root, urls["allMail"], 103, kind="partial.emlx"),
        multipart_partial_rfc822(),
        trailer(103, 400, 103, 0),
    )
    att = attachments_dir(root, urls["allMail"], 103, "2.2")
    att.mkdir(parents=True, exist_ok=True)
    (att / "receipt.png").write_bytes(minimal_png(128))
    # 104
    write_emlx(
        emlx_path(root, urls["allMail"], 104),
        simple_rfc822(
            sender="Example Sender <sender@example.test>",
            to="Example User <user@example.test>",
            subject="Hello there",
            body="Just saying hello.\n",
            message_id="<hello-104@example.test>",
        ),
        trailer(104, 500, 104, 0),
    )
    # 105
    write_emlx(
        emlx_path(root, urls["allMail"], 105),
        simple_rfc822(
            sender="Example Impact <impact@example.test>",
            to="Example User <user@example.test>",
            subject="High impact notice",
            body="This notice is marked high impact.\n",
            message_id="<impact-105@example.test>",
        ),
        trailer(105, 600, 105, 1),
    )
    # 106
    write_emlx(
        emlx_path(root, urls["allMail"], 106),
        simple_rfc822(
            sender="Example Sender <sender@example.test>",
            to="Example User <user@example.test>",
            subject="Remind me later",
            body="Please remind me about this.\n",
            message_id="<remind-106@example.test>",
        ),
        trailer(106, 700, 106, 1 | (1 << 4)),
    )
    # 107 thread sibling
    write_emlx(
        emlx_path(root, urls["allMail"], 107),
        simple_rfc822(
            sender="Example Billing <billing@example.test>",
            to="Example User <user@example.test>",
            subject="Shipment 88 follow-up",
            body="The package has a tracking number.\n",
            message_id="<ship-88b@example.test>",
        ),
        trailer(107, 200, 107, 1),
    )
    # 1234 — four-digit locator Data/1/Messages/1234.emlx
    write_emlx(
        emlx_path(root, urls["allMail"], 1234),
        simple_rfc822(
            sender="Example Billing <billing@example.test>",
            to="Example User <user@example.test>",
            subject="Quarterly statement",
            body="Quarterly statement is attached as text.\n",
            message_id="<stmt-1234@example.test>",
        ),
        trailer(1234, 800, 1234, 1),
    )
    # 109000 — row exists; file intentionally absent
    missing_parent = emlx_path(root, urls["allMail"], 109000).parent
    missing_parent.mkdir(parents=True, exist_ok=True)
    # 42 draft
    write_emlx(
        emlx_path(root, urls["drafts"], 42),
        simple_rfc822(
            sender="Example Drafts <drafts@example.test>",
            to="Example User <user@example.test>",
            subject="Draft note",
            body="This is still a draft.\n",
            message_id="<draft-42@example.test>",
        ),
        trailer(42, 1000, 42, 1 << 6),
    )
    # 7 SendLater
    write_emlx(
        emlx_path(root, urls["sendLater"], 7),
        simple_rfc822(
            sender="Example User <user@example.test>",
            to="Example Sender <sender@example.test>",
            subject="Send this tomorrow",
            body="Scheduled locally.\n",
            message_id="<later-7@example.test>",
        ),
        trailer(7, 1100, 7, 1),
    )
    # 108 unexpected pairing (file present so locator can resolve it)
    write_emlx(
        emlx_path(root, urls["allMail"], 108),
        simple_rfc822(
            sender="Example Billing <billing@example.test>",
            to="Example User <user@example.test>",
            subject="Unexpected pairing",
            body="Category pairing is intentionally wrong.\n",
            message_id="<pair-108@example.test>",
        ),
        trailer(108, 1200, 108, 1),
    )


def write_plists(mail_data: Path, manifest: dict) -> None:
    imap_inbox = f"x-apple-mail-mailbox://{ACCOUNT_IMAP}/INBOX"
    # One last-seen entry per category 0–3.
    categories = {}
    for code, digest in (
        (0, "aaaaaaaaaaaaaaaa"),
        (1, "bbbbbbbbbbbbbbbb"),
        (2, "cccccccccccccccc"),
        (3, "dddddddddddddddd"),
    ):
        categories[f"mailbox-category-h://{digest}"] = {
            "updatedAt": float(EPOCH),
            "value": {
                "category": code,
                "mailbox": imap_inbox,
                "ls": float(EPOCH),
                "lsd": float(EPOCH + 60),
            },
        }
    persist_dict(
        mail_data / "EMUbiquitouslyPersistedDictionary-com.apple.mail.mailboxCategories.plist",
        categories,
    )

    persist_dict(
        mail_data / "EMUbiquitouslyPersistedDictionary-com.apple.mail.remindMe.plist",
        {
            str(manifest["hashes"]["remindMe"]): {
                "updatedAt": float(EPOCH),
                "value": {
                    "date": float(EPOCH + 3600),
                    "display-date": float(EPOCH + 7200),
                    "message-id": "remind-106@example.test",
                },
            }
        },
    )

    persist_dict(
        mail_data / "EMUbiquitouslyPersistedDictionary-com.apple.mail.listUnsubscribeInfo.plist",
        {
            "L:list.example.test": {"updatedAt": float(EPOCH), "value": "accepted"},
            "S:promo@example.test": {"updatedAt": float(EPOCH), "value": "ignored"},
        },
    )

    persist_dict(
        mail_data / "EMUbiquitouslyPersistedDictionary-com.apple.mail.businesses.plist",
        {
            "bh-addr://0123456789abcdef": {
                "updatedAt": float(EPOCH),
                "value": {
                    "id": "business-addr:billing@example.test",
                    "category": 0,
                    "lastSeenDates": {"Transactions": float(EPOCH)},
                    "lastSeenDisplayDates": {"Transactions": float(EPOCH)},
                },
            },
            "bh-hld-cp://fedcba9876543210": {
                "updatedAt": float(EPOCH),
                "value": {
                    "id": "business-hld:example.test",
                    "lastSeenDates": {"Promotions": float(EPOCH)},
                    "lastSeenDisplayDates": {"Promotions": float(EPOCH)},
                },
            },
            "bh-bi://abcabcabcabcabca": {
                "updatedAt": float(EPOCH),
                "value": {
                    "id": "business-bi:1",
                    "lastSeenDates": {"Updates": float(EPOCH)},
                    "lastSeenDisplayDates": {"Updates": float(EPOCH)},
                },
            },
        },
    )

    write_plist(mail_data / "VIPs.plist", {})
    write_plist(mail_data / "VIPMailboxes.plist", {})
    write_plist(
        mail_data / "FlagMailboxes.plist",
        {"mailboxes": {"flag-0": {"MailboxUnreadCount": 0}, "flag-1": {"MailboxUnreadCount": 1}}},
    )
    write_plist(
        mail_data / "SyncedSmartMailboxes.plist",
        [
            {
                "MailboxID": "smart-unread-example",
                "MailboxName": "Unread example",
                "MailboxType": "smart",
                "MailboxAllCriteriaMustBeSatisfied": True,
                "MailboxCriteria": [{"criterion": "read", "expression": "no"}],
                "MailboxChildren": [],
                "IMAPMailboxAttributes": {},
            }
        ],
    )
    write_plist(
        mail_data / "SmartMailboxesLocalProperties.plist",
        {"smart-unread-example": {"MailboxUnreadCount": 2, "MailboxUserInfo": {}}},
    )
    write_plist(
        mail_data / "SyncedRules.plist",
        [
            {
                "RuleId": "rule-example-1",
                "RuleName": "Example rule",
                "AllCriteriaMustBeSatisfied": True,
                "Criteria": [{"qualifier": "from", "expression": "promo@example.test"}],
                "Deletes": False,
                "MarkFlagged": False,
                "MarkRead": False,
                "NotifyUser": False,
                "SendNotification": False,
                "ShouldCopyMessage": False,
                "ShouldTransferMessage": False,
                "StopEvaluatingRules": False,
                "TimeStamp": EPOCH,
            }
        ],
    )
    write_plist(mail_data / "UnsyncedRules.plist", [])
    write_plist(mail_data / "RulesActiveState.plist", {"rule-example-1": True})

    signatures = mail_data / "Signatures"
    signatures.mkdir(parents=True, exist_ok=True)
    sig_id = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
    write_plist(
        signatures / "AllSignatures.plist",
        [{"SignatureIsRich": False, "SignatureName": "Example", "SignatureUniqueId": sig_id}],
    )
    (signatures / f"{sig_id}.mailsignature").write_text(
        "Content-Type: text/plain; charset=utf-8\n"
        "Mime-Version: 1.0\n"
        "\n"
        "Sent from the MailCTL fixture.\n",
        encoding="utf-8",
    )

    biome = mail_data / "BiomeStream" / "mailIntelligence"
    biome.mkdir(parents=True, exist_ok=True)


def build(out: Path) -> dict:
    if out.exists():
        # Replace a previous fixture tree so --out is idempotent.
        if out.is_dir() and (out / "MailData").exists():
            import shutil

            shutil.rmtree(out)
        elif out.exists() and not out.is_dir():
            raise SystemExit(f"{out} exists and is not a directory")
        elif out.is_dir() and any(out.iterdir()) and not (out / "MailData").exists():
            raise SystemExit(f"{out} exists and does not look like a MailCTL fixture")

    mail_data = out / "MailData"
    mail_data.mkdir(parents=True, exist_ok=True)
    index_path = mail_data / "Envelope Index"
    conn = sqlite3.connect(index_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        apply_schema(conn)
        manifest = populate_index(conn)
    finally:
        conn.close()

    write_files(out, manifest)
    write_plists(mail_data, manifest)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def verify(out: Path, manifest: dict) -> None:
    index = out / "MailData" / "Envelope Index"
    conn = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
    try:
        version, minor, uuid, cat = conn.execute(
            "SELECT "
            "(SELECT value FROM properties WHERE key='version'),"
            "(SELECT value FROM properties WHERE key='minor_version'),"
            "(SELECT value FROM properties WHERE key='UUID'),"
            "(SELECT value FROM properties WHERE key='CategorizationVersion')"
        ).fetchone()
        if str(version) != "4" or str(minor) != "90006" or int(cat) != 3:
            raise SystemExit(f"properties mismatch: version={version} minor={minor} cat={cat}")
        if uuid != STORE_UUID:
            raise SystemExit(f"store UUID {uuid!r} != {STORE_UUID}")
        categories = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT model_category FROM message_global_data WHERE model_category IS NOT NULL"
            )
        }
        if categories != {0, 1, 2, 3}:
            raise SystemExit(f"expected categories 0-3, got {categories}")
        urgent = conn.execute(
            "SELECT m.ROWID FROM messages m "
            "JOIN message_global_data g ON m.global_message_id = g.ROWID "
            "WHERE m.is_urgent = 1 AND g.model_category = 3"
        ).fetchone()
        if not urgent:
            raise SystemExit("missing is_urgent promotions row")
        high = conn.execute(
            "SELECT 1 FROM message_global_data WHERE model_high_impact = 1"
        ).fetchone()
        if not high:
            raise SystemExit("missing high-impact row")
        uncat = conn.execute(
            "SELECT m.ROWID FROM messages m "
            "JOIN message_global_data g ON m.global_message_id = g.ROWID "
            "JOIN labels l ON l.message_id = m.ROWID "
            "WHERE g.model_category IS NULL AND l.mailbox_id = 9"
        ).fetchone()
        if not uncat:
            raise SystemExit("missing uncategorized inbox row")
        physical = conn.execute("SELECT mailbox FROM messages WHERE ROWID = 12").fetchone()
        if not physical or physical[0] != 2:
            raise SystemExit("message 12 is not the physical local INBOX row")
        labeled = conn.execute("SELECT count(*) FROM labels WHERE mailbox_id = 9").fetchone()[0]
        if labeled < 1:
            raise SystemExit("missing Gmail-style inbox labels")
    finally:
        conn.close()

    if emlx_path(out, manifest["urls"]["allMail"], 109000).exists():
        raise SystemExit("missing-emlx id 109000 unexpectedly has a file")
    if not emlx_path(out, manifest["urls"]["allMail"], 103, kind="partial.emlx").exists():
        raise SystemExit("partial.emlx for 103 is missing")
    receipt = attachments_dir(out, manifest["urls"]["allMail"], 103, "2.2") / "receipt.png"
    if not receipt.is_file():
        raise SystemExit("attachment tree for 103/2.2 is missing")
    for name in (
        "EMUbiquitouslyPersistedDictionary-com.apple.mail.mailboxCategories.plist",
        "EMUbiquitouslyPersistedDictionary-com.apple.mail.remindMe.plist",
        "EMUbiquitouslyPersistedDictionary-com.apple.mail.listUnsubscribeInfo.plist",
        "VIPs.plist",
    ):
        if not (out / "MailData" / name).is_file():
            raise SystemExit(f"missing plist {name}")
    cats = plistlib.loads(
        (out / "MailData" / "EMUbiquitouslyPersistedDictionary-com.apple.mail.mailboxCategories.plist").read_bytes()
    )
    seen = {entry["value"]["category"] for entry in cats["data"].values()}
    if seen != {0, 1, 2, 3}:
        raise SystemExit(f"mailboxCategories should cover 0-3, got {seen}")
    if plistlib.loads((out / "MailData" / "VIPs.plist").read_bytes()) != {}:
        raise SystemExit("VIPs.plist must be an empty dictionary")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a synthetic Mail V10 fixture store")
    parser.add_argument("--out", required=True, type=Path, help="V10 root to write (MAILCTL_MAIL_ROOT)")
    args = parser.parse_args(argv)
    out = args.out.expanduser().resolve()
    manifest = build(out)
    verify(out, manifest)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
