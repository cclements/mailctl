"""Publish private state files without exposing partial contents."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile


def write_private(path: Path, text: str, *, replace: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError(f"Refusing to replace a symbolic link: {path}")
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            # Unlike exists()+replace(), linking cannot overwrite a concurrent save.
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
