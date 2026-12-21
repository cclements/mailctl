"""Read engine launched by the verified Capability Host with isolated Python.

The host does not import this package from the app's files. It hands Python the
engine archive it checked, and this module and everything it imports load from
those bytes (`PythonRunner.bootstrap` in the host). So nothing here may read its
own files through `__file__` or `importlib.resources`: they have no files.
"""

from __future__ import annotations

import os
import sys

from .capability_policy import CAPABILITY_HOST_ACTIVE_ENV


def main(argv: list[str] | None = None) -> int:
    os.environ[CAPABILITY_HOST_ACTIVE_ENV] = "1"
    args = list(sys.argv[1:] if argv is None else argv)
    from .engine.dispatch import run_hosted

    return run_hosted(args)


if __name__ == "__main__":
    raise SystemExit(main())
