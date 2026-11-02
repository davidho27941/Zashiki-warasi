"""EmailAnalysis schema validators (importance coercion regression)."""

from __future__ import annotations

import pytest

from zashiki_warasi.core.schemas import EmailAnalysis, ExpenseDraft


def _make(importance) -> EmailAnalysis:
    return EmailAnalysis(
        importance=importance,
        urgency="normal",
        category="其他",
        summary="x",
    )


class TestImportanceCoercion:
    """llama.cpp + ChatOpenAI.with_structured_output() sometimes lets
    the model return importance as a string. Pydantic should still
    yield a valid int 1-5 rather than blowing up the agent."""

    def test_int_passes_through(self):
        assert _make(4).importance == 4

    @pytest.mark.parametrize(
        "raw,expected",
        [("1", 1), ("3", 3), ("5", 5)],
    )
    def test_digit_string_coerced(self, raw, expected):
        assert _make(raw).importance == expected

    def test_digit_with_trailing_label(self):
        # Model sometimes returns "4 (重要)" or "4 重要".
        assert _make("4 (重要)").importance == 4
        assert _make("4 重要").importance == 4

    @pytest.mark.parametrize(
        "label,expected",
        [
            ("非常不重要", 1),
            ("不重要", 2),
            ("普通", 3),
            ("重要", 4),
            ("非常重要", 5),
        ],
    )
    def test_chinese_labels_coerced(self, label, expected):
        assert _make(label).importance == expected

    @pytest.mark.parametrize(
        "label,expected",
        [
            ("very low", 1),
            ("low", 2),
            ("medium", 3),
            ("high", 4),
            ("very high", 5),
        ],
    )
    def test_english_labels_coerced(self, label, expected):
        assert _make(label).importance == expected

    def test_out_of_range_rejected(self):
        # ge/le bounds still enforced after coercion.
        with pytest.raises(Exception):
            _make(0)
        with pytest.raises(Exception):
            _make(6)
        with pytest.raises(Exception):
            _make("7")

    def test_garbage_string_rejected(self):
        # Unmappable labels surface as validation error so we know.
        with pytest.raises(Exception):
            _make("definitely not a level")


# --- AnalysisFailed ---


class TestAnalysisFailedReasons:
    """`reason` is a Literal with two variants, each mapping to a
    distinct operator remediation. Test both round-trip and reject
    unknown values so a typo in code doesn't silently coerce."""

    def test_content_too_long_roundtrip(self):
        from zashiki_warasi.core.schemas import AnalysisFailed

        af = AnalysisFailed(
            reason="content_too_long",
            detail="prompt=1745 completion=31023",
        )
        assert af.kind == "analysis_failed"
        assert af.reason == "content_too_long"
        assert af.detail == "prompt=1745 completion=31023"

    def test_prompt_too_long_roundtrip(self):
        """New variant added by handle-analyze-prompt-overflow. Same
        shape as content_too_long, different Literal value so the
        formatter can branch cleanly."""
        from zashiki_warasi.core.schemas import AnalysisFailed

        af = AnalysisFailed(
            reason="prompt_too_long",
            detail="prompt=58245 n_ctx=32768",
        )
        assert af.kind == "analysis_failed"
        assert af.reason == "prompt_too_long"
        assert af.detail == "prompt=58245 n_ctx=32768"

    def test_unknown_reason_rejected(self):
        """Guard against typos ("prompt_to_long", "content_too_ling",
        etc.) — Literal must fail-fast at construction, not silently
        accept."""
        from zashiki_warasi.core.schemas import AnalysisFailed

        with pytest.raises(Exception):
            AnalysisFailed(reason="prompt_to_long")  # typo

    def test_detail_optional(self):
        """detail can be None — some failure modes may not have a
        useful numeric summary to attach."""
        from zashiki_warasi.core.schemas import AnalysisFailed

        af = AnalysisFailed(reason="prompt_too_long")
        assert af.detail is None


class TestExpenseDraftCoercion:
    """Off-schema LLM values are coerced, never raised: a validation
    error aborts the poll tick (an SGD receipt once blocked it)."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("JPY", "JPY"),
            ("SGD", "SGD"),
            (" eur ", "EUR"),
            ("S$", None),
            ("新台幣", None),
            ("USDT", None),
            (None, None),
        ],
    )
    def test_currency(self, raw, expected):
        assert ExpenseDraft(currency=raw).currency == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("PayPay", "PayPay"), ("Apple Pay", "其他"), (None, None)],
    )
    def test_payment_method(self, raw, expected):
        assert ExpenseDraft(payment_method=raw).payment_method == expected
