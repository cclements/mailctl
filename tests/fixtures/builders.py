"""Builders for the on-disk formats MailCTL only ever reads."""

from __future__ import annotations

import plistlib
from pathlib import Path
from typing import Any


def make_keyed_archive(value: Any) -> bytes:
    """Build a minimal NSKeyedArchiver blob, as Accounts4.sqlite and Mail's plists store them."""
    objects: list[Any] = ["$null"]

    def intern(item: Any) -> plistlib.UID:
        if item is None:
            return plistlib.UID(0)
        if isinstance(item, (bool, int, float, str, bytes)):
            objects.append(item)
            return plistlib.UID(len(objects) - 1)
        if isinstance(item, list):
            objects.append({"$classname": "NSArray", "$classes": ["NSArray", "NSObject"]})
            class_uid = plistlib.UID(len(objects) - 1)
            item_uids = [intern(child) for child in item]
            objects.append({"$class": class_uid, "NS.objects": item_uids})
            return plistlib.UID(len(objects) - 1)
        if isinstance(item, dict):
            objects.append({"$classname": "NSDictionary", "$classes": ["NSDictionary", "NSObject"]})
            class_uid = plistlib.UID(len(objects) - 1)
            key_uids = [intern(key) for key in item.keys()]
            val_uids = [intern(val) for val in item.values()]
            objects.append({"$class": class_uid, "NS.keys": key_uids, "NS.objects": val_uids})
            return plistlib.UID(len(objects) - 1)
        objects.append(str(item))
        return plistlib.UID(len(objects) - 1)

    root_uid = intern(value)
    return plistlib.dumps(
        {
            "$version": 100000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": root_uid},
            "$objects": objects,
        },
        fmt=plistlib.FMT_BINARY,
    )


def write_emlx(path: Path | str, rfc822: bytes, trailer: dict[str, Any] | None = None) -> None:
    """Write a message file the way Mail frames it: byte count, RFC 822 bytes, plist trailer."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    header = f"{len(rfc822):10d}\n".encode("ascii")
    trailer_bytes = plistlib.dumps(trailer or {}, fmt=plistlib.FMT_XML)
    target.write_bytes(header + rfc822 + trailer_bytes)
