"""A write's answer over MCP, when it is too large for one reply.

A read that does not fit can be asked for again in smaller pieces. A write
cannot: repeating it to recover the answer would make the change again. So
the answer of a tool that changes something is shortened as JSON and never
cut off as text, and every message keeps its own outcome: `id`, `changed`,
`verified` and `code`. The same holds for a write's error.

The Capability Host is the fake of `test_write_identity`. Each call goes
through the executor the MCP server uses, with the argv the tool builds.
"""

from __future__ import annotations

import json

from mailctl import broker
from mailctl.jsonutil import RESULT_BYTE_LIMIT, STDERR_BYTE_LIMIT
from mailctl.mcp.catalog import TOOLS, TOOLS_BY_NAME
from mailctl.mcp.executor import Executor
from mailctl.mcp.results import envelope, fit_write
from mailctl.mcp.schema import validate_arguments
from mailctl.mcp.server import Dispatcher
from tests.unit.test_write_identity import _row, host  # noqa: F401 - `host` is a fixture

LOST = broker.HostedBrokerError("capability_host_unavailable", "MailCTL Capability Host is not running.", extra={"sent": True})



def _many(host, count: int = 100, subject: str = "x" * 400) -> list[int]:
    """`count` more messages in the fake mailbox, each with a long subject."""
    numbers = list(range(1001, 1001 + count))
    for number in numbers:
        host["rows"][number] = _row(number, 7000 + number, f"<message-{number}@example.test>")
        host["rows"][number]["subject"] = subject
    return numbers


def _call(name: str, arguments: dict) -> dict:
    executor = Executor()
    try:
        spec = TOOLS_BY_NAME[name]
        return executor.call_tool(spec, validate_arguments(spec.input_schema, arguments))
    finally:
        executor.close()


def test_a_large_batch_keeps_every_messages_outcome_over_mcp(host):
    """100 flagged messages came back as `{}` beside JSON cut off mid-row."""
    numbers = _many(host)
    result = _call(
        "mailctl_flag",
        {"ids": [str(n) for n in numbers], "expect": [{"id": n, "gid": 7000 + n} for n in numbers]},
    )
    assert len(host["events"][0]["targets"]) == 100
    assert result["succeeded"] and result["truncated"] is True
    assert result["stdout"] == "", "no cut-off text beside the result"
    answer = result["result"]
    assert answer["shortened"] is True
    assert (answer["status"], answer["count"], answer["changed"]) == ("ok", 100, 100)
    assert [(row["id"], row["changed"], row["verified"], row["code"]) for row in answer["results"]] == [
        (n, True, True, None) for n in numbers
    ]
    assert len(json.dumps(answer, separators=(",", ":")).encode()) <= RESULT_BYTE_LIMIT


def test_a_large_batch_refusal_keeps_every_row_over_mcp(host):
    """An error used to be cut at 16,000 bytes, wherever that fell."""
    numbers = _many(host)
    for number in numbers:
        host["refs"][f"mid:<{'r' * 300}-{number}@example.test>"] = [number]
    references = [f"mid:<{'r' * 300}-{n}@example.test>" for n in numbers]
    result = _call(
        "mailctl_flag",
        {"ids": references, "expect": [{"id": n, "gid": 1} for n in numbers]},
    )
    assert host["events"] == []
    assert not result["succeeded"] and result["truncated"] is True
    assert len(result["stderr"].encode()) <= STDERR_BYTE_LIMIT
    error = json.loads(result["stderr"])
    assert error["code"] == "expectation_failed" and error["shortened"] is True
    assert [(row["expected"], row["found"], row["changed"], row["code"]) for row in error["details"]["results"]] == [
        ({"id": n, "gid": 1}, {"id": n, "gid": 7000 + n}, False, "expectation_failed") for n in numbers
    ]


def test_a_large_lost_answer_keeps_every_row_unknown_over_mcp(host):
    numbers = _many(host)
    host["raise"] = LOST
    result = _call("mailctl_flag", {"ids": [str(n) for n in numbers]})
    error = json.loads(result["stderr"])
    assert error["code"] == "outcome_unknown" and error["details"]["sent"] is True
    assert [(row["id"], row["changed"], row["code"]) for row in error["details"]["results"]] == [
        (n, None, "outcome_unknown") for n in numbers
    ]


def test_the_text_a_client_reads_is_the_same_valid_json(host):
    """Through `tools/call`: the text block and `structuredContent` both carry the shortened answer."""
    numbers = _many(host)
    server = Dispatcher(executor=Executor())
    try:
        params = {"name": "mailctl_flag", "arguments": {"ids": [str(n) for n in numbers]}}
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})["result"]
    finally:
        server.executor.close()
    assert reply["isError"] is False
    assert json.loads(reply["content"][0]["text"]) == reply["structuredContent"]
    assert len(reply["structuredContent"]["result"]["results"]) == 100


def test_shortening_drops_text_before_it_drops_what_names_a_message():
    rows = [
        {"id": n, "messageId": f"<m{n}@example.test>", "subject": "s" * 500, "account": "iCloud", "foundIn": "INBOX",
         "changed": True, "verified": True, "code": None, "message": None}
        for n in range(50)
    ]
    payload = {"status": "ok", "verb": "flag", "count": 50, "changed": 50, "results": rows, "warnings": ["w" * 900]}
    lightly = fit_write(payload, 12_000)
    assert lightly["results"][0]["subject"] == "s" * 79 + "…" and lightly["results"][0]["foundIn"] == "INBOX"
    named = fit_write(payload, 6_000)
    assert set(named["results"][0]) == {"id", "messageId", "changed", "verified", "code"}
    bare = fit_write(payload, 3_000)
    assert set(bare["results"][0]) == {"id", "changed", "verified", "code"}
    for fitted in (lightly, named, bare):
        assert fitted["shortened"] is True and [row["id"] for row in fitted["results"]] == list(range(50))


def test_every_row_is_kept_even_when_the_limit_cannot_be_met():
    """The outcomes matter more than the limit: nothing shorter is left to drop."""
    rows = [{"id": n, "changed": False, "verified": None, "code": "mail_refused", "message": "m" * 200} for n in range(200)]
    fitted = fit_write({"status": "error", "code": "mail_refused", "message": "no", "details": {"results": rows}}, 100)
    assert [row["id"] for row in fitted["details"]["results"]] == list(range(200))
    assert json.loads(json.dumps(fitted)) == fitted


def test_a_large_draft_answer_keeps_what_was_made_and_from_which_message():
    payload = {
        "status": "ok", "verb": "reply-draft", "created": True, "verified": True,
        "requestId": "r-1", "to": [f"person{n}@example.test" for n in range(3000)],
        "draft": {"to": [f"person{n}@example.test" for n in range(3000)]},
        "source": {"id": 101, "gid": 7001, "messageId": "<a@example.test>", "account": "iCloud"},
    }
    result = envelope(tool="mailctl_reply_draft", exit_code=0, stdout=json.dumps(payload), stderr="",
                      duration_seconds=0, write=True)
    answer = result["result"]
    assert result["truncated"] and answer["shortened"] is True
    assert (answer["created"], answer["verified"], answer["requestId"]) == (True, True, "r-1")
    assert (answer["source"]["id"], answer["source"]["gid"]) == (101, 7001)


def test_an_ambiguous_reference_with_thousands_of_rows_is_still_a_readable_refusal():
    matches = [{"id": n, "gid": 9000 + n, "mailbox": "INBOX", "account": "A" * 36} for n in range(5000)]
    error = {"status": "error", "code": "reference_ambiguous", "message": "5000 messages carry this Message-ID.",
             "details": {"reference": "mid:<a@example.test>", "matches": matches}}
    result = envelope(tool="mailctl_flag", exit_code=2, stdout="", stderr=json.dumps(error), duration_seconds=0, write=True)
    told = json.loads(result["stderr"])
    assert told["code"] == "reference_ambiguous" and told["shortened"] is True
    assert len(told["details"]["matches"]) == 200 and told["details"]["matchesOmitted"] == 4800
    assert len(result["stderr"].encode()) <= STDERR_BYTE_LIMIT


def test_an_answer_that_fits_is_not_touched(host):
    result = _call("mailctl_flag", {"ids": ["101"]})
    assert result["truncated"] is False and "shortened" not in result["result"]


def test_a_read_is_still_cut_the_way_it_was():
    """Only a write is shortened this way. A read can be asked for again in pieces."""
    stdout = json.dumps({"body": "x" * 500})
    result = envelope(tool="mailctl_body", exit_code=0, stdout=stdout, stderr="", duration_seconds=0, limit=100)
    assert result["result"] == {} and result["truncated"] is True


def test_the_tools_whose_answers_are_never_cut_are_the_ones_that_change_something():
    assert {spec.name for spec in TOOLS if spec.is_write} == {
        "mailctl_archive", "mailctl_move", "mailctl_flag", "mailctl_mark_read",
        "mailctl_draft_create", "mailctl_reply_draft", "mailctl_forward_draft",
        "mailctl_template_save", "mailctl_mailbox_create", "mailctl_rule_set_enabled",
    }


def test_a_shortened_answer_still_says_why_it_needs_attention():
    """Shortening used to drop a row's cause, a draft's warnings and a saved template's name."""
    limit = 4000
    rows = [{"id": n, "changed": None, "verified": None, "code": "outcome_unknown", "cause": "mail_timeout",
             "subject": "x" * 400, "messageId": f"<{'m' * 300}{n}@example.test>"} for n in range(40)]
    flagged = fit_write({"status": "partial", "results": rows}, limit)
    assert all(row["cause"] == "mail_timeout" for row in flagged["results"])

    draft = fit_write({"created": True, "status": "partial", "verified": True,
                       "attachments": [{"name": "a" * 500}] * 20,
                       "warnings": ["Mail did not confirm closing the draft."] + ["w" * 900] * 9}, limit)
    assert draft["warnings"][0] == "Mail did not confirm closing the draft." and draft["warningsOmitted"] == 5

    template = fit_write({"status": "ok", "template": {"name": "Thanks", "body": "b" * 50000}}, limit)
    assert template["template"] == {"name": "Thanks"}
    for answer in (flagged, draft, template):
        assert answer["shortened"] is True
        assert len(json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode()) <= limit
