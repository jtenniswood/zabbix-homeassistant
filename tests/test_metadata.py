"""Verify Zabbix value-map comparison rules."""

import pytest

from custom_components.zabbix_monitor.metadata import ValueMapping, mapped_label


@pytest.mark.parametrize(
    ("raw", "numeric", "kind", "rule"),
    [
        ("1.0", True, "0", "1"),
        ("offline", False, "0", "offline"),
        ("42", True, "1", "42"),
        ("-1", True, "2", "0"),
        ("-2.5", True, "3", "-4--2,5"),
        ("1200", True, "3", "1K-2K"),
        ("offline", False, "4", "^off"),
    ],
)
def test_zabbix_value_map(raw, numeric, kind, rule):
    assert (
        mapped_label(
            raw,
            numeric,
            (ValueMapping("5", "", "Other"), ValueMapping(kind, rule, "Match")),
        )
        == "Match"
    )


def test_invalid_mapping_uses_default():
    assert (
        mapped_label(
            "offline",
            False,
            (ValueMapping("4", "[", "Invalid"), ValueMapping("5", "", "Other")),
        )
        == "Other"
    )
