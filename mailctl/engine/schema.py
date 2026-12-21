"""Envelope Index schema detection. Missing optional columns disable fields."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KNOWN_VERSION = 4

REQUIRED_TABLES = ("messages", "mailboxes", "subjects", "addresses", "properties")

OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "messages": (
        "is_urgent",
        "display_date",
        "document_id",
        "unsubscribe_type",
        "flag_color",
        "brand_indicator",
        "list_id_hash",
        "searchable_message",
        "fuzzy_ancestor",
        "automated_conversation",
        "root_status",
        "type",
        "color",
        "date_last_viewed",
        "global_message_id",
        "remote_id",
        "date_sent",
        "size",
        "conversation_id",
        "read",
        "flagged",
        "deleted",
        "flags",
        "summary",
        "sender",
        "subject",
        "subject_prefix",
        "mailbox",
        "remote_mailbox",
        "message_id",
    ),
    "message_global_data": (
        "model_category",
        "model_subcategory",
        "category_is_temporary",
        "category_model_version",
        "model_high_impact",
        "model_analytics",
        "generated_summary",
        "urgent",
        "message_id_header",
        "follow_up_start_date",
        "follow_up_end_date",
        "read_later_date",
        "send_later_date",
        "due_by",
        "message_id",
        "validation_state",
    ),
    "attachments": ("attachment_id", "name", "message"),
    "mailboxes": (
        "url",
        "total_count",
        "unread_count",
        "deleted_count",
        "unseen_count",
        "unread_count_adjusted_for_duplicates",
        "source",
    ),
    "labels": ("message_id", "mailbox_id"),
    "recipients": ("message", "address", "type", "position"),
    "events": (
        "message_id",
        "start_date",
        "end_date",
        "location",
        "is_all_day",
        "ical_uid",
        "is_response_requested",
        "out_of_date",
        "processed",
        "associated_id_string",
        "original_receiving_account",
    ),
    "rich_links": ("title", "url", "hash"),
    "message_rich_links": ("global_message_id", "rich_link"),
    "searchable_messages": ("message_body_indexed", "reindex_type", "message", "transaction_id"),
    "server_messages": ("junk_level", "junk_level_set_by_user", "message", "draft", "forwarded", "redirected"),
    "summaries": ("summary",),
    "generated_summaries": ("summary", "status"),
    "senders": ("bucket", "user_initiated", "contact_identifier"),
}


@dataclass
class SchemaInfo:
    path: str
    mtime: float
    properties: dict[str, Any] = field(default_factory=dict)
    tables: dict[str, list[str]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    biome: str = "absent"

    @property
    def version(self) -> int | None:
        return _as_int(self.properties.get("version"))

    @property
    def minor_version(self) -> int | None:
        return _as_int(self.properties.get("minor_version"))

    @property
    def schema_label(self) -> str:
        major = self.version
        minor = self.minor_version
        if major is None:
            return "unknown"
        if minor is None:
            return str(major)
        return f"{major}.{minor}"

    @property
    def uuid(self) -> str | None:
        value = self.properties.get("UUID")
        return str(value) if value not in (None, "") else None

    @property
    def write_generation(self) -> int | None:
        return _as_int(self.properties.get("WriteTransactionGeneration"))

    @property
    def categorization_version(self) -> int | None:
        return _as_int(self.properties.get("CategorizationVersion"))

    def has_table(self, name: str) -> bool:
        return name in self.tables

    def columns(self, table: str) -> set[str]:
        return set(self.tables.get(table, ()))

    def has_column(self, table: str, column: str) -> bool:
        return column in self.columns(table)

    def optional_map(self) -> dict[str, bool]:
        present: dict[str, bool] = {}
        for table, columns in OPTIONAL_COLUMNS.items():
            for column in columns:
                present[f"{table}.{column}"] = self.has_column(table, column)
        return present

    def features(self) -> dict[str, Any]:
        return {
            "categories": self.has_column("message_global_data", "model_category"),
            "subcategory": self.has_column("message_global_data", "model_subcategory"),
            "highImpact": self.has_column("message_global_data", "model_high_impact"),
            "temporary": self.has_column("message_global_data", "category_is_temporary"),
            "generatedSummaries": self.has_table("generated_summaries")
            or self.has_column("message_global_data", "generated_summary"),
            "timeSensitive": self.has_column("messages", "is_urgent"),
            "followUp": self.has_column("message_global_data", "follow_up_start_date"),
            "remindMe": self.has_column("message_global_data", "read_later_date"),
            "sendLater": self.has_column("message_global_data", "send_later_date"),
            "events": _table_presence(self, "events"),
            "dataDetection": _table_presence(self, "data_detection_results"),
            "richLinks": self.has_table("rich_links"),
            "labels": self.has_table("labels"),
            "bodyIndex": False,
            "biome": self.biome,
        }

    def to_json(self) -> dict[str, Any]:
        tables: dict[str, Any] = {}
        for name, columns in sorted(self.tables.items()):
            entry: dict[str, Any] = {"columns": columns}
            if name in self.counts:
                entry["count"] = self.counts[name]
            tables[name] = entry
        return {
            "status": "ok",
            "store": {
                "version": "V10",
                "schema": self.schema_label,
                "uuid": self.uuid,
                "categorizationVersion": self.categorization_version,
                "feature2026Version": _as_int(self.properties.get("feature2026_version")),
                "lastWriteFrameworkVersion": _as_str(self.properties.get("last_write_framework_version")),
                "writeGeneration": self.write_generation,
            },
            "properties": dict(self.properties),
            "tables": tables,
            "optionalColumns": self.optional_map(),
            "features": self.features(),
            "warnings": list(self.warnings),
            "biome": self.biome,
        }


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _table_presence(schema: SchemaInfo, name: str) -> Any:
    if not schema.has_table(name):
        return False
    count = schema.counts.get(name)
    if count == 0:
        return "table_present_empty"
    return True


def _biome_status(mail_root: Path | None) -> str:
    if mail_root is None:
        return "absent"
    path = Path(mail_root) / "MailData" / "BiomeStream" / "mailIntelligence"
    if path.is_dir():
        return "present, not_decoded"
    return "absent"


def read_properties(conn: Any) -> dict[str, Any]:
    if not _table_exists(conn, "properties"):
        return {}
    rows = conn.execute("SELECT key, value FROM properties").fetchall()
    result: dict[str, Any] = {}
    for row in rows:
        key = row[0] if not hasattr(row, "keys") else row["key"]
        value = row[1] if not hasattr(row, "keys") else row["value"]
        result[str(key)] = value
    return result


def _table_exists(conn: Any, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def table_columns(conn: Any, name: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
    columns: list[str] = []
    for row in rows:
        if hasattr(row, "keys"):
            columns.append(str(row["name"]))
        else:
            columns.append(str(row[1]))
    return columns


def inspect(
    conn: Any,
    path: Path | str,
    *,
    mail_root: Path | None = None,
    census: bool = False,
) -> SchemaInfo:
    target = Path(path)
    try:
        mtime = target.stat().st_mtime
    except OSError:
        mtime = 0.0
    info = SchemaInfo(path=str(target), mtime=mtime)
    info.properties = read_properties(conn)
    master = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    names = [row[0] if not hasattr(row, "keys") else row["name"] for row in master]
    for name in names:
        if name.startswith("sqlite_"):
            continue
        info.tables[str(name)] = table_columns(conn, str(name))
    for required in REQUIRED_TABLES:
        if required not in info.tables:
            info.warnings.append(f"missing_table:{required}")
    version = info.version
    if version is None:
        info.warnings.append("schema_version_unknown")
    elif version != KNOWN_VERSION:
        info.warnings.append(f"schema_version_unknown:{version}")
    info.biome = _biome_status(mail_root)
    if census:
        for name in list(info.tables):
            try:
                info.counts[name] = int(conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0])
            except Exception:
                info.warnings.append(f"census_failed:{name}")
    return info
