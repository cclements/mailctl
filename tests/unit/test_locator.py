from __future__ import annotations

from mailctl.engine.locator import (
    candidate_emlx_paths,
    digit_dirs,
    locate_attachment,
    locate_emlx,
    mbox_path,
    parse_mailbox_url,
)
from tests.unit.conftest import ACCOUNT_UUID, STORE_UUID


def test_digit_dirs_examples():
    assert digit_dirs(42) == ()
    assert digit_dirs(999) == ()
    assert digit_dirs(9865) == ("9",)
    assert digit_dirs(109000) == ("9", "0", "1")
    assert digit_dirs(170615) == ("0", "7", "1")


def test_percent_decode_and_nested_mbox(mail_env):
    url = f"imap://{ACCOUNT_UUID}/%5BGmail%5D/All%20Mail"
    parsed = parse_mailbox_url(url)
    assert parsed.account == ACCOUNT_UUID
    assert parsed.segments == ("[Gmail]", "All Mail")
    path = mbox_path(mail_env, url)
    assert path.name == "All Mail.mbox"
    assert path.parent.name == "[Gmail].mbox"


def test_local_url(mail_env):
    from tests.unit.conftest import LOCAL_UUID

    parsed = parse_mailbox_url(f"local://{LOCAL_UUID}/SendLater")
    assert parsed.scheme == "local"
    assert parsed.name == "SendLater"
    assert mbox_path(mail_env, parsed.raw).name == "SendLater.mbox"


def test_locate_n_less_than_1000(mail_env):
    url = f"imap://{ACCOUNT_UUID}/INBOX"
    found = locate_emlx(mail_env, url, STORE_UUID, 1)
    assert found is not None
    assert found.kind == "emlx"
    assert found.path.name == "1.emlx"
    assert "Messages" in found.path.parts
    assert "9" not in found.path.parts


def test_locate_9865(mail_env):
    url = f"imap://{ACCOUNT_UUID}/%5BGmail%5D/All%20Mail"
    found = locate_emlx(mail_env, url, STORE_UUID, 9865)
    assert found is not None
    assert found.path.as_posix().endswith("Data/9/Messages/9865.emlx")


def test_locate_109000_prefers_partial(mail_env):
    url = f"imap://{ACCOUNT_UUID}/%5BGmail%5D/All%20Mail"
    found = locate_emlx(mail_env, url, STORE_UUID, 109000)
    assert found is not None
    assert found.kind == "partial.emlx"
    assert found.path.as_posix().endswith("Data/9/0/1/Messages/109000.partial.emlx")
    att = locate_attachment(mail_env, url, STORE_UUID, 109000, "2", "photo.png")
    assert att is not None
    assert att.name == "photo.png"


def test_probe_order_emlx_then_partial_then_part(tmp_path):
    messages = tmp_path / "Messages"
    messages.mkdir()
    paths = candidate_emlx_paths(messages, 77)
    assert [kind for _path, kind in paths] == ["emlx", "partial.emlx", "emlxpart"]
    (messages / "77.emlxpart").write_text("legacy")
    (messages / "77.partial.emlx").write_text("partial")
    from mailctl.engine.locator import locate_emlx as _locate

    # Build a fake tree that only has partial + part.
    store = tmp_path / "acct" / "INBOX.mbox" / "uuid" / "Data" / "Messages"
    store.mkdir(parents=True)
    (store / "77.partial.emlx").write_text("p")
    (store / "77.emlxpart").write_text("l")
    found = _locate(tmp_path, "imap://acct/INBOX", "uuid", 77)
    assert found is not None
    assert found.kind == "partial.emlx"
    (store / "77.emlx").write_text("full")
    found = _locate(tmp_path, "imap://acct/INBOX", "uuid", 77)
    assert found.kind == "emlx"


def test_missing_file_returns_none(mail_env):
    url = f"imap://{ACCOUNT_UUID}/INBOX"
    assert locate_emlx(mail_env, url, STORE_UUID, 15) is None


def test_semicolon_stays_in_the_mailbox_path(mail_env):
    """`urlparse` cut `imap` paths at `;`, as if the rest were URL parameters."""
    from mailctl.writes import _mailbox_path

    url = f"imap://{ACCOUNT_UUID}/Notes;%20Q1"
    assert parse_mailbox_url(url).segments == ("Notes; Q1",)
    assert mbox_path(mail_env, url).name == "Notes; Q1.mbox"
    assert _mailbox_path({"url": url}) == "Notes; Q1"


# --- Mailbox paths stay inside the Mail folder -----------

import pytest


@pytest.mark.parametrize("url", [
    f"imap://{ACCOUNT_UUID}/..%2F..%2F..%2Foutside%2Fplanted",
    f"imap://{ACCOUNT_UUID}/INBOX/..",
    f"imap://{ACCOUNT_UUID}/a%2Fb",
    f"imap://{ACCOUNT_UUID}/%2Fetc",
    f"imap://{ACCOUNT_UUID}/a%00b",
    "imap://..%2F..%2Foutside/INBOX",
    "imap://../INBOX",
])
def test_a_mailbox_url_that_climbs_out_of_the_mail_folder_is_refused(mail_env, url):
    with pytest.raises(ValueError):
        mbox_path(mail_env, url)
    assert locate_emlx(mail_env, url, STORE_UUID, 1) is None
    assert locate_attachment(mail_env, url, STORE_UUID, 109000, "2") is None


def test_a_crafted_url_does_not_read_a_planted_file(mail_env, tmp_path):
    planted = tmp_path / "outside" / "planted.mbox" / STORE_UUID / "Data" / "Messages" / "1.emlx"
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"10\nFrom: x\n\nhi")
    url = f"imap://{ACCOUNT_UUID}/..%2F..%2Foutside%2Fplanted"
    assert locate_emlx(mail_env, url, STORE_UUID, 1) is None


def test_ordinary_names_with_dots_and_encoded_characters_still_resolve(mail_env):
    path = mbox_path(mail_env, f"imap://{ACCOUNT_UUID}/Projects/v1.2%20notes/..hidden")
    assert path == mail_env / ACCOUNT_UUID / "Projects.mbox" / "v1.2 notes.mbox" / "..hidden.mbox"
