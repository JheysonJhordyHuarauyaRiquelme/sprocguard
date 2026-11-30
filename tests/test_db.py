import datetime as dt
import ipaddress
import json
import uuid
from decimal import Decimal

import pytest

from sprocguard.db import normalize_value


class _Custom:
    def __str__(self) -> str:
        return "custom-value"


@pytest.mark.parametrize("value", [None, "text", 42, 1.5])
def test_plain_values_are_unchanged(value):
    assert normalize_value(value) == value
    assert type(normalize_value(value)) is type(value)


@pytest.mark.parametrize(("value", "expected"), [(True, 1), (False, 0)])
def test_bool_becomes_int(value, expected):
    result = normalize_value(value)
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("33.750"), "33.750"),
        (Decimal("1E+2"), "100"),
        (Decimal("-0.0001"), "-0.0001"),
    ],
)
def test_decimal_keeps_precision_without_scientific_notation(value, expected):
    assert normalize_value(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (dt.datetime(2026, 11, 16, 9, 30, 15, 123000), "2026-11-16T09:30:15.123000"),
        (dt.date(2026, 11, 16), "2026-11-16"),
        (dt.time(9, 30, 15), "09:30:15"),
    ],
)
def test_dates_and_times_use_iso_format(value, expected):
    assert normalize_value(value) == expected


@pytest.mark.parametrize("value", [b"\x01\xab", bytearray(b"\x01\xab"), memoryview(b"\x01\xab")])
def test_binary_becomes_upper_case_hex(value):
    assert normalize_value(value) == "0x01AB"


def test_uuid_becomes_upper_case_string():
    value = uuid.UUID("6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b")
    assert normalize_value(value) == "6F1C2A3B-4D5E-4F60-8A7B-9C0D1E2F3A4B"


def test_other_objects_use_str():
    assert normalize_value(_Custom()) == "custom-value"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (dt.timedelta(days=1, hours=2), "P1DT2H"),
        (dt.timedelta(), "PT0S"),
        (dt.timedelta(microseconds=1), "PT0.000001S"),
        (dt.timedelta(seconds=61, microseconds=123000), "PT1M1.123S"),
        (dt.timedelta(seconds=-1), "-PT1S"),
        (dt.timedelta(days=-2, hours=-3), "-P2DT3H"),
        (dt.timedelta.max, "P999999999DT23H59M59.999999S"),
    ],
)
def test_intervals_are_exact_iso_durations(value, expected):
    assert normalize_value(value) == expected


def test_nested_arrays_and_json_values_are_normalized_without_mutation():
    value = {"rows": [[Decimal("1.200"), dt.date(2026, 11, 30)], None], "enabled": True}
    result = normalize_value(value)
    assert result == {"rows": [["1.200", "2026-11-30"], None], "enabled": 1}
    assert value["rows"][0][0] == Decimal("1.200")
    assert value["enabled"] is True
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize(
    "value",
    [
        ipaddress.ip_address("192.0.2.1"),
        ipaddress.ip_address("2001:db8::1"),
        ipaddress.ip_network("192.0.2.0/24"),
        ipaddress.ip_network("2001:db8::/32"),
    ],
)
def test_network_values_are_strings(value):
    assert normalize_value(value) == str(value)


class _Range:
    """psycopg Range's public bound properties, without importing a driver."""

    def __init__(self, lower=None, upper=None, bounds="[)", empty=False):
        self.lower = lower
        self.upper = upper
        self.isempty = empty
        self.lower_inc = not empty and lower is not None and bounds[0] == "["
        self.upper_inc = not empty and upper is not None and bounds[1] == "]"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            _Range(Decimal("1.25"), Decimal("2.50")),
            {"lower": "1.25", "upper": "2.50", "bounds": "[)"},
        ),
        (
            _Range(None, dt.date(2026, 11, 30), "(]"),
            {"lower": None, "upper": "2026-11-30", "bounds": "(]"},
        ),
        (_Range(), {"lower": None, "upper": None, "bounds": "()"}),
        (_Range(empty=True), {"lower": None, "upper": None, "bounds": ""}),
    ],
)
def test_ranges_keep_normalized_bounds_and_distinguish_empty(value, expected):
    assert normalize_value(value) == expected
