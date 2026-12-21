"""Search grammar → parameterized SQL. Unknown tokens are invalid_query."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .dates import local_day_bounds, parse_age, parse_size
from .errors import UsageError
from .schema import SchemaInfo

PREFIXES = frozenset(
    {
        "from",
        "sender",
        "to",
        "cc",
        "subject",
        "category",
        "subcategory",
        "mailbox",
        "in",
        "label",
        "account",
        "is",
        "has",
        "filename",
        "larger",
        "smaller",
        "before",
        "after",
        "on",
        "newer-than",
        "older-than",
    }
)

IS_VALUES = frozenset(
    {
        "unread",
        "read",
        "flagged",
        "vip",
        "urgent",
        "time-sensitive",
        "high-impact",
        "temporary",
        "uncategorized",
        "draft",
        "answered",
        "forwarded",
        "junk",
    }
)

HAS_VALUES = frozenset({"attachment", "link", "summary", "ics", "unsubscribe"})

CATEGORY_CODES = {
    "primary": 0,
    "transactions": 1,
    "updates": 2,
    "promotions": 3,
    "uncategorized": None,
}

SUBCATEGORY_CODES = {
    "unknown": 0,
    "personal": 1,
    "promotions": 2,
    "social": 3,
    "transaction": 4,
    "news": 5,
    "others": 6,
    "unsupported_language": 7,
    "system_account": 8,
}

MailboxResolver = Callable[[str], list[int]]
AccountResolver = Callable[[str], list[int]]


class QueryError(UsageError):
    def __init__(self, message: str, *, token: str | None = None) -> None:
        super().__init__(message, code="invalid_query", details={"token": token} if token else None)


@dataclass
class Token:
    kind: str
    key: str | None
    value: str
    negated: bool


@dataclass
class CompiledQuery:
    where: list[str] = field(default_factory=list)
    params: list[Any] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    free_text: list[str] = field(default_factory=list)
    excluded_text: list[str] = field(default_factory=list)

    def clause(self) -> str:
        if not self.where:
            return "1=1"
        return " AND ".join(f"({item})" for item in self.where)


def tokenize(query: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(query)
    while i < n:
        while i < n and query[i].isspace():
            i += 1
        if i >= n:
            break
        negated = False
        if query[i] == "-":
            negated = True
            i += 1
            if i < n and query[i].isspace():
                raise QueryError("dangling negation", token="-")
            if i >= n:
                raise QueryError("dangling negation", token="-")
        if query[i] == '"':
            phrase, i = _read_quoted(query, i)
            tokens.append(Token("text", None, phrase, negated))
            continue
        word, i = _read_word(query, i)
        if not word:
            continue
        if ":" in word:
            key, _, rest = word.partition(":")
            key_l = key.lower()
            if key_l not in PREFIXES:
                raise QueryError(f"unknown token: {key_l}", token=word)
            if rest == "" and i < n and query[i] == '"':
                rest, i = _read_quoted(query, i)
            elif rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
                rest = rest[1:-1]
            if rest == "":
                raise QueryError(f"empty value for {key_l}", token=word)
            tokens.append(Token("filter", key_l, rest, negated))
        else:
            tokens.append(Token("text", None, word, negated))
    return tokens


def _read_quoted(query: str, start: int) -> tuple[str, int]:
    if start >= len(query) or query[start] != '"':
        raise QueryError("unterminated quote")
    i = start + 1
    chars: list[str] = []
    while i < len(query):
        ch = query[i]
        if ch == "\\":
            if i + 1 < len(query):
                chars.append(query[i + 1])
                i += 2
                continue
            chars.append("\\")
            i += 1
            continue
        if ch == '"':
            return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    raise QueryError("unterminated quote")


def _read_word(query: str, start: int) -> tuple[str, int]:
    i = start
    chars: list[str] = []
    while i < len(query) and not query[i].isspace():
        if query[i] == '"' and chars and chars[-1] != ":":
            break
        if query[i] == '"':
            quoted, i = _read_quoted(query, i)
            chars.append(quoted)
            break
        chars.append(query[i])
        i += 1
    return "".join(chars), i


def like_param(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _negate(sql: str, negated: bool) -> str:
    return f"NOT ({sql})" if negated else sql


@dataclass
class QueryContext:
    schema: SchemaInfo
    resolve_mailbox: MailboxResolver | None = None
    resolve_account: AccountResolver | None = None
    resolve_label: MailboxResolver | None = None
    vip_addresses: list[str] | None = None
    junk_mailbox_ids: list[int] = field(default_factory=list)
    draft_mailbox_ids: list[int] = field(default_factory=list)


def compile_query(query: str, ctx: QueryContext, *, body: bool = False) -> CompiledQuery:
    tokens = tokenize(query)
    compiled = CompiledQuery()
    for token in tokens:
        if token.kind == "text":
            if body:
                target = compiled.excluded_text if token.negated else compiled.free_text
                target.append(token.value)
            else:
                _apply_text(compiled, token, ctx)
        else:
            _apply_filter(compiled, token, ctx)
    return compiled


def _disabled(compiled: CompiledQuery, name: str) -> None:
    compiled.warnings.append(f"predicate_disabled:{name}")


def _subject_like(schema: SchemaInfo) -> str:
    """A message's subject LIKE one parameter, its reply prefix included.

    Mail keeps "Re: " or "Fwd: " in messages.subject_prefix and the rest of
    the subject in subjects, so "re: hello" only matches the two together.
    """
    subject = "s.subject"
    if schema.has_column("messages", "subject_prefix"):
        subject = "COALESCE(messages.subject_prefix, '') || s.subject"
    return (
        "EXISTS (SELECT 1 FROM subjects s WHERE s.ROWID = messages.subject "
        f"AND {subject} LIKE ? ESCAPE '\\')"
    )


def _apply_text(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    compiled.free_text.append(token.value)
    if not ctx.schema.has_table("subjects"):
        _disabled(compiled, "text")
        return
    compiled.where.append(_negate(_subject_like(ctx.schema), token.negated))
    compiled.params.append(like_param(token.value))


def _apply_filter(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    key = token.key or ""
    value = token.value
    schema = ctx.schema
    if key in {"from", "sender"}:
        if not schema.has_table("addresses"):
            _disabled(compiled, key)
            return
        sql = (
            "EXISTS (SELECT 1 FROM addresses a WHERE a.ROWID = messages.sender "
            "AND (a.address LIKE ? ESCAPE '\\' OR a.comment LIKE ? ESCAPE '\\'))"
        )
        compiled.where.append(_negate(sql, token.negated))
        needle = like_param(value)
        compiled.params.extend([needle, needle])
        return
    if key in {"to", "cc"}:
        if not schema.has_table("recipients") or not schema.has_table("addresses"):
            _disabled(compiled, key)
            return
        rec_type = 0 if key == "to" else 1
        sql = (
            "EXISTS (SELECT 1 FROM recipients r JOIN addresses a ON a.ROWID = r.address "
            "WHERE r.message = messages.ROWID AND r.type = ? "
            "AND (a.address LIKE ? ESCAPE '\\' OR a.comment LIKE ? ESCAPE '\\'))"
        )
        compiled.where.append(_negate(sql, token.negated))
        needle = like_param(value)
        compiled.params.extend([rec_type, needle, needle])
        return
    if key == "subject":
        if not schema.has_table("subjects"):
            _disabled(compiled, key)
            return
        compiled.where.append(_negate(_subject_like(schema), token.negated))
        compiled.params.append(like_param(value))
        return
    if key == "category":
        _apply_category(compiled, token, ctx)
        return
    if key == "subcategory":
        _apply_subcategory(compiled, token, ctx)
        return
    if key in {"mailbox", "in"}:
        _apply_mailbox_list(compiled, token, ctx, labels_too=True)
        return
    if key == "label":
        _apply_label(compiled, token, ctx)
        return
    if key == "account":
        _apply_account(compiled, token, ctx)
        return
    if key == "is":
        _apply_is(compiled, token, ctx)
        return
    if key == "has":
        _apply_has(compiled, token, ctx)
        return
    if key == "filename":
        if not schema.has_table("attachments"):
            _disabled(compiled, key)
            return
        sql = (
            "EXISTS (SELECT 1 FROM attachments att WHERE att.message = messages.ROWID "
            "AND att.name LIKE ? ESCAPE '\\')"
        )
        compiled.where.append(_negate(sql, token.negated))
        compiled.params.append(like_param(value))
        return
    if key in {"larger", "smaller"}:
        try:
            size = parse_size(value)
        except ValueError as exc:
            raise QueryError(str(exc), token=f"{key}:{value}") from exc
        if not schema.has_column("messages", "size"):
            _disabled(compiled, key)
            return
        op = ">" if key == "larger" else "<"
        compiled.where.append(_negate(f"messages.size {op} ?", token.negated))
        compiled.params.append(size)
        return
    if key in {"before", "after", "on"}:
        _apply_date(compiled, token, ctx)
        return
    if key in {"newer-than", "older-than"}:
        try:
            seconds = parse_age(value)
        except ValueError as exc:
            raise QueryError(str(exc), token=f"{key}:{value}") from exc
        cutoff = int(time.time()) - seconds
        op = ">=" if key == "newer-than" else "<"
        compiled.where.append(_negate(f"messages.date_received {op} ?", token.negated))
        compiled.params.append(cutoff)
        return
    raise QueryError(f"unknown token: {key}", token=key)


def _mgd_exists(predicate: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM message_global_data mgd "
        f"WHERE mgd.ROWID = messages.global_message_id AND {predicate})"
    )


def _apply_category(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    name = token.value.lower()
    if name not in CATEGORY_CODES:
        raise QueryError(f"unknown category: {token.value}", token=f"category:{token.value}")
    if not ctx.schema.has_column("message_global_data", "model_category"):
        _disabled(compiled, "category")
        return
    code = CATEGORY_CODES[name]
    if code is None:
        sql = (
            "NOT EXISTS (SELECT 1 FROM message_global_data mgd "
            "WHERE mgd.ROWID = messages.global_message_id AND mgd.model_category IS NOT NULL)"
        )
        compiled.where.append(_negate(sql, token.negated))
        return
    compiled.where.append(_negate(_mgd_exists("mgd.model_category = ?"), token.negated))
    compiled.params.append(code)


def _apply_subcategory(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    name = token.value.lower()
    if name not in SUBCATEGORY_CODES:
        raise QueryError(f"unknown subcategory: {token.value}", token=f"subcategory:{token.value}")
    if not ctx.schema.has_column("message_global_data", "model_subcategory"):
        _disabled(compiled, "subcategory")
        return
    compiled.where.append(_negate(_mgd_exists("mgd.model_subcategory = ?"), token.negated))
    compiled.params.append(SUBCATEGORY_CODES[name])


def _in_mailboxes(ids: list[int], *, labels_too: bool) -> tuple[str, list[Any]]:
    if not ids:
        return "0=1", []
    placeholders = ",".join("?" * len(ids))
    physical = f"messages.mailbox IN ({placeholders})"
    if not labels_too:
        return physical, list(ids)
    labels = (
        f"EXISTS (SELECT 1 FROM labels l WHERE l.message_id = messages.ROWID "
        f"AND l.mailbox_id IN ({placeholders}))"
    )
    return f"{physical} OR {labels}", list(ids) + list(ids)


def _apply_mailbox_list(
    compiled: CompiledQuery,
    token: Token,
    ctx: QueryContext,
    *,
    labels_too: bool,
) -> None:
    if ctx.resolve_mailbox is None:
        _disabled(compiled, token.key or "mailbox")
        return
    ids = ctx.resolve_mailbox(token.value)
    sql, params = _in_mailboxes(ids, labels_too=labels_too and ctx.schema.has_table("labels"))
    compiled.where.append(_negate(sql, token.negated))
    compiled.params.extend(params)


def _apply_label(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    if not ctx.schema.has_table("labels"):
        _disabled(compiled, "label")
        return
    resolver = ctx.resolve_label or ctx.resolve_mailbox
    if resolver is None:
        _disabled(compiled, "label")
        return
    ids = resolver(token.value)
    if not ids:
        compiled.where.append(_negate("0=1", token.negated))
        return
    placeholders = ",".join("?" * len(ids))
    sql = (
        f"EXISTS (SELECT 1 FROM labels l WHERE l.message_id = messages.ROWID "
        f"AND l.mailbox_id IN ({placeholders}))"
    )
    compiled.where.append(_negate(sql, token.negated))
    compiled.params.extend(ids)


def _apply_account(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    if ctx.resolve_account is None:
        _disabled(compiled, "account")
        return
    ids = ctx.resolve_account(token.value)
    sql, params = _in_mailboxes(ids, labels_too=ctx.schema.has_table("labels"))
    compiled.where.append(_negate(sql, token.negated))
    compiled.params.extend(params)


def _apply_is(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    value = token.value.lower()
    if value not in IS_VALUES:
        raise QueryError(f"unknown is: token: {token.value}", token=f"is:{token.value}")
    schema = ctx.schema
    if value == "unread":
        compiled.where.append(_negate("messages.read = 0", token.negated))
        return
    if value == "read":
        compiled.where.append(_negate("messages.read = 1", token.negated))
        return
    if value == "flagged":
        compiled.where.append(_negate("messages.flagged = 1", token.negated))
        return
    if value in {"urgent", "time-sensitive"}:
        if not schema.has_column("messages", "is_urgent"):
            _disabled(compiled, f"is:{value}")
            return
        compiled.where.append(_negate("messages.is_urgent = 1", token.negated))
        return
    if value == "high-impact":
        if not schema.has_column("message_global_data", "model_high_impact"):
            _disabled(compiled, "is:high-impact")
            return
        compiled.where.append(_negate(_mgd_exists("mgd.model_high_impact = 1"), token.negated))
        return
    if value == "temporary":
        if not schema.has_column("message_global_data", "category_is_temporary"):
            _disabled(compiled, "is:temporary")
            return
        compiled.where.append(_negate(_mgd_exists("mgd.category_is_temporary = 1"), token.negated))
        return
    if value == "uncategorized":
        if not schema.has_column("message_global_data", "model_category"):
            _disabled(compiled, "is:uncategorized")
            return
        sql = (
            "NOT EXISTS (SELECT 1 FROM message_global_data mgd "
            "WHERE mgd.ROWID = messages.global_message_id AND mgd.model_category IS NOT NULL)"
        )
        compiled.where.append(_negate(sql, token.negated))
        return
    # Drafts and junk count a Gmail label (the labels table) as `mailbox drafts`
    # and `mailbox junk` do: Gmail files both in All Mail.
    if value == "draft":
        parts = ["(messages.flags & 64) != 0"]
        params: list[Any] = []
        if ctx.draft_mailbox_ids:
            sql, extra = _in_mailboxes(ctx.draft_mailbox_ids, labels_too=schema.has_table("labels"))
            parts.append(sql)
            params.extend(extra)
        sql = " OR ".join(parts)
        compiled.where.append(_negate(sql, token.negated))
        compiled.params.extend(params)
        return
    if value == "answered":
        compiled.where.append(_negate("(messages.flags & 4) != 0", token.negated))
        return
    if value == "forwarded":
        compiled.where.append(_negate("(messages.flags & 256) != 0", token.negated))
        return
    if value == "junk":
        parts = []
        params: list[Any] = []
        if schema.has_column("server_messages", "junk_level"):
            parts.append(
                "EXISTS (SELECT 1 FROM server_messages sm "
                "WHERE sm.message = messages.ROWID AND sm.junk_level = 2)"
            )
        if ctx.junk_mailbox_ids:
            sql, extra = _in_mailboxes(ctx.junk_mailbox_ids, labels_too=schema.has_table("labels"))
            parts.append(sql)
            params.extend(extra)
        if not parts:
            _disabled(compiled, "is:junk")
            return
        compiled.where.append(_negate(" OR ".join(parts), token.negated))
        compiled.params.extend(params)
        return
    if value == "vip":
        if not ctx.vip_addresses:
            compiled.where.append("1=1" if token.negated else "0=1")
            return
        placeholders = ",".join("?" * len(ctx.vip_addresses))
        sql = (
            "EXISTS (SELECT 1 FROM addresses a WHERE a.ROWID = messages.sender "
            f"AND a.address COLLATE NOCASE IN ({placeholders}))"
        )
        compiled.where.append(_negate(sql, token.negated))
        compiled.params.extend(ctx.vip_addresses)
        return


def _apply_has(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    value = token.value.lower()
    if value not in HAS_VALUES:
        raise QueryError(f"unknown has: token: {token.value}", token=f"has:{token.value}")
    schema = ctx.schema
    if value == "attachment":
        if schema.has_table("attachments"):
            sql = "EXISTS (SELECT 1 FROM attachments att WHERE att.message = messages.ROWID)"
            compiled.where.append(_negate(sql, token.negated))
            return
        compiled.where.append(
            _negate("((messages.flags >> 10) & 63) != 0 AND ((messages.flags >> 10) & 63) != 63", token.negated)
        )
        return
    if value == "link":
        if not schema.has_table("message_rich_links"):
            _disabled(compiled, "has:link")
            return
        sql = (
            "EXISTS (SELECT 1 FROM message_rich_links mrl "
            "WHERE mrl.global_message_id = messages.global_message_id)"
        )
        compiled.where.append(_negate(sql, token.negated))
        return
    if value == "summary":
        parts = []
        if schema.has_column("messages", "summary"):
            parts.append("messages.summary IS NOT NULL")
        if schema.has_column("message_global_data", "generated_summary"):
            parts.append(_mgd_exists("mgd.generated_summary IS NOT NULL"))
        if not parts:
            _disabled(compiled, "has:summary")
            return
        compiled.where.append(_negate(" OR ".join(parts), token.negated))
        return
    if value == "ics":
        if not schema.has_table("events"):
            _disabled(compiled, "has:ics")
            return
        sql = "EXISTS (SELECT 1 FROM events e WHERE e.message_id = messages.ROWID)"
        compiled.where.append(_negate(sql, token.negated))
        return
    if value == "unsubscribe":
        if not schema.has_column("messages", "unsubscribe_type"):
            _disabled(compiled, "has:unsubscribe")
            return
        compiled.where.append(_negate("messages.unsubscribe_type IS NOT NULL", token.negated))
        return


def _apply_date(compiled: CompiledQuery, token: Token, ctx: QueryContext) -> None:
    try:
        start, end = local_day_bounds(token.value)
    except ValueError as exc:
        raise QueryError(str(exc), token=f"{token.key}:{token.value}") from exc
    key = token.key
    if key == "before":
        compiled.where.append(_negate("messages.date_received < ?", token.negated))
        compiled.params.append(start)
        return
    if key == "after":
        compiled.where.append(_negate("messages.date_received >= ?", token.negated))
        compiled.params.append(start)
        return
    compiled.where.append(_negate("messages.date_received >= ? AND messages.date_received < ?", token.negated))
    compiled.params.extend([start, end])
