"""A BLOB in the Envelope Index must never end a command in a traceback.

Mail keeps a document id, 16 raw bytes, on every draft and every message sent
from the Mac. `info` and `show` crashed on all of
them with "Object of type bytes is not JSON serializable", on stderr, as a
traceback rather than the one JSON object MailCTL promises. The write verbs read
`info` first, so they could not touch those messages either.
"""

from __future__ import annotations

import importlib
import io
import json
import sqlite3
import uuid
from contextlib import redirect_stderr, redirect_stdout

from mailctl.engine.rows import document_id_text
from mailctl.jsonutil import dumps

# The package exports a function named `dispatch`, which hides the module.
dispatch = importlib.import_module("mailctl.engine.dispatch")

DOCUMENT = uuid.UUID("11111111-1111-4111-8111-111111111111")


def _hosted(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = dispatch.run_hosted(argv)
    return code, out.getvalue(), err.getvalue()


def test_a_draft_document_id_reads_as_the_uuid_mail_uses(mail_env):
    with sqlite3.connect(mail_env / "MailData" / "Envelope Index") as conn:
        conn.execute("UPDATE messages SET document_id = ? WHERE ROWID = 1", (DOCUMENT.bytes,))
    for command in ("info", "show"):
        code, out, err = _hosted([command, "1", "--json"])
        assert code == 0, (command, err)
        assert err == "", command
        payload = json.loads(out)
        message = payload.get("message", payload)
        if command == "info":
            assert message["documentId"] == "11111111-1111-4111-8111-111111111111"


def test_document_id_text_leaves_text_alone_and_hexes_odd_lengths():
    assert document_id_text(DOCUMENT.bytes) == str(DOCUMENT).upper()
    assert document_id_text(b"\x01\x02") == "0102"
    assert document_id_text("already-text") == "already-text"
    assert document_id_text(None) is None


def test_bytes_nobody_decoded_print_as_hex():
    assert json.loads(dumps({"blob": b"\xab\xcd"})) == {"blob": "ABCD"}


def test_a_payload_json_cannot_carry_is_still_one_error_object(monkeypatch):
    monkeypatch.setattr(dispatch, "execute_hosted", lambda argv: {"status": "ok", "odd": object()})
    code, out, err = _hosted(["stats", "--json"])
    assert code == 1
    assert out == ""
    error = json.loads(err)
    assert error["code"] == "internal"
    assert "not JSON serializable" in error["message"]
