"""Regression coverage for connection-string redaction and detection."""

from statistics import median
from time import perf_counter

import pytest
from semantica_dataagent.semantic_overrides import (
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
def test_connection_string_scrubbing_large_text(line: str, expected_line: str) -> None:
    repeats = 100_000 // len(line) + 1
    value = line * repeats
    expected = expected_line * repeats
    elapsed = []
    for _ in range(3):
        started = perf_counter()
        actual = scrub_untrusted_text(value)
        elapsed.append(perf_counter() - started)
        assert actual == expected
    assert median(elapsed) < 0.5
