"""Intelligence decode tests. Synthetic hashes and constructed archiver graphs only."""

from __future__ import annotations

import plistlib

from mailctl.engine.intelligence import (
    decode_generated_summary,
    follow_up_window,
    join_remind_me,
    resolve_uid,
    walk_keyed_archiver,
)


def _summary_graph(top_line: str, synopsis: str) -> dict:
    return {
        "$archiver": "NSKeyedArchiver",
        "$version": 100000,
        "$top": {
            "generatedSummary.topLine": plistlib.UID(1),
            "generatedSummary.synopsis": plistlib.UID(2),
        },
        "$objects": ["$null", top_line, synopsis],
    }


def test_uid_walker_on_constructed_top_objects_graph():
    graph = _summary_graph("Invoice due tomorrow", "A notice about a due date.")
    resolved = walk_keyed_archiver(graph)
    assert resolved["generatedSummary.topLine"] == "Invoice due tomorrow"
    assert resolved["generatedSummary.synopsis"] == "A notice about a due date."
    leaf = resolve_uid(plistlib.UID(1), graph["$objects"])
    assert leaf == "Invoice due tomorrow"


def test_decode_generated_summary_from_graph_and_binary_plist():
    graph = _summary_graph("Package arriving today", "A delivery update.")
    assert decode_generated_summary(graph) == {
        "topLine": "Package arriving today",
        "synopsis": "A delivery update.",
    }
    blob = plistlib.dumps(graph, fmt=plistlib.FMT_BINARY)
    assert blob.startswith(b"bplist")
    assert decode_generated_summary(blob) == {
        "topLine": "Package arriving today",
        "synopsis": "A delivery update.",
    }


def test_decode_generated_summary_nested_object_and_nsstring():
    graph = {
        "$top": {"root": plistlib.UID(1)},
        "$objects": [
            "$null",
            {
                "$class": plistlib.UID(4),
                "topLine": plistlib.UID(2),
                "synopsis": plistlib.UID(3),
            },
            {"NS.string": "Nested top line"},
            "Nested synopsis",
            {"$classname": "GeneratedSummary", "$classes": ["GeneratedSummary", "NSObject"]},
        ],
    }
    decoded = decode_generated_summary(graph)
    assert decoded["topLine"] == "Nested top line"
    assert decoded["synopsis"] == "Nested synopsis"


def test_decode_generated_summary_empty():
    assert decode_generated_summary(None) == {"topLine": None, "synopsis": None}
    assert decode_generated_summary(b"not-a-plist") == {"topLine": None, "synopsis": None}


def test_decode_generated_summary_nsattributed_string_and_null():
    graph = {
        "$archiver": "NSKeyedArchiver",
        "$version": 100000,
        "$top": {
            "generatedSummary.topLine": plistlib.UID(1),
            "generatedSummary.synopsis": plistlib.UID(0),
        },
        "$objects": [
            "$null",
            {
                "$class": plistlib.UID(5),
                "NSString": plistlib.UID(2),
                "NSAttributes": plistlib.UID(3),
            },
            "CARROT Weather app ready for testing",
            {"NS.keys": [], "NS.objects": [], "$class": plistlib.UID(4)},
            {"$classname": "NSDictionary", "$classes": ["NSDictionary", "NSObject"]},
            {"$classname": "NSAttributedString", "$classes": ["NSAttributedString", "NSObject"]},
        ],
    }
    decoded = decode_generated_summary(graph)
    assert decoded["topLine"] == "CARROT Weather app ready for testing"
    assert decoded["synopsis"] is None


def test_follow_up_window():
    assert follow_up_window(None, None) is None
    assert follow_up_window(0, 0) is None
    assert follow_up_window(1_746_000_000, None) is not None
    window = follow_up_window(1_746_000_000, 1_746_086_400)
    assert window["start"].endswith("Z")
    assert window["end"].endswith("Z")


def test_remind_me_hash_join_on_synthetic_plist():
    plist = {
        "data": {
            "9001": {
                "value": {
                    "date": 1_746_000_000,
                    "display-date": 1_746_000_100,
                    "message-id": "<synthetic-9001@example.test>",
                }
            },
            "9002": {
                "value": {
                    "date": 1_746_000_200,
                    "display-date": 1_746_000_300,
                    "message-id": "<synthetic-9002@example.test>",
                }
            },
        }
    }
    messages = {
        9001: {"id": 42, "message_id": 9001, "subject": "synthetic-alpha"},
        "9002": {"id": 43, "message_id": 9002, "subject": "synthetic-beta"},
    }
    items = join_remind_me(plist, messages)
    assert {item["messageIdHash"] for item in items} == {9001, 9002}
    by_hash = {item["messageIdHash"]: item for item in items}
    assert by_hash[9001]["id"] == 42
    assert by_hash[9002]["id"] == 43
    assert by_hash[9001]["messageId"] == "<synthetic-9001@example.test>"
    assert by_hash[9001]["date"].endswith("Z")
    missing = join_remind_me({"1100": {"date": 1, "display-date": 1, "message-id": "<x@example.test>"}}, {})
    assert missing[0]["id"] is None
    assert missing[0]["messageIdHash"] == 1100
