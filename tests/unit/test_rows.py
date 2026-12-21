from __future__ import annotations

from mailctl.engine.dates import epoch_to_iso, viewed_to_iso
from mailctl.engine.rows import (
    decode_flag_color,
    decode_flags,
    decode_recipient_type,
    decode_unsubscribe_type,
    deep_link,
    message_row,
)


def test_flag_bits():
    flags = (
        (1 << 0)  # read
        | (1 << 2)  # answered
        | (1 << 4)  # flagged
        | (1 << 6)  # draft
        | (1 << 8)  # forwarded
        | (1 << 9)  # redirected
        | (3 << 10)  # attachment count 3
    )
    decoded = decode_flags(flags)
    assert decoded["read"] is True
    assert decoded["answered"] is True
    assert decoded["flagged"] is True
    assert decoded["draft"] is True
    assert decoded["forwarded"] is True
    assert decoded["redirected"] is True
    assert decoded["attachmentCount"] == 3
    assert decoded["attachmentCountKnown"] is True


def test_attachment_sentinel_63():
    decoded = decode_flags(63 << 10)
    assert decoded["attachmentCount"] == 0
    assert decoded["attachmentCountKnown"] is False


def test_epoch_to_iso_and_never_viewed():
    from datetime import datetime, timezone

    stamp = int(datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp())
    assert epoch_to_iso(stamp) == "2026-09-01T00:00:00Z"
    assert viewed_to_iso(0) is None
    assert viewed_to_iso(None) is None
    assert viewed_to_iso(stamp) == "2026-09-01T00:00:00Z"


def test_flag_color_inferred_palette():
    assert decode_flag_color(0) is None
    assert decode_flag_color(1) == {"code": 1, "name": "red", "inferred": True}
    assert decode_flag_color(7)["name"] == "gray"


def test_unsubscribe_type_all_observed_values():
    assert decode_unsubscribe_type(None) is None
    zero = decode_unsubscribe_type(0)
    assert zero["usable"] is False
    assert zero["kinds"] == []
    assert decode_unsubscribe_type(1)["kinds"] == ["mailto"]
    assert decode_unsubscribe_type(2)["kinds"] == ["http"]
    assert set(decode_unsubscribe_type(3)["kinds"]) == {"mailto", "http"}
    assert set(decode_unsubscribe_type(6)["kinds"]) == {"http", "oneClick"}
    seven = decode_unsubscribe_type(7)
    assert set(seven["kinds"]) == {"mailto", "http", "oneClick"}
    assert seven["mailto"] and seven["http"] and seven["oneClick"]


def test_recipient_types():
    assert decode_recipient_type(0)["name"] == "to"
    assert decode_recipient_type(1)["name"] == "cc"
    assert decode_recipient_type(2)["name"] == "bcc"


def test_message_row_minimal_and_category_passthrough():
    row = {
        "id": 9,
        "date_received": 1_756_684_800,
        "sender_address": "billing@example.test",
        "sender_comment": "Billing",
        "subject_text": "Urgent Invoice",
        "read": 0,
        "flagged": 0,
        "flags": 0,
        "conversation_id": 9,
        "global_message_id": 9,
        "message_id_header": "<urgent.invoice@example.test>",
        "model_category": 1,
        "model_subcategory": 4,
        "model_high_impact": 1,
        "is_urgent": 1,
        "date_last_viewed": 0,
    }
    minimal = message_row(row, fields="minimal")
    assert set(minimal) >= {"id", "dateReceived", "from", "subject", "unread", "flagged"}
    assert "body" not in minimal
    standard = message_row(row, fields="standard")
    category = standard["category"]
    assert category is not None
    assert category.get("code") == 1 or category.get("type") in {1, "transactions"}
    assert standard["highImpact"] is True
    assert standard["timeSensitive"] is True
    assert standard["deepLink"] == deep_link("<urgent.invoice@example.test>")
    full = message_row(row, fields="full")
    assert full["dateLastViewed"] is None
    assert full["raw"]["flags"] == 0


def test_deep_link_wraps_brackets():
    assert deep_link("a@b.test") == "message://%3Ca@b.test%3E"
    assert deep_link("<a@b.test>") == "message://%3Ca@b.test%3E"
