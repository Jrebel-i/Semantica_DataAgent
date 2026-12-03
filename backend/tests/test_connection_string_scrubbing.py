"""Regression coverage for connection-string redaction and detection."""

from statistics import median
from time import perf_counter

import pytest

from semantica_dataagent.semantic_overrides import (
    _SECRET_PATTERNS,
    scan_secrets_and_injections,
    scrub_untrusted_text,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("postgresql://u:p@h/db", "[REDACTED]h/db"),
        ("mysql+pymysql://u:p@h/db", "[REDACTED]h/db"),
        ("redis://:pw@h", "redis://:pw@h"),
        ("s3+custom://u:p@bucket", "[REDACTED]bucket"),
        ("POSTGRESQL://u:p@h", "POSTGRESQL://u:p@h"),
        ("PostgreSQL://u:p@h", "PostgreSQL://u:p@h"),
        ("postgresql://u:p@h:5432/db", "[REDACTED]h:5432/db"),
        ("postgresql://u%40x:p%2Fq@h", "[REDACTED]h"),
        ("db=mysql://u:p@a and redis://u:p@b", "db=[REDACTED]a and [REDACTED]b"),
        ("mysql://u:p@a\nredis://u:p@b", "[REDACTED]a\n[REDACTED]b"),
        ("前缀mysql://u:p@主机后缀", "前缀[REDACTED]主机后缀"),
        ("http://example.com/a:b", "http://example.com/a:b"),
        ("scheme://user@host", "scheme://user@host"),
        ("42+.-mysql://u:p@h", "42+.-[REDACTED]h"),
        ("42+.-://u:p@h", "42+.-://u:p@h"),
        ("a" * 256 + "://u:p@h", "[REDACTED]h"),
        ("scheme://user:@host", "scheme://user:@host"),
        ("scheme://user:pa:ss@host", "[REDACTED]host"),
        ("one://u:p@two://v:q@host", "[REDACTED][REDACTED]host"),
        ("scheme://user:p/a@host", "scheme://user:p/a@host"),
        ("x://q://u:p@host", "x://[REDACTED]host"),
    ],
)
def test_connection_string_redaction_and_detection(value: str, expected: str) -> None:
    assert scrub_untrusted_text(value) == expected
    expected_errors = (
        ["Detected potential secret/credential (connection_string) in <text>"]
        if expected != value
        else []
    )
    assert scan_secrets_and_injections(value) == expected_errors


def test_connection_string_checks_each_scheme_run_from_its_start() -> None:
    pattern = dict(_SECRET_PATTERNS)["connection_string"]
    value = " db+custom://u:p@host/db"
    start = 1
    assert pattern.match(value, start) is not None
    for offset in range(start + 1, value.index(":")):
        assert pattern.match(value, offset) is None, (
            f"retried scheme at offset {offset}"
        )


@pytest.mark.parametrize(
    ("line", "expected_line"),
    [
        pytest.param(
            "ordinary documentation\n", "ordinary documentation\n", id="prose"
        ),
        pytest.param("file+name-2026.log\n", "file+name-2026.log\n", id="identifiers"),
        pytest.param(
            "https://example.test/path\n", "https://example.test/path\n", id="urls"
        ),
        pytest.param(
            "db=postgresql://u:p@host/db and https://example.test/path\n",
            "db=[REDACTED]host/db and https://example.test/path\n",
            id="mixed",
        ),
    ],
)
def test_connection_string_scrubbing_many_short_lines(
    line: str, expected_line: str
) -> None:
    repeats = 100_000 // len(line) + 1
    assert_scrubs_quickly(line * repeats, expected_line * repeats)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(
            "db" + "z" * 100_000 + "://u:p@host/db",
            "[REDACTED]host/db",
            id="long-scheme",
        ),
        pytest.param(
            "db+" + "driver.2026-" * 9_000 + "://u:p@host/db",
            "[REDACTED]host/db",
            id="compound-scheme",
        ),
        pytest.param(
            "db://u:" + "p%2Fq" * 20_000 + "@host/db",
            "[REDACTED]host/db",
            id="long-password",
        ),
        pytest.param(
            "source=2026-" + "catalog." * 12_500 + "db://u:p@host/db",
            "source=2026-[REDACTED]host/db",
            id="long-scheme-with-prefix",
        ),
    ],
)
def test_connection_string_scrubbing_long_valid_values(
    value: str, expected: str
) -> None:
    assert_scrubs_quickly(value, expected)


@pytest.mark.parametrize(
    ("suffix", "expected_suffix"),
    [
        pytest.param("", "", id="prose"),
        pytest.param("daily+rollup-2026", "daily+rollup-2026", id="identifier"),
        pytest.param("db=postgresql://u:p", "db=postgresql://u:p", id="incomplete"),
        pytest.param(
            "db=postgresql://u:p@host/db",
            "db=[REDACTED]host/db",
            id="connection-string",
        ),
    ],
)
def test_connection_string_scrubbing_linear_on_plain_text(
    suffix: str, expected_suffix: str
) -> None:
    prefix = "Daily totals are reconciled against the source ledger. " * 1_900
    value = prefix + suffix
    assert_scrubs_quickly(value, prefix + expected_suffix)
    expected_errors = (
        ["Detected potential secret/credential (connection_string) in <text>"]
        if suffix != expected_suffix
        else []
    )
    assert scan_secrets_and_injections(value) == expected_errors


@pytest.mark.parametrize(
    ("value", "expected", "expected_errors"),
    [
        pytest.param("a" * 100_000, "a" * 100_000, [], id="a"),
        pytest.param("ab+" * 33_000, "ab+" * 33_000, [], id="ab"),
        pytest.param(
            "x://u:" + "p" * 100_000,
            "x://u:" + "p" * 100_000,
            [],
            id="incomplete",
        ),
        pytest.param(
            "a" * 100_000 + " db=postgresql://u:p@host/db",
            "a" * 100_000 + " db=[REDACTED]host/db",
            ["Detected potential secret/credential (connection_string) in <text>"],
            id="mixed",
        ),
    ],
)
def test_connection_string_scrubbing_linear_on_long_runs(
    value: str, expected: str, expected_errors: list[str]
) -> None:
    assert_scrubs_quickly(value, expected)
    assert scan_secrets_and_injections(value) == expected_errors


def assert_scrubs_quickly(value: str, expected: str) -> None:
    elapsed = []
    for _ in range(3):
        started = perf_counter()
        actual = scrub_untrusted_text(value)
        elapsed.append(perf_counter() - started)
        assert actual == expected
    median_elapsed = median(elapsed)
    assert median_elapsed < 0.5, f"median scrubbing time: {median_elapsed:.3f}s"
