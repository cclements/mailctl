"""The local commands: completion, open, and permissions.

These run in the client rather than in the Capability Host, so nothing in this
file talks to the host or to Mail. The one command that reaches outside the
process is `mailctl open`, which hands a `message://` link to `/usr/bin/open`;
that call is replaced here, so running the suite never opens Mail.
"""
from __future__ import annotations

import json
import types

import pytest

from mailctl import local_commands
from mailctl.capability_policy import (
    CLIENT_WRITE_VERBS,
    HOSTED_READ_COMMANDS,
    LOCAL_COMMANDS,
    REFUSED_VERBS,
    RESERVED_WRITE_VERBS,
)


@pytest.fixture
def captured(capsys):
    def read():
        out, err = capsys.readouterr()
        return out, err
    return read


# --- completion -------------------------------------------------------------


@pytest.mark.parametrize("shell", ["zsh", "bash", "fish"])
def test_completion_script_lists_every_command(shell):
    script = local_commands.completion_script(shell)
    # The write verbs too: completion once offered `trash`, which is refused, and not `archive`.
    every = LOCAL_COMMANDS | HOSTED_READ_COMMANDS | CLIENT_WRITE_VERBS | RESERVED_WRITE_VERBS | REFUSED_VERBS
    missing = sorted(name for name in every if name not in script)
    assert missing == [], f"{shell} completion is missing {missing}"


@pytest.mark.parametrize("shell,marker", [
    ("zsh", "#compdef"),
    ("bash", "complete -F _mailctl"),
    ("fish", "__fish_use_subcommand"),
])
def test_completion_script_is_in_the_right_dialect(shell, marker):
    assert marker in local_commands.completion_script(shell)


def test_completion_script_offers_all_three_command_names():
    for shell in ("zsh", "bash", "fish"):
        script = local_commands.completion_script(shell)
        for name in ("mailctl", "mctl", "mail"):
            assert name in script


def test_run_completion_json(captured):
    assert local_commands.run_completion(shell="zsh", json_mode=True) == 0
    out, _err = captured()
    payload = json.loads(out)
    assert payload["status"] == "ok"
    assert payload["shell"] == "zsh"
    assert "inbox" in payload["commands"]


def test_run_completion_text_prints_the_script(captured):
    assert local_commands.run_completion(shell="bash", json_mode=False) == 0
    out, _err = captured()
    assert "complete -F _mailctl" in out


# --- open -------------------------------------------------------------------


class FakeOpen:
    """Stands in for /usr/bin/open and records what it was asked to open."""

    def __init__(self, returncode: int = 0, stderr: str = ""):
        self.returncode = returncode
        self.stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return types.SimpleNamespace(returncode=self.returncode, stderr=self.stderr, stdout="")


def test_open_requires_an_id(captured):
    assert local_commands.run_open(token="", json_mode=True) == 2
    _out, err = captured()
    assert json.loads(err)["code"] == "usage"


def test_open_requires_a_non_blank_id(captured):
    assert local_commands.run_open(token="   ", json_mode=True) == 2


def test_open_hands_the_link_to_open(monkeypatch, captured):
    fake = FakeOpen()
    monkeypatch.setattr(local_commands.subprocess, "run", fake)
    monkeypatch.setattr(local_commands, "run_hosted",
                        lambda argv, timeout=None: {"deepLink": "message://%3Cx%40y%3E"})
    assert local_commands.run_open(token="1", json_mode=True) == 0
    assert fake.calls == [["/usr/bin/open", "message://%3Cx%40y%3E"]]
    out, _err = captured()
    payload = json.loads(out)
    assert payload["status"] == "ok"
    assert payload["deepLink"] == "message://%3Cx%40y%3E"


def test_open_prints_the_link_in_text_mode(monkeypatch, captured):
    monkeypatch.setattr(local_commands.subprocess, "run", FakeOpen())
    monkeypatch.setattr(local_commands, "run_hosted",
                        lambda argv, timeout=None: {"deepLink": "message://z"})
    assert local_commands.run_open(token="1", json_mode=False) == 0
    out, _err = captured()
    assert out.strip() == "message://z"


def test_open_reports_a_failure_from_open(monkeypatch, captured):
    monkeypatch.setattr(local_commands.subprocess, "run", FakeOpen(returncode=1, stderr="no handler"))
    monkeypatch.setattr(local_commands, "run_hosted",
                        lambda argv, timeout=None: {"deepLink": "message://z"})
    assert local_commands.run_open(token="1", json_mode=True) == 1
    out, err = captured()
    assert out == ""
    assert (json.loads(err)["status"], json.loads(err)["code"]) == ("error", "open_failed")


def test_open_refuses_an_id_it_cannot_resolve(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "run_hosted", lambda argv, timeout=None: {"subject": "no id"})
    assert local_commands.run_open(token="1", json_mode=True) == 2
    _out, err = captured()
    assert "deep link" in json.loads(err)["message"]


def test_open_never_shells_out_when_the_link_cannot_be_built(monkeypatch):
    fake = FakeOpen()
    monkeypatch.setattr(local_commands.subprocess, "run", fake)
    monkeypatch.setattr(local_commands, "run_hosted", lambda argv, timeout=None: {})
    local_commands.run_open(token="1", json_mode=True)
    assert fake.calls == [], "open(1) was called with nothing to open"


def test_open_surfaces_a_broker_error_as_json(monkeypatch, captured):
    def boom(argv, timeout=None):
        raise local_commands.HostedBrokerError(code="usage", message="invalid message id: nope")

    monkeypatch.setattr(local_commands, "run_hosted", boom)
    assert local_commands.run_open(token="nope", json_mode=True) == 2
    _out, err = captured()
    payload = json.loads(err)
    assert payload["code"] == "usage"
    assert payload["fix"]


# --- permissions ------------------------------------------------------------


def test_permissions_status_reports_authorized(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "permission_status",
                        lambda: {"fullDiskAccess": "authorized"})
    assert local_commands.run_permissions(action="status", json_mode=True) == 0
    out, _err = captured()
    assert json.loads(out)["fullDiskAccess"] == "authorized"


def test_permissions_status_is_non_zero_when_not_authorized(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "permission_status",
                        lambda: {"fullDiskAccess": "denied"})
    assert local_commands.run_permissions(action="status", json_mode=True) == 1


def test_permissions_status_reports_an_unreachable_host(monkeypatch, captured):
    def boom():
        raise RuntimeError("socket missing")

    monkeypatch.setattr(local_commands, "permission_status", boom)
    assert local_commands.run_permissions(action="status", json_mode=True) == 1
    _out, err = captured()
    assert json.loads(err)["code"] == "capability_host_unavailable"


def test_permissions_restart_host(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "restart_host", lambda: {"status": "restarted"})
    assert local_commands.run_permissions(action="restart-host", json_mode=True) == 0
    out, _err = captured()
    assert json.loads(out)["status"] == "restarted"


def test_permissions_restart_host_failure(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "restart_host", lambda: {"status": "failed"})
    assert local_commands.run_permissions(action="restart-host", json_mode=True) == 1
    out, err = captured()
    assert out == ""
    assert json.loads(err)["code"] == "restart_failed"


def test_permissions_full_disk_access(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "open_full_disk_access", lambda: {"opened": True})
    monkeypatch.setattr(local_commands, "permission_status",
                        lambda: {"fullDiskAccess": "authorized"})
    assert local_commands.run_permissions(action="full-disk-access", json_mode=True) == 0
    out, _err = captured()
    assert json.loads(out)["opened"] is True


def test_permissions_full_disk_access_text_mode_names_the_host(monkeypatch, captured):
    monkeypatch.setattr(local_commands, "open_full_disk_access", lambda: {"opened": True})
    monkeypatch.setattr(local_commands, "permission_status",
                        lambda: {"fullDiskAccess": "authorized"})
    local_commands.run_permissions(action="full-disk-access", json_mode=False)
    out, _err = captured()
    assert "MailCTL Capability Host" in out
    assert "Terminal" in out, "the warning about Terminal must stay in the advice"


def test_permissions_status_agrees_with_doctor_about_each_folder(monkeypatch, captured):
    """Exit 0 only when all three folders are readable, whichever grant the host holds."""
    import mailctl.broker

    monkeypatch.setattr(mailctl.broker, "automation_status", lambda **_kwargs: {"automation": "authorized"})
    folders = {"mail": "authorized", "accounts": "denied", "mailContainer": "authorized"}
    for access in ("partial", "fullDiskAccess"):
        monkeypatch.setattr(local_commands, "permission_status",
                            lambda access=access: {"fullDiskAccess": "authorized", "access": access, "folders": folders})
        assert local_commands.run_permissions(action="status", json_mode=False) == 1
        out, _err = captured()
        assert "missing ~/Library/Accounts" in out
    monkeypatch.setattr(local_commands, "permission_status",
                        lambda: {"fullDiskAccess": "authorized", "access": "folders",
                                 "folders": dict.fromkeys(folders, "authorized")})
    assert local_commands.run_permissions(action="status", json_mode=False) == 0
    assert "Mail data: Choose Folders" in captured()[0]


def test_permissions_full_disk_access_when_the_host_is_missing(monkeypatch, captured):
    def boom():
        raise RuntimeError("no host")

    monkeypatch.setattr(local_commands, "open_full_disk_access", boom)
    assert local_commands.run_permissions(action="full-disk-access", json_mode=True) == 1
    _out, err = captured()
    assert json.loads(err)["code"] == "capability_host_unavailable"
