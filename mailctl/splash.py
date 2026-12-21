"""MailCTL splash — wax-seal envelope, teal falling into blue ink.

The mark is original: a solid-weight envelope cut from the same blocks as
the wordmark, its flap folding down to the wax seal ◉ on the fold. Not
the Unicode envelope, not an emoji, not FIGlet. Color is teal → ink on
the terminal's charcoal; MailCTL never paints a background.

Width contract
    ≥68  full mark + wordmark + ``MailCTL  vX.Y.Z`` + tagline
    46–67 compact seal + title
    <46  ``MailCTL vX.Y.Z`` only
    hard cap 80 columns

``NO_COLOR``, ``CLICOLOR=0``, ``TERM=dumb``, or a non-TTY drop CSI.
``splash --json`` returns ``{"rendered": …}`` with no escape codes.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import textwrap
from collections.abc import Mapping, Sequence
from typing import TextIO, TypeAlias

from . import TAGLINE, VERSION

TEAL = (38, 196, 188)
INK = (58, 102, 196)
MUTED = (142, 149, 158)

FULL_SPLASH_MIN_WIDTH = 68
COMPACT_SPLASH_MIN_WIDTH = 46
MAX_PANEL_WIDTH = 80
MIN_BOX_WIDTH = 12

RGB: TypeAlias = tuple[int, int, int]
Segment: TypeAlias = tuple[str, RGB | None]
CommandPair: TypeAlias = tuple[str, str]

# Envelope in the wordmark's own weight: solid body, flap folding down to
# the wax seal on the fold. Same baseline as the letters beside it.
ENVELOPE = (
    "▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄",
    "█▀▄           ▄▀█",
    "█   ▀▄     ▄▀   █",
    "█     ▀▄◉▄▀     █",
    "▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
)

COMPACT_SEAL = (
    "█▀▄▄▄◉▄▄▄▀█",
    "▀▀▀▀▀▀▀▀▀▀▀",
)

# 3-line MAILCTL on one baseline: flat feet, open A, wider gap at Mail|CTL.
_LETTERS: dict[str, tuple[str, str, str]] = {
    "M": ("█▀▄▀█", "█ ▀ █", "█   █"),
    "A": ("▄▀▀▀▄", "█▀▀▀█", "█   █"),
    "I": ("▀█▀", " █ ", "▄█▄"),
    "L": ("█   ", "█   ", "█▄▄▄"),
    "C": ("▄▀▀▀", "█   ", "▀▄▄▄"),
    "T": ("▀▀█▀▀", "  █  ", "  █  "),
}

# Index of "C" in MAILCTL. Mail and CTL take two spaces between them so the
# teal-to-ink color change reads as a seam, not a kerning accident.
_WORDMARK_SPLIT = 4

COMMANDS: tuple[CommandPair, ...] = (
    ("mailctl inbox", "Every account's inbox, newest first."),
    ("mailctl primary", "Primary, plus anything time-sensitive."),
    ("mailctl search", "Search by sender, subject, date, and more."),
    ("mailctl show", "Read one message."),
    ("mailctl onboard", "Guided setup: permissions and AI apps."),
    ("mailctl doctor", "Check that everything works."),
)


def _wordmark() -> tuple[str, str, str]:
    rows = ["", "", ""]
    for index, glyph in enumerate("MAILCTL"):
        if index == 0:
            gap = ""
        elif index == _WORDMARK_SPLIT:
            gap = "  "
        else:
            gap = " "
        for row, piece in enumerate(_LETTERS[glyph]):
            rows[row] += gap + piece
    return rows[0], rows[1], rows[2]


WORDMARK = _wordmark()


def _stream_is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError):
        return False


def _output_stream(stream: TextIO | None) -> TextIO:
    return sys.stdout if stream is None else stream


def color_enabled(
    *,
    stream: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    target = _output_stream(stream)
    return (
        "NO_COLOR" not in env
        and env.get("CLICOLOR") != "0"
        and env.get("TERM", "").casefold() != "dumb"
        and _stream_is_tty(target)
    )


def _paint(value: str, color: RGB | None, enabled: bool) -> str:
    if not enabled or color is None or not value:
        return value
    return f"\x1b[38;2;{color[0]};{color[1]};{color[2]}m{value}\x1b[0m"


def _segments_width(segments: Sequence[Segment]) -> int:
    return sum(len(value) for value, _color in segments)


def _clip(value: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(value) <= width:
        return value
    return value[: width - 1] + "…"


def _plain_lines(value: str, *, width: int) -> list[str]:
    return textwrap.wrap(
        value,
        width=max(width, 1),
        break_long_words=True,
        break_on_hyphens=False,
    ) or [""]


def _gradient(row: int, rows: int) -> RGB:
    if rows <= 1:
        return TEAL
    ratio = row / (rows - 1)
    return (
        round(TEAL[0] + (INK[0] - TEAL[0]) * ratio),
        round(TEAL[1] + (INK[1] - TEAL[1]) * ratio),
        round(TEAL[2] + (INK[2] - TEAL[2]) * ratio),
    )


def _box(
    lines: Sequence[Sequence[Segment]],
    *,
    width: int,
    color: bool,
    align: str = "left",
) -> str:
    width = max(width, 1)
    if width < MIN_BOX_WIDTH:
        return "\n".join(
            _paint(_clip("".join(value for value, _color in line), width), None, color)
            for line in lines
        )

    inner = width - 2
    content_width = max(inner - 2, 0)
    rendered = [_paint("╭" + "─" * inner + "╮", INK, color)]
    for original in lines:
        segments = list(original)
        current = _segments_width(segments)
        if current > content_width:
            plain = "".join(value for value, _segment_color in segments)
            segments = [(_clip(plain, content_width), None)]
            current = _segments_width(segments)
        remaining = max(content_width - current, 0)
        left = remaining // 2 if align == "center" else 0
        right = remaining - left
        rendered.append(
            _paint("│", INK, color)
            + " "
            + " " * left
            + "".join(_paint(value, segment_color, color) for value, segment_color in segments)
            + " " * right
            + " "
            + _paint("│", INK, color)
        )
    rendered.append(_paint("╰" + "─" * inner + "╯", INK, color))
    return "\n".join(rendered)


def _join_mark_word(
    mark: Sequence[str],
    word: Sequence[str],
    *,
    extras: Sequence[tuple[int, str]] = (),
) -> list[str]:
    mark_width = max(map(len, mark))
    height = max(len(mark), max((index + 1 for index, _text in extras), default=0), len(word))
    extra_at = dict(extras)
    rows: list[str] = []
    for index in range(height):
        left = mark[index] if index < len(mark) else " " * mark_width
        if index < len(word):
            right = word[index]
        elif index in extra_at:
            right = extra_at[index]
        else:
            right = ""
        gap = "  " if right else ""
        rows.append(f"{left:<{mark_width}}{gap}{right}")
    block = max((len(row) for row in rows), default=0)
    return [f"{row:<{block}}" for row in rows]


def _full_lines(version: str) -> list[str]:
    extras = (
        (3, f"MailCTL  v{version}"),
        (4, TAGLINE),
    )
    return _join_mark_word(ENVELOPE, WORDMARK, extras=extras)


def _compact_lines(version: str) -> list[str]:
    return [
        f"{COMPACT_SEAL[0]}  MailCTL  v{version}",
        COMPACT_SEAL[1],
    ]


def _text_identity(version: str, *, width: int, color: bool) -> str:
    line = _clip(f"MailCTL v{version}", width)
    if not color:
        return line
    if line.startswith("MailCTL"):
        suffix = line[len("MailCTL") :]
        return _paint("Mail", TEAL, True) + _paint("CTL", INK, True) + _paint(suffix, MUTED, True)
    return _paint(line, TEAL, True)


def _title_or_word_segments(text: str) -> list[Segment]:
    if not text:
        return []
    stripped = text.lstrip()
    pad = text[: len(text) - len(stripped)]
    segments: list[Segment] = [(pad, None)] if pad else []
    if "█" in stripped:
        # MAILCTL wordmark: Mail (M A I L) TEAL, CTL INK.
        mail_width = sum(len(_LETTERS[glyph][0]) for glyph in "MAIL") + 3
        if len(stripped) >= mail_width:
            segments.extend([(stripped[:mail_width], TEAL), (stripped[mail_width:], INK)])
        else:
            segments.append((stripped, TEAL))
        return segments
    if stripped.startswith("MailCTL"):
        rest = stripped[len("MailCTL") :]
        segments.extend([("Mail", TEAL), ("CTL", INK), (rest, MUTED)])
        return segments
    segments.append((stripped, MUTED))
    return segments


def _identity_segments(lines: Sequence[str]) -> list[list[Segment]]:
    mark, compact = ENVELOPE, COMPACT_SEAL
    mark_width = max(map(len, mark))
    compact_width = max(map(len, compact))
    rendered: list[list[Segment]] = []
    for index, line in enumerate(lines):
        mark_prefix = mark[index] if index < len(mark) else ""
        if mark_prefix and line.startswith(mark_prefix):
            right = line[mark_width:]
            rendered.append(
                [(line[:mark_width], _gradient(index, len(mark))), *_title_or_word_segments(right)]
            )
            continue
        compact_prefix = next((row for row in compact if line.startswith(row)), "")
        if compact_prefix:
            right = line[compact_width:]
            rendered.append([(line[:compact_width], TEAL), *_title_or_word_segments(right)])
            continue
        rendered.append(_title_or_word_segments(line) or [(line, MUTED)])
    return rendered


def _command_lines(commands: Sequence[CommandPair], *, width: int) -> list[list[Segment]]:
    if not commands:
        return []
    width = max(width, 1)
    name_width = min(max(len(name) for name, _summary in commands), width)
    rendered: list[list[Segment]] = []
    for name, summary in commands:
        if width >= name_width + 6:
            summary_width = width - name_width - 2
            wrapped = _plain_lines(summary, width=summary_width)
            rendered.append(
                [(f"{_clip(name, name_width):<{name_width}}", TEAL), ("  " + wrapped[0], None)]
            )
            rendered.extend([(" " * (name_width + 2) + line, None)] for line in wrapped[1:])
        else:
            rendered.append([(_clip(name, width), TEAL)])
            rendered.extend(
                [("  " + line, None)] for line in _plain_lines(summary, width=max(width - 2, 1))
            )
    return rendered


def _sanitize_version(version: str) -> str:
    cleaned = "".join(ch for ch in version if ch.isprintable() and ch not in "\x1b\x07")
    return cleaned.strip() or "0.0.0"


def render_splash(*, color: bool, width: int, version: str) -> str:
    """Render the launch / help identity and command pairs."""
    terminal_width = max(int(width), 1)
    panel_width = min(terminal_width, MAX_PANEL_WIDTH)
    safe_version = _sanitize_version(version)
    if terminal_width < COMPACT_SPLASH_MIN_WIDTH:
        return _text_identity(safe_version, width=terminal_width, color=color)

    full = panel_width >= FULL_SPLASH_MIN_WIDTH
    content_width = max(panel_width - 4, 1)
    identity: list[str] = []
    for line in _full_lines(safe_version) if full else _compact_lines(safe_version):
        if line == TAGLINE:
            identity.extend(_plain_lines(TAGLINE, width=content_width))
        else:
            identity.append(line)
    hero = _box(
        _identity_segments(identity), width=panel_width, color=color, align="center" if full else "left"
    )

    command_body: list[list[Segment]] = [[("Commands", INK)]]
    command_body.extend(_command_lines(COMMANDS, width=content_width))
    command_body.extend(
        [(line, MUTED)]
        for line in _plain_lines("Run mailctl --help for the full command reference.", width=content_width)
    )

    parts = [hero]
    if not full:
        parts.append(_paint(TAGLINE, MUTED, color))
    parts.append(_box(command_body, width=panel_width, color=color))
    return "\n".join(parts)


def splash_width(width: int | None = None) -> int:
    if width is not None:
        return max(int(width), 1)
    return max(shutil.get_terminal_size((80, 24)).columns, 1)


def print_splash(*, json_mode: bool = False, no_color: bool = False, width: int | None = None) -> int:
    panel = splash_width(width)
    if json_mode:
        rendered = render_splash(color=False, width=panel, version=VERSION)
        sys.stdout.write(json.dumps({"rendered": rendered}, ensure_ascii=False) + "\n")
        return 0
    color = (not no_color) and color_enabled()
    sys.stdout.write(render_splash(color=color, width=panel, version=VERSION) + "\n")
    return 0
