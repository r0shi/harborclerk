"""`log_safe`: a user-supplied value interpolated into a log message stays on one line (CWE-117)."""

import logging
import uuid

import pytest

from harbor_clerk.log_setup import log_safe


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("a\nb", "a\\nb"),
        ("a\rb", "a\\rb"),
        ("a\r\nb", "a\\r\\nb"),
        ("a\tb", "a\\tb"),
        ("a\x00b", "a\\x00b"),
        ("a\x1b[31mb", "a\\x1b[31mb"),  # no ANSI sequence reaches a terminal
        ("a\x7fb", "a\\x7fb"),
        ("a\x85b", "a\\x85b"),  # NEL
        ("a b", "a\\u2028b"),  # line separator
        ("a b", "a\\u2029b"),  # paragraph separator
    ],
)
def test_control_characters_are_escaped(raw, escaped):
    assert log_safe(raw) == escaped


def test_a_forged_record_stays_on_the_line_it_came_in_on():
    forged = "x\n2026-12-10 00:00:00,000 INFO harbor_clerk.auth admin logged in"
    assert len(log_safe(forged).splitlines()) == 1


def test_backslash_is_escaped_so_an_escape_is_unambiguous():
    # A literal backslash-n typed by the caller must not read as an escaped newline.
    assert log_safe("a\\nb") == "a\\\\nb"
    assert log_safe("a\\nb") != log_safe("a\nb")


def test_printable_text_is_unchanged():
    text = "Résumé – 日本語 report (v2).pdf"
    assert log_safe(text) == text


def test_non_string_values_are_rendered_with_str():
    value = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert log_safe(value) == str(value)
    assert log_safe(ValueError("bad\nvalue")) == "bad\\nvalue"
    assert log_safe(None) == "None"


def test_the_model_restart_reason_is_logged_on_one_line(monkeypatch, caplog):
    """A representative site: the reason names the model id the request sent."""
    from harbor_clerk.llm import health

    monkeypatch.setattr(health, "_signal_restart", lambda: None)
    with caplog.at_level(logging.INFO, logger="harbor_clerk.llm.health"):
        health.request_llm_restart("model switch 'a' → 'b\nFAKE RECORD'")
    [record] = [r for r in caplog.records if r.name == "harbor_clerk.llm.health"]
    message = record.getMessage()
    assert "\n" not in message
    assert "b\\nFAKE RECORD" in message
