from __future__ import annotations

import json
import re

from mailctl import TAGLINE
from mailctl.splash import (
    COMMANDS,
    COMPACT_SEAL,
    ENVELOPE,
    FULL_SPLASH_MIN_WIDTH,
    INK,
    MUTED,
    TEAL,
    WORDMARK,
    color_enabled,
    print_splash,
    render_splash,
)

CSI = re.compile(r"\x1b")


class TTY:
    def isatty(self) -> bool:
        return True


class Pipe:
    def isatty(self) -> bool:
        return False


def test_envelope_mark_matches_plan() -> None:
    assert ENVELOPE == (
        "▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄",
        "█▀▄           ▄▀█",
        "█   ▀▄     ▄▀   █",
        "█     ▀▄◉▄▀     █",
        "▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    )
    assert "✉" not in "".join(ENVELOPE)
    assert "📧" not in "".join(ENVELOPE)


def test_wordmark_is_three_aligned_mailctl_lines() -> None:
    assert len(WORDMARK) == 3
    assert len({len(line) for line in WORDMARK}) == 1
    assert all("█" in line or "▀" in line or "▄" in line for line in WORDMARK)
    joined = "\n".join(WORDMARK)
    assert "MAILCTL" not in joined
    assert "╔" not in joined


def test_command_pairs_match_plan() -> None:
    names = [name for name, _summary in COMMANDS]
    assert names == [
        "mailctl inbox",
        "mailctl primary",
        "mailctl search",
        "mailctl show",
        "mailctl onboard",
        "mailctl doctor",
    ]


def test_palette() -> None:
    assert TEAL == (38, 196, 188)
    assert INK == (58, 102, 196)
    assert MUTED == (142, 149, 158)


def test_splash_widths_20_45_46_67_68_80() -> None:
    tiny = render_splash(color=False, width=20, version="0.1.0")
    almost = render_splash(color=False, width=45, version="0.1.0")
    compact = render_splash(color=False, width=46, version="0.1.0")
    just_under = render_splash(color=False, width=67, version="0.1.0")
    full = render_splash(color=False, width=68, version="0.1.0")
    wide = render_splash(color=False, width=80, version="0.1.0")

    assert tiny == "MailCTL v0.1.0"
    assert almost == "MailCTL v0.1.0"
    assert "█" not in tiny
    assert "onboard" not in tiny
    assert TAGLINE not in tiny

    assert "MailCTL" in compact
    assert "v0.1.0" in compact
    assert TAGLINE in compact
    assert COMPACT_SEAL[0] in compact
    assert "mailctl onboard" in compact
    assert "mailctl doctor" in compact
    assert ENVELOPE[0] not in compact
    assert ENVELOPE[0] not in just_under
    assert COMPACT_SEAL[0] in just_under

    assert all(line in full for line in ENVELOPE)
    assert all(line in full for line in WORDMARK)
    assert TAGLINE in full
    assert "MailCTL  v0.1.0" in full
    assert "mailctl onboard" in full
    assert "mailctl doctor" in wide
    assert max(len(line) for line in full.splitlines()) == 68
    assert max(len(line) for line in wide.splitlines()) == 80
    assert max(len(line) for line in compact.splitlines()) == 46


def test_hard_cap_80_for_wider_terminals() -> None:
    rendered = render_splash(color=False, width=200, version="0.1.0")
    assert max(len(line) for line in rendered.splitlines()) == 80
    assert ENVELOPE[0] in rendered


def test_no_csi_when_color_false() -> None:
    for width in (20, 45, 46, 67, 68, 80):
        rendered = render_splash(color=False, width=width, version="0.1.0")
        assert "\x1b" not in rendered
        assert "\x9b" not in rendered


def test_color_uses_teal_to_ink() -> None:
    rendered = render_splash(color=True, width=80, version="0.1.0")
    assert f"38;2;{TEAL[0]};{TEAL[1]};{TEAL[2]}" in rendered
    assert f"38;2;{INK[0]};{INK[1]};{INK[2]}" in rendered
    assert f"38;2;{MUTED[0]};{MUTED[1]};{MUTED[2]}" in rendered
    assert "38;2;250;176;50" not in rendered


def test_splash_json_has_no_csi(capsys) -> None:
    assert print_splash(json_mode=True, width=80) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"rendered"}
    assert "\x1b" not in payload["rendered"]
    assert TAGLINE in payload["rendered"]
    assert ENVELOPE[2] in payload["rendered"]


def test_color_enabled_respects_no_color_and_dumb_term(monkeypatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert color_enabled(stream=TTY()) is True
    assert color_enabled(stream=Pipe()) is False

    monkeypatch.setenv("NO_COLOR", "1")
    assert color_enabled(stream=TTY()) is False

    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert color_enabled(stream=TTY()) is False


def test_full_layout_threshold() -> None:
    assert FULL_SPLASH_MIN_WIDTH == 68
