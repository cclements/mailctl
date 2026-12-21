"""Pure category contract tests. No live Mail data."""

from __future__ import annotations

import pytest

from mailctl.engine.categories import (
    DEFAULT_LIMIT,
    GLOBAL_DATA_JOIN,
    MAX_LIMIT,
    PAIRING_WARNING,
    SUBTYPE_NAMES,
    SUBTYPE_ROLLUP,
    TYPE_NAMES,
    build_category_list_sql,
    build_category_match_count_sql,
    clamp_limit,
    decorate_category,
    derive_state,
    pairing_is_expected,
    primary_reason,
    rollup_counts,
)


def test_exactly_four_types_and_nine_subtypes():
    assert set(TYPE_NAMES) == {0, 1, 2, 3}
    assert 4 not in TYPE_NAMES
    assert set(SUBTYPE_NAMES) == set(range(9))
    assert TYPE_NAMES[0] == "primary"
    assert TYPE_NAMES[1] == "transactions"
    assert TYPE_NAMES[2] == "updates"
    assert TYPE_NAMES[3] == "promotions"


def test_subtype_rollup_table():
    assert SUBTYPE_ROLLUP == {0: 0, 1: 0, 2: 3, 3: 2, 4: 1, 5: 2, 6: 2, 7: 0, 8: 2}


@pytest.mark.parametrize("type_code", range(4))
@pytest.mark.parametrize("subtype_code", range(9))
def test_decorate_all_type_subtype_pairs(type_code, subtype_code):
    result = decorate_category(type_code, subtype_code, 0, None, False)
    assert result["type"] == TYPE_NAMES[type_code]
    assert result["subtype"] == SUBTYPE_NAMES[subtype_code]
    assert result["model"] == TYPE_NAMES[type_code]
    assert result["effective"] == TYPE_NAMES[type_code]
    assert result["state"] == "model"
    expected = pairing_is_expected(type_code, subtype_code)
    if expected is False:
        assert result.get("warnings") == [PAIRING_WARNING]
    else:
        assert PAIRING_WARNING not in result.get("warnings", [])


def test_pairing_matches_reference_store_pairs():
    assert pairing_is_expected(0, 1) is True
    assert pairing_is_expected(1, 4) is True
    assert pairing_is_expected(2, 3) is True
    assert pairing_is_expected(2, 5) is True
    assert pairing_is_expected(2, 6) is True
    assert pairing_is_expected(3, 2) is True
    assert pairing_is_expected(0, 2) is False
    assert pairing_is_expected(None, 1) is None
    assert pairing_is_expected(0, 99) is None


def test_state_uncategorized_when_model_category_is_null():
    result = decorate_category(None, None, 0, None, False)
    assert result["state"] == "uncategorized"
    assert result["type"] is None
    assert result["model"] is None
    assert result["effective"] is None


def test_state_uncategorized_wins_over_temporary_when_null():
    assert derive_state(None, 1, 0, 1) == "uncategorized"


def test_state_temporary():
    result = decorate_category(1, 4, 1, None, False)
    assert result["state"] == "temporary"
    assert result["type"] == "transactions"


def test_state_user_from_business_override():
    result = decorate_category(3, 2, 0, 0, False)
    assert result["state"] == "user"
    assert result["model"] == "promotions"
    assert result["effective"] == "primary"


def test_state_user_from_sender_initiated():
    result = decorate_category(2, 5, 0, None, 1)
    assert result["state"] == "user"
    assert result["effective"] == "updates"


def test_state_model_default():
    result = decorate_category(0, 1, 0, None, 0)
    assert result["state"] == "model"


def test_temporary_beats_user():
    result = decorate_category(1, 4, 1, 0, 1)
    assert result["state"] == "temporary"


def test_high_impact_and_model_version_passed_in():
    result = decorate_category(1, 4, 0, None, False, high_impact=1, model_version=3)
    assert result["highImpact"] is True
    assert result["modelVersion"] == 3
    result_off = decorate_category(2, 5, 0, None, False, 0, 2)
    assert result_off["highImpact"] is False
    assert result_off["modelVersion"] == 2


def test_unknown_ints_are_code_name_null():
    result = decorate_category(99, 42, 0, None, False)
    assert result["type"] == {"code": 99, "name": None}
    assert result["subtype"] == {"code": 42, "name": None}
    assert result["model"] == {"code": 99, "name": None}
    assert PAIRING_WARNING not in result.get("warnings", [])


@pytest.mark.parametrize("type_code", (1, 2, 3, None))
def test_mail_outside_the_primary_category_is_primary_only_when_time_sensitive(type_code):
    assert primary_reason(type_code, 1) == "time-sensitive"
    assert primary_reason(type_code, 0) is None


def test_category_zero_is_primary_whether_or_not_it_is_urgent():
    assert primary_reason(0, 0) == "category"
    assert primary_reason(0, 1) == "category"


def test_decorate_category_accepts_stream_a_payload():
    payload = decorate_category(
        {
            "id": 9,
            "category": {
                "code": 0,
                "name": None,
                "subtype": {"code": 1, "name": None},
                "highImpact": False,
                "temporary": False,
                "modelVersion": 3,
            },
            "timeSensitive": False,
        }
    )
    assert payload["id"] == 9
    assert payload["category"]["type"] == "primary"
    assert payload["category"]["subtype"] == "personal"
    assert payload["category"]["state"] == "model"
    assert payload["category"]["modelVersion"] == 3


def test_clamp_limit_default_and_cap():
    assert clamp_limit(None) == DEFAULT_LIMIT
    assert clamp_limit(12) == 12
    assert clamp_limit(9999) == MAX_LIMIT
    assert clamp_limit(-3) == 0


def test_list_sql_uses_inbox_or_labels_and_global_message_id_join():
    sql, params = build_category_list_sql(view="primary", inbox_ids=[7, 9], limit=50)
    assert GLOBAL_DATA_JOIN in sql
    assert "messages.global_message_id = message_global_data.ROWID" in sql
    assert "messages.mailbox IN (?, ?)" in sql
    assert "labels.message_id = messages.ROWID" in sql
    assert "labels.mailbox_id IN (?, ?)" in sql
    assert "model_category = 0 OR messages.is_urgent = 1" in sql
    assert params[:4] == [7, 9, 7, 9]
    assert params[-2:] == [50, 0]


def test_list_sql_uncategorized_and_limit_cap():
    sql, params = build_category_list_sql(view="uncategorized", inbox_ids=[1], limit=5000)
    assert "model_category IS NULL" in sql
    assert params[-2] == 500


def test_match_count_sql_shares_predicates_without_limit():
    sql, params = build_category_match_count_sql(
        view="all",
        inbox_ids=[],
        all_mailboxes=True,
        extra_predicate="message_global_data.model_high_impact = 1",
    )
    assert "COUNT(*)" in sql
    assert "LIMIT ?" not in sql
    assert "model_high_impact = 1" in sql
    assert "COALESCE(messages.deleted, 0) = 0" in sql
    assert params == []


def test_rollup_counts_separates_uncategorized():
    body = rollup_counts(
        [
            {"model_category": 0, "model_subcategory": 1, "count": 5, "high_impact": 0, "temporary": 1},
            {"model_category": None, "model_subcategory": None, "count": 3, "high_impact": 0, "temporary": 0},
            {"model_category": 1, "model_subcategory": 4, "count": 2, "high_impact": 2, "temporary": 0},
        ]
    )
    assert body["uncategorized"] == 3
    assert body["total"] == 10
    assert body["categories"][0]["type"] == "primary"
    assert body["categories"][1]["highImpact"] == 2
