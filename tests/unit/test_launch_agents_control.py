"""LaunchAgent state parsing and bounded startup, without changing real jobs."""
from __future__ import annotations

import plistlib
import subprocess
import types
from pathlib import Path

import pytest

from mailctl import launch_agents

RUNNING = """\
net.macstories.mailctl.capability-host = {
	active count = 1
	path = /Users/someone/Library/LaunchAgents/net.macstories.mailctl.capability-host.plist
	state = running
	pid = 4242
	runs = 3
	last exit code = 0
}
"""

CRASHED = """\
net.macstories.mailctl.capability-host = {
	state = not running
	runs = 9
	last exit code = (never exited)
	last terminating signal = SIGABRT: 6
}
"""

STOPPED = """\
net.macstories.mailctl.capability-host = {
	state = stopped
	pid = 77
	runs = 1
}
"""


def fake_run(stdout: str = "", returncode: int = 0, stderr: str = ""):
    def run(argv, **kwargs):
        run.calls.append(list(argv))
        return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
    run.calls = []
    return run


# --- parsing launchctl print ------------------------------------------------


def test_a_running_job_is_reported_as_running(monkeypatch):
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    payload = launch_agents._apply_print({"stopped": False}, RUNNING)
    assert payload["loaded"] is True
    assert payload["state"] == "running"
    assert payload["pid"] == 4242
    assert payload["runs"] == 3
    assert payload["lastExitCode"] == 0
    assert payload["recentCrash"] is False
    assert payload["crashLoop"] is False


def test_a_crashing_job_is_recognised(monkeypatch):
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    payload = launch_agents._apply_print({"stopped": False}, CRASHED)
    assert payload["lastTerminatingSignalName"] == "SIGABRT"
    assert payload["recentCrash"] is True
    assert payload["crashLoop"] is True, "nine runs ending in SIGABRT is a crash loop"


def test_a_crash_with_few_restarts_is_not_yet_a_loop(monkeypatch):
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    payload = launch_agents._apply_print({"stopped": False}, CRASHED.replace("runs = 9", "runs = 2"))
    assert payload["recentCrash"] is True
    assert payload["crashLoop"] is False


def test_a_stopped_job_is_reported_as_stopped(monkeypatch):
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    payload = launch_agents._apply_print({"stopped": False}, STOPPED)
    assert payload["state"] == "stopped"
    assert payload["stopped"] is True


def test_a_suspended_process_counts_as_stopped(monkeypatch):
    """`ps` state starting with T means the process is suspended, not running."""
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: True)
    payload = launch_agents._apply_print({"stopped": False}, RUNNING)
    assert payload["state"] == "stopped"


def test_output_with_nothing_recognisable_still_returns_fields(monkeypatch):
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    payload = launch_agents._apply_print({"stopped": False}, "nothing useful here")
    assert payload["loaded"] is True
    assert payload["state"] == "not running"
    assert payload["pid"] is None


# --- signal names -----------------------------------------------------------


@pytest.mark.parametrize("number,expected", [
    (6, "SIGABRT"), (9, "SIGKILL"), (11, "SIGSEGV"), (13, "SIGPIPE"), (15, "SIGTERM"),
])
def test_signal_numbers_are_named(number, expected):
    assert launch_agents._signal_name(None, number) == expected


@pytest.mark.parametrize("text,expected", [
    ("Abort trap", "SIGABRT"),
    ("Broken pipe", "SIGPIPE"),
    ("Segmentation fault", "SIGSEGV"),
    ("Killed", "SIGKILL"),
    ("Terminated", "SIGTERM"),
])
def test_signal_words_are_named(text, expected):
    assert launch_agents._signal_name(text, None) == expected


def test_an_unknown_signal_is_passed_through():
    assert launch_agents._signal_name("SIGWHATEVER", None) == "SIGWHATEVER"


def test_no_signal_is_none():
    assert launch_agents._signal_name(None, None) is None
    assert launch_agents._signal_name("   ", None) is None


@pytest.mark.parametrize("raw,expected", [("12", 12), ("0", 0), (None, None), ("x", None), ("", None)])
def test_integers_are_parsed_leniently(raw, expected):
    assert launch_agents._parse_int(raw) == expected


# --- loading and unloading --------------------------------------------------


def write_plist(tmp_path: Path, label: str) -> Path:
    path = tmp_path / f"{label}.plist"
    path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/true"]}))
    return path


def test_bootstrap_refuses_when_the_plist_is_missing(tmp_path):
    with pytest.raises(launch_agents.LaunchAgentError) as caught:
        launch_agents.bootstrap("some.job", tmp_path / "absent.plist")
    assert "Reinstall MailCTL" in str(caught.value), "the error should say how to fix it"


def test_bootstrap_unloads_before_it_loads(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")
    run = fake_run()
    monkeypatch.setattr(launch_agents.subprocess, "run", run)
    monkeypatch.setattr(launch_agents, "_registered", lambda label: False)
    launch_agents.bootstrap("some.job", plist)
    verbs = [argv[1] for argv in run.calls]
    assert verbs == ["bootout", "bootstrap"], "a stale job must be booted out first"


def test_bootstrap_reports_why_launchctl_refused(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")
    monkeypatch.setattr(launch_agents.subprocess, "run",
                        fake_run(returncode=5, stderr="Input/output error"))
    monkeypatch.setattr(launch_agents.time, "sleep", lambda seconds: None)
    with pytest.raises(launch_agents.LaunchAgentError) as caught:
        launch_agents.bootstrap("some.job", plist)
    assert "Input/output error" in str(caught.value)


def test_bootstrap_survives_launchctl_hanging(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")

    def boom(argv, **kwargs):
        if argv[1] == "bootstrap":
            raise subprocess.TimeoutExpired(argv, 8)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(launch_agents.subprocess, "run", boom)
    monkeypatch.setattr(launch_agents, "_registered", lambda label: False)
    with pytest.raises(launch_agents.LaunchAgentError):
        launch_agents.bootstrap("some.job", plist)


def test_bootstrap_waits_for_removal_and_retries(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")
    registrations = iter([True, False])
    attempts = []
    monkeypatch.setattr(launch_agents, "_registered", lambda label: next(registrations))
    monkeypatch.setattr(launch_agents, "is_loaded", lambda label, path: False)
    monkeypatch.setattr(launch_agents.time, "sleep", lambda seconds: None)
    def run(argv, **kwargs):
        if argv[1] == "bootstrap":
            attempts.append(argv)
            return types.SimpleNamespace(returncode=5 if len(attempts) == 1 else 0, stdout="", stderr="Input/output error")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(launch_agents.subprocess, "run", run)
    launch_agents.bootstrap("some.job", plist)
    assert len(attempts) == 2


def test_bootout_never_raises(monkeypatch):
    def boom(argv, **kwargs):
        raise OSError("launchctl is not here")

    monkeypatch.setattr(launch_agents.subprocess, "run", boom)
    launch_agents.bootout("some.job")  # must not raise


def test_is_loaded_matches_the_installed_plist(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")
    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run(stdout=f"path = {plist}\n"))
    assert launch_agents.is_loaded("some.job", plist) is True


def test_is_loaded_is_false_when_launchctl_points_elsewhere(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "some.job")
    monkeypatch.setattr(launch_agents.subprocess, "run",
                        fake_run(stdout="path = /somewhere/else.plist\n"))
    assert launch_agents.is_loaded("some.job", plist) is False


def test_is_loaded_is_false_when_the_label_does_not_match(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "other.job")
    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run(stdout=f"path = {plist}\n"))
    assert launch_agents.is_loaded("some.job", plist) is False


def test_is_loaded_is_false_for_an_unreadable_plist(tmp_path):
    bad = tmp_path / "broken.plist"
    bad.write_text("this is not a plist")
    assert launch_agents.is_loaded("some.job", bad) is False


def test_is_loaded_is_false_when_the_plist_is_absent(tmp_path):
    assert launch_agents.is_loaded("some.job", tmp_path / "absent.plist") is False


# --- inspect ----------------------------------------------------------------


def test_inspect_reports_missing_when_nothing_is_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(launch_agents, "launch_agent_path", lambda: tmp_path / "absent.plist",
                        raising=False)
    monkeypatch.setattr("mailctl.paths.launch_agent_path", lambda: tmp_path / "absent.plist")
    payload = launch_agents.inspect()
    assert payload["installed"] is False
    assert payload["state"] == "missing"
    assert payload["loaded"] is False


def test_inspect_reports_unloaded_when_launchctl_does_not_know_the_job(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "net.macstories.mailctl.capability-host")
    monkeypatch.setattr("mailctl.paths.launch_agent_path", lambda: plist)
    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run(returncode=113))
    payload = launch_agents.inspect()
    assert payload["installed"] is True
    assert payload["state"] == "unloaded"


def test_inspect_reports_unknown_when_launchctl_cannot_be_run(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "net.macstories.mailctl.capability-host")
    monkeypatch.setattr("mailctl.paths.launch_agent_path", lambda: plist)

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(launch_agents.subprocess, "run", boom)
    assert launch_agents.inspect()["state"] == "unknown"


def test_inspect_reads_a_running_job(monkeypatch, tmp_path):
    plist = write_plist(tmp_path, "net.macstories.mailctl.capability-host")
    monkeypatch.setattr("mailctl.paths.launch_agent_path", lambda: plist)
    monkeypatch.setattr(launch_agents, "_process_stopped", lambda pid: False)
    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run(stdout=RUNNING))
    payload = launch_agents.inspect()
    assert payload["state"] == "running"
    assert payload["pid"] == 4242


def test_the_domain_is_the_users_gui_session():
    assert launch_agents.domain().startswith("gui/")
