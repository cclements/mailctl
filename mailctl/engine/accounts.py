"""Accounts4.sqlite reader, mailbox roles, heuristic fallback."""

from __future__ import annotations

import plistlib
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ..paths import accounts_db_path as default_accounts_db
from ..paths import mail_root as default_mail_root
from .errors import UsageError
from .folder_names import ENGLISH, fold, languages_of, role_for
from .locator import mbox_path, parse_mailbox_url
from .store import connect_readonly

MAIL_STORE_TYPES = frozenset(
    {
        "com.apple.account.IMAP",
        "com.apple.account.IMAPMail",
        "com.apple.account.Exchange",
        "com.apple.account.OnMyDevice",
        "com.apple.account.POP",
    }
)

# The names Mail saves for an account's special mailboxes. The inbox has one on
# Exchange only, where the server names it in the mailbox's language.
ROLE_KEYS = {
    "InboxMailboxName": "inbox",
    "DraftsMailboxName": "drafts",
    "SentMessagesMailboxName": "sent",
    "JunkMailboxName": "junk",
    "TrashMailboxName": "trash",
    "ArchiveMailboxName": "archive",
    "OutboxMailboxName": "outbox",
}

# Folders a server keeps its special mailboxes in: Gmail's `[Gmail]`
# (`[Google Mail]` in the UK and Germany), and `INBOX` on servers that put
# every folder under it. A mailbox one level below one of these can have a
# role; one below a user's own folder, like `Projects/Inbox`, cannot.
SERVER_NAMESPACES = frozenset({"[gmail]", "[google mail]", "inbox"})


def unarchive_keyed(data: bytes | Any) -> Any:
    """Decode an NSKeyedArchiver plist without Foundation."""
    if data is None:
        return None
    if isinstance(data, (dict, list, str, int, float, bool)):
        root = data
    else:
        blob = bytes(data)
        try:
            root = plistlib.loads(blob)
        except Exception:
            try:
                return blob.decode("utf-8")
            except Exception:
                return None
    if not isinstance(root, dict) or "$objects" not in root:
        return root
    objects = list(root.get("$objects") or [])
    top = root.get("$top") or {}

    def resolve(obj: Any, seen: frozenset[int] | None = None) -> Any:
        seen_set = seen or frozenset()
        if isinstance(obj, plistlib.UID):
            idx = int(obj)
            if idx in seen_set or idx < 0 or idx >= len(objects):
                return None
            return resolve(objects[idx], seen_set | {idx})
        if obj == "$null":
            return None
        if isinstance(obj, dict):
            if "NS.keys" in obj and "NS.objects" in obj:
                keys = [resolve(item, seen_set) for item in obj["NS.keys"]]
                vals = [resolve(item, seen_set) for item in obj["NS.objects"]]
                return {key: val for key, val in zip(keys, vals)}
            if "NS.objects" in obj:
                return [resolve(item, seen_set) for item in obj["NS.objects"]]
            if "NS.string" in obj:
                return resolve(obj["NS.string"], seen_set)
            if "NS.bytes" in obj:
                return obj["NS.bytes"]
            result = {}
            for key, val in obj.items():
                if str(key).startswith("$"):
                    continue
                result[key] = resolve(val, seen_set)
            return result
        if isinstance(obj, list):
            return [resolve(item, seen_set) for item in obj]
        return obj

    if "root" in top:
        return resolve(top["root"])
    return {key: resolve(val) for key, val in top.items()}


@dataclass
class Account:
    id: str
    name: str
    type: str
    addresses: list[str] = field(default_factory=list)
    roles: dict[str, str] = field(default_factory=dict)
    role_source: str = "heuristic"
    disk_root: str | None = None
    gmail_label_stores: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
    parent_id: str | None = None
    parent_name: str | None = None
    parent_type: str | None = None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "addresses": list(self.addresses),
            "specialMailboxes": dict(self.roles),
            "diskRoot": self.disk_root,
            "roleSource": self.role_source,
            "gmailLabelStores": self.gmail_label_stores,
        }
        if self.parent_id:
            payload["parent"] = {
                "id": self.parent_id,
                "name": self.parent_name,
                "type": self.parent_type,
            }
        return payload


@dataclass
class Mailbox:
    id: int
    url: str
    name: str
    path: str
    account_id: str
    role: str | None
    role_source: str
    total_count: int = 0
    unread_count: int = 0
    deleted_count: int = 0
    unseen_count: int = 0
    info: dict[str, Any] | None = None
    # Further roles the mailbox answers to: Gmail's All Mail, when Accounts4
    # names it as the archive, is `all-mail` and also `archive`.
    other_roles: tuple[str, ...] = ()

    def has_role(self, role: str) -> bool:
        return self.role == role or role in self.other_roles

    def to_json(self, *, tree: bool = False) -> dict[str, Any]:
        payload = {
            "id": self.id,
            "url": self.url,
            "name": self.name,
            "path": self.path,
            "role": self.role,
            "account": self.account_id,
            "roleSource": self.role_source,
            "counts": {
                "total": self.total_count,
                "unread": self.unread_count,
                "deleted": self.deleted_count,
                "unseen": self.unseen_count,
            },
        }
        if tree and self.info:
            payload["info"] = self.info
        return payload


def _can_have_role(path: str) -> bool:
    """A top-level mailbox, or one directly inside a server namespace."""
    parts = _norm(path).strip("/").split("/")
    return len(parts) == 1 or (len(parts) == 2 and parts[0] in SERVER_NAMESPACES)


def _name_candidates(path: str, name: str) -> set[str]:
    """The names a mailbox goes by, or none when it sits where no special mailbox can."""
    return {path.strip("/").split("/")[-1], name} if _can_have_role(path) else set()


def heuristic_role(path: str, name: str) -> str | None:
    """The role a mailbox's English name suggests, when Accounts4 does not give one."""
    return role_for(_name_candidates(path, name), ENGLISH)


def _guess_roles(boxes: list[Mailbox]) -> None:
    """Give one account's mailboxes the roles Accounts4 left out, by name.

    Only Exchange translates its folders; on IMAP the inbox is always `INBOX`,
    so a `Posteingang` there is a folder someone made. On Exchange an inbox
    called `Postvak IN` means the account is Dutch, so `Archiveren` is its
    archive and an `Archive` beside it is only a folder. English names fill
    what Accounts4 and the account's own language leave open.
    """
    names = [{fold(name) for name in _name_candidates(box.path, box.name)} for box in boxes]
    taken: set[str] = set()
    if not boxes[0].url.lower().startswith(("imap:", "pop:", "local:")):
        taken = {role for box in boxes for role in (box.role, *box.other_roles) if role}
        for table in languages_of(set().union(*names)):
            for role, ranked in table.items():
                # One folder per role: the likeliest name the account has.
                found = (box for name in ranked for box, own in zip(boxes, names) if name in own and box.role is None)
                box = next(found, None) if role not in taken else None
                if box:
                    box.role = role
                    taken.add(role)
    for box, own in zip(boxes, names):
        role = role_for(own, ENGLISH)
        if box.role is None and role not in taken:
            box.role = role


def _looks_like_email(value: Any) -> bool:
    return isinstance(value, str) and "@" in value and " " not in value.strip()


def _collect_addresses(decoded: Any, into: list[str]) -> None:
    if _looks_like_email(decoded):
        if decoded not in into:
            into.append(decoded)
        return
    if isinstance(decoded, list):
        for item in decoded:
            _collect_addresses(item, into)
        return
    if isinstance(decoded, dict):
        for item in decoded.values():
            _collect_addresses(item, into)


def _mail_props(decoded: Any) -> dict[str, Any]:
    if not isinstance(decoded, dict):
        return {}
    mail = decoded.get("com.apple.Dataclass.Mail")
    if isinstance(mail, dict):
        return mail
    return decoded if any(key in decoded for key in ROLE_KEYS) else {}


_CHILD_ADDRESS_KEYS = ("IdentityEmailAddress", "EmailAliases", "email-address")
_PARENT_ADDRESS_KEYS = ("primaryEmail", "appleIDAliases", "EmailAliases")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _append_username(username: Any, into: list[str]) -> None:
    if _looks_like_email(username) and username not in into:
        into.append(username)


def _collect_named_addresses(decoded_props: dict[str, Any], keys: tuple[str, ...], into: list[str]) -> None:
    for key in keys:
        _collect_addresses(decoded_props.get(key), into)


def _parent_chain(start_pk: int | None, by_pk: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    seen: set[int] = set()
    pk = start_pk
    while pk and pk not in seen:
        seen.add(int(pk))
        row = by_pk.get(int(pk))
        if row is None:
            break
        chain.append(row)
        pk = row.get("parent_pk")
    return chain


def _account_name(
    description: Any,
    ident: str,
    addresses: list[str],
    decoded_props: dict[str, Any],
    parents: list[dict[str, Any]],
) -> str:
    text = (description or "").strip() if isinstance(description, str) else ""
    if text:
        return text
    for parent in parents:
        desc = parent.get("description")
        text = desc.strip() if isinstance(desc, str) else ""
        if text:
            return text
    for parent in parents:
        username = parent.get("username")
        text = username.strip() if isinstance(username, str) else ""
        if text:
            return text
    prop_maps = [decoded_props]
    for parent in parents:
        parent_props = parent.get("props")
        if isinstance(parent_props, dict):
            prop_maps.append(parent_props)
    for props in prop_maps:
        full = props.get("ACPropertyFullName")
        if isinstance(full, str) and full.strip():
            return full.strip()
    if addresses:
        return addresses[0]
    return ident


def _parent_display_name(parent: dict[str, Any]) -> str:
    desc = parent.get("description")
    if isinstance(desc, str) and desc.strip():
        return desc.strip()
    username = parent.get("username")
    if isinstance(username, str) and username.strip():
        return username.strip()
    return str(parent.get("ident") or "")


def _roles_from_dataclass(raw_dc: Any) -> tuple[dict[str, str], bool, str]:
    roles: dict[str, str] = {}
    gmail = False
    source = "heuristic"
    if not raw_dc:
        return roles, gmail, source
    mail_props = _mail_props(unarchive_keyed(raw_dc))
    if not mail_props:
        return roles, gmail, source
    for key, role in ROLE_KEYS.items():
        value = mail_props.get(key)
        if isinstance(value, str) and value:
            roles[role] = value
    if mail_props.get("HasServerDefinedAllMailMailbox") or mail_props.get("ShouldUseGmailLabelStores"):
        if "All Mail" not in " ".join(str(v) for v in mail_props.values()):
            roles.setdefault("all-mail", "[Gmail]/All Mail")
        else:
            for value in mail_props.values():
                if isinstance(value, str) and value.lower().endswith("all mail"):
                    roles["all-mail"] = value
    gmail = bool(mail_props.get("ShouldUseGmailLabelStores"))
    if mail_props.get("HasServerDefinedAllMailMailbox") and "all-mail" not in roles:
        roles["all-mail"] = "[Gmail]/All Mail"
    if roles:
        source = "accounts"
    return roles, gmail, source


def load_accounts_db(
    path: Path | str | None = None,
    *,
    wanted_ids: set[str] | None = None,
) -> tuple[list[Account], list[str]]:
    warnings: list[str] = []
    db_path = Path(path) if path is not None else default_accounts_db()
    if not db_path.exists():
        return [], ["accounts_unreadable"]
    try:
        conn = connect_readonly(db_path)
    except sqlite3.Error:
        return [], ["accounts_unreadable"]
    accounts: list[Account] = []
    try:
        columns = _table_columns(conn, "ZACCOUNT")
        parent_sql = "a.ZPARENTACCOUNT AS parent_pk" if "ZPARENTACCOUNT" in columns else "NULL AS parent_pk"
        rows = conn.execute(
            f"""
            SELECT a.Z_PK AS pk,
                   a.ZIDENTIFIER AS identifier,
                   a.ZACCOUNTDESCRIPTION AS description,
                   a.ZUSERNAME AS username,
                   a.ZDATACLASSPROPERTIES AS dataclass,
                   {parent_sql},
                   t.ZIDENTIFIER AS type_id
            FROM ZACCOUNT a
            LEFT JOIN ZACCOUNTTYPE t ON t.Z_PK = a.ZACCOUNTTYPE
            """
        ).fetchall()
        props_by_owner: dict[int, dict[str, Any]] = {}
        try:
            # Some Macs keep property rows whose account was deleted (ZOWNER is NULL); skip them.
            for prop in conn.execute(
                "SELECT ZOWNER, ZKEY, ZVALUE FROM ZACCOUNTPROPERTY WHERE ZOWNER IS NOT NULL"
            ):
                props_by_owner.setdefault(int(prop["ZOWNER"]), {})[str(prop["ZKEY"])] = prop["ZVALUE"]
        except sqlite3.Error:
            warnings.append("accounts_properties_unreadable")
        raw_by_pk: dict[int, dict[str, Any]] = {}
        raw_rows: list[dict[str, Any]] = []
        for row in rows:
            ident = row["identifier"]
            if not ident:
                continue
            pk = int(row["pk"])
            parent_pk = row["parent_pk"]
            item = {
                "pk": pk,
                "ident": ident,
                "description": row["description"],
                "username": row["username"],
                "dataclass": row["dataclass"],
                "type_id": row["type_id"] or "unknown",
                "parent_pk": int(parent_pk) if parent_pk else None,
                "props": {key: unarchive_keyed(val) for key, val in props_by_owner.get(pk, {}).items()},
            }
            raw_by_pk[pk] = item
            raw_rows.append(item)
        for item in raw_rows:
            parents = _parent_chain(item["parent_pk"], raw_by_pk)
            addresses: list[str] = []
            _collect_named_addresses(item["props"], _CHILD_ADDRESS_KEYS, addresses)
            _append_username(item["username"], addresses)
            if not addresses:
                for parent in parents:
                    _append_username(parent.get("username"), addresses)
                    _collect_named_addresses(parent.get("props") or {}, _PARENT_ADDRESS_KEYS, addresses)
                    if addresses:
                        break
            name = _account_name(item["description"], item["ident"], addresses, item["props"], parents)
            roles, gmail, source = _roles_from_dataclass(item["dataclass"])
            parent = parents[0] if parents else None
            accounts.append(
                Account(
                    id=item["ident"],
                    name=name,
                    type=item["type_id"],
                    addresses=addresses,
                    roles=roles,
                    role_source=source,
                    gmail_label_stores=gmail,
                    parent_id=parent["ident"] if parent else None,
                    parent_name=_parent_display_name(parent) if parent else None,
                    parent_type=parent["type_id"] if parent else None,
                )
            )
    except sqlite3.Error:
        warnings.append("accounts_unreadable")
        conn.close()
        return [], warnings
    conn.close()
    if wanted_ids is not None:
        wanted_upper = {item.upper() for item in wanted_ids}
        accounts = [item for item in accounts if item.id.upper() in wanted_upper]
    return accounts, warnings


def _mailbox_info(root: Path, url: str) -> dict[str, Any] | None:
    try:
        info = mbox_path(root, url) / "Info.plist"
        if not info.is_file():
            return None
        data = plistlib.loads(info.read_bytes())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    keep = {}
    for key in ("MailboxID", "MailboxName"):
        if key in data:
            keep[key] = data[key]
    return keep or None


def load_mailboxes(
    store: Any,
    accounts: list[Account],
    *,
    mail_root: Path | None = None,
    include_info: bool = False,
) -> list[Mailbox]:
    root = Path(mail_root) if mail_root is not None else default_mail_root()
    by_id = {account.id.upper(): account for account in accounts}
    rows = store.execute(
        "SELECT ROWID AS id, url, total_count, unread_count, deleted_count, unseen_count FROM mailboxes"
    ).fetchall()
    mailboxes: list[Mailbox] = []
    for row in rows:
        parsed = parse_mailbox_url(row["url"])
        account = by_id.get(parsed.account.upper())
        path = parsed.path
        name = parsed.name
        info = _mailbox_info(root, row["url"]) if include_info else None
        if info and info.get("MailboxName"):
            name = str(info["MailboxName"])
        roles = _roles_from_account(account, path, name) if account else []
        role = roles[0] if roles else None
        source = account.role_source if role and account else "heuristic"
        mailbox = Mailbox(
            id=int(row["id"]),
            url=row["url"],
            name=name,
            path=path,
            account_id=parsed.account,
            role=role,
            role_source=source,
            total_count=int(row["total_count"] or 0),
            unread_count=int(row["unread_count"] or 0),
            deleted_count=int(row["deleted_count"] or 0),
            unseen_count=int(row["unseen_count"] or 0),
            info=info,
            other_roles=tuple(roles[1:]),
        )
        mailboxes.append(mailbox)
    by_account: dict[str, list[Mailbox]] = {}
    for box in mailboxes:
        by_account.setdefault(box.account_id.upper(), []).append(box)
    for ident, boxes in by_account.items():
        _guess_roles(boxes)
        # Gmail archives into All Mail, so it answers to `archive` too, unless
        # Accounts4 names some other archive mailbox.
        account = by_id.get(ident)
        if not (account and account.roles.get("archive")):
            for box in boxes:
                if box.role == "all-mail" and "archive" not in box.other_roles:
                    box.other_roles = (*box.other_roles, "archive")
    return mailboxes


def _norm(value: str) -> str:
    return value.strip().lower().replace("\\", "/")


def _roles_from_account(account: Account, path: str, name: str) -> list[str]:
    """Every role Accounts4 gives this mailbox, the one to show first.

    Accounts4 names a mailbox by its full path, or by its name alone when it
    is top level or inside a server namespace (`Sent Mail` for
    `[Gmail]/Sent Mail`). Gmail's All Mail can be both `all-mail` and
    `archive`; it shows as `all-mail`.
    """
    path_n = _norm(path).strip("/")
    leaf_names = {path_n.split("/")[-1], _norm(name)} if _can_have_role(path) else set()
    roles = [
        role
        for role, mapped in account.roles.items()
        if _norm(mapped).strip("/") == path_n or _norm(mapped) in leaf_names
    ]
    if "all-mail" in roles:
        roles.remove("all-mail")
        roles.insert(0, "all-mail")
    return roles


def discover_account_ids(store: Any, mail_root: Path | str | None = None) -> set[str]:
    ids: set[str] = set()
    root = Path(mail_root) if mail_root is not None else default_mail_root()
    try:
        for row in store.execute("SELECT url FROM mailboxes").fetchall():
            parsed = parse_mailbox_url(row["url"])
            if parsed.account:
                ids.add(parsed.account)
    except Exception:
        pass
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and child.name not in {"MailData"} and len(child.name) >= 8:
                ids.add(child.name)
    return ids


def attach_disk_roots(accounts: list[Account], mail_root: Path) -> None:
    for account in accounts:
        disk = mail_root / account.id
        if disk.is_dir():
            account.disk_root = str(disk)


def apply_heuristic_account_roles(accounts: list[Account], mailboxes: list[Mailbox]) -> None:
    """Fill the special mailboxes Accounts4 leaves out from mailbox / on-disk folder names.

    Accounts4 often names a few roles and leaves the rest to the server
    (`HasServerDefinedArchiveMailbox`); a role it does name always wins.
    """
    boxes_by_account: dict[str, list[Mailbox]] = {}
    for box in mailboxes:
        boxes_by_account.setdefault(box.account_id.upper(), []).append(box)
    for account in accounts:
        filled = dict(account.roles)
        for box in boxes_by_account.get(account.id.upper(), []):
            for role in (box.role, *box.other_roles):
                if role:
                    filled.setdefault(role, box.path or box.name)
        if account.disk_root:
            root = Path(account.disk_root)
            if root.is_dir():
                try:
                    children = list(root.iterdir())
                except OSError:
                    children = []
                for child in children:
                    name = child.name
                    if name.endswith(".mbox"):
                        name = name[: -len(".mbox")]
                    role = heuristic_role(name, name)
                    if role:
                        filled.setdefault(role, name)
        account.roles = filled


def ensure_missing_accounts(ids: set[str], accounts: list[Account], mail_root: Path) -> list[Account]:
    have = {item.id.upper() for item in accounts}
    extras: list[Account] = []
    for ident in sorted(ids):
        if ident.upper() in have:
            continue
        extras.append(
            Account(
                id=ident,
                name=ident,
                type="unknown",
                role_source="heuristic",
                disk_root=str(mail_root / ident) if (mail_root / ident).is_dir() else None,
            )
        )
    return extras


def load_directory(
    store: Any,
    *,
    accounts_db: Path | str | None = None,
    mail_root: Path | str | None = None,
    include_info: bool = False,
) -> tuple[list[Account], list[Mailbox], list[str]]:
    root = Path(mail_root) if mail_root is not None else default_mail_root()
    wanted = discover_account_ids(store, root)
    accounts, warnings = load_accounts_db(accounts_db, wanted_ids=wanted or None)
    if not accounts and wanted:
        warnings.append("accounts_unreadable" if "accounts_unreadable" not in warnings else "roleSource:heuristic")
        accounts = [Account(id=ident, name=ident, type="unknown") for ident in sorted(wanted)]
    attach_disk_roots(accounts, root)
    accounts.extend(ensure_missing_accounts(wanted, accounts, root))
    mailboxes = load_mailboxes(store, accounts, mail_root=root, include_info=include_info)
    apply_heuristic_account_roles(accounts, mailboxes)
    # An account with a `[Gmail]` mailbox (`[Google Mail]` in the UK and
    # Germany) keeps its mailboxes as Gmail labels, even when Accounts4 does
    # not say so. Mail stores the URL percent-encoded (`%5BGmail%5D`), so
    # decode it before looking.
    by_id = {account.id.upper(): account for account in accounts}
    for box in mailboxes:
        url = unquote(box.url or "").lower()
        if "/[gmail]" not in url and "/[google mail]" not in url:
            continue
        account = by_id.get(url.split("://", 1)[-1].split("/", 1)[0].upper())
        if account is not None:
            account.gmail_label_stores = True
    if all(box.role_source == "heuristic" for box in mailboxes if box.role):
        if (
            not any(account.role_source == "accounts" for account in accounts)
            and "accounts_unreadable" not in warnings
            and not Path(accounts_db or default_accounts_db()).exists()
        ):
            warnings.append("roleSource:heuristic")
    return accounts, mailboxes, warnings


def match_account(accounts: list[Account], token: str) -> Account | None:
    """The one account a name, id, or address names: exact matches first, then partial.

    A mail account wins over the parent it shares a name with (iCloud's IMAP
    account over the Apple Account). Two mail accounts that both match, like
    two Gmail accounts Internet Accounts named `Google`, are refused rather
    than one picked.
    """
    needle = token.strip().lower()
    if not needle:
        return None

    def store_rank(account: Account) -> int:
        return 1 if account.type in MAIL_STORE_TYPES else 0

    def only(found: list[Account]) -> Account:
        best = max(store_rank(account) for account in found)
        tied = [account for account in found if store_rank(account) == best]
        if len(tied) > 1:
            named = ", ".join(
                f"{account.id} ({account.addresses[0]})" if account.addresses else account.id
                for account in tied
            )
            raise UsageError(
                f"{token} names more than one account: {named}. Give the account's id instead.",
                code="account_ambiguous",
            )
        return tied[0]

    exact: list[Account] = []
    for account in accounts:
        if account.id.lower() == needle or account.name.lower() == needle:
            exact.append(account)
        elif any(addr.lower() == needle for addr in account.addresses):
            exact.append(account)
    if exact:
        return only(exact)
    partial: list[Account] = []
    for account in accounts:
        if needle in account.name.lower() or needle in account.id.lower():
            partial.append(account)
        elif any(needle in addr.lower() for addr in account.addresses):
            partial.append(account)
    if partial:
        return only(partial)
    return None


def match_mailboxes(mailboxes: list[Mailbox], token: str, *, account_id: str | None = None) -> list[Mailbox]:
    """Mailboxes a token names: an id, a whole URL, a role, a path or name, then part of one."""
    needle = token.strip()
    if not needle:
        return []
    scoped = [box for box in mailboxes if account_id is None or box.account_id.lower() == account_id.lower()]
    if needle.isdigit():
        matches = [box for box in scoped if box.id == int(needle)]
        if matches:
            return matches
    lowered = needle.lower()
    exact_url = [box for box in scoped if box.url.lower() == lowered]
    if exact_url:
        return exact_url
    exact_role = [box for box in scoped if box.has_role(lowered)]
    if exact_role:
        return exact_role
    exact_path = [box for box in scoped if box.path.lower() == lowered or box.name.lower() == lowered]
    if exact_path:
        return exact_path
    # Not the URL: its scheme, account UUID and `%20` would match unrelated mailboxes.
    return [box for box in scoped if lowered in box.path.lower() or lowered in box.name.lower()]


def inbox_warnings(accounts: list[Account], mailboxes: list[Mailbox], account_id: str | None = None) -> list[str]:
    """`inbox_unknown:<account>` for each mail account with no recognized inbox.

    Without it, a list of inboxes would leave that account out and look complete.
    """
    with_mail = {box.account_id.upper() for box in mailboxes}
    with_inbox = {box.account_id.upper() for box in mailboxes if box.has_role("inbox")}
    return [
        f"inbox_unknown:{account.name}"
        for account in accounts
        if account.type in MAIL_STORE_TYPES - {"com.apple.account.OnMyDevice"}
        and (account_id is None or account.id.upper() == account_id.upper())
        and account.id.upper() in with_mail - with_inbox
    ]


def unknown_mailbox(token: str, account: Account | None = None) -> UsageError:
    """The error for a mailbox name or role that matches nothing."""
    where = f" in {account.name}" if account else ""
    listing = f"mailctl mailboxes --account {account.id}" if account else "mailctl mailboxes"
    return UsageError(f"unknown mailbox{where}: {token}. `{listing}` lists the names to use.")


def mailbox_tree(mailboxes: list[Mailbox]) -> list[dict[str, Any]]:
    nodes: dict[tuple[str, str], dict[str, Any]] = {}
    roots: list[dict[str, Any]] = []
    by_path: dict[tuple[str, str], Mailbox] = {(box.account_id, box.path): box for box in mailboxes}

    def node_for(account_id: str, path: str) -> dict[str, Any]:
        key = (account_id, path)
        if key in nodes:
            return nodes[key]
        box = by_path.get(key)
        name = path.split("/")[-1] if path else account_id
        payload = {
            "account": account_id,
            "path": path,
            "name": box.name if box else name,
            "mailbox": box.to_json(tree=True) if box else None,
            "children": [],
        }
        nodes[key] = payload
        if "/" not in path:
            parent_path = ""
        else:
            parent_path = path.rsplit("/", 1)[0]
        if path == "":
            roots.append(payload)
            return payload
        parent = node_for(account_id, parent_path)
        if path:
            parent["children"].append(payload)
        else:
            roots.append(payload)
        return payload

    for box in sorted(mailboxes, key=lambda item: (item.account_id, item.path)):
        node_for(box.account_id, box.path)
    # Top-level children hang off path="" nodes created as parents.
    account_roots = [node for key, node in nodes.items() if key[1] == ""]
    if account_roots:
        return account_roots
    return roots
