"""openspec fix-classifier-input-text D4: input cleaning before the cap.

Fixtures are synthetic — shaped like the Coursera / SMBC mails from #11,
never copied from real mail.
"""

from __future__ import annotations

from datetime import datetime, timezone

from zashiki_warasi.classifier.text_clean import clean_text, shorten_urls
from zashiki_warasi.classifier.truncation import (
    CLASSIFIER_BODY_PREFIX_CHARS,
    CLASSIFIER_INPUT_VERSION,
    build_classifier_input,
)
from zashiki_warasi.core.schemas import EmailMessage

_PAD = "\u034f\u200c\u00ad " * 1000
_TRACKING = "https://link.coursera.org/f/a/" + "Xy9_-" * 60 + "?utm=1#frag"


def _email(body_plain: str) -> EmailMessage:
    return EmailMessage(
        id="msg-clean",
        thread_id="t",
        history_id=1,
        from_address="no-reply@example.com",
        subject="Weekly picks",
        snippet="",
        body_plain=body_plain,
        body_html=None,
        received_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
    )


class TestCleanText:
    def test_literal_entities(self):
        assert clean_text("Find&nbsp;your&nbsp;AI&nbsp;Series") == (
            "Find your AI Series")

    def test_invisible_characters_removed(self):
        raw = "a\u034fb\u200bc\u200cd\u200de\u2007f\u2060g\ufeffh\u00adi"
        assert clean_text(raw) == "abcdefghi"

    def test_entity_encoded_invisibles_removed_too(self):
        assert clean_text("x&zwnj;&shy;y") == "xy"

    def test_whitespace_collapsed(self):
        raw = "a \t\u00a0 b  \r\n  \r\n\r\n\r\n c\u3000d"
        assert clean_text(raw) == "a b\n\nc d"

    def test_query_string_ampersands_untouched(self):
        # html.unescape alone would yield "®ion", "×tamp", "¤cy".
        url = "https://x.example/j?id=1&region=jp&timestamp=5&currency=JPY"
        assert clean_text(f"pay at {url}") == f"pay at {url}"

    def test_numeric_references(self):
        assert clean_text("caf&#233; &#x2014; ok") == "café — ok"

    def test_visible_text_and_urls_untouched(self):
        raw = "三井住友カード ご利用明細 https://example.jp/a?b=1"
        assert clean_text(raw) == raw


class TestShortenUrls:
    def test_tracking_url_reduced_to_host(self):
        assert shorten_urls(f"Enroll ({_TRACKING})") == (
            "Enroll ((link.coursera.org))")

    def test_bare_host_and_port(self):
        assert shorten_urls("see http://example.com:8080, then") == (
            "see (example.com:8080), then")


class TestClassifierInputV2:
    def test_version_pinned(self):
        assert CLASSIFIER_INPUT_VERSION == 2

    def test_preheader_padding_does_not_consume_budget(self):
        out = build_classifier_input(
            _email(_PAD + "\nMachine Learning Specialization\nDeep Learning"))
        assert "Machine Learning Specialization" in out
        assert "Deep Learning" in out
        assert not any(c in out for c in "\u034f\u200c\u00ad")

    def test_tracking_urls_do_not_consume_budget(self):
        body = "\n".join(f"Course {i} ({_TRACKING})" for i in range(40))
        out = build_classifier_input(_email(body))
        assert "Course 39 ((link.coursera.org))" in out
        assert "/f/a/" not in out

    def test_cap_applies_after_cleaning(self):
        out = build_classifier_input(_email(_PAD + "字" * 5000))
        body = out.split("\n\n", 1)[1]
        assert body == "字" * CLASSIFIER_BODY_PREFIX_CHARS

    def test_all_invisible_body_yields_subject_only(self):
        assert build_classifier_input(_email(_PAD)) == "Weekly picks"
