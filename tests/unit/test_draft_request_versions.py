"""Request records, shared by an older build and this version.

A request record is the file `--request-id` leaves behind, so a retry returns
the draft already made instead of making a second. Every MailCTL on a Mac
keeps them in one folder. An MCP server started before an upgrade keeps
running the older client, so both versions can meet one record.

An older build recognises a record by its fingerprint and nothing else. Its
side of these tests is its own code: `fingerprint_prerelease` and
`begin_request_prerelease` are lifted from `mailctl/drafts.py` as that version had
them, unchanged but for the names. The Capability Host is the fake of
`test_write_identity`.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

import pytest

from mailctl import drafts
from mailctl.writes import WriteError
from tests.unit.test_write_identity import host, mailctl  # noqa: F401 - `host` is a fixture


def fingerprint_prerelease(verb, request, attachments):
    draft = dict(request.get("draft") or {})
    draft.pop("attachments", None)
    shape = {
        "verb": verb,
        "draft": draft,
        "source": [target.get("messageId") for target in request.get("targets") or []],
        "files": [row["sha256"] for row in attachments],
    }
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode("utf-8")).hexdigest()


def begin_request_prerelease(request_id, fingerprint, summary):
    now = time.time()
    path = drafts._request_path(request_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"state": "pending", "fingerprint": fingerprint, "startedAt": now, **summary}
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            earlier = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            earlier = {}
        if earlier.get("fingerprint") != fingerprint:
            raise WriteError(
                f"The request id {request_id} was already used for a different draft. Use a new one.",
                code="request_id_reused",
            ) from None
        if earlier.get("state") == "done" and isinstance(earlier.get("payload"), dict):
            return earlier["payload"]
        raise WriteError("An earlier call started and did not say how it ended.", code="draft_state_uncertain", exit_code=1) from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    return None


REPLY = ["--body", "Thanks."]


def _request_for(host, capsys, row: str) -> dict:
    """The `mailEvent` request a reply to `row` sends, taken from a call that claims no id."""
    mailctl(capsys, "reply-draft", row, *REPLY)
    return host["events"].pop()


def _another_message(host) -> None:
    """Row 245 becomes a different message: the same Message-ID and text, its own global id."""
    host["rows"][245]["globalMessageId"] = 7999


# --- a record this version wrote, read by an older build ---------------------------------------


def test_prerelease_does_not_replay_a_new_record_for_another_message(host, capsys):
    """The older build hashes the same thing for both messages, and used to find it in the record."""
    _another_message(host)
    theirs = _request_for(host, capsys, "245")
    code, first = mailctl(capsys, "reply-draft", "101", *REPLY, "--request-id", "mixed-1")
    assert code == 0 and first["source"]["gid"] == 7001
    record = json.loads(drafts._request_path("mixed-1").read_text())
    old = fingerprint_prerelease("reply-draft", theirs, [])
    # Both versions agree on the content, which is why the fingerprint must not be the content.
    assert old == record["content"]
    assert old != record["fingerprint"]
    with pytest.raises(WriteError) as refused:
        begin_request_prerelease("mixed-1", old, {"verb": "reply-draft"})
    assert refused.value.code == "request_id_reused"
    assert len(host["events"]) == 1, "no second draft"
    assert json.loads(drafts._request_path("mixed-1").read_text()) == record, "and the record is as it was"


def test_prerelease_refuses_a_new_record_even_for_the_same_message(host, capsys):
    """It cannot check which message the record answers, so it is never handed the draft."""
    same = _request_for(host, capsys, "101")
    mailctl(capsys, "reply-draft", "101", *REPLY, "--request-id", "mixed-2")
    with pytest.raises(WriteError) as refused:
        begin_request_prerelease("mixed-2", fingerprint_prerelease("reply-draft", same, []), {"verb": "reply-draft"})
    assert refused.value.code == "request_id_reused"


def test_prerelease_refuses_a_new_record_of_a_new_message_too(host, capsys):
    argv = ["draft-create", "--to", "ada@example.test", "--subject", "Plans"]
    mailctl(capsys, *argv)
    request = host["events"].pop()
    mailctl(capsys, *argv, "--request-id", "mixed-3")
    with pytest.raises(WriteError) as refused:
        begin_request_prerelease("mixed-3", fingerprint_prerelease("draft-create", request, []), {"verb": "draft-create"})
    assert refused.value.code == "request_id_reused"


def test_a_pending_claim_of_this_version_is_refused_by_prerelease_and_not_released(host, capsys):
    request = _request_for(host, capsys, "101")
    content = drafts._content_fingerprint("reply-draft", request, [])
    source = {"id": 101, "gid": 7001}
    assert drafts.begin_request("mixed-4", drafts._fingerprint(content, source), {}, source, content=content) is None
    with pytest.raises(WriteError) as refused:
        begin_request_prerelease("mixed-4", fingerprint_prerelease("reply-draft", request, []), {})
    assert refused.value.code == "request_id_reused"
    assert drafts._request_path("mixed-4").exists()


# --- a record an older build wrote, read by this version ---------------------------------------


def _recorded_by_prerelease(host, capsys, request_id: str, row: str = "101") -> dict:
    """Have the older build's own code claim `request_id` for a reply to `row`, and finish it as that build did."""
    request = _request_for(host, capsys, row)
    assert begin_request_prerelease(request_id, fingerprint_prerelease("reply-draft", request, []), {"verb": "reply-draft"}) is None
    payload = {
        "status": "ok", "verb": "reply-draft", "created": True, "verified": True, "subject": "Re: Plans",
        "messageId": "draft-by-prerelease@example.test", "requestId": request_id,
        "source": {"messageId": "<a@example.test>", "account": "iCloud", "foundIn": "INBOX"},
    }
    drafts.finish_request(request_id, payload)
    return payload


def test_a_prerelease_record_replays_through_the_legacy_path_with_its_source_unknown(host, capsys):
    recorded = _recorded_by_prerelease(host, capsys, "legacy-1")
    code, again = mailctl(capsys, "reply-draft", "101", *REPLY, "--request-id", "legacy-1")
    assert code == 0 and again["replayed"] is True
    assert again["messageId"] == recorded["messageId"]
    assert again["source"] == {"messageId": "<a@example.test>", "account": "iCloud", "foundIn": "INBOX", "identity": "unknown"}
    assert again["status"] == "partial"
    assert host["events"] == [], "the draft that exists is reported, and none is made"


def test_a_prerelease_record_is_never_reported_as_the_message_named_now(host, capsys):
    """The record cannot say which of the two messages it answers. Neither gets its row back."""
    _recorded_by_prerelease(host, capsys, "legacy-2")
    _another_message(host)
    code, again = mailctl(capsys, "reply-draft", "245", *REPLY, "--request-id", "legacy-2", "--expect=id=245,gid=7999")
    assert code == 0 and again["replayed"] is True
    assert again["source"]["identity"] == "unknown"
    assert "id" not in again["source"] and "gid" not in again["source"]
    assert host["events"] == []


def test_a_prerelease_claim_that_never_finished_stays_uncertain(host, capsys):
    request = _request_for(host, capsys, "101")
    begin_request_prerelease("legacy-3", fingerprint_prerelease("reply-draft", request, []), {"verb": "reply-draft"})
    code, error = mailctl(capsys, "reply-draft", "101", *REPLY, "--request-id", "legacy-3")
    assert code == 1 and error["code"] == "draft_state_uncertain"
    assert host["events"] == []


def test_a_prerelease_record_of_other_words_is_a_different_draft(host, capsys):
    _recorded_by_prerelease(host, capsys, "legacy-4")
    code, error = mailctl(capsys, "reply-draft", "101", "--body", "Something else.", "--request-id", "legacy-4")
    assert code == 2 and error["code"] == "request_id_reused"
    assert "different draft" in error["message"]
    assert host["events"] == []


# --- what the fingerprint covers ------------------------------------------------------


def test_the_fingerprint_names_its_version_and_the_message_answered():
    content = "c" * 64
    here = drafts._fingerprint(content, {"id": 101, "gid": 7001})
    assert here.startswith("v2:") and here != content
    assert here == drafts._fingerprint(content, {"id": 245, "gid": 7001}), "a message that moved is the same message"
    assert here != drafts._fingerprint(content, {"id": 101, "gid": 7999})
    assert here != drafts._fingerprint(content, None)
    # Without a global id, only the row can say which message it is.
    assert drafts._fingerprint(content, {"id": 101, "gid": None}) != drafts._fingerprint(content, {"id": 245, "gid": None})


def test_a_reused_id_whose_first_call_never_ended_points_at_drafts(host):
    """"Use a new one" invited a second draft while the first may exist."""
    assert drafts.begin_request("pending-1", "first", {}) is None
    with pytest.raises(WriteError) as refused:
        drafts.begin_request("pending-1", "second", {})
    assert refused.value.code == "request_id_reused"
    assert "Use a new one" not in str(refused.value) and "Drafts" in str(refused.value)
    assert "Drafts" in refused.value.fix
    assert drafts._request_path("pending-1").exists()
