"""What a caller is told when a write ends without a plain answer.

A write cannot be repeated to find out what it did: a second archive moves
nothing, and a second draft is a second draft. So when the connection to
MailCTL Capability Host fails, the caller is told whether the request had
left. A request that never left changed nothing (`not_attempted`). One that
left and lost its answer may have changed anything it named
(`outcome_unknown`). The two never share an error code.

Most tests replace the two broker calls with the fake of
`test_write_identity`. The ones marked "on the wire" start a fake Capability
Host on a real Unix socket instead and leave the broker alone, so the framing,
the `sent` flag and the command are tested together. Nothing here reads real
mail and nothing asks Apple Mail anything.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import struct
import tempfile
import threading
from pathlib import Path

import pytest

from mailctl import broker, drafts, writes
from tests.unit.test_write_identity import A, CHANGES, DRAFTS, host, mailctl  # noqa: F401 - `host` is a fixture

# The broker's own calls, kept from before any test replaces them.
REAL_RUN_HOSTED = broker.run_hosted
REAL_MAIL_EVENT = broker.mail_event

NOT_SENT = broker.HostedBrokerError("capability_host_unavailable", "MailCTL Capability Host is not running.", extra={"sent": False})
LOST = broker.HostedBrokerError("capability_host_unavailable", "MailCTL Capability Host is not running.", extra={"sent": True})
TIMED_OUT = broker.HostedBrokerError("capability_host_timeout", "MailCTL Capability Host did not answer in time.", extra={"sent": True})


# --- a change: sent or not ----------------------------------------------------------


@pytest.mark.parametrize("verb", sorted(CHANGES))
def test_a_change_that_never_reached_the_host_reports_every_message_not_attempted(host, capsys, verb):
    host["raise"] = NOT_SENT
    code, error = mailctl(capsys, verb, "101", "102", *CHANGES[verb])
    assert code == 1
    assert error["code"] == "capability_host_unavailable"
    assert error["details"]["sent"] is False
    assert (error["details"]["changed"], error["details"]["unknown"]) == (0, 0)
    assert [(row["id"], row["changed"], row["code"]) for row in error["details"]["results"]] == [
        (101, False, "not_attempted"), (102, False, "not_attempted"),
    ]


@pytest.mark.parametrize("verb", sorted(CHANGES))
def test_a_change_whose_answer_was_lost_reports_every_message_unknown(host, capsys, verb):
    host["raise"] = LOST
    code, error = mailctl(capsys, verb, "101", "102", *CHANGES[verb])
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"]["sent"] is True
    assert error["details"]["cause"] == "capability_host_unavailable"
    assert error["details"]["changed"] is None
    assert error["details"]["unknown"] == 2
    rows = error["details"]["results"]
    assert [(row["id"], row["messageId"]) for row in rows] == [(101, "<a@example.test>"), (102, "<b@example.test>")]
    # Unknown is not "did not change": `changed` is null, never false.
    assert all(row["changed"] is None and row["verified"] is None and row["code"] == "outcome_unknown" for row in rows)


def test_sent_and_not_sent_never_share_an_error_code(host, capsys):
    """The two used to be the same object, code and all."""
    answers = []
    for failure in (NOT_SENT, LOST):
        host["raise"] = failure
        answers.append(mailctl(capsys, "flag", "101", "--expect=id=101,gid=7001")[1])
    assert answers[0]["code"] != answers[1]["code"]
    assert answers[0]["details"]["sent"] is False and answers[1]["details"]["sent"] is True
    assert answers[0]["details"]["results"][0]["code"] == "not_attempted"
    assert answers[1]["details"]["results"][0]["code"] == "outcome_unknown"


def test_a_timeout_after_sending_is_unknown_and_keeps_its_cause(host, capsys):
    host["raise"] = TIMED_OUT
    _code, error = mailctl(capsys, "archive", "101")
    assert error["code"] == "outcome_unknown"
    assert error["details"]["cause"] == "capability_host_timeout"


def test_an_error_the_host_answered_with_keeps_its_own_code(host, capsys):
    """The host said why it did nothing. That is its answer, not a lost one."""
    host["raise"] = broker.HostedBrokerError("mail_not_running", "Apple Mail is not running.")
    code, error = mailctl(capsys, "flag", "101")
    assert code == 1
    assert error["code"] == "mail_not_running"
    assert "details" not in error


def test_a_read_that_fails_before_the_change_is_not_called_unknown(host, capsys, monkeypatch):
    """Looking the message up is a read. Its failure changed nothing, whatever the connection did."""
    def run_hosted(argv, **_kwargs):
        raise broker.HostedBrokerError("capability_host_timeout", "MailCTL Capability Host did not answer in time.")

    monkeypatch.setattr(broker, "run_hosted", run_hosted)
    code, error = mailctl(capsys, "flag", "101")
    assert code == 1
    assert error["code"] == "capability_host_timeout"
    assert host["events"] == []


# --- a change Mail was sent and did not confirm -------------------------------------

TIMEOUT_WORDS = "Apple Mail did not answer in time, so MailCTL cannot tell whether the change was made. Look in Mail before trying again."
REFUSED_WORDS = "Apple Mail refused the change (Apple Event error -10000)."
NOT_SENT_ROW = {
    "messageId": "<b@example.test>", "changed": False, "code": "not_attempted",
    "message": "Not sent to Apple Mail: it stopped answering, or the request ran out of time. Try this message again.",
}

# One message whose change timed out, then one never sent, as each host answers.
# The first is an older host (native/.../MailBridge.swift,
# the `catch` in `changeMessages`): it calls the timed-out row `changed: false`.
TIMED_OUT_THEN_NOT_SENT = {
    "older host": {
        "status": "error", "protocolVersion": 1, "count": 2, "changed": 0,
        "results": [
            {"messageId": "<a@example.test>", "account": "iCloud", "foundIn": "INBOX",
             "changed": False, "code": "mail_timeout", "message": TIMEOUT_WORDS},
            NOT_SENT_ROW,
        ],
    },
    "this host": {
        "status": "error", "protocolVersion": 1, "count": 2, "changed": 0, "unknown": 1,
        "results": [
            {"messageId": "<a@example.test>", "account": "iCloud", "foundIn": "INBOX",
             "changed": None, "code": "mail_timeout", "message": TIMEOUT_WORDS},
            NOT_SENT_ROW,
        ],
    },
}


def _answers(monkeypatch, answer: dict) -> None:
    """Have the host answer every `mailEvent` with `answer`."""
    monkeypatch.setattr(broker, "mail_event", lambda request, **_kwargs: json.loads(json.dumps(answer)))


@pytest.mark.parametrize("version", sorted(TIMED_OUT_THEN_NOT_SENT))
@pytest.mark.parametrize("verb", sorted(CHANGES))
def test_a_change_that_timed_out_in_mail_is_unknown_and_the_next_was_not_attempted(host, capsys, monkeypatch, verb, version):
    """The first row used to say `changed: false`, under `write_failed`."""
    _answers(monkeypatch, TIMED_OUT_THEN_NOT_SENT[version])
    code, error = mailctl(capsys, verb, "101", "102", *CHANGES[verb])
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["message"] == TIMEOUT_WORDS
    assert "Look at each message" in error["fix"]
    details = error["details"]
    assert (details["count"], details["changed"], details["unknown"]) == (2, 0, 1)
    assert details["cause"] == "mail_timeout"
    first, second = details["results"]
    assert (first["id"], first["changed"], first["verified"], first["code"], first["cause"]) == (
        101, None, None, "outcome_unknown", "mail_timeout",
    )
    assert (second["id"], second["changed"], second["code"]) == (102, False, "not_attempted")
    assert "cause" not in second


@pytest.mark.parametrize(
    "row",
    [
        {"changed": False, "code": "mail_refused", "message": REFUSED_WORDS},
        {"changed": None, "code": "outcome_unknown", "cause": "mail_refused", "message": "Apple Mail answered the change with an error."},
    ],
    ids=["older host", "this host"],
)
def test_an_error_mail_answered_a_change_with_is_unknown_too(host, capsys, monkeypatch, row):
    """Mail was sent the change and said it failed. It does not say how far it got."""
    _answers(monkeypatch, {"status": "error", "count": 1, "changed": 0, "results": [{"messageId": "<a@example.test>", **row}]})
    code, error = mailctl(capsys, "archive", "101")
    assert code == 1 and error["code"] == "outcome_unknown"
    assert error["details"]["cause"] == "mail_refused"
    assert error["details"]["results"][0]["changed"] is None
    assert "cannot tell" in error["message"] or "error" in error["message"]


def test_a_row_the_host_says_did_not_change_stays_false(host, capsys, monkeypatch):
    """`message_not_found` comes from the lookup, before any change is sent."""
    gone = {"messageId": "<a@example.test>", "changed": False, "code": "message_not_found", "message": "gone"}
    _answers(monkeypatch, {"status": "error", "count": 1, "changed": 0, "results": [gone]})
    code, error = mailctl(capsys, "flag", "101")
    assert code == 1 and error["code"] == "message_not_found"
    assert error["details"]["unknown"] == 0
    assert error["details"]["results"][0]["changed"] is False


def test_an_unknown_row_beside_a_changed_one_is_counted_apart(host, capsys, monkeypatch):
    """`changed: 1` of 2 does not say the other did not change."""
    _answers(monkeypatch, {
        "status": "partial", "count": 2, "changed": 1,
        "results": [
            {"messageId": "<a@example.test>", "changed": True, "verified": True},
            {"messageId": "<b@example.test>", "changed": False, "code": "mail_timeout", "message": TIMEOUT_WORDS},
        ],
    })
    code, payload = mailctl(capsys, "flag", "101", "102")
    assert code == 0
    assert (payload["status"], payload["changed"], payload["unknown"]) == ("partial", 1, 1)
    assert [(row["id"], row["changed"], row["code"]) for row in payload["results"]] == [
        (101, True, None), (102, None, "outcome_unknown"),
    ]


def test_an_answer_with_no_unknown_row_counts_none(host, capsys):
    code, payload = mailctl(capsys, "flag", "101", "102")
    assert code == 0 and (payload["changed"], payload["unknown"]) == (2, 0)
    assert all("cause" not in row for row in payload["results"])


def test_an_unknown_row_is_marked_for_a_person(host, capsys, monkeypatch):
    _answers(monkeypatch, {
        "status": "partial", "count": 2, "changed": 1,
        "results": [
            {"messageId": "<a@example.test>", "changed": True, "verified": True},
            {"messageId": "<b@example.test>", "changed": None, "code": "mail_timeout", "message": TIMEOUT_WORDS},
        ],
    })
    capsys.readouterr()
    from mailctl import cli

    assert cli.main(["flag", "101", "102"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("ok  ") and lines[1].startswith("??  ")
    assert TIMEOUT_WORDS in lines[2]


def test_null_stays_null_through_the_merge():
    resolved = [{"id": 101, "messageId": "a", "subject": "x"}]
    merged = writes._merge(resolved, [{"messageId": "a", "changed": None, "code": "mail_timeout"}])
    assert merged[0]["changed"] is None
    assert (merged[0]["code"], merged[0]["cause"]) == ("outcome_unknown", "mail_timeout")
    # A row that says nothing about `changed` does not say false either.
    assert writes._merge(resolved, [{"messageId": "a"}])[0]["changed"] is None


TWICE = [{"id": 101, "messageId": "same@example.test", "subject": "a"}, {"id": 245, "messageId": "same@example.test", "subject": "a"}]


def test_one_row_does_not_answer_for_two_messages():
    """Two rows named by number share a Message-ID, and the answer has one row.

    That row used to be read for both, then for the first. Nothing says which
    message it belongs to, so both are unknown.
    """
    rows = writes._merge(TWICE, [{"messageId": "same@example.test", "changed": True, "verified": True}])
    assert [(row["id"], row["changed"], row["code"]) for row in rows] == [(101, None, "outcome_unknown"), (245, None, "outcome_unknown")]
    assert "no row for this message" in rows[1]["message"]
    assert writes._tally(rows) == {"status": "error", "count": 2, "changed": 0, "unknown": 2}


def test_an_entry_that_is_not_a_row_keeps_its_place():
    """A non-object entry used to be dropped, so the next row shifted onto the wrong message."""
    answer = ["garbage", {"messageId": "same@example.test", "changed": True, "verified": True}]
    rows = writes._merge(TWICE, answer)
    assert [(row["id"], row["changed"]) for row in rows] == [(101, None), (245, True)]


def test_a_change_mail_took_but_nobody_confirmed_is_not_plain_success(capsys):
    """`verified: false` used to leave the status at ok, and `verified: null` printed `ok`."""
    rows = [
        {"id": 101, "changed": True, "verified": False, "code": None},
        {"id": 102, "changed": True, "verified": None, "code": None},
    ]
    assert writes._tally(rows)["status"] == "partial"
    assert writes._tally([{**rows[0], "verified": True}])["status"] == "ok"
    writes._print_human("flag", {"results": rows})
    assert [line[:2] for line in capsys.readouterr().out.splitlines()] == ["??", "??"]


@pytest.mark.parametrize("check", [{"verified": None}, {}], ids=["null", "missing"])
def test_a_change_nothing_checked_is_not_plain_success(check):
    """Only `verified: false` counted, so a move whose source mailbox the host could
    not find, and so never checked, was `ok`."""
    assert writes._tally([{"id": 101, "changed": True, "code": None, **check}])["status"] == "partial"


def test_each_row_is_read_once_and_in_its_own_place_first():
    first = {"messageId": "same@example.test", "changed": True, "foundIn": "INBOX"}
    second = {"messageId": "same@example.test", "changed": False, "code": "message_not_found", "foundIn": "Archive"}
    assert [row["foundIn"] for row in writes._merge(TWICE, [first, second])] == ["INBOX", "Archive"]
    # A row out of place is still found by a Message-ID only one message
    # carries. In a short answer, a shared one is tied to no message.
    other = {"id": 102, "messageId": "other@example.test", "subject": "b"}
    rows = writes._merge([other, *TWICE], [first, {"messageId": "other@example.test", "changed": True}])
    assert [(row["id"], row["changed"]) for row in rows] == [(102, True), (101, None), (245, None)]


def test_a_row_that_names_another_message_answers_for_none():
    rows = writes._merge(TWICE[:1], [{"messageId": "another@example.test", "changed": True}])
    assert (rows[0]["changed"], rows[0]["code"]) == (None, "outcome_unknown")


# --- a draft: sent or not -----------------------------------------------------------


@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_draft_whose_answer_was_lost_is_unknown_and_its_request_id_stays_claimed(host, capsys, verb):
    argv = ["--to", "ada@example.test", "--subject", "Plans"] if verb == "draft-create" else ["101", *DRAFTS[verb]]
    host["raise"] = LOST
    code, error = mailctl(capsys, verb, *argv, "--request-id", "lost-1")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "capability_host_unavailable"}
    assert "Drafts" in error["fix"]
    # The draft may exist, so the same id does not make it again.
    host["raise"] = None
    code, error = mailctl(capsys, verb, *argv, "--request-id", "lost-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_draft_that_never_reached_the_host_says_so_and_frees_its_request_id(host, capsys, verb):
    argv = ["--to", "ada@example.test", "--subject", "Plans"] if verb == "draft-create" else ["101", *DRAFTS[verb]]
    host["raise"] = NOT_SENT
    code, error = mailctl(capsys, verb, *argv, "--request-id", "unsent-1")
    assert code == 1
    assert error["code"] == "capability_host_unavailable"
    assert error["details"] == {"sent": False}
    host["raise"] = None
    code, payload = mailctl(capsys, verb, *argv, "--request-id", "unsent-1")
    assert code == 0 and payload["created"] is True and "replayed" not in payload


def test_a_mail_timeout_on_a_draft_is_unknown_and_names_its_cause(host, capsys):
    """Every open outcome has one code. `mail_timeout` is why, and rides as the cause."""
    host["raise"] = broker.HostedBrokerError("mail_timeout", "Apple Mail did not answer in time.")
    _code, error = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.")
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "mail_timeout"}
    assert "Drafts" in error["fix"]


# --- a draft that failed after Mail had made its outgoing message -------------------

REPLY_ALL = ["reply-draft", "101", "--all", "--body", "Thanks."]
# What an older host answers when Mail made the reply and then refused
# to remove the caller's own address from it (`dropOwnAddresses`, which that
# host runs outside its cleanup): Mail's refusal, as if nothing had been made.
REMOVAL_REFUSED_PRERELEASE = broker.HostedBrokerError("mail_refused", "Apple Mail refused the change (Apple Event error -10000).")


def test_a_reply_whose_recipient_removal_failed_keeps_its_request_id(host, capsys):
    """The id used to be freed, and the retry made a second draft."""
    host["raise"] = REMOVAL_REFUSED_PRERELEASE
    code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "cleanup-1")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "mail_refused"}
    assert "Apple Event error -10000" in error["message"]
    assert "Drafts" in error["fix"]
    assert drafts._request_path("cleanup-1").exists()
    host["raise"] = None
    code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "cleanup-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1, "the retry asked Mail for nothing"


def test_a_draft_whose_cleanup_mail_did_not_confirm_keeps_its_request_id(host, capsys):
    """This host: a step failed, and Mail did not confirm closing the unfinished draft."""
    host["raise"] = broker.HostedBrokerError(
        "outcome_unknown", "Apple Mail answered the change with an error. Mail did not confirm the close.",
        extra={"cause": "mail_refused"},
    )
    code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "cleanup-2")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "mail_refused"}
    host["raise"] = None
    _code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "cleanup-2")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


# How a host says "a step failed, and Mail confirmed closing the unfinished
# draft unsaved". This host answers `outcome_unknown` and names the close as
# the cause. A build from before that answered the code `draft_discarded`.
CLOSE_CONFIRMED = {
    "this host": ("outcome_unknown", {"cause": "draft_discarded"}),
    "an earlier build": ("draft_discarded", {"cause": "mail_refused"}),
}


@pytest.mark.parametrize("answer", sorted(CLOSE_CONFIRMED))
def test_a_draft_mail_autosaved_survives_a_confirmed_close_and_is_not_made_twice(host, capsys, monkeypatch, answer):
    """Mail saves an open draft on its own, and closing it
    "without saving" drops unsaved changes, not the copy already in Drafts.

    The confirmed close used to free the request id, so the retry made a
    second draft beside the one Mail had kept.
    """
    code, extra = CLOSE_CONFIRMED[answer]
    in_drafts: list[str] = []

    def mail_event(request, **_kwargs):
        # Mail makes the outgoing message and autosaves it. A later step
        # fails. The host asks Mail to close the message unsaved, and Mail
        # confirms: the saved copy stays where it is.
        in_drafts.append(request["verb"])
        raise broker.HostedBrokerError(code, "Mail said no. MailCTL then closed the unfinished draft.", extra=extra)

    monkeypatch.setattr(broker, "mail_event", mail_event)
    exit_code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "autosaved-1")
    assert exit_code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "draft_discarded"}
    assert "Drafts" in error["fix"]
    assert drafts._request_path("autosaved-1").exists()
    exit_code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "autosaved-1")
    assert exit_code == 1 and error["code"] == "draft_state_uncertain"
    assert in_drafts == ["reply-draft"], "one draft, not two"


def test_a_saved_draft_mail_did_not_confirm_closing_is_reported_saved_and_never_made_again(host, capsys, monkeypatch):
    """The host's answer when the draft was saved and the close afterwards was not confirmed."""
    asked: list[dict] = []
    close_warning = "Mail saved the draft and did not confirm closing it afterwards (Apple Event error -1712)."

    def mail_event(request, **_kwargs):
        asked.append(request)
        return {"status": "partial", "verb": request["verb"], "created": True, "verified": True, "subject": "Re: Plans", "warnings": [close_warning]}

    monkeypatch.setattr(broker, "mail_event", mail_event)
    code, payload = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "close-1")
    assert code == 0
    assert (payload["status"], payload["created"]) == ("partial", True)
    assert close_warning in payload["warnings"]
    code, again = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "close-1")
    assert code == 0 and again["replayed"] is True and close_warning in again["warnings"]
    assert len(asked) == 1


@pytest.mark.parametrize("code", ["mail_refused", "draft_failed", "mail_timeout", "capability_host_unhealthy", "a_code_from_a_later_host"])
@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_code_that_does_not_prove_nothing_was_made_keeps_the_claim(host, capsys, verb, code):
    argv = ["--to", "ada@example.test", "--subject", "Plans"] if verb == "draft-create" else ["101", *DRAFTS[verb]]
    host["raise"] = broker.HostedBrokerError(code, "The host's words.")
    _code, error = mailctl(capsys, verb, *argv, "--request-id", "open-1")
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": code}
    host["raise"] = None
    _code, error = mailctl(capsys, verb, *argv, "--request-id", "open-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


@pytest.mark.parametrize("code", sorted(writes.REFUSED_BEFORE_MAIL_ACTED))
def test_each_code_that_proves_nothing_was_made_frees_the_claim(host, capsys, code):
    """As this host answers them: with its outcome contract on the error."""
    argv = ["draft-create", "--to", "ada@example.test", "--subject", "Plans", "--request-id", "refused-1"]
    host["raise"] = broker.HostedBrokerError(code, "The host's words.", extra={"outcomes": 2})
    exit_code, error = mailctl(capsys, *argv)
    assert exit_code == 1
    assert error["code"] == code and error["message"] == "The host's words."
    assert "details" not in error
    host["raise"] = None
    exit_code, payload = mailctl(capsys, *argv)
    assert exit_code == 0 and payload["created"] is True


def test_the_codes_that_prove_nothing_was_made_are_listed_one_by_one():
    """Anything not on this list keeps a draft's claim. Adding to it is a decision, so the test spells it out."""
    assert writes.REFUSED_BEFORE_MAIL_ACTED == {
        "protocol_mismatch", "invalid_argument", "read_only", "capability_host_busy", "client_outdated",
        "mail_not_running", "automation_denied", "automation_undetermined", "automation_unknown", "mail_unavailable",
        "message_not_found", "account_mismatch", "account_not_found", "attachment_refused",
        "rule_not_found", "rule_ambiguous", "mailbox_failed",
    }
    # `draft_discarded` is not proof: Mail may have saved the draft before it closed it.
    for open_code in ("mail_refused", "mail_timeout", "draft_failed", "outcome_unknown", "capability_host_unhealthy", "draft_discarded"):
        assert open_code not in writes.REFUSED_BEFORE_MAIL_ACTED


@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_read_that_fails_before_a_draft_is_not_called_unknown(host, capsys, monkeypatch, verb):
    """The account list is read before Mail is asked anything, and before the id is claimed."""
    def run_hosted(argv, **_kwargs):
        raise broker.HostedBrokerError("capability_host_unhealthy", "The read failed.")

    monkeypatch.setattr(broker, "run_hosted", run_hosted)
    argv = ["--to", "ada@example.test", "--subject", "Plans"] if verb == "draft-create" else ["101", *DRAFTS[verb]]
    code, error = mailctl(capsys, verb, *argv, "--request-id", "read-1")
    assert code == 1
    assert error["code"] == "capability_host_unhealthy" and "details" not in error
    assert host["events"] == [] and not drafts._request_path("read-1").exists()


def test_a_mailbox_or_rule_change_mail_answered_with_an_error_is_unknown(host, capsys):
    host["raise"] = broker.HostedBrokerError("mail_refused", "Apple Mail refused the change (Apple Event error -10000).")
    for verb, argv, where in (("mailbox-create", ["Receipts", "--account", "iCloud"], "mailboxes"), ("rule-enable", ["News"], "rules")):
        code, error = mailctl(capsys, verb, *argv)
        assert code == 1 and error["code"] == "outcome_unknown"
        assert error["details"] == {"sent": True, "cause": "mail_refused"}
        assert where in error["fix"]
    host["raise"] = broker.HostedBrokerError("rule_not_found", "Apple Mail has no rule called News.")
    code, error = mailctl(capsys, "rule-enable", "News")
    assert error["code"] == "rule_not_found" and "details" not in error


def test_a_read_that_fails_before_a_mailbox_is_made_is_not_called_unknown(host, capsys, monkeypatch):
    def run_hosted(argv, **_kwargs):
        raise broker.HostedBrokerError("capability_host_unhealthy", "The read failed.")

    monkeypatch.setattr(broker, "run_hosted", run_hosted)
    code, error = mailctl(capsys, "mailbox-create", "Receipts", "--account", "iCloud")
    assert code == 1 and error["code"] == "capability_host_unhealthy"
    assert host["events"] == []


@pytest.mark.parametrize(
    ("verb", "argv"),
    [("mailbox-create", ["Receipts/2026", "--account", "iCloud"]), ("rule-enable", ["News"]), ("rule-disable", ["News"])],
)
def test_a_mailbox_or_rule_change_whose_answer_was_lost_is_unknown_too(host, capsys, verb, argv):
    host["raise"] = LOST
    code, error = mailctl(capsys, verb, *argv)
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "capability_host_unavailable"}
    host["raise"] = NOT_SENT
    _code, error = mailctl(capsys, verb, *argv)
    assert error["code"] == "capability_host_unavailable"
    assert error["details"] == {"sent": False}


# --- the same, on the wire ------------------------------------------------------------


class WireHost:
    """A fake Capability Host on a real Unix socket.

    It answers reads from the fake mailbox of the `host` fixture. What it does
    with a `mailEvent` request is the test's to choose: answer it, read it and
    hang up without answering (`lose_answer`), answer with an error of its own
    (`fail_with`), or be gone before it arrives (`vanish_after`, the read
    after which it stops listening).

    `outcomes` is the outcome contract the host speaks. None is a
    older host: it reads the request fields it knows, ignores the rest, and
    puts no `outcomes` on its answers. A number is this host
    (native/.../HostRuntime.swift, the `mailEvent` case): it refuses a
    `mailEvent` whose `outcomes` is lower before Mail is asked anything, and
    puts its own on every answer to one. `requests` keeps each `mailEvent`
    as it arrived.
    """

    # What this host answers a client that does not say it reads unknown
    # outcomes (HostError.clientOutdated in native/.../HostProtocol.swift).
    CLIENT_OUTDATED = {
        "status": "error", "code": "client_outdated",
        "message": (
            "This MailCTL client is older than MailCTL Capability Host, so the change was not attempted "
            "and nothing in Mail changed. Reconnect or restart the app that runs it. Reading mail still works."
        ),
        "fix": "Reconnect MailCTL in the app that ran this, or quit and reopen that app.",
    }

    def __init__(self, run, event):
        self.folder = Path(tempfile.mkdtemp(prefix="mailctl-", dir="/tmp"))  # A socket path is at most 104 bytes.
        self.path = self.folder / "host.sock"
        self.run, self.event = run, event
        self.lose_answer = False
        self.fail_with: dict | None = None
        self.vanish_after: list[str] | None = None
        self.outcomes: int | None = None
        self.operations: list[str] = []
        self.requests: list[dict] = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.path))
        self.path.chmod(0o600)
        self.listener.listen(8)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _address = self.listener.accept()
            except OSError:
                return
            with connection:
                (length,) = struct.unpack("!I", connection.recv(4, socket.MSG_WAITALL))
                request = json.loads(connection.recv(length, socket.MSG_WAITALL))
                self.operations.append(request["operation"])
                if request["operation"] == "run":
                    argv = [item for item in request["argv"] if item != "--json"]
                    try:
                        answer = {
                            "status": "completed", "exitCode": 0, "stderrBase64": "",
                            "stdoutBase64": base64.b64encode(json.dumps(self.run(argv)).encode()).decode(),
                        }
                    except broker.HostedBrokerError as exc:
                        answer = {"status": "error", "code": exc.code, "message": str(exc)}
                    vanish = argv == self.vanish_after
                else:
                    self.requests.append(request)
                    vanish = False
                    said = request.get("outcomes")
                    if self.outcomes is not None and not (isinstance(said, int) and said >= self.outcomes):
                        answer = self.CLIENT_OUTDATED  # Refused first: `event` never runs.
                    else:
                        fields = {"verb", "targets", "draft", "mailbox", "rule"}
                        answer = dict(self.event({key: value for key, value in request.items() if key in fields}))
                        if self.lose_answer:
                            continue  # Mail was asked, and the caller never hears.
                        if self.fail_with is not None:
                            answer = self.fail_with
                    if self.outcomes is not None:
                        answer = {**answer, "outcomes": self.outcomes}
                body = json.dumps({**answer, "protocolVersion": broker.PROTOCOL_VERSION}).encode()
                connection.sendall(struct.pack("!I", len(body)) + body)
                if vanish:
                    self.close()
                    return

    def close(self) -> None:
        self.listener.close()
        shutil.rmtree(self.folder, ignore_errors=True)


@pytest.fixture
def wire(host, monkeypatch):
    """The `host` mailbox behind a real socket, with the real broker in front of it."""
    served = WireHost(broker.run_hosted, broker.mail_event)
    monkeypatch.setattr(broker, "run_hosted", REAL_RUN_HOSTED)
    monkeypatch.setattr(broker, "mail_event", REAL_MAIL_EVENT)
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST_SOCKET", str(served.path))
    yield served
    served.close()
    served.thread.join(timeout=5)


def test_on_the_wire_a_change_is_sent_and_answered(wire, host, capsys):
    code, payload = mailctl(capsys, "flag", A, "--expect=id=101,gid=7001")
    assert code == 0 and payload["results"][0]["changed"] is True
    assert wire.operations == ["run", "run", "mailEvent"]
    assert host["events"][0]["targets"][0]["rowid"] == 101


def test_on_the_wire_a_host_that_hangs_up_after_the_request_leaves_the_outcome_unknown(wire, host, capsys):
    wire.lose_answer = True
    code, error = mailctl(capsys, "flag", "101", "102")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"]["sent"] is True and error["details"]["cause"] == "capability_host_unavailable"
    assert [(row["id"], row["changed"], row["code"]) for row in error["details"]["results"]] == [
        (101, None, "outcome_unknown"), (102, None, "outcome_unknown"),
    ]
    assert len(host["events"]) == 1, "the fake host did act: unknown was the honest answer"


def test_on_the_wire_a_host_that_is_gone_before_the_request_changes_nothing(wire, host, capsys):
    wire.vanish_after = ["info", "101"]
    code, error = mailctl(capsys, "flag", "101")
    assert code == 1
    assert error["code"] == "capability_host_unavailable"
    assert error["details"]["sent"] is False
    assert [(row["id"], row["changed"], row["code"]) for row in error["details"]["results"]] == [(101, False, "not_attempted")]
    assert host["events"] == [] and "mailEvent" not in wire.operations


@pytest.mark.parametrize("answer", [
    {"status": "error", "code": "capability_host_unhealthy", "message": "the handler failed"},
    {"status": "error", "code": "payload_too_large", "message": "IPC payload exceeds its size limit."},
    {"status": "error", "message": "an error with no code"},
])
def test_on_the_wire_a_host_that_fails_with_the_request_in_hand_leaves_the_outcome_unknown(wire, host, capsys, answer):
    """The host got the request and failed. It did not say Mail was never asked, so nobody may assume it."""
    wire.fail_with = answer
    code, error = mailctl(capsys, "archive", "101")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"]["sent"] is True and error["details"]["cause"] == answer.get("code", "capability_host_unhealthy")
    assert error["details"]["results"][0]["code"] == "outcome_unknown"


def test_on_the_wire_a_refusal_the_host_answers_with_is_passed_on(wire, host, capsys):
    """`mail_not_running` is the host saying it asked Mail nothing. That stays what it is."""
    wire.fail_with = {"status": "error", "code": "mail_not_running", "message": "Apple Mail is not running."}
    code, error = mailctl(capsys, "archive", "101")
    assert code == 1
    assert error["code"] == "mail_not_running" and "details" not in error


def test_on_the_wire_a_draft_whose_answer_was_lost_is_unknown(wire, host, capsys):
    wire.lose_answer = True
    code, error = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "wire-1")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "capability_host_unavailable"}
    wire.lose_answer = False
    _code, error = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "wire-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ({"status": "error", "code": "mail_refused", "message": "Apple Mail refused the change (Apple Event error -10000)."}, "mail_refused"),
        ({"status": "error", "code": "outcome_unknown", "cause": "mail_refused", "message": "Mail did not confirm the close."}, "mail_refused"),
        ({"status": "error", "code": "mail_timeout", "message": "Apple Mail did not answer in time."}, "mail_timeout"),
        ({"status": "error", "code": "outcome_unknown", "cause": "draft_discarded", "message": "Closed unsaved."}, "draft_discarded"),
    ],
    ids=["older-host-refused", "this-host-cleanup-unconfirmed", "timeout", "this-host-cleanup-confirmed"],
)
def test_on_the_wire_a_draft_failure_that_may_have_left_a_draft_keeps_the_claim(wire, host, capsys, answer, cause):
    wire.fail_with = answer
    code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "wire-2")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": cause}
    wire.fail_with = None
    _code, error = mailctl(capsys, *REPLY_ALL, "--request-id", "wire-2")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


# --- an answer in another protocol version --------------------------------------------


def _host_answers(monkeypatch, answer: dict) -> list:
    """The real `mail_event`, with a host that answers every request with `answer`."""
    asked: list = []

    def request(payload, **_kwargs):
        asked.append(payload)
        return dict(answer)

    monkeypatch.setattr(broker, "mail_event", REAL_MAIL_EVENT)
    monkeypatch.setattr(broker, "_request", request)
    return asked


def test_a_draft_answered_in_another_protocol_version_is_unknown_and_keeps_its_claim(host, capsys, monkeypatch):
    """The host said "created" in a protocol this client does not read.

    That used to be `protocol_mismatch` with the request id freed, and the
    retry was sent to Mail a second time.
    """
    asked = _host_answers(monkeypatch, {"protocolVersion": 2, "status": "ok", "created": True})
    code, error = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "protocol-1")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "protocol_mismatch"}
    assert "Reinstall MailCTL" in error["message"]
    assert drafts._request_path("protocol-1").exists()
    _code, error = mailctl(capsys, "reply-draft", "101", "--body", "Thanks.", "--request-id", "protocol-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(asked) == 1, "the retry was not sent"


def test_a_change_answered_in_another_protocol_version_is_unknown_for_every_message(host, capsys, monkeypatch):
    _host_answers(monkeypatch, {"protocolVersion": 2, "status": "ok", "count": 2, "changed": 2, "results": []})
    code, error = mailctl(capsys, "flag", "101", "102")
    assert code == 1 and error["code"] == "outcome_unknown"
    assert error["details"]["cause"] == "protocol_mismatch"
    assert [(row["id"], row["changed"]) for row in error["details"]["results"]] == [(101, None), (102, None)]


@pytest.mark.parametrize("version", [2, None], ids=["another-version", "no-version"])
def test_an_error_code_in_another_protocol_version_is_not_believed(host, capsys, monkeypatch, version):
    """`mail_not_running` proves nothing was made only in the protocol this client reads."""
    _host_answers(monkeypatch, {"protocolVersion": version, "status": "error", "code": "mail_not_running", "message": "Closed."})
    code, error = mailctl(capsys, "draft-create", "--to", "ada@example.test", "--request-id", "protocol-2")
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "protocol_mismatch"}
    assert drafts._request_path("protocol-2").exists()


def test_a_host_that_refuses_the_requests_version_changed_nothing(host, capsys, monkeypatch):
    """The host checks the version before anything else, and says so in its own version."""
    asked = _host_answers(monkeypatch, {
        "protocolVersion": 2, "status": "error", "code": "protocol_mismatch",
        "message": "Capability Host protocol mismatch. Reinstall MailCTL.",
    })
    code, error = mailctl(capsys, "draft-create", "--to", "ada@example.test", "--request-id", "protocol-3")
    assert code == 1
    assert error["code"] == "protocol_mismatch" and "details" not in error
    assert not drafts._request_path("protocol-3").exists()
    mailctl(capsys, "draft-create", "--to", "ada@example.test", "--request-id", "protocol-3")
    assert len(asked) == 2, "the id was free, so the retry was sent"


def test_the_code_for_a_lost_answer_is_one_name_everywhere():
    assert writes.OUTCOME_UNKNOWN == "outcome_unknown"
    assert drafts.event_error is writes.event_error
