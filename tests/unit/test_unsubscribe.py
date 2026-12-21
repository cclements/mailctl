"""Unsubscribe bitmask, header targets, and L:/S: decisions."""

from __future__ import annotations

import pytest

from mailctl.engine.unsubscribe import (
    decode_unsubscribe_decisions,
    decode_unsubscribe_type,
    headers_from_emlx_bytes,
    lookup_decision,
    parse_list_unsubscribe,
    parse_list_unsubscribe_post,
    unsubscribe_info,
)

BITMASK_CASES = {
    0: {"mailto": False, "http": False, "oneClick": False, "flags": [], "usable": False},
    1: {"mailto": True, "http": False, "oneClick": False, "flags": ["mailto"], "usable": True},
    2: {"mailto": False, "http": True, "oneClick": False, "flags": ["http"], "usable": True},
    3: {"mailto": True, "http": True, "oneClick": False, "flags": ["mailto", "http"], "usable": True},
    6: {"mailto": False, "http": True, "oneClick": True, "flags": ["http", "oneClick"], "usable": True},
    7: {"mailto": True, "http": True, "oneClick": True, "flags": ["mailto", "http", "oneClick"], "usable": True},
}


@pytest.mark.parametrize("code", (0, 1, 2, 3, 6, 7))
def test_unsubscribe_bitmask_observed_store_values(code):
    decoded = decode_unsubscribe_type(code)
    expected = BITMASK_CASES[code]
    assert decoded["code"] == code
    assert decoded["mailto"] is expected["mailto"]
    assert decoded["http"] is expected["http"]
    assert decoded["oneClick"] is expected["oneClick"]
    assert decoded["flags"] == expected["flags"]
    assert decoded["present"] is True
    assert decoded["usable"] is expected["usable"]


def test_null_means_none_and_four_alone_is_decodable_but_not_store_typical():
    none = decode_unsubscribe_type(None)
    assert none["code"] is None
    assert none["present"] is False
    assert none["usable"] is False
    lone = decode_unsubscribe_type(4)
    assert lone["oneClick"] is True
    assert lone["http"] is False
    assert lone["mailto"] is False


def test_list_unsubscribe_header_targets():
    targets = parse_list_unsubscribe(
        "<mailto:leave@lists.example.test>, <https://lists.example.test/leave>"
    )
    assert targets == [
        {"type": "mailto", "uri": "mailto:leave@lists.example.test"},
        {"type": "http", "uri": "https://lists.example.test/leave"},
    ]
    assert parse_list_unsubscribe("mailto:leave@lists.example.test")[0]["type"] == "mailto"
    assert parse_list_unsubscribe_post("List-Unsubscribe=One-Click") is True
    assert parse_list_unsubscribe_post(None) is False


def test_emlx_header_extract_is_lazy_and_skips_count_line():
    body = (
        b"0000000123\n"
        b"From: sender@example.test\n"
        b"List-Unsubscribe: <mailto:leave@lists.example.test>, <https://lists.example.test/u>\n"
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        b"List-Id: <announcements.example.test>\n"
        b"\n"
        b"synthetic body\n"
    )
    headers = headers_from_emlx_bytes(body)
    assert "List-Unsubscribe" in headers
    info = unsubscribe_info(unsubscribe_type=7, headers=body, list_id="announcements.example.test")
    assert [target["type"] for target in info["targets"]] == ["mailto", "http"]
    assert info["oneClickHeader"] is True


def test_list_unsubscribe_info_decisions():
    plist = {
        "data": {
            "L:announcements.example.test": {"value": "accepted"},
            "S:sender@example.test": {"value": "ignored"},
        }
    }
    decisions = decode_unsubscribe_decisions(plist)
    by_kind = {item["kind"]: item for item in decisions}
    assert by_kind["list"]["decision"] == "accepted"
    assert by_kind["sender"]["decision"] == "ignored"
    assert lookup_decision(decisions, list_id="announcements.example.test") == "accepted"
    assert lookup_decision(decisions, sender="sender@example.test") == "ignored"
    assert lookup_decision(decisions, sender="other@example.test") is None


# --- Hostile headers ------------------------------

import time


@pytest.mark.parametrize("header", [
    "<shortcuts://run-shortcut?name=X>",
    "<file:///Users/me/.zshenv>",
    "<javascript:alert(1)>",
    "<x-apple.systempreferences:com.apple.preference.security>",
    "<httpx://example.test/u>",
    "<http:example.test/u>",
])
def test_a_target_that_is_not_http_https_or_mailto_is_dropped(header):
    assert parse_list_unsubscribe(header) == []


def test_each_target_is_labelled_by_its_own_scheme():
    targets = parse_list_unsubscribe(
        "<shortcuts://x>, <HTTPS://lists.example.test/u>, <http://lists.example.test/v>, <MAILTO:leave@example.test>"
    )
    assert targets == [
        {"type": "http", "uri": "HTTPS://lists.example.test/u"},
        {"type": "http", "uri": "http://lists.example.test/v"},
        {"type": "mailto", "uri": "MAILTO:leave@example.test"},
    ]


def test_a_space_the_sender_wrote_inside_a_uri_drops_it_and_a_fold_does_not():
    # Written on one line: removing the space would make a URL nobody wrote.
    assert parse_list_unsubscribe("< https://good.example/u nsub >") == []
    # A long header folded across lines: the fold is not part of the URI.
    assert parse_list_unsubscribe("<https://good.example/u\r\n nsub>, <mailto:x@example.test>") == [
        {"type": "http", "uri": "https://good.example/unsub"},
        {"type": "mailto", "uri": "mailto:x@example.test"},
    ]
    # Space just inside the brackets is not inside the URI.
    assert parse_list_unsubscribe("<  https://good.example/u  >")[0]["uri"] == "https://good.example/u"


def test_a_folded_header_read_from_the_message_keeps_its_uri_whole():
    raw = b"0000000123\nList-Unsubscribe: <https://example.test/unsub/\n long-token>\n\nbody\n"
    assert unsubscribe_info(headers=raw)["targets"] == [
        {"type": "http", "uri": "https://example.test/unsub/long-token"}
    ]


@pytest.mark.parametrize("make", [
    lambda: parse_list_unsubscribe("<" * 200_000),
    lambda: lookup_decision([{"kind": "list", "identifier": "x", "decision": "a"}], list_id="<" * 200_000),
    lambda: unsubscribe_info(headers={"List-Unsubscribe": "<" * 200_000, "List-Id": "<" * 200_000}),
], ids=["List-Unsubscribe", "List-Id", "both"])
def test_200_kb_of_angle_brackets_is_read_in_under_a_second(make):
    started = time.perf_counter()
    make()
    assert time.perf_counter() - started < 1
