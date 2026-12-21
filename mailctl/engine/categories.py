"""Apple Intelligence inbox categories. Four types, nine subtypes. No writes."""

from __future__ import annotations

from typing import Any, Mapping

_MISSING = object()

# EMStringFromCategoryType range-checks type < 4. There is no fifth category.
TYPE_NAMES: dict[int, str] = {
    0: "primary",
    1: "transactions",
    2: "updates",
    3: "promotions",
}

SUBTYPE_NAMES: dict[int, str] = {
    0: "unknown",
    1: "personal",
    2: "promotions",
    3: "social",
    4: "transaction",
    5: "news",
    6: "others",
    7: "unsupported_language",
    8: "system_account",
}

# EMCategoryFromSubtype
SUBTYPE_ROLLUP: dict[int, int] = {
    0: 0,
    1: 0,
    2: 3,
    3: 2,
    4: 1,
    5: 2,
    6: 2,
    7: 0,
    8: 2,
}

PAIRING_WARNING = "category_pairing_unexpected"

DEFAULT_LIMIT = 50
MAX_LIMIT = 500

GLOBAL_DATA_JOIN = (
    "LEFT JOIN message_global_data "
    "ON messages.global_message_id = message_global_data.ROWID"
)

DELETED_PREDICATE = "COALESCE(messages.deleted, 0) = 0"

SORT_COLUMNS = {
    "received": "messages.date_received",
    "sent": "messages.date_sent",
    "display": "COALESCE(messages.display_date, messages.date_received)",
}

_TYPE_BY_NAME = {name: code for code, name in TYPE_NAMES.items()}


def coded_name(code: Any, names: Mapping[int, str]) -> Any:
    """Known ints become the JSON name; unknown ints are {code, name: null}."""
    if code is None:
        return None
    if isinstance(code, bool):
        code = int(code)
    if isinstance(code, int):
        name = names.get(code)
        return name if name is not None else {"code": code, "name": None}
    try:
        as_int = int(code)
    except (TypeError, ValueError):
        return {"code": code, "name": None}
    name = names.get(as_int)
    return name if name is not None else {"code": as_int, "name": None}


def type_name(code: Any) -> Any:
    return coded_name(code, TYPE_NAMES)


def subtype_name(code: Any) -> Any:
    return coded_name(code, SUBTYPE_NAMES)


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flag(value: Any) -> bool:
    return value in (1, True, "1")


def pairing_is_expected(model_category: Any, model_subcategory: Any) -> bool | None:
    """True if the pair matches the rollup table, False if it violates it.

    None when either side is missing or not a known enum integer.
    """
    type_code = _as_int(model_category)
    subtype_code = _as_int(model_subcategory)
    if type_code not in TYPE_NAMES or subtype_code not in SUBTYPE_NAMES:
        return None
    return SUBTYPE_ROLLUP[subtype_code] == type_code


def derive_state(
    model_category: Any,
    category_is_temporary: Any,
    business_override: Any,
    sender_user_initiated: Any,
) -> str:
    """Disk-derivable EMCategorizationState. Never needs_recategorization."""
    if model_category is None:
        return "uncategorized"
    if _flag(category_is_temporary):
        return "temporary"
    if business_override is not None or _flag(sender_user_initiated):
        return "user"
    return "model"


def _subtype_code_from(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Mapping):
        if value.get("code") is not None:
            return value.get("code")
        name = value.get("name")
        if isinstance(name, str):
            for code, label in SUBTYPE_NAMES.items():
                if label == name:
                    return code
        return None
    if isinstance(value, str):
        for code, label in SUBTYPE_NAMES.items():
            if label == value:
                return code
    return value


def _type_code_from(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Mapping):
        if value.get("code") is not None:
            return value.get("code")
        name = value.get("name") or value.get("type")
        if isinstance(name, str) and name in _TYPE_BY_NAME:
            return _TYPE_BY_NAME[name]
        return None
    if isinstance(value, str) and value in _TYPE_BY_NAME:
        return _TYPE_BY_NAME[value]
    return value


def decorate_message_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Decorate the category on a serialized message."""
    out = dict(payload)
    existing = out.get("category") if isinstance(out.get("category"), Mapping) else {}
    type_code = _type_code_from(existing.get("type", existing.get("code")))
    if type_code is None:
        type_code = out.get("model_category")
    subtype_code = _subtype_code_from(existing.get("subtype"))
    if subtype_code is None:
        subtype_code = out.get("model_subcategory")
    out["category"] = decorate_category(
        type_code,
        subtype_code,
        existing.get("temporary", out.get("category_is_temporary")),
        out.get("business_override", out.get("business_category")),
        out.get("sender_user_initiated", out.get("userInitiated", out.get("user_initiated"))),
        high_impact=existing.get("highImpact", out.get("highImpact", out.get("model_high_impact"))),
        model_version=existing.get("modelVersion", out.get("category_model_version")),
    )
    return out


def decorate_category(
    model_category: Any,
    model_subcategory: Any = _MISSING,
    category_is_temporary: Any = None,
    business_override: Any = None,
    sender_user_initiated: Any = None,
    high_impact: Any = 0,
    model_version: Any = None,
) -> dict[str, Any]:
    """Return a category object, or decorate a supplied message payload."""
    if isinstance(model_category, Mapping) and model_subcategory is _MISSING:
        return decorate_message_payload(model_category)
    if model_subcategory is _MISSING:
        model_subcategory = None

    type_code = _as_int(model_category) if model_category is not None else None
    type_value = model_category if type_code is None and model_category is not None else type_code
    subtype_code = _as_int(model_subcategory) if model_subcategory is not None else None
    subtype_value = (
        model_subcategory if subtype_code is None and model_subcategory is not None else subtype_code
    )

    state = derive_state(
        model_category, category_is_temporary, business_override, sender_user_initiated
    )
    if state == "user" and business_override is not None:
        effective_source = business_override
    else:
        effective_source = model_category

    payload: dict[str, Any] = {
        "type": None if model_category is None else type_name(type_value),
        "subtype": None if model_subcategory is None else subtype_name(subtype_value),
        "state": state,
        "effective": None if effective_source is None else type_name(effective_source),
        "model": None if model_category is None else type_name(type_value),
        "highImpact": _flag(high_impact),
        "modelVersion": _as_int(model_version),
    }
    if pairing_is_expected(model_category, model_subcategory) is False:
        payload["warnings"] = [PAIRING_WARNING]
    return payload


def category_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Decorate a joined messages + message_global_data row."""
    return decorate_category(
        row.get("model_category"),
        row.get("model_subcategory"),
        row.get("category_is_temporary"),
        row.get("business_override", row.get("business_category")),
        row.get("sender_user_initiated", row.get("user_initiated")),
        high_impact=row.get("model_high_impact", row.get("high_impact")),
        model_version=row.get("category_model_version", row.get("model_version")),
    )


def primary_reason(model_category: Any, is_urgent: Any) -> str | None:
    """`category` for type 0; `time-sensitive` for urgent rows in types 1–3."""
    if _as_int(model_category) == 0:
        return "category"
    if _flag(is_urgent):
        return "time-sensitive"
    return None


def clamp_limit(limit: Any, default: int = DEFAULT_LIMIT, cap: int = MAX_LIMIT) -> int:
    if limit is None or limit is False:
        return default
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    if value < 0:
        return 0
    return min(value, cap)


def category_sql_predicate(view: str) -> str:
    """SQL fragment for a supported category view. `view` is one of the four names, uncategorized, or all."""
    if view == "all":
        return "1 = 1"
    if view == "primary":
        return "(message_global_data.model_category = 0 OR messages.is_urgent = 1)"
    if view == "uncategorized":
        return "message_global_data.model_category IS NULL"
    if view in _TYPE_BY_NAME:
        return f"message_global_data.model_category = {_TYPE_BY_NAME[view]}"
    raise ValueError(f"unknown category view: {view!r}")


def inbox_membership_sql(
    inbox_count: int,
    *,
    labels_column: str = "mailbox_id",
    include_labels: bool = True,
) -> str:
    """messages.mailbox IN inbox_ids OR labels(message_id, inbox mailbox)."""
    if inbox_count <= 0:
        return "0"
    marks = ", ".join("?" * inbox_count)
    physical = f"messages.mailbox IN ({marks})"
    if not include_labels:
        return f"({physical})"
    return (
        f"({physical} OR EXISTS ("
        f"SELECT 1 FROM labels WHERE labels.message_id = messages.ROWID "
        f"AND labels.{labels_column} IN ({marks})))"
    )


def inbox_membership_params(inbox_ids: list[Any]) -> list[Any]:
    """Bind the inbox id list twice (physical mailbox + Gmail labels)."""
    return list(inbox_ids) + list(inbox_ids)


def _has_column(schema: Any, table: str, column: str) -> bool:
    if schema is None:
        return True
    fn = getattr(schema, "has_column", None)
    if callable(fn):
        return bool(fn(table, column))
    return True


def _has_table(schema: Any, table: str) -> bool:
    if schema is None:
        return True
    fn = getattr(schema, "has_table", None)
    if callable(fn):
        return bool(fn(table))
    return True


def sort_expression(schema: Any, sort: str | None) -> str:
    column = {"sent": "date_sent", "display": "display_date"}.get(sort)
    if column and not _has_column(schema, "messages", column):
        return SORT_COLUMNS["received"]
    return SORT_COLUMNS.get(sort, SORT_COLUMNS["received"])


def _select_list(schema: Any = None, *, fields: str = "full") -> str:
    columns = [
        "messages.ROWID AS id",
        "messages.conversation_id AS conversation_id",
        "messages.global_message_id AS global_message_id",
        "messages.message_id AS message_id",
        "messages.mailbox AS mailbox",
        "messages.flags AS flags",
        "messages.read AS read",
        "messages.flagged AS flagged",
        "messages.date_received AS date_received",
        "messages.deleted AS deleted",
    ]
    optional = (
        ("messages", "remote_id", "messages.remote_id AS remote_id"),
        ("messages", "document_id", "messages.document_id AS document_id"),
        ("messages", "date_sent", "messages.date_sent AS date_sent"),
        ("messages", "date_last_viewed", "messages.date_last_viewed AS date_last_viewed"),
        ("messages", "is_urgent", "messages.is_urgent AS is_urgent"),
        ("messages", "unsubscribe_type", "messages.unsubscribe_type AS unsubscribe_type"),
        ("messages", "sender", "messages.sender AS sender"),
        ("messages", "subject", "messages.subject AS subject"),
        ("messages", "subject_prefix", "messages.subject_prefix AS subject_prefix"),
        ("messages", "display_date", "messages.display_date AS display_date"),
        ("messages", "flag_color", "messages.flag_color AS flag_color"),
        ("messages", "size", "messages.size AS size"),
        ("messages", "type", "messages.type AS type"),
        ("messages", "root_status", "messages.root_status AS root_status"),
        ("messages", "automated_conversation", "messages.automated_conversation AS automated_conversation"),
        ("messages", "fuzzy_ancestor", "messages.fuzzy_ancestor AS fuzzy_ancestor"),
        ("messages", "list_id_hash", "messages.list_id_hash AS list_id_hash"),
        ("subjects", "subject", "subjects.subject AS subject_text"),
        ("addresses", "address", "addresses.address AS sender_address"),
        ("addresses", "comment", "addresses.comment AS sender_comment"),
        ("summaries", "summary", "summaries.summary AS preview_text"),
        ("message_global_data", "model_category", "message_global_data.model_category AS model_category"),
        ("message_global_data", "model_subcategory", "message_global_data.model_subcategory AS model_subcategory"),
        (
            "message_global_data",
            "category_is_temporary",
            "message_global_data.category_is_temporary AS category_is_temporary",
        ),
        ("message_global_data", "model_high_impact", "message_global_data.model_high_impact AS model_high_impact"),
        (
            "message_global_data",
            "category_model_version",
            "message_global_data.category_model_version AS category_model_version",
        ),
        ("message_global_data", "generated_summary", "message_global_data.generated_summary AS generated_summary"),
        (
            "message_global_data",
            "follow_up_start_date",
            "message_global_data.follow_up_start_date AS follow_up_start_date",
        ),
        (
            "message_global_data",
            "follow_up_end_date",
            "message_global_data.follow_up_end_date AS follow_up_end_date",
        ),
        ("message_global_data", "send_later_date", "message_global_data.send_later_date AS send_later_date"),
        ("message_global_data", "read_later_date", "message_global_data.read_later_date AS read_later_date"),
        ("message_global_data", "message_id_header", "message_global_data.message_id_header AS message_id_header"),
    )
    for table, column, fragment in optional:
        if fields == "minimal" and column not in {
            "subject", "address", "comment", "model_category", "is_urgent",
            "follow_up_start_date", "follow_up_end_date",
        }:
            continue
        if _has_column(schema, table, column):
            columns.append(fragment)
    return ", ".join(columns)


def _category_scope_clauses(
    *,
    view: str,
    inbox_ids: list[Any],
    all_mailboxes: bool = False,
    unread: bool = False,
    since_epoch: float | None = None,
    account: str | None = None,
    mailbox: str | None = None,
    mailbox_ids: list[Any] | None = None,
    extra_predicate: str | None = None,
    extra_params: list[Any] | None = None,
    schema: Any = None,
) -> tuple[list[str], list[Any]]:
    """Shared WHERE clauses for category list and match-count SQL."""
    params: list[Any] = []
    clauses = [DELETED_PREDICATE]
    if view != "all":
        clauses.append(category_sql_predicate(view))

    include_labels = _has_table(schema, "labels")
    scope_ids = mailbox_ids if mailbox_ids is not None else inbox_ids
    if mailbox_ids is not None:
        clauses.append(inbox_membership_sql(len(mailbox_ids), include_labels=include_labels))
        params.extend(inbox_membership_params(mailbox_ids) if include_labels else list(mailbox_ids))
    elif mailbox:
        clauses.append("(mailboxes.ROWID = ? OR mailboxes.url = ? OR mailboxes.url LIKE ?)")
        params.extend([mailbox, mailbox, f"%{mailbox}%"])
    elif not all_mailboxes:
        clauses.append(inbox_membership_sql(len(scope_ids), include_labels=include_labels))
        if include_labels:
            params.extend(inbox_membership_params(scope_ids))
        else:
            params.extend(list(scope_ids))

    if unread:
        clauses.append("COALESCE(messages.read, 0) = 0")
    if since_epoch is not None:
        clauses.append("messages.date_received >= ?")
        params.append(since_epoch)
    if account and mailbox_ids is None and mailbox is None:
        clauses.append("mailboxes.url LIKE ?")
        params.append(f"%{account}%")
    if extra_predicate:
        clauses.append(f"({extra_predicate})")
        params.extend(extra_params or [])
    return clauses, params


def build_category_list_sql(
    *,
    view: str,
    inbox_ids: list[Any],
    all_mailboxes: bool = False,
    unread: bool = False,
    since_epoch: float | None = None,
    sort: str = "received",
    limit: int | None = DEFAULT_LIMIT,
    offset: int = 0,
    account: str | None = None,
    mailbox: str | None = None,
    mailbox_ids: list[Any] | None = None,
    extra_predicate: str | None = None,
    extra_params: list[Any] | None = None,
    schema: Any = None,
    threads: bool = False,
    fields: str = "full",
) -> tuple[str, list[Any]]:
    """Parameterized list SQL for category views and shared find filters."""
    # Internal callers can read a small union before applying its final page.
    limit = clamp_limit(limit) if limit is not None else None
    offset = max(0, int(offset or 0))
    sort_column = sort_expression(schema, sort)
    clauses, params = _category_scope_clauses(
        view=view,
        inbox_ids=inbox_ids,
        all_mailboxes=all_mailboxes,
        unread=unread,
        since_epoch=since_epoch,
        account=account,
        mailbox=mailbox,
        mailbox_ids=mailbox_ids,
        extra_predicate=extra_predicate,
        extra_params=extra_params,
        schema=schema,
    )

    scope = (
        "FROM messages "
        f"{GLOBAL_DATA_JOIN} "
        "LEFT JOIN mailboxes ON mailboxes.ROWID = messages.mailbox "
    )
    joins = (
        "LEFT JOIN subjects ON subjects.ROWID = messages.subject "
        "LEFT JOIN addresses ON addresses.ROWID = messages.sender "
    )
    if fields != "minimal":
        joins += "LEFT JOIN summaries ON summaries.ROWID = messages.summary "
    where = f"WHERE {' AND '.join(clauses)} "
    select = f"SELECT {_select_list(schema, fields=fields)} "
    if threads:
        # Page conversations first, then fetch all matching messages in that
        # page, ordered inside each thread by the same column.
        sql = (
            f"WITH page AS (SELECT messages.conversation_id, MAX({sort_column}) AS latest "
            f"{scope}{where} GROUP BY messages.conversation_id "
            "ORDER BY latest DESC, messages.conversation_id DESC LIMIT ? OFFSET ?) "
            f"{select}{scope}JOIN page ON page.conversation_id IS messages.conversation_id "
            f"{joins}{where}ORDER BY page.latest DESC, page.conversation_id DESC, "
            f"{sort_column} DESC, messages.ROWID ASC"
        )
        params = [*params, limit, offset, *params]
    else:
        sql = f"{select}{scope}{joins}{where}ORDER BY {sort_column} DESC, messages.ROWID ASC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
    return sql, params


def build_category_match_count_sql(
    *,
    view: str,
    inbox_ids: list[Any],
    all_mailboxes: bool = False,
    unread: bool = False,
    since_epoch: float | None = None,
    account: str | None = None,
    mailbox: str | None = None,
    mailbox_ids: list[Any] | None = None,
    extra_predicate: str | None = None,
    extra_params: list[Any] | None = None,
    schema: Any = None,
    threads: bool = False,
) -> tuple[str, list[Any]]:
    """COUNT(*) for the same predicates as `build_category_list_sql` (no LIMIT)."""
    clauses, params = _category_scope_clauses(
        view=view,
        inbox_ids=inbox_ids,
        all_mailboxes=all_mailboxes,
        unread=unread,
        since_epoch=since_epoch,
        account=account,
        mailbox=mailbox,
        mailbox_ids=mailbox_ids,
        extra_predicate=extra_predicate,
        extra_params=extra_params,
        schema=schema,
    )
    sql = (
        "SELECT COUNT(*) AS n "
        "FROM messages "
        f"{GLOBAL_DATA_JOIN} "
        "LEFT JOIN mailboxes ON mailboxes.ROWID = messages.mailbox "
        f"WHERE {' AND '.join(clauses)}"
    )
    if threads:
        sql = (
            "SELECT COUNT(*) AS n FROM (SELECT messages.conversation_id "
            f"FROM messages {GLOBAL_DATA_JOIN} "
            "LEFT JOIN mailboxes ON mailboxes.ROWID = messages.mailbox "
            f"WHERE {' AND '.join(clauses)} GROUP BY messages.conversation_id)"
        )
    return sql, params


def build_category_counts_sql(
    *,
    inbox_ids: list[Any],
    all_mailboxes: bool = False,
    unread: bool = False,
    since_epoch: float | None = None,
) -> tuple[str, list[Any]]:
    params: list[Any] = []
    clauses = [DELETED_PREDICATE]
    if not all_mailboxes:
        clauses.append(inbox_membership_sql(len(inbox_ids)))
        params.extend(inbox_membership_params(inbox_ids))
    if unread:
        clauses.append("COALESCE(messages.read, 0) = 0")
    if since_epoch is not None:
        clauses.append("messages.date_received >= ?")
        params.append(since_epoch)
    sql = (
        "SELECT message_global_data.model_category AS model_category, "
        "message_global_data.model_subcategory AS model_subcategory, "
        "SUM(CASE WHEN message_global_data.model_high_impact = 1 THEN 1 ELSE 0 END) AS high_impact, "
        "SUM(CASE WHEN message_global_data.category_is_temporary = 1 THEN 1 ELSE 0 END) AS temporary, "
        "COUNT(*) AS count "
        "FROM messages "
        f"{GLOBAL_DATA_JOIN} "
        f"WHERE {' AND '.join(clauses)} "
        "GROUP BY message_global_data.model_category, message_global_data.model_subcategory"
    )
    return sql, params


def rollup_counts(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate count rows into the `categories` command payload body."""
    by_type: dict[int | None, dict[str, Any]] = {}
    uncategorized = 0
    for row in rows:
        code = _as_int(row.get("model_category"))
        if row.get("model_category") is None:
            uncategorized += int(row.get("count") or 0)
            continue
        if code not in by_type:
            by_type[code] = {
                "type": type_name(code if code is not None else row.get("model_category")),
                "code": code,
                "count": 0,
                "highImpact": 0,
                "temporary": 0,
                "subtypes": [],
            }
        entry = by_type[code]
        count = int(row.get("count") or 0)
        entry["count"] += count
        entry["highImpact"] += int(row.get("high_impact") or 0)
        entry["temporary"] += int(row.get("temporary") or 0)
        subtype_code = _as_int(row.get("model_subcategory"))
        entry["subtypes"].append(
            {
                "subtype": subtype_name(
                    subtype_code if row.get("model_subcategory") is not None else row.get("model_subcategory")
                ),
                "code": subtype_code,
                "count": count,
            }
        )

    ordered = [by_type[code] for code in TYPE_NAMES if code in by_type]
    ordered.extend(by_type[code] for code in by_type if code not in TYPE_NAMES)
    return {
        "categories": ordered,
        "uncategorized": uncategorized,
        "total": sum(item["count"] for item in ordered) + uncategorized,
    }
