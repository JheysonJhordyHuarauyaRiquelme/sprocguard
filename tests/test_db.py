import datetime as dt
import ipaddress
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
        (dt.timedelta(days=3), "P3D"),
        (dt.timedelta(hours=5, minutes=30), "PT5H30M"),
        (dt.timedelta(seconds=45), "PT45S"),
        (dt.timedelta(microseconds=500000), "PT0.5S"),
        (dt.timedelta(0), "PT0S"),
        (dt.timedelta(days=-1, hours=-2), "-P1DT2H"),
    ],
)
def test_timedelta_uses_iso_duration(value, expected):
    assert normalize_value(value) == expected


def test_list_and_array_normalized_recursively():
    val = [Decimal("10.5"), True, dt.date(2026, 1, 1), [Decimal("2.0")]]
    expected = ["10.5", 1, "2026-01-01", ["2.0"]]
    assert normalize_value(val) == expected


def test_dict_json_normalized_recursively():
    val = {
        "price": Decimal("19.99"),
        "active": True,
        "tags": [Decimal("1"), "sale"],
        "nested": {"created": dt.date(2026, 5, 20)},
    }
    expected = {
        "price": "19.99",
        "active": 1,
        "tags": ["1", "sale"],
        "nested": {"created": "2026-05-20"},
    }
    assert normalize_value(val) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (ipaddress.IPv4Address("192.168.1.1"), "192.168.1.1"),
        (ipaddress.IPv6Address("2001:db8::1"), "2001:db8::1"),
        (ipaddress.IPv4Network("10.0.0.0/24"), "10.0.0.0/24"),
        (ipaddress.IPv6Network("2001:db8::/32"), "2001:db8::/32"),
    ],
)
def test_ipaddress_becomes_string(value, expected):
    assert normalize_value(value) == expected


class _FakeRange:
    def __init__(self, lower, upper, bounds="[)"):
        self.lower = lower
        self.upper = upper
        self.bounds = bounds


def test_range_normalized_to_dict():
    r = _FakeRange(Decimal("10.5"), Decimal("20.0"), "[)")
    expected = {"lower": "10.5", "upper": "20.0", "bounds": "[)"}
    assert normalize_value(r) == expected
