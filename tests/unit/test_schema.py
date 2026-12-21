from __future__ import annotations

import sqlite3

from mailctl.engine.schema import inspect
from mailctl.engine.store import EnvelopeStore
from tests.unit.conftest import make_v10


def test_detects_feature_columns(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        info = store.refresh_schema(census=True)
        assert info.schema_label == "4.90006"
        assert info.uuid is not None
        assert info.has_column("messages", "is_urgent")
        assert info.has_column("message_global_data", "model_category")
        assert info.features()["categories"] is True
        assert info.features()["highImpact"] is True
        assert info.biome == "present, not_decoded"
        assert info.counts["messages"] > 0
        payload = info.to_json()
        assert payload["status"] == "ok"
        assert payload["store"]["version"] == "V10"
        assert payload["optionalColumns"]["message_global_data.model_category"] is True
    finally:
        store.close()


def test_missing_optional_column_disables_feature(tmp_path, monkeypatch):
    v10 = make_v10(tmp_path, drop_mgd_category=True)
    monkeypatch.setenv("MAILCTL_MAIL_ROOT", str(v10))
    store = EnvelopeStore.open(v10)
    try:
        info = store.schema
        assert info.has_column("message_global_data", "model_category") is False
        assert info.has_column("messages", "is_urgent") is False
        features = info.features()
        assert features["categories"] is False
        assert features["highImpact"] is False
        assert features["timeSensitive"] is False
        assert info.optional_map()["message_global_data.model_category"] is False
    finally:
        store.close()


def test_unknown_version_warns(mail_env):
    conn = sqlite3.connect(mail_env / "MailData" / "Envelope Index")
    conn.execute("UPDATE properties SET value = '99' WHERE key = 'version'")
    conn.commit()
    info = inspect(conn, mail_env / "MailData" / "Envelope Index", mail_root=mail_env)
    conn.close()
    assert any(item.startswith("schema_version_unknown") for item in info.warnings)


def test_missing_required_table_warns(tmp_path):
    db = tmp_path / "empty.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE properties (key, value)")
    info = inspect(conn, db)
    conn.close()
    assert "missing_table:messages" in info.warnings
