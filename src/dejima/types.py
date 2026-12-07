"""Column types of the relational view layer.

Values inside the core are kept in a canonical, JSON-serialisable form:

* string / path  -> str
* integer        -> int
* decimal        -> canonical str (e.g. "17", "8.5", "0.3"); never float
* boolean        -> bool
* datetime       -> ISO-8601 str
* sha256         -> 64 lowercase hex chars

NULL is ``None``. There is no implicit "unknown == NULL == 0".
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

TYPES = ("string", "integer", "decimal", "boolean", "datetime", "path", "sha256")

_SHA = re.compile(r"^[0-9a-f]{64}$")


class TypeErrorValue(ValueError):
    """A value does not conform to its declared column type."""


def canon_decimal(v: Any) -> str:
    if isinstance(v, bool):
        raise TypeErrorValue(f"boolean is not a decimal: {v!r}")
    if isinstance(v, float):
        # floats are only accepted if they round-trip exactly through repr
        d = Decimal(repr(v))
    elif isinstance(v, Decimal):
        d = v
    else:
        try:
            d = Decimal(str(v).strip())
        except InvalidOperation as e:
            raise TypeErrorValue(f"not a decimal: {v!r}") from e
    if not d.is_finite():
        raise TypeErrorValue(f"non-finite decimal: {v!r}")
    d = d.normalize()
    s = format(d, "f")
    if s == "-0":
        s = "0"
    return s


def coerce(value: Any, type_: str, *, column: str = "?") -> Any:
    """Strictly convert ``value`` to the canonical representation of ``type_``."""
    if value is None:
        return None
    try:
        if type_ in ("string", "path"):
            if isinstance(value, (dict, list)):
                raise TypeErrorValue("structured value")
            if isinstance(value, float):
                raise TypeErrorValue("float given for string column")
            return str(value)
        if type_ == "integer":
            if isinstance(value, bool):
                raise TypeErrorValue("boolean")
            if isinstance(value, int):
                return value
            d = Decimal(canon_decimal(value))
            if d != d.to_integral_value():
                raise TypeErrorValue("not integral")
            return int(d)
        if type_ == "decimal":
            return canon_decimal(value)
        if type_ == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, int) and value in (0, 1):
                return bool(value)
            s = str(value).strip().lower()
            if s in ("true", "1", "yes"):
                return True
            if s in ("false", "0", "no"):
                return False
            raise TypeErrorValue("not a boolean")
        if type_ == "datetime":
            if isinstance(value, datetime):
                return value.isoformat()
            return datetime.fromisoformat(str(value)).isoformat()
        if type_ == "sha256":
            s = str(value).strip().lower()
            if not _SHA.match(s):
                raise TypeErrorValue("not a sha256 hex digest")
            return s
    except TypeErrorValue as e:
        raise TypeErrorValue(f"column {column}: {e}: {value!r}") from None
    except (ValueError, InvalidOperation) as e:
        raise TypeErrorValue(f"column {column}: cannot convert {value!r} to {type_}: {e}") from None
    raise TypeErrorValue(f"unknown type {type_}")


def normalize_for_compare(value: Any, type_: str, rules: dict | None) -> Any:
    """Normalisation used only for comparison (declared per column in the view)."""
    if value is None:
        return None
    rules = rules or {}
    if type_ == "decimal":
        return Decimal(value)  # numeric equality: "8.50" == "8.5"
    if isinstance(value, str):
        s = value
        if rules.get("newlines", True):
            s = s.replace("\r\n", "\n").replace("\r", "\n")
        if rules.get("strip"):
            s = s.strip()
        if rules.get("collapse_ws"):
            s = re.sub(r"\s+", " ", s)
        if rules.get("casefold"):
            s = s.casefold()
        if rules.get("nfkc"):
            import unicodedata

            s = unicodedata.normalize("NFKC", s)
        return s
    return value
