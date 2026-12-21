"""Read-only category and intelligence commands."""

from __future__ import annotations

import argparse
import sqlite3
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Iterable

from .categories import (
    build_category_counts_sql,
    build_category_list_sql,
    build_category_match_count_sql,
    category_from_row,
    clamp_limit,
    primary_reason,
    rollup_counts,
)
from .dates import parse_since
from .emlx import parse_emlx_path
from .errors import EngineError, UsageError
from .hosted import command_parser, common_list_parser, list_envelope, parse_known as _parse, positive_int
from .intelligence import (
    decode_generated_summary,
    epoch_to_iso,
    follow_up_sql_predicate,
    follow_up_window,
    high_impact_sql_predicate,
    join_remind_me,
    read_later_sql_predicate,
    remind_me_hash_sql,
    send_later_sql_predicate,
    urgent_sql_predicate,
)
from .plists import (
    apply_flag_names,
    biome_schema_status,
    decode_flag_mailboxes,
    decode_remind_me_plist,
    decode_rules,
    decode_signatures,
    decode_smart_mailboxes,
    decode_vips,
    decode_vip_mailboxes,
    mailbox_category_last_seen,
    mail_data_dir,
    plist_path,
    read_mail_prefs,
    read_plist_if_present,
)
from .registry import register
from ..paths import mail_root as _mail_root
from .accounts import inbox_warnings, load_directory, match_account, match_mailboxes, unknown_mailbox
from .locator import locate_emlx
from .rows import message_row, thread_row
from .store import EnvelopeStore, open_store as _open_store
from .commands_reads import ReadContext, _labels_for, _serialize_messages
from .unsubscribe import decode_unsubscribe_decisions, unsubscribe_info

CATEGORY_VIEWS = frozenset(
    {"inbox", "primary", "transactions", "updates", "promotions", "uncategorized", "all"}
)


def _store_execute(store: EnvelopeStore, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in store.execute(sql, tuple(params))]


def _execute_optional(store: EnvelopeStore, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """Rows, or none when this store lacks an optional table or column the query names."""
    try:
        return _store_execute(store, sql, params)
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "no such column" in message or "no such table" in message:
            return []
        raise


def _ids_for_role(mailboxes: list[Any], role: str) -> list[Any]:
    return [box.id for box in mailboxes if box.role == role]


def _since_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(parse_since(value))
    except Exception as exc:
        raise UsageError(f"invalid --since value: {value!r}") from exc


def _serialize_message(ctx: ReadContext, row: dict[str, Any], *, fields: str = "standard") -> dict[str, Any]:
    mailbox = ctx.by_id.get(row.get("mailbox"))
    payload = message_row(
        row,
        fields=fields,
        mailbox=mailbox.to_json() if mailbox else None,
        labels=[box.to_json() for box in _labels_for(ctx, [row["id"]])[row["id"]]],
    )
    reason = primary_reason(row.get("model_category"), row.get("is_urgent"))
    if reason:
        payload["primaryReason"] = reason
    follow = follow_up_window(row.get("follow_up_start_date"), row.get("follow_up_end_date"))
    if follow:
        payload["followUp"] = follow
    return payload


def _group_threads(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[Any, list[dict[str, Any]]] = {}
    for message in messages:
        groups.setdefault(message.get("conversationId"), []).append(message)
    return [thread_row(key, items) for key, items in groups.items()]


def _scope(args: argparse.Namespace, category: str | None) -> dict[str, Any]:
    return {
        "account": getattr(args, "account", None),
        "mailbox": getattr(args, "mailbox", None),
        "allMailboxes": bool(getattr(args, "all_mailboxes", False)),
        "unread": bool(getattr(args, "unread", False)),
        "threads": bool(getattr(args, "threads", False)),
        "since": getattr(args, "since", None),
        "category": category,
        "sort": getattr(args, "sort", "received"),
        "fields": getattr(args, "fields", "standard"),
    }


def _resolve_scope(
    args: argparse.Namespace,
    accounts: list[Any],
    mailboxes: list[Any],
    *,
    inbox_default: bool,
) -> tuple[list[Any], list[Any] | None]:
    scoped = list(mailboxes)
    account = None
    if args.account:
        account = match_account(accounts, args.account)
        if account is None:
            # Silently dropping the filter would answer with another account's
            # mail, which reads as a correct result. Refuse, as `recent` does.
            raise UsageError(f"unknown account: {args.account}")
        scoped = [box for box in scoped if box.account_id.lower() == account.id.lower()]
    if args.mailbox:
        matched = match_mailboxes(scoped, args.mailbox, account_id=account.id if account else None)
        if not matched:
            raise unknown_mailbox(args.mailbox, account)
        return [box.id for box in scoped if box.role == "inbox"], [box.id for box in matched]
    inbox_ids = _ids_for_role(scoped, "inbox")
    if account and (args.all_mailboxes or not inbox_default):
        return inbox_ids, [box.id for box in scoped]
    return inbox_ids, None


def _inbox_scope_warnings(
    args: argparse.Namespace, accounts: list[Any], mailboxes: list[Any], *, inbox_default: bool
) -> list[str]:
    """Accounts a list of inboxes leaves out, when inboxes are what it lists."""
    named_inbox = (args.mailbox or "").strip().lower() == "inbox"
    if not named_inbox and (args.mailbox or args.all_mailboxes or not inbox_default):
        return []
    account = match_account(accounts, args.account) if args.account else None
    return inbox_warnings(accounts, mailboxes, account.id if account else None)


def _list_sql_view(
    argv: list[str],
    *,
    view: str,
    extra_predicate: str | None = None,
    extra_params: list[Any] | None = None,
    inbox_default: bool = True,
) -> dict[str, Any]:
    args = _parse(common_list_parser(view), argv)
    if view == "inbox":
        category = args.category or "all"
    elif view in CATEGORY_VIEWS:
        category = view
    else:
        category = "all"
    sql_view = category if view in CATEGORY_VIEWS or view == "inbox" else "all"
    limit = clamp_limit(args.limit)
    offset = max(0, int(args.offset or 0))
    with _open_store() as store:
        accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        inbox_ids, mailbox_ids = _resolve_scope(args, accounts, mailboxes, inbox_default=inbox_default)
        all_mailboxes = bool(args.all_mailboxes) or (not inbox_default and mailbox_ids is None and not args.mailbox)
        _warnings.extend(_inbox_scope_warnings(args, accounts, mailboxes, inbox_default=inbox_default))
        sql, params = build_category_list_sql(
            view=sql_view,
            inbox_ids=inbox_ids,
            all_mailboxes=all_mailboxes,
            unread=bool(args.unread),
            since_epoch=_since_epoch(args.since),
            sort=args.sort,
            limit=limit,
            offset=offset,
            mailbox_ids=mailbox_ids,
            extra_predicate=extra_predicate,
            extra_params=extra_params,
            schema=store.schema,
            threads=args.threads,
            fields=args.fields,
        )
        rows = _execute_optional(store, sql, params)
        ctx = ReadContext(store, accounts, mailboxes, _warnings)
        serialized = _serialize_messages(ctx, rows, fields=args.fields)
        for row, item in zip(rows, serialized):
            reason = primary_reason(row.get("model_category"), row.get("is_urgent"))
            if reason and category in {"primary", "all"}:
                item["primaryReason"] = reason
            follow = follow_up_window(row.get("follow_up_start_date"), row.get("follow_up_end_date"))
            if follow:
                item["followUp"] = follow
        key = "threads" if args.threads else "messages"
        items: list[Any] = _group_threads(serialized) if args.threads else serialized
        count_sql, count_params = build_category_match_count_sql(
            view=sql_view,
            inbox_ids=inbox_ids,
            all_mailboxes=all_mailboxes,
            unread=bool(args.unread),
            since_epoch=_since_epoch(args.since),
            mailbox_ids=mailbox_ids,
            extra_predicate=extra_predicate,
            extra_params=extra_params,
            schema=store.schema,
            threads=args.threads,
        )
        counted = _execute_optional(store, count_sql, count_params)
        meta = store.meta()
        meta["countSemantics"] = "matching_threads" if args.threads else "matching_messages"
        return list_envelope(
            items=items,
            key=key,
            offset=offset,
            limit=limit,
            scope=_scope(args, category),
            meta=meta,
            count=int(counted[0]["n"]) if counted else len(items),
            warnings=_warnings or None,
        )


def _id_parser(command: str, *, lists: bool) -> argparse.ArgumentParser:
    """One message by id. `summaries` lists instead when no id is given; the
    paging flags are accepted either way, and shown only where they do something."""
    parser = command_parser(command)
    shown = (lambda text: text) if lists else (lambda text: argparse.SUPPRESS)
    parser.add_argument("id", nargs="?", help="Message id from any list, mid:<Message-ID>, or gid:<id>")
    parser.add_argument("--limit", type=positive_int("--limit"), default=50, metavar="N", help=shown("Rows to return (default 50, at most 500)"))
    parser.add_argument("--offset", type=positive_int("--offset"), default=0, metavar="N", help=shown("Skip this many rows, to page through the list"))
    parser.add_argument("--account", help=shown("Only this account: its name, id, or address"))
    return parser


def _lookup_message(store: Any, identifier: str) -> dict[str, Any] | None:
    token = identifier
    if token.startswith("mid:"):
        extra = "message_global_data.message_id_header = ?"
        bind: tuple[Any, ...] = (token[4:],)
    elif token.startswith("gid:"):
        extra = "messages.global_message_id = ?"
        bind = (token[4:],)
    else:
        extra = "messages.ROWID = ?"
        bind = (token,)
    # Rebuild a one-row lookup with the same select list.
    sql, params = build_category_list_sql(
        view="all",
        inbox_ids=[],
        all_mailboxes=True,
        limit=1,
        offset=0,
        extra_predicate=extra,
        extra_params=list(bind),
        schema=store.schema,
    )
    rows = _store_execute(store, sql, params)
    return rows[0] if rows else None


def _emlx_headers_for_row(store: Any, row: dict[str, Any], mailboxes: list[Any]) -> dict[str, str] | None:
    box = next((item for item in mailboxes if item.id == row.get("mailbox")), None)
    uuid = store.schema.uuid
    if box is None or not uuid:
        return None
    location = locate_emlx(store.mail_root, box.url, uuid, row.get("id"))
    if location is None:
        return None
    try:
        # List-Unsubscribe keeps its line breaks, so a folded URI reads whole.
        return parse_emlx_path(location.path).header_map(folded=("List-Unsubscribe",))
    except Exception:
        return None


@register("inbox")
def cmd_inbox(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="inbox")


@register("primary")
def cmd_primary(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="primary")


@register("transactions")
def cmd_transactions(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="transactions")


@register("updates")
def cmd_updates(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="updates")


@register("promotions")
def cmd_promotions(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="promotions")


@register("uncategorized")
def cmd_uncategorized(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="uncategorized")


@register("categories")
def cmd_categories(argv: list[str]) -> dict[str, Any]:
    parser = common_list_parser("categories")
    args = _parse(parser, argv)
    with _open_store() as store:
        accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        inbox_ids, mailbox_ids = _resolve_scope(args, accounts, mailboxes, inbox_default=True)
        _warnings.extend(_inbox_scope_warnings(args, accounts, mailboxes, inbox_default=True))
        sql, params = build_category_counts_sql(
            inbox_ids=mailbox_ids if mailbox_ids is not None else inbox_ids,
            all_mailboxes=bool(args.all_mailboxes) and mailbox_ids is None,
            unread=bool(args.unread),
            since_epoch=_since_epoch(args.since),
        )
        body = rollup_counts(_execute_optional(store, sql, params))
        last_seen = mailbox_category_last_seen(
            read_plist_if_present(plist_path("mailboxCategories", _mail_root())) or {}
        )
        payload = {
            "status": "ok",
            **body,
            "lastSeen": last_seen,
            "scope": _scope(args, None),
            "warnings": _warnings or None,
            "meta": store.meta(),
        }
        payload["meta"]["biome"] = biome_schema_status(_mail_root())
        return payload


@register("urgent")
def cmd_urgent(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="urgent", extra_predicate=urgent_sql_predicate(), inbox_default=False)


@register("high-impact")
def cmd_high_impact(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="high-impact", extra_predicate=high_impact_sql_predicate(), inbox_default=False)


@register("follow-up")
def cmd_follow_up(argv: list[str]) -> dict[str, Any]:
    return _list_sql_view(argv, view="follow-up", extra_predicate=follow_up_sql_predicate(), inbox_default=False)


@register("remind-me")
def cmd_remind_me(argv: list[str]) -> dict[str, Any]:
    parser = common_list_parser("remind-me")
    args = _parse(parser, argv)
    # Remind Me items are single messages; nothing here groups them, so
    # --threads would be reported and ignored.
    if args.threads:
        raise UsageError("remind-me does not take --threads: each Remind Me item is one message")
    limit = clamp_limit(args.limit)
    offset = max(0, int(args.offset or 0))
    with _open_store() as store:
        accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        _inbox_ids, mailbox_ids = _resolve_scope(args, accounts, mailboxes, inbox_default=False)
        plist = read_plist_if_present(plist_path("remindMe", _mail_root())) or {}
        mapping = decode_remind_me_plist(plist)
        hash_pred, hash_params = remind_me_hash_sql(mapping.keys())
        extra = f"{hash_pred} OR {read_later_sql_predicate()}" if hash_params else read_later_sql_predicate()
        extra_params = hash_params
        sql, params = build_category_list_sql(
            view="all",
            inbox_ids=[],
            all_mailboxes=True,
            mailbox_ids=mailbox_ids,
            unread=bool(args.unread),
            since_epoch=_since_epoch(args.since),
            sort=args.sort,
            limit=None,
            offset=0,
            extra_predicate=extra,
            extra_params=extra_params,
            schema=store.schema,
        )
        rows = _execute_optional(store, sql, params)
        by_hash = {row.get("message_id"): row for row in rows}
        items = join_remind_me(plist, by_hash)
        if args.account or args.mailbox or args.unread or args.since:
            items = [item for item in items if item.get("id") is not None]
        seen_ids = {item.get("id") for item in items if item.get("id") is not None}
        ctx = ReadContext(store, accounts, mailboxes, _warnings)
        for row in rows:
            if row.get("id") in seen_ids:
                continue
            if row.get("read_later_date") not in (None, 0):
                items.append(
                    {
                        "messageIdHash": row.get("message_id"),
                        "date": epoch_to_iso(row.get("read_later_date")),
                        "displayDate": epoch_to_iso(row.get("read_later_date")),
                        "messageId": None,
                        "id": row.get("id"),
                        "source": "read_later_date",
                        "message": _serialize_message(ctx, row),
                    }
                )
        for item in items:
            message = item.get("message")
            if isinstance(message, dict) and "category" not in message:
                item["message"] = _serialize_message(ctx, message, fields=args.fields)
        order = {row["id"]: i for i, row in enumerate(rows)}
        items.sort(key=lambda item: order.get(item.get("id"), len(rows)))
        sliced = items[offset : offset + limit]
        meta = store.meta()
        meta["countSemantics"] = "remindMe_union_read_later"
        return list_envelope(
            items=sliced,
            key="reminders",
            offset=offset,
            limit=limit,
            scope=_scope(args, None),
            meta=meta,
            count=len(items),
        )


@register("send-later")
def cmd_send_later(argv: list[str]) -> dict[str, Any]:
    # Parse first, so `--help` and a bad argument never need a readable store.
    _parse(common_list_parser("send-later"), argv)
    with _open_store() as store:
        _accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        predicate, extra_params = send_later_sql_predicate(mailbox_ids=_ids_for_role(mailboxes, "send-later"))
    return _list_sql_view(
        argv, view="send-later", extra_predicate=predicate, extra_params=extra_params, inbox_default=False
    )


@register("summaries")
def cmd_summaries(argv: list[str]) -> dict[str, Any]:
    args = _parse(_id_parser("summaries", lists=True), argv)
    with _open_store() as store:
        _accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        ctx = ReadContext(store, _accounts, mailboxes, _warnings)
        account_ids = ctx.ids_for_account(args.account) if args.account else None
        if args.id:
            row = _lookup_message(store, args.id)
            if row is None or (account_ids is not None and row.get("mailbox") not in account_ids):
                raise EngineError(f"message {args.id!r} was not found", code="not_found")
            blob = None
            summary_id = row.get("generated_summary")
            if summary_id is not None:
                blobs = _store_execute(
                    store,
                    "SELECT summary FROM generated_summaries WHERE ROWID = ?",
                    (summary_id,),
                )
                if blobs:
                    blob = blobs[0].get("summary")
            decoded = decode_generated_summary(blob)
            payload = _serialize_message(ctx, row)
            payload["summary"] = decoded
            payload["status"] = "ok"
            payload["meta"] = store.meta()
            return payload
        limit = clamp_limit(args.limit)
        offset = max(0, int(args.offset or 0))
        extra = "message_global_data.generated_summary IS NOT NULL"
        sql, params = build_category_list_sql(
            view="all",
            inbox_ids=[],
            all_mailboxes=True,
            mailbox_ids=account_ids,
            limit=limit,
            offset=offset,
            extra_predicate=extra,
            schema=store.schema,
        )
        rows = _store_execute(store, sql, params)
        blobs_by_id: dict[Any, Any] = {}
        summary_ids = [row.get("generated_summary") for row in rows if row.get("generated_summary") is not None]
        if summary_ids:
            marks = ", ".join("?" * len(summary_ids))
            for blob_row in _store_execute(
                store,
                f"SELECT ROWID AS id, summary FROM generated_summaries WHERE ROWID IN ({marks})",
                summary_ids,
            ):
                blobs_by_id[blob_row.get("id")] = blob_row.get("summary")
        items = []
        for row in rows:
            item = _serialize_message(ctx, row)
            item["summary"] = decode_generated_summary(blobs_by_id.get(row.get("generated_summary")))
            items.append(item)
        count_sql, count_params = build_category_match_count_sql(
            view="all",
            inbox_ids=[],
            all_mailboxes=True,
            mailbox_ids=account_ids,
            extra_predicate=extra,
            schema=store.schema,
        )
        counted = _execute_optional(store, count_sql, count_params)
        meta = store.meta()
        meta["countSemantics"] = "messages_with_generated_summary"
        return list_envelope(
            items=items,
            key="messages",
            offset=offset,
            limit=limit,
            scope={"id": None},
            meta=meta,
            count=int(counted[0]["n"]) if counted else len(items),
        )


@register("unsubscribe-info")
def cmd_unsubscribe_info(argv: list[str]) -> dict[str, Any]:
    parser = _id_parser("unsubscribe-info", lists=False)
    args = _parse(parser, argv)
    if not args.id:
        raise UsageError("unsubscribe-info requires an id")
    with _open_store() as store:
        row = _lookup_message(store, args.id)
        if row is None:
            raise EngineError(f"message {args.id!r} was not found", code="not_found")
        _accounts, mailboxes, _warnings = load_directory(store, mail_root=store.mail_root)
        decisions = decode_unsubscribe_decisions(
            read_plist_if_present(plist_path("listUnsubscribeInfo", _mail_root())) or {}
        )
        headers = _emlx_headers_for_row(store, row, mailboxes)
        # Mail keys a sender's saved answer by bare address. With no message
        # file, the address Mail stored for the row stands in. The List-Id
        # comes from the headers inside unsubscribe_info.
        sender = parseaddr(str((headers or {}).get("From") or ""))[1]
        info = unsubscribe_info(
            unsubscribe_type=row.get("unsubscribe_type"),
            headers=headers,
            decisions=decisions,
            sender=sender or row.get("sender_address"),
        )
        return {
            "status": "ok",
            "id": row.get("id"),
            "unsubscribe": info,
            "category": category_from_row(row),
            "meta": store.meta(),
        }


@register("businesses")
def cmd_businesses(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("businesses")
    parser.add_argument("--search", metavar="TEXT", help="Only rows that contain this text")
    parser.add_argument("--limit", type=positive_int("--limit"), default=50, metavar="N", help="Rows to return (default 50, at most 500)")
    parser.add_argument("--offset", type=positive_int("--offset"), default=0, metavar="N", help="Skip this many rows, to page through the list")
    args = _parse(parser, argv)
    limit = clamp_limit(args.limit)
    offset = max(0, int(args.offset or 0))
    with _open_store() as store:
        columns = [
            col
            for col in ("address_comment", "domain", "localized_brand_name", "name")
            if store.schema.has_column("businesses", col)
        ]
        sql = "SELECT * FROM businesses"
        params: list[Any] = []
        if args.search:
            needle = f"%{args.search}%"
            likes = [f"COALESCE({col}, '') LIKE ?" for col in columns]
            likes.append("CAST(ROWID AS TEXT) LIKE ?")
            sql = f"SELECT * FROM businesses WHERE {' OR '.join(likes)}"
            params = [needle] * (len(likes))
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        items = []
        for row in _execute_optional(store, sql, params):
            item = dict(row)
            item.setdefault("id", row.get("ROWID", row.get("id")))
            items.append(item)
        return list_envelope(
            items=items,
            key="businesses",
            offset=offset,
            limit=limit,
            scope={"search": args.search},
            meta=store.meta(),
        )


@register("senders")
def cmd_senders(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("senders")
    parser.add_argument("--search", metavar="TEXT", help="Only rows that contain this text")
    parser.add_argument("--limit", type=positive_int("--limit"), default=50, metavar="N", help="Rows to return (default 50, at most 500)")
    parser.add_argument("--offset", type=positive_int("--offset"), default=0, metavar="N", help="Skip this many rows, to page through the list")
    args = _parse(parser, argv)
    limit = clamp_limit(args.limit)
    offset = max(0, int(args.offset or 0))
    with _open_store() as store:
        schema = store.schema
        sql = "SELECT senders.* FROM senders"
        params: list[Any] = []
        if args.search:
            needle = f"%{args.search}%"
            clauses = []
            if schema.has_column("senders", "contact_identifier"):
                clauses.append("COALESCE(senders.contact_identifier, '') LIKE ?")
                params.append(needle)
            join = ""
            if schema.has_table("sender_addresses") and schema.has_table("addresses"):
                join = (
                    " LEFT JOIN sender_addresses sa ON sa.sender = senders.ROWID "
                    "LEFT JOIN addresses a ON a.ROWID = sa.address"
                )
                clauses.append("COALESCE(a.address, '') LIKE ?")
                clauses.append("COALESCE(a.comment, '') LIKE ?")
                params.extend([needle, needle])
            if clauses:
                sql = f"SELECT DISTINCT senders.* FROM senders{join} WHERE {' OR '.join(clauses)}"
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        items = []
        for row in _execute_optional(store, sql, params):
            item = dict(row)
            item.setdefault("id", row.get("ROWID", row.get("id")))
            item["bucket"] = row.get("bucket")
            item["userInitiated"] = row.get("user_initiated", row.get("userInitiated"))
            items.append(item)
        return list_envelope(
            items=items,
            key="senders",
            offset=offset,
            limit=limit,
            scope={"search": args.search},
            meta=store.meta(),
        )


def _plist_meta(root: Path) -> dict[str, Any]:
    return {"source": "plist", "mailRoot": str(root), "biome": biome_schema_status(root)}


@register("vips")
def cmd_vips(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("vips")
    _parse(parser, argv)
    root = _mail_root()
    vips = decode_vips(read_plist_if_present(plist_path("vips", root)) or {})
    mailboxes = decode_vip_mailboxes(read_plist_if_present(plist_path("vipMailboxes", root)) or {})
    return {
        "status": "ok",
        "count": vips["count"],
        "vips": vips["vips"],
        "vipMailboxes": mailboxes,
        "meta": _plist_meta(root),
    }


@register("flags")
def cmd_flags(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("flags")
    _parse(parser, argv)
    root = _mail_root()
    flags = decode_flag_mailboxes(read_plist_if_present(plist_path("flagMailboxes", root)) or {})
    flags = apply_flag_names(flags, read_mail_prefs())
    return {
        "status": "ok",
        "count": len(flags),
        "flags": flags,
        "meta": _plist_meta(root),
    }


@register("smart-mailboxes")
def cmd_smart_mailboxes(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("smart-mailboxes")
    _parse(parser, argv)
    root = _mail_root()
    items = decode_smart_mailboxes(
        read_plist_if_present(plist_path("syncedSmartMailboxes", root)),
        read_plist_if_present(plist_path("smartMailboxesLocal", root)),
    )
    return {
        "status": "ok",
        "count": len(items),
        "smartMailboxes": items,
        "meta": _plist_meta(root),
    }


@register("rules")
def cmd_rules(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("rules")
    _parse(parser, argv)
    root = _mail_root()
    items = decode_rules(
        read_plist_if_present(plist_path("syncedRules", root)),
        read_plist_if_present(plist_path("unsyncedRules", root)),
        read_plist_if_present(plist_path("rulesActiveState", root)),
    )
    return {
        "status": "ok",
        "count": len(items),
        "rules": items,
        "meta": _plist_meta(root),
    }


@register("signatures")
def cmd_signatures(argv: list[str]) -> dict[str, Any]:
    parser = command_parser("signatures")
    parser.add_argument("--body", action="store_true", help="Include each signature's text")
    args = _parse(parser, argv)
    root = _mail_root()
    sig_dir = mail_data_dir(root) / "Signatures"
    all_sigs = read_plist_if_present(sig_dir / "AllSignatures.plist")
    files: list[tuple[str, str]] = []
    if sig_dir.is_dir():
        for path in sorted(sig_dir.glob("*.mailsignature")):
            files.append((path.name, path.read_text(encoding="utf-8", errors="replace")))
    items = decode_signatures(all_sigs, files, include_body=bool(args.body))
    return {
        "status": "ok",
        "count": len(items),
        "signatures": items,
        "meta": _plist_meta(root),
    }
