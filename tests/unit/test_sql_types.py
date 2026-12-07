"""SQL evaluation, decimal handling and type coercion."""
import pytest

from dejima.mapping import SQLError, coerce_output, run_select
from dejima.types import TypeErrorValue, coerce

T = {"g": ({"sid": "string", "score": "decimal"}, [
    {"sid": "S1", "score": "0.1"}, {"sid": "S1", "score": "0.2"},
    {"sid": "S2", "score": "8.50"}, {"sid": "S2", "score": None},
])}


def test_dsum_is_exact():
    _, rows = run_select("SELECT sid, dsum(score) AS s FROM g GROUP BY sid ORDER BY sid", T)
    assert rows == [{"sid": "S1", "s": "0.3"}, {"sid": "S2", "s": "8.5"}]


def test_float_sum_refused_for_decimal_output():
    _, rows = run_select("SELECT sid, SUM(score) AS s FROM g GROUP BY sid", T)
    with pytest.raises(SQLError, match="float"):
        coerce_output(rows, {"sid": "string", "s": "decimal"})


def test_dround_half_up_and_dcmp():
    _, rows = run_select("SELECT dround('2.5', 0) AS a, dround('0.125', 2) AS b, dcmp('10', '9') AS c", {})
    assert rows == [{"a": "3", "b": "0.13", "c": 1}]


def test_with_select_allowed_multiple_statements_refused():
    run_select("WITH x AS (SELECT sid FROM g) SELECT * FROM x", T)
    with pytest.raises(SQLError):
        run_select("SELECT 1; SELECT 2", {})


def test_null_unknown_zero_distinct():
    assert coerce(None, "decimal") is None
    assert coerce("0", "decimal") == "0"
    with pytest.raises(TypeErrorValue):
        coerce("unknown", "decimal")


def test_leading_zero_ids_preserved():
    assert coerce("000123", "string") == "000123"
    with pytest.raises(TypeErrorValue):
        coerce(1.5, "string")


def test_sha256_and_integer_validation():
    with pytest.raises(TypeErrorValue):
        coerce("abc", "sha256")
    assert coerce("10.0", "integer") == 10
    with pytest.raises(TypeErrorValue):
        coerce("10.5", "integer")
