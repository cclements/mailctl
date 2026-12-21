"""The client absorbs an ordinary collision on the single-flight host.

The host serves one caller at a time and, since the accept loop stopped
handling connections inline, says `capability_host_busy` instead of queueing
the second caller in silence. That is right for a stuck host and wrong for two
commands that merely overlap, which would otherwise fail where they used to
wait and succeed. These tests pin the retry that absorbs the overlap, and pin
the limits that stop it hiding a real stall.
"""

from __future__ import annotations


import pytest

from mailctl import broker


OK = {"status": "ok", "protocolVersion": broker.PROTOCOL_VERSION}
BUSY = {"status": "error", "code": broker.HOST_BUSY_CODE, "message": "busy"}
PAYLOAD = {"protocolVersion": broker.PROTOCOL_VERSION, "operation": "ping"}


@pytest.fixture(autouse=True)
def _no_real_sleeping(monkeypatch):
    """Keep the tests fast without removing the delay's effect on the deadline."""
    slept: list[float] = []
    monkeypatch.setattr(broker.time, "sleep", slept.append)
    return slept


def _attempts(monkeypatch, outcomes):
    """Make `_request_once` yield `outcomes` in order, recording each call."""
    calls: list[dict] = []

    def fake(payload, *, timeout):
        calls.append({"payload": payload, "timeout": timeout})
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(broker, "_request_once", fake)
    return calls


def test_free_host_is_not_retried_and_pays_nothing(monkeypatch, _no_real_sleeping):
    calls = _attempts(monkeypatch, [OK])
    assert broker._request(PAYLOAD, timeout=10) == OK
    assert len(calls) == 1
    assert _no_real_sleeping == []


def test_busy_exception_then_success(monkeypatch):
    calls = _attempts(monkeypatch, [broker.HostBusy(), OK])
    assert broker._request(PAYLOAD, timeout=10) == OK
    assert len(calls) == 2


def test_busy_response_then_success(monkeypatch):
    calls = _attempts(monkeypatch, [BUSY, OK])
    assert broker._request(PAYLOAD, timeout=10) == OK
    assert len(calls) == 2


def test_a_host_that_stays_busy_still_fails(monkeypatch):
    calls = _attempts(monkeypatch, [broker.HostBusy()])
    with pytest.raises(broker.HostBusy):
        broker._request(PAYLOAD, timeout=10)
    assert len(calls) == broker.HOST_BUSY_RETRY_ATTEMPTS


def test_a_host_that_stays_busy_by_response_returns_that_response(monkeypatch):
    """The caller still gets the error it knows how to render, not an exception."""
    calls = _attempts(monkeypatch, [BUSY])
    assert broker._request(PAYLOAD, timeout=10) == BUSY
    assert len(calls) == broker.HOST_BUSY_RETRY_ATTEMPTS


@pytest.mark.parametrize(
    "error",
    [broker.HostUnavailable(), broker.HostUnhealthy(), broker.HostTimeout()],
)
def test_other_failures_are_not_retried(monkeypatch, error):
    """Only 'busy' means try again. A stalled or missing host must fail at once."""
    calls = _attempts(monkeypatch, [error])
    with pytest.raises(type(error)):
        broker._request(PAYLOAD, timeout=10)
    assert len(calls) == 1


def test_retrying_stays_inside_the_caller_deadline(monkeypatch):
    """A short timeout must not be extended by the retries."""
    calls = _attempts(monkeypatch, [broker.HostBusy()])

    now = [0.0]
    monkeypatch.setattr(broker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(broker.time, "sleep", lambda d: now.__setitem__(0, now[0] + d))

    with pytest.raises(broker.HostBusy):
        broker._request(PAYLOAD, timeout=0.05)

    assert now[0] <= 0.05
    assert len(calls) < broker.HOST_BUSY_RETRY_ATTEMPTS


def test_each_attempt_gets_only_the_remaining_budget(monkeypatch):
    calls = _attempts(monkeypatch, [broker.HostBusy(), OK])
    now = [0.0]
    monkeypatch.setattr(broker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(broker.time, "sleep", lambda d: now.__setitem__(0, now[0] + d))

    broker._request(PAYLOAD, timeout=10)

    assert calls[0]["timeout"] == pytest.approx(10, abs=0.001)
    assert calls[1]["timeout"] < 10


def test_the_wait_is_bounded(monkeypatch):
    """A host that stays busy costs a few seconds, never the caller's whole timeout."""
    slept: list[float] = []
    monkeypatch.setattr(broker.time, "sleep", slept.append)
    _attempts(monkeypatch, [broker.HostBusy()])

    with pytest.raises(broker.HostBusy):
        broker._request(PAYLOAD, timeout=60)

    assert 1.0 < sum(slept) < 4.5, f"retry budget is {sum(slept):.2f}s"
    assert all(d <= broker.HOST_BUSY_RETRY_MAX_DELAY * 1.5 for d in slept)


def test_a_socket_with_nothing_listening_does_not_claim_the_host_is_busy(monkeypatch):
    """A dead host must not be described as busy, and must not say 'do not reinstall'.

    Before the accept loop became concurrent, ECONNREFUSED on an existing
    socket really did mean busy: a working host stopped accepting for the
    duration of a request. Now a busy host accepts and answers, so this path
    is reached by a host that has died without unlinking its socket, or one
    that KeepAlive is restarting. It is still retried, because that rides out
    the restart, but neither the message nor the code may say "busy": doctor
    reports from the code, and telling someone their host is busy while it is
    in fact down is wrong in the one moment they most need the truth.
    """
    monkeypatch.setattr(broker, "socket_metadata", lambda: {"secure": True, "exists": True})
    monkeypatch.setattr(broker, "socket_path", lambda: "/nonexistent/mailctl.sock")

    class RefusingSocket:
        def __init__(self, *a, **k): pass
        def settimeout(self, *a): pass
        def connect(self, *a): raise ConnectionRefusedError(61, "Connection refused")
        def close(self): pass

    monkeypatch.setattr(broker.socket, "socket", RefusingSocket)
    monkeypatch.setattr(broker.time, "sleep", lambda d: None)

    with pytest.raises(broker.HostDown) as caught:
        broker._request(PAYLOAD, timeout=1)

    assert caught.value.code == broker.HOST_DOWN_CODE
    assert caught.value.code != broker.HOST_BUSY_CODE
    # Retried all the same: HostDown is transient, which is what rides out a
    # LaunchAgent restart. That is the one thing it shares with busy.
    assert isinstance(caught.value, broker.HostTransient)
    assert not isinstance(caught.value, broker.HostBusy)

    text = str(caught.value)
    assert "not answering" in text
    assert "down or restarting" in text
    assert "busy with another command" not in text, "a dead host is not a busy one"
    assert "Do not reinstall" not in text, "points away from the fix when the host is down"
