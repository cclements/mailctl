"""MCP output limits count UTF-8 bytes and report omitted data."""
import json

import pytest

from mailctl.mcp.results import envelope


@pytest.mark.parametrize("text", ["a" * 200, "🦊" * 60])
def test_result_limit_is_applied_to_retained_output(text):
    result = envelope(tool="test", exit_code=0, stdout=json.dumps({"body": text}, ensure_ascii=False),
                      stderr="", duration_seconds=0, limit=100)
    assert result["result"] == {}
    assert result["truncated"] is True
    assert len(result["stdout"].encode("utf-8")) <= 100


def test_a_list_too_large_for_one_reply_keeps_the_rows_that_fit():
    """It used to come back as an empty result beside JSON cut off mid-row."""
    rows = [{"id": index, "subject": "x" * 900} for index in range(50)]
    stdout = json.dumps({"status": "ok", "count": 400, "offset": 100, "limit": 50, "messages": rows, "meta": {"returned": 50}})
    result = envelope(tool="mailctl_inbox", exit_code=0, stdout=stdout, stderr="", duration_seconds=0.1, limit=10_000)
    kept = result["result"]["messages"]
    assert result["truncated"] is True and result["stdout"] == ""
    assert 0 < len(kept) < 50 and kept == rows[: len(kept)]
    assert result["result"]["omitted"] == 50 - len(kept)
    assert result["result"]["nextOffset"] == 100 + len(kept)
    assert result["result"]["meta"]["returned"] == len(kept)
    assert result["result"]["count"] == 400
    assert len(json.dumps(result["result"], separators=(",", ":")).encode()) <= 10_000


def test_a_thread_too_large_for_one_reply_has_no_offset_to_resume_from():
    """A thread or the mailboxes list takes no offset, and used to get a nextOffset its tool refused.

    A thread also repeats its first message as `latest`; that copy's body goes
    before any message does.
    """
    body = "x" * 3000
    messages = [{"id": index, "subject": "Re: plan", "body": body} for index in range(6)]
    stdout = json.dumps({"status": "ok", "conversationId": 7, "count": 6, "latest": messages[0], "messages": messages})
    result = envelope(tool="mailctl_thread", exit_code=0, stdout=stdout, stderr="", duration_seconds=0.1, limit=10_000)
    fitted = result["result"]
    assert result["truncated"] is True and "nextOffset" not in fitted
    assert len(fitted["messages"]) == 3 and fitted["omitted"] == 3
    assert fitted["messages"][0]["body"] == body
    assert fitted["latest"] == {"id": 0, "subject": "Re: plan"}
