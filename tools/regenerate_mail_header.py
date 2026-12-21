#!/usr/bin/env python3
"""Regenerate native/Sources/MailScripting/include/Mail.h from Mail.app.

Apple Mail publishes the terms it understands in a scripting dictionary. macOS
ships a tool, `sdp`, that turns that dictionary into an Objective-C header:

    sdef /System/Applications/Mail.app | sdp -fh --basename Mail

`sdp` writes every term as an Objective-C class. Those classes do not exist in
any library: ScriptingBridge builds them while the program runs. Objective-C is
happy with that, because it looks a class up by name at run time. Swift is not:
when Swift names a class it asks the linker for that class, and the link fails.

So this script rewrites each generated class as a protocol, and declares that
SBObject, the one class ScriptingBridge really does ship, carries all of them.
The vocabulary does not change: same terms, same four-character codes, same
properties. Only the way Swift is allowed to name them changes.

Run this when Mail's dictionary changes, and commit the result. Do not edit the
generated header by hand.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import tempfile

MAIL_APP = "/System/Applications/Mail.app"
HEADER = (
    pathlib.Path(__file__).resolve().parent.parent
    / "native/Sources/MailScripting/include/Mail.h"
)

BLOCK = re.compile(
    r"^@interface\s+(\w+)\s*(?::\s*(\w+)\s*(?:<([^>]*)>)?|\(\s*(\w+)\s*\))\s*\n(.*?)^@end\s*$",
    re.S | re.M,
)

BANNER = """
/*
 * MailCTL: rewritten from sdp's output by tools/regenerate_mail_header.py.
 * The generated classes exist only at run time, so Swift cannot name them.
 * They are protocols here, and SBObject is declared to carry every one.
 * Same terms, same codes, same properties. Do not hand-edit.
 */
@interface SBObject (MailCTLScripting) <%s>
@end
"""


def generate() -> str:
    with tempfile.TemporaryDirectory() as work:
        sdef = subprocess.run(
            ["/usr/bin/sdef", MAIL_APP], capture_output=True, text=True, check=True
        ).stdout
        (pathlib.Path(work) / "Mail.sdef").write_text(sdef)
        subprocess.run(
            ["/usr/bin/sdp", "-fh", "--basename", "Mail", "Mail.sdef"],
            cwd=work,
            check=True,
        )
        return (pathlib.Path(work) / "Mail.h").read_text()


def rewrite(source: str) -> str:
    primary: dict[str, list[str]] = {}
    categories: dict[str, list[str]] = {}
    order: list[str] = []
    for match in BLOCK.finditer(source):
        name, super_name, protocols, category, body = match.groups()
        if category is not None:
            categories.setdefault(name, []).append(body)
            continue
        inherited = [item.strip() for item in (protocols or "").split(",") if item.strip()]
        if super_name and super_name.startswith("Mail"):
            inherited.insert(0, super_name)
        primary[name] = inherited
        order.append(name)

    def replace(match: re.Match[str]) -> str:
        name, _super, _protocols, category, body = match.groups()
        if category is not None:
            # A category cannot reopen a protocol, so its members move into the
            # protocol itself. sdp only ever writes one, for the application.
            return ""
        inherited = primary[name]
        extra = "".join(categories.get(name, []))
        head = f"@protocol {name}"
        if inherited:
            head += " <" + ", ".join(inherited) + ">"
        return f"{head}\n{body}{extra}@end\n"

    out = BLOCK.sub(replace, source)
    out = re.sub(r"^@class\s+([^;]+);", r"@protocol \1;", out, flags=re.M)
    for name in sorted(primary, key=len, reverse=True):
        out = out.replace(f"{name} *", f"SBObject<{name}> *")
    return out + BANNER % ", ".join(order)


def main() -> int:
    HEADER.write_text(rewrite(generate()))
    print(f"wrote {HEADER}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
