"""An older build and this version, on either side of the host's socket.

An upgrade replaces the files, not the processes. An MCP server an AI app
started before the upgrade keeps running the older client until that app
reconnects, and by then it is talking to the new Capability Host. The other
way round happens too: a new `mailctl` from a checkout against an installed
older host.

The older client must not be answered for a change. It reports a row with
`changed: null` as not changed, and it frees a draft's request id after
`outcome_unknown`. So every `mailEvent` request says which outcome contract
its client reads (`outcomes`), and this host refuses one that does not.

The older side of these tests is that version's own code: `mail_event_prerelease` and
`uncertain_prerelease` are lifted from `mailctl/broker.py` and `mailctl/drafts.py`
as that version had them, unchanged but for the names. `broker._request`,
which they send through, is the same code in both versions: the framing and
the retry on `capability_host_busy` have not changed since. The host is the
fake of `test_write_outcomes`, on a real socket, with the real host's rule
(tested in Swift, `WriteOutcomeTests`). Nothing here asks Apple Mail anything.
"""

from __future__ import annotations

import time

import pytest

from mailctl import OUTCOMES_VERSION, broker, drafts
from tests.unit.test_draft_request_versions import begin_request_prerelease, fingerprint_prerelease
from tests.unit.test_write_identity import CHANGES, DRAFTS, host, mailctl  # noqa: F401 - `host` is a fixture
from tests.unit.test_write_outcomes import REAL_RUN_HOSTED, wire  # noqa: F401 - `wire` is a fixture

# Every command that asks Mail for a change, with an argv that is valid for it.
WRITES = {
    **{verb: ["101", *extra] for verb, extra in CHANGES.items()},
    **{verb: ["101", *extra] for verb, extra in DRAFTS.items()},
    "draft-create": ["--to", "ada@example.test", "--subject", "Plans"],
    "mailbox-create": ["Receipts", "--account", "iCloud"],
    "rule-enable": ["News"],
    "rule-disable": ["News"],
}


def mail_event_prerelease(request, *, timeout=180):
    payload = {
        "protocolVersion": 1,
        "operation": "mailEvent",
        "deadlineEpoch": time.time() + timeout,
    }
    payload.update(request)
    try:
        response = broker._request(payload, timeout=timeout)
    except broker.CapabilityHostError as exc:
        raise broker.HostedBrokerError(exc.code, str(exc), extra={"sent": exc.sent}) from exc
    if response.get("protocolVersion") != 1:
        raise broker.HostedBrokerError("protocol_mismatch", "Capability Host protocol mismatch. Reinstall MailCTL.")
    if response.get("status") == "error" and "results" not in response:
        raise broker.HostedBrokerError(
            str(response.get("code") or "capability_host_unhealthy"),
            str(response.get("message") or "Apple Mail refused the change."),
            extra={"fix": response["fix"]} if isinstance(response.get("fix"), str) else None,
        )
    return response


def uncertain_prerelease(exc) -> bool:
    """The older build's whole rule for keeping a draft's request id after a failure."""
    return exc.code in frozenset({"mail_timeout"}) or bool(exc.extra.get("sent"))


def _request_of(wire, host, capsys, verb: str) -> dict:
    """The request `verb` hands to `mail_event`, taken from a call this client makes.

    Both versions build it the same way and hand it to their own
    `mail_event`, which is where `outcomes` is added or is not.
    """
    code, _payload = mailctl(capsys, verb, *WRITES[verb])
    assert code == 0
    wire.requests.clear()
    return host["events"].pop()


# --- the older client and this host ---------------------------------------------------


@pytest.mark.parametrize("verb", sorted(WRITES))
def test_this_host_refuses_every_change_the_prerelease_client_asks_for(wire, host, capsys, verb):
    request = _request_of(wire, host, capsys, verb)
    wire.outcomes = OUTCOMES_VERSION
    with pytest.raises(broker.HostedBrokerError) as refused:
        mail_event_prerelease(request)
    error = refused.value
    # A plain refusal, in words that say what to do. The older client prints all three.
    assert error.code == "client_outdated"
    assert "older than MailCTL Capability Host" in str(error) and "nothing in Mail changed" in str(error)
    assert "Reconnect" in error.extra["fix"]
    # It was asked once, and Mail was asked nothing.
    assert [sent["verb"] for sent in wire.requests] == [verb]
    assert "outcomes" not in wire.requests[0]
    assert host["events"] == []
    # The older client frees a draft's request id on it. Nothing was made, so that is right.
    assert not uncertain_prerelease(error)


def test_this_host_still_answers_the_reads_of_a_prerelease_client(wire, host):
    """A read is a `run` request, the same in both versions. It names no outcome contract."""
    wire.outcomes = OUTCOMES_VERSION
    assert REAL_RUN_HOSTED(["info", "101"])["id"] == 101
    assert wire.operations == ["run"]


def test_a_draft_the_prerelease_client_was_refused_is_made_once_after_it_reconnects(wire, host, capsys):
    """The old process is refused, frees its id, and the new client then makes the one draft."""
    wire.outcomes = OUTCOMES_VERSION
    argv = ["reply-draft", "101", "--body", "Thanks."]
    request = {"verb": "reply-draft", "targets": [{"rowid": 101, "messageId": "<a@example.test>"}], "draft": {"content": "Thanks."}}
    assert begin_request_prerelease("upgrade-1", fingerprint_prerelease("reply-draft", request, []), {"verb": "reply-draft"}) is None
    with pytest.raises(broker.HostedBrokerError) as refused:
        mail_event_prerelease(request)
    assert not uncertain_prerelease(refused.value)
    drafts.release_request("upgrade-1")  # What the older client does when a failure is not uncertain.
    assert host["events"] == []
    code, payload = mailctl(capsys, *argv, "--request-id", "upgrade-1")
    assert code == 0 and payload["created"] is True and "replayed" not in payload
    assert len(host["events"]) == 1


# --- this client and either host ------------------------------------------------------


@pytest.mark.parametrize("outcomes", [None, OUTCOMES_VERSION], ids=["older-host", "this-host"])
@pytest.mark.parametrize("verb", sorted(WRITES))
def test_this_client_says_which_outcomes_it_reads_and_both_hosts_answer(wire, host, capsys, verb, outcomes):
    """The older host reads the request fields it knows and ignores this one."""
    wire.outcomes = outcomes
    code, payload = mailctl(capsys, verb, *WRITES[verb])
    assert code == 0 and payload["status"] == "ok"
    assert [(sent["verb"], sent["outcomes"]) for sent in wire.requests] == [(verb, OUTCOMES_VERSION)]
    assert len(host["events"]) == 1
    assert "outcomes" not in payload, "the host's stamp is the broker's to read, not the caller's"


# --- `automation_denied`, which an older host can answer after it started a draft -------

DENIED = {"status": "error", "code": "automation_denied", "message": "Apple Mail refused the change. Allow MailCTL Capability Host."}


@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_draft_an_older_host_denied_keeps_its_request_id(wire, host, capsys, verb):
    """That host says this at any step, and after one of them a draft is open in Mail."""
    wire.fail_with = DENIED
    code, error = mailctl(capsys, verb, *WRITES[verb], "--request-id", "denied-1")
    assert code == 1
    assert error["code"] == "outcome_unknown"
    assert error["details"] == {"sent": True, "cause": "automation_denied"}
    assert "Allow MailCTL Capability Host" in error["message"]
    assert drafts._request_path("denied-1").exists()
    wire.fail_with = None
    code, error = mailctl(capsys, verb, *WRITES[verb], "--request-id", "denied-1")
    assert error["code"] == "draft_state_uncertain"
    assert len(host["events"]) == 1


@pytest.mark.parametrize("verb", ["draft-create", *sorted(DRAFTS)])
def test_a_draft_this_host_denied_is_a_plain_refusal(wire, host, capsys, verb):
    """This host says it only for an event macOS never delivered, before anything was made."""
    wire.outcomes = OUTCOMES_VERSION
    wire.fail_with = DENIED
    code, error = mailctl(capsys, verb, *WRITES[verb], "--request-id", "denied-2")
    assert code == 1
    assert error["code"] == "automation_denied" and "details" not in error
    assert not drafts._request_path("denied-2").exists()
    wire.fail_with = None
    code, payload = mailctl(capsys, verb, *WRITES[verb], "--request-id", "denied-2")
    assert code == 0 and payload["created"] is True


@pytest.mark.parametrize("verb", sorted(set(WRITES) - {"draft-create", *DRAFTS}))
def test_a_change_an_older_host_denied_is_still_a_plain_refusal(wire, host, capsys, verb):
    """One event, never delivered: nothing changed, whichever host says so."""
    wire.fail_with = DENIED
    code, error = mailctl(capsys, verb, *WRITES[verb])
    assert code == 1
    assert error["code"] == "automation_denied" and "details" not in error
