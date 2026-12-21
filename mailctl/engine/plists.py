"""Read-only Mail property lists. Never write. Never decode Biome streams."""

from __future__ import annotations

import plistlib
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

UBIQUITOUS_PREFIX = "EMUbiquitouslyPersistedDictionary-"

PLIST_NAMES = {
    "mailboxCategories": f"{UBIQUITOUS_PREFIX}com.apple.mail.mailboxCategories.plist",
    "remindMe": f"{UBIQUITOUS_PREFIX}com.apple.mail.remindMe.plist",
    "listUnsubscribeInfo": f"{UBIQUITOUS_PREFIX}com.apple.mail.listUnsubscribeInfo.plist",
    "vips": "VIPs.plist",
    "vipMailboxes": "VIPMailboxes.plist",
    "flagMailboxes": "FlagMailboxes.plist",
    "syncedSmartMailboxes": "SyncedSmartMailboxes.plist",
    "smartMailboxesLocal": "SmartMailboxesLocalProperties.plist",
    "syncedRules": "SyncedRules.plist",
    "unsyncedRules": "UnsyncedRules.plist",
    "rulesActiveState": "RulesActiveState.plist",
}

BIOME_PRESENT = "present, not_decoded"
BIOME_ABSENT = "absent"

MAIL_PREF_KEYS = (
    "FlagNames",
    "FlagColorToDisplay",
    "CategoriesEnabledByDefault",
    "MailSections",
)


def _iso(value: Any) -> str | None:
    from .intelligence import epoch_to_iso

    return epoch_to_iso(value)


def _type_name(code: Any) -> Any:
    from .categories import type_name

    return type_name(code)


def mail_data_dir(root: Path | str | None = None) -> Path:
    if root is None:
        from ..paths import mail_root

        root = mail_root()
    path = Path(root)
    if (path / "MailData").is_dir():
        return path / "MailData"
    return path


def plist_path(name: str, root: Path | str | None = None) -> Path:
    filename = PLIST_NAMES.get(name, name)
    return mail_data_dir(root) / filename


def read_plist(path: Path | str) -> Any:
    """Read a plist. Never writes."""
    with Path(path).open("rb") as handle:
        return plistlib.load(handle)


def read_plist_if_present(path: Path | str) -> Any | None:
    target = Path(path)
    if not target.is_file():
        return None
    return read_plist(target)


def unwrap_ubiquitous(plist: Any) -> dict[Any, Any]:
    """Map logical keys to values for EMUbiquitouslyPersistedDictionary files.

    Observed shape: `data.<key>.value = <payload>`. Bare dicts pass through.
    """
    if plist is None:
        return {}
    if not isinstance(plist, Mapping):
        return {}
    data = plist.get("data", plist)
    if not isinstance(data, Mapping):
        return {}
    out: dict[Any, Any] = {}
    for key, entry in data.items():
        if isinstance(entry, Mapping) and "value" in entry:
            out[key] = entry["value"]
        else:
            out[key] = entry
    return out


def iter_ubiquitous_entries(plist: Any) -> Iterator[tuple[Any, Any]]:
    yield from unwrap_ubiquitous(plist).items()


def mailbox_category_last_seen(plist: Any) -> list[dict[str, Any]]:
    """lastSeen / lastSeenDisplay per (mailbox, category). Does not guess further."""
    items: list[dict[str, Any]] = []
    for _key, value in iter_ubiquitous_entries(plist):
        if not isinstance(value, Mapping):
            continue
        category = value.get("category")
        items.append(
            {
                "mailbox": value.get("mailbox"),
                "category": None if category is None else _type_name(category),
                "categoryCode": category,
                "lastSeen": _iso(value.get("ls")),
                "lastSeenDisplay": _iso(value.get("lsd")),
            }
        )
    return items


def _as_vip_entry(key: Any, value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        # Mail keeps every address of a VIP in one list; `email` is the first.
        listed = value.get("EmailAddresses")
        emails = [item for item in listed if isinstance(item, str)] if isinstance(listed, list) else []
        email = value.get("email") or value.get("address") or value.get("EmailAddress") or next(iter(emails), None)
        name = value.get("name") or value.get("displayName") or value.get("Name")
        entry = {
            "key": key,
            "email": email if email is not None else (key if isinstance(key, str) else None),
            "name": name,
        }
        if emails:
            entry["emails"] = emails
        extra = {
            field: value[field]
            for field in value
            if field not in {"email", "address", "EmailAddress", "EmailAddresses", "name", "displayName", "Name"}
        }
        if extra:
            entry["raw"] = extra
        return entry
    if isinstance(value, str):
        looks_like_email = "@" in value
        key_is_email = isinstance(key, str) and "@" in key
        return {
            "key": key,
            "email": key if key_is_email else (value if looks_like_email else key),
            "name": value if key_is_email or not looks_like_email else None,
        }
    return {"key": key, "email": key if isinstance(key, str) else None, "name": value}


def decode_vips(plist: Any) -> dict[str, Any]:
    """Empty VIP dict (reference Mac) and populated forms both decode."""
    if plist is None or plist == {} or plist == []:
        return {"vips": [], "count": 0}
    if isinstance(plist, list):
        vips = [_as_vip_entry(item.get("email") if isinstance(item, Mapping) else None, item) for item in plist]
        return {"vips": vips, "count": len(vips)}
    mapping = unwrap_ubiquitous(plist) if isinstance(plist, Mapping) else {}
    vips = [_as_vip_entry(key, value) for key, value in mapping.items()]
    return {"vips": vips, "count": len(vips)}


def vip_addresses() -> list[str]:
    """Use the same VIP list for search and the `vips` command."""
    entries = decode_vips(read_plist_if_present(plist_path("vips")))["vips"]
    addresses = [address for entry in entries for address in entry.get("emails") or [entry.get("email")]]
    return [address for address in addresses if isinstance(address, str) and "@" in address]


def decode_vip_mailboxes(plist: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    mapping = unwrap_ubiquitous(plist) if plist else {}
    for key, value in mapping.items():
        payload = value if isinstance(value, Mapping) else {"MailboxUnreadCount": value}
        items.append(
            {
                "mailbox": key,
                "unreadCount": payload.get("MailboxUnreadCount", payload.get("unreadCount", 0)),
            }
        )
    return items


def decode_flag_mailboxes(plist: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    mapping = unwrap_ubiquitous(plist) if plist else {}
    nested = mapping.get("mailboxes")
    if isinstance(nested, Mapping):
        mapping = nested
    for key, value in mapping.items():
        payload = value if isinstance(value, Mapping) else {"MailboxUnreadCount": value}
        flag_id = None
        key_text = str(key)
        if key_text.startswith("flag-"):
            try:
                flag_id = int(key_text.split("-", 1)[1])
            except ValueError:
                flag_id = None
        items.append(
            {
                "id": flag_id,
                "key": key_text,
                "unreadCount": payload.get("MailboxUnreadCount", payload.get("unreadCount", 0)),
            }
        )
    items.sort(key=lambda item: (item["id"] is None, item["id"] or 0, item["key"]))
    return items


def _smart_mailbox_entry(node: Any, *, local: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    if not isinstance(node, Mapping):
        return None
    name = (
        node.get("MailboxName")
        or node.get("name")
        or node.get("Name")
        or node.get("smartMailboxName")
    )
    identifier = node.get("MailboxID") or node.get("uuid") or node.get("UniqueId") or node.get("id")
    criteria = (
        node.get("MailboxCriteria")
        or node.get("Criteria")
        or node.get("criteria")
        or node.get("AllCriteria")
    )
    all_must = node.get("MailboxAllCriteriaMustBeSatisfied")
    if all_must is None:
        all_must = node.get("AllCriteriaMustBeSatisfied")
    entry = {
        "id": identifier,
        "name": name,
        "allCriteriaMustBeSatisfied": all_must,
        "criteria": criteria,
        "evaluated": False,
    }
    if local and identifier is not None and identifier in local:
        entry["local"] = local[identifier]
    return entry


def decode_smart_mailboxes(synced: Any, local: Any = None) -> list[dict[str, Any]]:
    """Definitions only. MailCTL does not evaluate smart mailboxes in v1."""
    local_map: dict[Any, Any] = {}
    if isinstance(local, Mapping):
        local_map = unwrap_ubiquitous(local) if "data" in local else dict(local)
    nodes: list[Any]
    if isinstance(synced, list):
        nodes = synced
    elif isinstance(synced, Mapping):
        if "$objects" in synced or "$top" in synced:
            from .intelligence import walk_keyed_archiver

            resolved = walk_keyed_archiver(synced)
            if isinstance(resolved, list):
                nodes = resolved
            elif isinstance(resolved, Mapping):
                nodes = list(resolved.values())
            else:
                nodes = [resolved]
        else:
            payload = unwrap_ubiquitous(synced)
            if isinstance(payload, list):
                nodes = payload
            else:
                nodes = list(payload.values()) if payload else list(synced.values())
    else:
        nodes = []
    items: list[dict[str, Any]] = []
    for node in nodes:
        entry = _smart_mailbox_entry(node, local=local_map)
        if entry is not None:
            items.append(entry)
    return items


def _rule_entry(node: Any, *, synced: bool, active_map: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(node, Mapping):
        return None
    name = node.get("RuleName") or node.get("name") or node.get("Name")
    identifier = node.get("RuleId") or node.get("UniqueId") or node.get("id") or node.get("uuid") or name
    active = None
    if active_map and identifier in active_map:
        active = bool(active_map[identifier])
    elif "Enabled" in node:
        active = bool(node.get("Enabled"))
    entry = {
        "id": identifier,
        "name": name,
        "synced": synced,
        "criteria": node.get("Criteria") or node.get("criteria"),
        "actions": node.get("Actions") or node.get("actions"),
    }
    # Left out when Mail keeps no on/off state for the rule on this Mac.
    if active is not None:
        entry["active"] = active
    return entry


def decode_rules(synced: Any = None, unsynced: Any = None, active: Any = None) -> list[dict[str, Any]]:
    active_map: dict[Any, Any] = {}
    if isinstance(active, Mapping):
        active_map = unwrap_ubiquitous(active) if "data" in active else dict(active)

    def nodes_of(blob: Any) -> list[Any]:
        if blob is None:
            return []
        if isinstance(blob, list):
            return blob
        if isinstance(blob, Mapping):
            if "$objects" in blob or "$top" in blob:
                from .intelligence import walk_keyed_archiver

                resolved = walk_keyed_archiver(blob)
                if isinstance(resolved, list):
                    return resolved
                if isinstance(resolved, Mapping):
                    return list(resolved.values())
                return [resolved]
            payload = unwrap_ubiquitous(blob)
            if isinstance(payload, list):
                return payload
            return list(payload.values()) if payload else list(blob.values())
        return []

    items: list[dict[str, Any]] = []
    for node in nodes_of(synced):
        entry = _rule_entry(node, synced=True, active_map=active_map)
        if entry:
            items.append(entry)
    for node in nodes_of(unsynced):
        entry = _rule_entry(node, synced=False, active_map=active_map)
        if entry:
            items.append(entry)
    return items


def decode_remind_me_plist(plist: Any) -> dict[Any, Any]:
    return unwrap_ubiquitous(plist)


def parse_mailsignature(text: str) -> dict[str, Any]:
    headers: dict[str, str] = {}
    body = text
    if "\n\n" in text:
        head, body = text.split("\n\n", 1)
        for line in head.splitlines():
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip()] = value.strip()
    return {"headers": headers, "body": body, "name": headers.get("Name") or headers.get("name")}


def decode_signatures(
    all_signatures: Any = None,
    files: Iterable[tuple[str, str]] | None = None,
    *,
    include_body: bool = False,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    nodes: list[Any] = []
    if isinstance(all_signatures, list):
        nodes = all_signatures
    elif isinstance(all_signatures, Mapping):
        payload = unwrap_ubiquitous(all_signatures)
        if isinstance(payload.get("Signatures"), list):
            nodes = payload["Signatures"]
        elif isinstance(payload.get("signatures"), list):
            nodes = payload["signatures"]
        else:
            nodes = [{"id": key, **(value if isinstance(value, Mapping) else {"name": value})} for key, value in payload.items()]
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        identifier = str(
            node.get("SignatureUniqueId")
            or node.get("UniqueId")
            or node.get("id")
            or node.get("uuid")
            or node.get("key")
            or ""
        )
        name = node.get("SignatureName") or node.get("name") or node.get("Name")
        accounts = node.get("Accounts") or node.get("accounts")
        entry = {"id": identifier or None, "name": name, "accounts": accounts}
        if include_body and node.get("body") is not None:
            entry["body"] = node.get("body")
        items.append(entry)
        if identifier:
            seen.add(identifier)
    for filename, text in files or []:
        parsed = parse_mailsignature(text)
        stem = Path(filename).stem
        entry = {
            "id": stem,
            "name": parsed.get("name") or stem,
            "file": filename,
        }
        if include_body:
            entry["body"] = parsed.get("body")
        if stem in seen:
            for existing in items:
                if existing.get("id") == stem:
                    if include_body:
                        existing["body"] = parsed.get("body")
                    existing.setdefault("file", filename)
                    break
        else:
            items.append(entry)
    return items


def biome_schema_status(root: Path | str | None) -> str:
    """Do not decode Biome. Report present/not_decoded when the directory exists."""
    if root is None:
        return BIOME_ABSENT
    path = Path(root)
    candidates = (
        path / "BiomeStream" / "mailIntelligence",
        path / "MailData" / "BiomeStream" / "mailIntelligence",
    )
    for candidate in candidates:
        if candidate.is_dir():
            return BIOME_PRESENT
    return BIOME_ABSENT


def read_mail_prefs(path: Path | str | None = None) -> dict[str, Any]:
    """Read selected com.apple.mail prefs. Never defaults write."""
    if path is None:
        home = Path.home()
        candidates = (
            home / "Library/Containers/com.apple.mail/Data/Library/Preferences/com.apple.mail.plist",
            home / "Library/Preferences/com.apple.mail.plist",
        )
    else:
        candidates = (Path(path),)
    for candidate in candidates:
        # These only add names to the flag colours. A process without Full
        # Disk Access cannot read Mail's container, and loses the names, not
        # the command.
        try:
            blob = read_plist_if_present(candidate)
        except OSError:
            continue
        if not isinstance(blob, Mapping):
            continue
        return {key: blob.get(key) for key in MAIL_PREF_KEYS if key in blob}
    return {}


def apply_flag_names(flags: list[dict[str, Any]], prefs: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Attach FlagNames from prefs only. Do not invent a palette."""
    names = None
    if prefs:
        names = prefs.get("FlagNames")
    if not isinstance(names, Mapping):
        return flags
    out = []
    for item in flags:
        copy = dict(item)
        flag_id = copy.get("id")
        name = None
        if flag_id is not None and flag_id in names:
            name = names[flag_id]
        elif copy.get("key") in names:
            name = names[copy["key"]]
        elif flag_id is not None and str(flag_id) in names:
            name = names[str(flag_id)]
        if name is not None:
            copy["name"] = name
            copy["nameSource"] = "prefs"
        out.append(copy)
    return out
