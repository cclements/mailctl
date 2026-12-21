"""Cover what a person sees when they leave `--json` off.

Every mailctl read command builds a payload: a dict of plain data. With
`--json` that dict is printed as JSON. Without it, `render.render_payload`
picks a layout for it — a list of messages, a category tally, a stats table,
one message's body — and falls back to printing the JSON when it knows no
layout. That fallback is not an error, but it is what a person gets, so the
tests below say which payloads reach a layout and which reach the fallback.

The existing test_render.py covers the message list. This file covers the
dispatch itself, the other layouts, and the shapes that used to crash it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from mailctl import render


@pytest.fixture(autouse=True)
def fixed_width(monkeypatch):
    """Pin the terminal width so a line's length is the same on every machine."""

    monkeypatch.setattr(render.shutil, "get_terminal_size", lambda default=(80, 24): type("S", (), {"columns": 100})())


# --- picking a layout ---------------------------------------------------------


def test_a_message_list_gets_the_list_layout():
    out = render.render_payload({"messages": [{"id": 7, "subject": "Hello"}], "count": 1})
    assert "Hello" in out
    assert out.endswith("1 shown")


def test_a_thread_list_gets_the_list_layout():
    out = render.render_payload({"threads": [{"id": 3, "subject": "Re: Hello"}]})
    assert "Re: Hello" in out


def test_an_empty_message_list_still_reports_the_count():
    assert render.render_payload({"messages": [], "count": 0}) == "0 shown"


def test_stats_is_not_mistaken_for_a_message_list():
    # `stats` keeps a summary object under "messages", not rows. Choosing the
    # layout by the key alone sent this to the list renderer, which called
    # .get() on a string and crashed.
    payload = {
        "messages": {"total": 178693, "unread": 4021, "flagged": 12, "deleted": 6},
        "accounts": [{"name": "Work", "messages": 120000}],
    }
    out = render.render_payload(payload)
    assert "178693" in out
    assert "Work" in out
    assert "shown" not in out


def test_a_message_body_gets_the_body_layout():
    out = render.render_payload({"id": 42, "subject": "Invoice", "body": "Line one\nLine two"})
    assert out.startswith("#42  Invoice\n\n")
    assert out.endswith("Line two")


def test_a_thread_with_bodies_prints_them():
    """`thread --bodies` used to print the list rows and no text."""
    out = render.render_payload({"messages": [{"id": 2, "subject": "Re: Plans", "body": "See you."},
                                              {"id": 1, "subject": "Plans", "bodyAvailability": "not_downloaded"}]})
    assert out.startswith("#2  Re: Plans\n\nSee you.\n\n#1  Plans\n") and "has not downloaded" in out


def test_a_body_cut_short_says_so():
    out = render.render_payload({"id": 42, "body": "x" * 1200, "truncated": True})
    assert out.endswith("[Cut at 1,200 characters. --max-chars N shows more.]")


def test_a_body_with_no_header_fields_is_the_text_alone():
    """`body` carries no subject, so it used to print `#42` and an empty subject."""
    assert render.render_payload({"id": 42, "body": "text"}) == "text"


def test_show_prints_who_and_when_and_says_when_the_text_is_not_downloaded():
    """Plain `show` printed no sender or date, and raw JSON for a message Mail had not downloaded."""
    message = {
        "id": 42,
        "subject": "Invoice",
        "from": {"name": "Ada", "address": "ada@example.test"},
        "recipients": [
            {"address": "me@example.test", "name": None, "type": {"name": "to"}},
            {"address": "cc@example.test", "name": None, "type": {"name": "cc"}},
        ],
        "dateReceived": "2026-04-17T04:01:00Z",
    }
    lines = render.render_payload({**message, "body": "Hi"}).splitlines()
    assert lines[:3] == ["#42  Invoice", "From: Ada <ada@example.test>", "To: me@example.test"]
    assert lines[3].startswith("Date: 2026-04-1") and lines[-1] == "Hi"
    missing = render.render_payload({**message, "status": "partial", "bodyAvailability": "not_downloaded"})
    assert missing.startswith("#42  Invoice\n") and missing.endswith("Open it in Mail to fetch it.")


def test_a_payload_with_no_layout_falls_back_to_json():
    payload = {"accounts": [{"id": "a", "name": "Work"}]}
    assert json.loads(render.render_payload(payload)) == payload


# --- the category tally -------------------------------------------------------


def test_categories_are_tallied_by_name():
    payload = {
        "categories": [
            {"type": "primary", "code": 0, "count": 760, "highImpact": 0},
            {"type": "transactions", "code": 1, "count": 97, "highImpact": 19},
        ]
    }
    lines = render.render_payload(payload).splitlines()
    assert lines[0].startswith("primary")
    assert "760" in lines[0] and "high-impact 0" in lines[0]
    assert "high-impact 19" in lines[1]


def test_a_category_falls_back_to_its_code_when_it_has_no_name():
    payload = {"categories": [{"code": 9, "count": 4, "highImpact": 0}]}
    assert render.render_payload(payload).startswith("9")


def test_the_uncategorized_count_is_its_own_line():
    payload = {"categories": [{"type": "primary", "code": 0, "count": 1, "highImpact": 0}], "uncategorized": 12}
    assert render.render_payload(payload).splitlines()[-1].startswith("uncategorized")


def test_an_uncategorized_count_of_zero_is_still_shown():
    payload = {"categories": [{"type": "primary", "code": 0, "count": 1, "highImpact": 0}], "uncategorized": 0}
    assert "uncategorized" in render.render_payload(payload)


def test_an_empty_category_list_falls_back_to_json():
    payload = {"categories": []}
    assert json.loads(render.render_payload(payload)) == payload


def test_a_missing_high_impact_count_reads_as_zero():
    payload = {"categories": [{"type": "primary", "code": 0, "count": 5}]}
    assert "high-impact 0" in render.render_payload(payload)


# --- the stats table ----------------------------------------------------------


def test_stats_lists_the_four_totals_in_order():
    payload = {"messages": {"total": 10, "unread": 3, "flagged": 2, "deleted": 1}, "accounts": []}
    labels = [line.split()[0] for line in render.render_stats(payload).splitlines() if line]
    assert labels == ["total", "unread", "flagged", "deleted"]


def test_stats_reads_a_missing_total_as_zero():
    out = render.render_stats({"messages": {}, "accounts": []})
    assert out.splitlines()[0].split()[-1] == "0"


def test_stats_clips_a_long_account_name():
    payload = {"messages": {}, "accounts": [{"name": "A" * 40, "messages": 7}]}
    line = render.render_stats(payload).splitlines()[-1]
    assert line.startswith("A" * 15 + "…")


def test_stats_skips_an_account_row_that_is_not_an_object():
    payload = {"messages": {}, "accounts": ["nonsense", {"name": "Real", "messages": 1}]}
    out = render.render_stats(payload)
    assert "Real" in out
    assert "nonsense" not in out


# --- the message list ---------------------------------------------------------


def test_a_row_that_is_not_an_object_is_skipped():
    out = render.render_messages({"messages": ["nonsense", {"id": 1, "subject": "Real"}]})
    assert "Real" in out
    assert "nonsense" not in out


def test_a_conversation_row_shows_its_newest_message():
    payload = {
        "threads": [
            {
                "conversationId": 55,
                "messages": [
                    {"id": 9, "subject": "Newest", "from": {"name": "Ann"}},
                    {"id": 8, "subject": "Older", "from": {"name": "Bo"}},
                ],
            }
        ]
    }
    out = render.render_messages(payload)
    assert "c55" in out and "Newest" in out and "Ann" in out
    assert "Older" not in out


def test_an_empty_conversation_falls_back_to_the_conversation_row():
    payload = {"threads": [{"conversationId": 55, "messages": [], "subject": "Thread subject"}]}
    assert "Thread subject" in render.render_messages(payload)


def test_the_count_defaults_to_the_number_of_rows():
    assert render.render_messages({"messages": [{"id": 1}, {"id": 2}]}).endswith("2 shown")


def test_a_page_of_a_larger_total_says_both():
    # `count` is the matching total, so one row of 1,500 matches is a page, not everything.
    assert render.render_messages({"messages": [{"id": 1}], "count": 1500}).endswith("1 of 1,500 shown")


def test_a_body_search_that_stopped_early_says_so():
    page = {"messages": [{"id": 1}], "count": 1}
    assert "Only the text of the newest messages was searched" in render.render_messages({**page, "meta": {"bodyTruncated": True}})
    assert "Only the text" not in render.render_messages({**page, "meta": {"bodyTruncated": False}})


def test_a_long_subject_is_clipped_to_the_terminal():
    out = render.render_messages({"messages": [{"id": 1, "subject": "S" * 300}]})
    first = out.splitlines()[0]
    assert len(first) <= 100
    assert first.endswith("…")


@pytest.mark.parametrize("width", [20, 40, 60, 80])
def test_narrow_lists_keep_the_subject_within_the_terminal(monkeypatch, width):
    monkeypatch.setattr(render, "_width", lambda: width)
    payload = {"messages": [{"id": 1, "from": {"name": "A long sender name"}, "subject": "Subject " * 30}]}
    line = render.render_messages(payload).splitlines()[0]
    assert len(line) <= width
    assert "Subject" in line


# --- the marks beside each message ------------------------------------------------


@pytest.mark.parametrize(
    ("row", "mark"),
    [
        ({"unread": True}, "●"),
        ({"flagged": True}, "⚑"),
        ({"timeSensitive": True}, "⏱"),
        ({"highImpact": True}, "✦"),
        ({"category": {"highImpact": True}}, "✦"),
        ({"attachmentCount": 2}, "⌁"),
    ],
)
def test_each_mark_appears_for_its_field(row, mark):
    assert mark in render._marks(row)


def test_no_marks_for_a_plain_message():
    assert render._marks({"unread": False, "attachmentCount": 0}) == ""


def test_the_marks_keep_their_order():
    row = {"unread": True, "flagged": True, "timeSensitive": True, "highImpact": True, "attachmentCount": 1}
    assert render._marks(row) == "●⚑⏱✦⌁"


def test_a_category_that_is_not_an_object_does_not_break_the_marks():
    assert render._marks({"category": "primary"}) == ""


# --- the category label -----------------------------------------------------------


def test_the_category_label_is_its_type():
    assert render._category_label({"category": {"type": "promotions"}}) == "promotions"


def test_an_uncategorized_message_is_labelled_uncat():
    assert render._category_label({"category": {"state": "uncategorized"}}) == "uncat"


def test_no_category_means_no_label():
    assert render._category_label({}) == ""
    assert render._category_label({"category": None}) == ""
    assert render._category_label({"category": "primary"}) == ""


def test_an_empty_category_object_has_no_label():
    assert render._category_label({"category": {}}) == ""


# --- who a message is from ---------------------------------------------------------


def test_a_sender_is_shown_by_name():
    assert render._from_label({"name": "Ann Example", "address": "ann@example.com"}) == "Ann Example"


def test_a_sender_with_no_name_is_shown_by_address():
    assert render._from_label({"address": "ann@example.com"}) == "ann@example.com"


def test_a_sender_that_is_already_a_string_is_kept():
    assert render._from_label("ann@example.com") == "ann@example.com"


def test_a_missing_sender_is_blank():
    assert render._from_label(None) == ""
    assert render._from_label({}) == ""


# --- when a message arrived ---------------------------------------------------------


# Wall-clock times are made naive and then localized, so each carries the UTC
# offset in force on its own day. Subtracting days from an aware "now" keeps
# today's offset, which is an hour off across a daylight-saving change.


def test_today_is_shown_as_a_clock_time():
    stamp = datetime.now().replace(hour=9, minute=5).astimezone()
    assert render._when(stamp.isoformat()) == "09:05"


def test_this_year_is_shown_as_a_day_and_month():
    now = datetime.now()
    stamp = (now - timedelta(days=40)).replace(hour=12).astimezone()
    if stamp.year != now.year:  # early January
        pytest.skip("the 40-day window crosses into last year")
    assert render._when(stamp.isoformat()) == stamp.strftime("%b %d")


def test_another_year_is_shown_as_a_full_date():
    assert render._when("2019-03-04T10:00:00+00:00").startswith("2019-")


def test_a_trailing_z_is_understood():
    assert render._when("2019-03-04T10:00:00Z").startswith("2019-")


def test_a_date_that_will_not_parse_is_shown_as_written():
    assert render._when("not a date at all") == "not a date at al"


def test_no_date_is_blank():
    assert render._when(None) == ""
    assert render._when("") == ""


# --- clipping ------------------------------------------------------------------------


def test_text_that_fits_is_untouched():
    assert render._clip("short", 10) == "short"


def test_text_that_does_not_fit_ends_in_an_ellipsis():
    assert render._clip("abcdefghij", 5) == "abcd…"


def test_clipping_to_one_character_or_less_just_cuts():
    assert render._clip("abcdef", 1) == "a"
    assert render._clip("abcdef", 0) == ""


def test_the_width_is_capped_so_a_wide_terminal_does_not_run_away(monkeypatch):
    monkeypatch.setattr(render.shutil, "get_terminal_size", lambda default=(80, 24): type("S", (), {"columns": 400})())
    assert render._width() == 120


def test_a_narrow_terminal_is_taken_as_it_is(monkeypatch):
    monkeypatch.setattr(render.shutil, "get_terminal_size", lambda default=(80, 24): type("S", (), {"columns": 60})())
    assert render._width() == 60


def test_only_show_and_body_get_the_not_downloaded_sentence():
    """`info` and `body --part` say not_downloaded about something else and keep their JSON."""
    info = {"id": 9, "subject": "S", "bodyAvailability": "not_downloaded", "server": {"uid": 4}}
    part = {"id": 9, "part": "3", "bodyAvailability": "not_downloaded", "status": "partial"}
    for payload in (info, part):
        text = render.render_payload(payload)
        assert "has not downloaded this message" not in text
        assert json.loads(text) == payload
    show = {"id": 9, "subject": "S", "bodyAvailability": "not_downloaded"}
    assert "has not downloaded this message" in render.render_payload(show)


# --- Terminal control codes from mail --------------------

from mailctl.jsonutil import dumps

HOSTILE = (
    "Click https://apple.com/ \x1b]8;;https://evil.example/\x07here\x1b]8;;\x07\n"
    "\x1b]52;c;ZXZpbA==\x07\x1b[2A\x1b]0;title\x07\x9b2J\x85\r"
    "invoice‮fdp.exe ⁦x⁩\tend"
)
UNSAFE = ["\x1b", "\x07", "\x9b", "\x85", "\r", "‮", "⁦", "⁩"]


def test_a_message_body_prints_with_no_terminal_control_codes():
    out = render.render_payload({"id": 7, "subject": "Re\x1b[31m", "from": {"name": "Ev\x9bil", "address": "e@x.test"},
                                 "body": HOSTILE})
    assert not [ch for ch in UNSAFE if ch in out]
    assert "https://apple.com/" in out and "\tend" in out


def test_a_message_list_prints_with_no_terminal_control_codes():
    out = render.render_payload({"messages": [{"id": 7, "subject": HOSTILE, "from": {"name": "\x1b]0;x\x07"}}], "count": 1})
    assert not [ch for ch in UNSAFE if ch in out]


def test_json_keeps_the_text_and_escapes_what_a_terminal_acts_on():
    payload = {"body": HOSTILE}
    text = dumps(payload)
    assert not [ch for ch in UNSAFE if ch in text]
    assert json.loads(text) == payload
    assert json.loads(dumps(payload, pretty=False)) == payload
    fallback = render.render_payload({"unknown": HOSTILE})
    assert json.loads(fallback) == {"unknown": HOSTILE}
