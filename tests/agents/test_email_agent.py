"""Behavioural tests for EmailAgent.

The LLM is mocked out — we never actually invoke a model. The
checkpointer uses LangGraph's `InMemorySaver` and the DB uses
SQLite in memory, so these tests run in <1s with no external
dependencies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from zashiki_warasi.agents.email_agent import EmailAgent
from zashiki_warasi.core.models import Base
from zashiki_warasi.core.models import EmailAnalysis as EmailAnalysisORM
from zashiki_warasi.core.schemas import (
    AnalysisFailed,
    EmailAnalysis,
    EmailMessage,
)


def _make_length_finish_error(
    prompt_tokens: int = 31059, completion_tokens: int = 1709
):
    """Build a real `LengthFinishReasonError` — its `__init__` needs a
    valid ChatCompletion, so we synthesise a minimal one instead of
    reaching for `MagicMock(spec=...)` which would fail pydantic
    validation in `_parse_chat_completion`."""
    from openai import LengthFinishReasonError
    from openai.types.chat.chat_completion import (
        ChatCompletion,
        ChatCompletionMessage,
        Choice,
    )
    from openai.types.completion_usage import CompletionUsage

    completion = ChatCompletion(
        id="c-1",
        created=0,
        model="test",
        object="chat.completion",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant", content="partial"
                ),
                finish_reason="length",
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )
    return LengthFinishReasonError(completion=completion)


def _make_bad_request_error(body: dict, message: str = "Bad Request"):
    """Build a real `openai.BadRequestError` — its constructor requires
    a real `httpx.Response` because internal `.status_code` /
    `.headers` / `.text` accesses happen. Synthesise the minimum
    viable request/response pair from httpx primitives; do NOT reach
    for MagicMock because openai's `APIStatusError.__init__` calls
    `response.request.url` etc.
    """
    import json as _json

    import httpx
    from openai import BadRequestError

    request = httpx.Request("POST", "http://test/v1/chat/completions")
    response = httpx.Response(
        status_code=400,
        request=request,
        headers={"content-type": "application/json"},
        content=_json.dumps(body).encode("utf-8"),
    )
    return BadRequestError(message=message, response=response, body=body)


@dataclass
class MockChat:
    """Bundle returned by the mock_chat_model fixture.

    `model` is the BaseChatModel mock (assert against
    with_structured_output);  `structured` is the runnable returned by
    .with_structured_output() (assert against invoke).
    """

    model: MagicMock
    structured: MagicMock


# ---------- fixtures ----------


@pytest.fixture
def session_factory():
    """In-memory SQLite with our domain tables created on the fly."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def fake_email() -> EmailMessage:
    return EmailMessage(
        id="msg-abc",
        thread_id="thread-1",
        history_id=12345,
        from_address="alice@example.com",
        to_addresses=["me@example.com"],
        cc_addresses=[],
        subject="Quarterly report",
        snippet="Here is the Q2 report.",
        body_plain="Please review the attached quarterly report by Friday.",
        body_html="<p>Please review the attached quarterly report.</p>",
        received_at=datetime(2026, 6, 22, 10, 0, tzinfo=timezone.utc),
        labels=["INBOX", "UNREAD"],
        attachments=[],
    )


@pytest.fixture
def fixed_analysis() -> EmailAnalysis:
    return EmailAnalysis(
        importance=4,
        urgency="urgent",
        category="會議邀請",
        summary="Quarterly report needs review by Friday.",
        keywords=["report", "Q2", "Friday"],
    )


@pytest.fixture
def mock_chat_model(monkeypatch, fixed_analysis) -> MockChat:
    """Patch get_chat_model so EmailAgent's analyze node uses a mock."""
    structured = MagicMock(name="structured_output")
    structured.invoke.return_value = fixed_analysis

    model = MagicMock(name="chat_model")
    model.with_structured_output.return_value = structured

    monkeypatch.setattr(
        "zashiki_warasi.agents.email_agent.get_chat_model",
        lambda *a, **kw: model,
    )
    return MockChat(model=model, structured=structured)


@pytest.fixture
def mock_notifier() -> MagicMock:
    """Default mock for tests that don't care about telegram delivery."""
    return MagicMock(name="notifier")


@pytest.fixture
def mock_client() -> MagicMock:
    """GmailClient mock — expense subgraph uses it for get_attachment."""
    return MagicMock(name="gmail_client")


@pytest.fixture
def agent(
    session_factory, mock_chat_model, mock_notifier, mock_client
) -> EmailAgent:
    return EmailAgent(
        checkpointer=InMemorySaver(),
        session_factory=session_factory,
        notifier=mock_notifier,
        client=mock_client,
    )


def _count_analyses(session_factory) -> int:
    with session_factory() as session:
        return session.scalar(
            select(func.count()).select_from(EmailAnalysisORM)
        )


# ---------- persistence ----------


class TestPersistence:
    def test_creates_row_with_correct_fields(
        self, agent, fake_email, session_factory
    ):
        agent.handle_email(fake_email)

        with session_factory() as session:
            row = session.get(EmailAnalysisORM, fake_email.id)

        assert row is not None
        assert row.message_id == fake_email.id
        assert row.category == "會議邀請"
        assert row.importance == 4
        assert row.urgency == "urgent"
        assert row.summary == "Quarterly report needs review by Friday."
        assert row.keywords == ["report", "Q2", "Friday"]

    def test_analyzed_at_populated(
        self, agent, fake_email, session_factory
    ):
        agent.handle_email(fake_email)
        with session_factory() as session:
            row = session.get(EmailAnalysisORM, fake_email.id)
        assert row.analyzed_at is not None


# ---------- idempotency ----------


class TestIdempotency:
    def test_second_call_does_not_duplicate(
        self, agent, fake_email, session_factory
    ):
        agent.handle_email(fake_email)
        agent.handle_email(fake_email)
        assert _count_analyses(session_factory) == 1

    def test_different_emails_create_separate_rows(
        self, agent, fake_email, session_factory
    ):
        agent.handle_email(fake_email)
        other = fake_email.model_copy(update={"id": "msg-xyz"})
        agent.handle_email(other)
        assert _count_analyses(session_factory) == 2


# ---------- LLM invocation ----------


class TestLLMInvocation:
    def test_llm_invoked_once_per_email(
        self, agent, fake_email, mock_chat_model
    ):
        agent.handle_email(fake_email)
        assert mock_chat_model.structured.invoke.call_count == 1

    def test_with_structured_output_uses_email_analysis_schema(
        self, agent, mock_chat_model
    ):
        # Analyze uses the active taxonomy's output model (v1 by
        # default); the expense subgraph (built in __init__) also calls
        # with_structured_output(ExpenseDraft) on the same model.
        from zashiki_warasi.core.schemas import AnalysisOutputV1, ExpenseDraft

        targets = [
            c.args[0]
            for c in mock_chat_model.model.with_structured_output.call_args_list
        ]
        assert AnalysisOutputV1 in targets
        assert ExpenseDraft in targets

    def test_system_prompt_starts_correctly(
        self, agent, fake_email, mock_chat_model
    ):
        agent.handle_email(fake_email)
        messages = mock_chat_model.structured.invoke.call_args.args[0]
        # New prompt is Chinese; check for a stable marker phrase
        assert "電子郵件分析助理" in messages[0].content

    def test_system_prompt_lists_aggregate_categories(
        self, agent, fake_email, mock_chat_model
    ):
        # 點數資訊彙整 and 消費資訊彙整 were added so the LLM doesn't
        # have to fall back to 其他 for Rakuten point / credit-card
        # roll-up notifications.
        agent.handle_email(fake_email)
        prompt = mock_chat_model.structured.invoke.call_args.args[0][0].content
        assert "點數資訊彙整" in prompt
        assert "消費資訊彙整" in prompt

    def test_system_prompt_disambiguates_points_vs_expense(
        self, agent, fake_email, mock_chat_model
    ):
        # Rakuten / d points must NOT route to the expense subgraph.
        agent.handle_email(fake_email)
        prompt = mock_chat_model.structured.invoke.call_args.args[0][0].content
        assert "點數消費" in prompt or "點數" in prompt
        # The rule must explicitly say it's not a 消費支出.
        assert "不視為「消費支出」" in prompt or "不要" in prompt

    def test_system_prompt_requires_payment_specifics_in_summary(
        self, agent, fake_email, mock_chat_model
    ):
        # We deliberately reverted the earlier "do NOT include
        # amounts/time/vendor in summary" rule — too much info was
        # lost for non-expense emails that have no structured-data
        # fallback (points, aggregates, bills).
        agent.handle_email(fake_email)
        prompt = mock_chat_model.structured.invoke.call_args.args[0][0].content
        assert "金額" in prompt
        assert "時間" in prompt
        # Either 地點 (location) or 來源 (source) should appear.
        assert "地點" in prompt or "來源" in prompt

    def test_user_prompt_contains_email_fields(
        self, agent, fake_email, mock_chat_model
    ):
        agent.handle_email(fake_email)
        messages = mock_chat_model.structured.invoke.call_args.args[0]
        user_content = messages[1].content
        assert "alice@example.com" in user_content
        assert "Quarterly report" in user_content
        assert "2026-06-22" in user_content
        assert "Please review the attached" in user_content

    def test_body_plain_preferred_over_snippet(
        self, agent, fake_email, mock_chat_model
    ):
        agent.handle_email(fake_email)
        user_content = mock_chat_model.structured.invoke.call_args.args[0][1].content
        assert "Please review the attached" in user_content
        # snippet text is a different string in our fixture
        assert "Here is the Q2 report." not in user_content

    def test_falls_back_to_snippet_when_body_plain_missing(
        self, agent, mock_chat_model
    ):
        email = EmailMessage(
            id="msg-no-body",
            thread_id="t-x",
            history_id=200,
            from_address="x@y.com",
            subject="No body",
            snippet="snippet only",
            body_plain=None,
            received_at=datetime(2026, 6, 22, tzinfo=timezone.utc),
        )
        agent.handle_email(email)
        user_content = mock_chat_model.structured.invoke.call_args.args[0][1].content
        assert "snippet only" in user_content

    def test_falls_back_to_html_when_body_plain_missing(
        self, agent, mock_chat_model
    ):
        # HTML-only email (modern e-receipt). Analyze sees the
        # converted HTML rather than the ~200-char snippet.
        email = EmailMessage(
            id="msg-html-only",
            thread_id="t-h",
            history_id=300,
            from_address="auto@merchant.example",
            subject="Receipt",
            snippet="short preview",
            body_plain=None,
            body_html=(
                "<html><body>"
                "<h2>Order Confirmation</h2>"
                "<p>Total: <b>¥1,198</b></p>"
                "<p>Vendor: スターバックス 渋谷店</p>"
                "</body></html>"
            ),
            received_at=datetime(2026, 6, 22, tzinfo=timezone.utc),
        )
        agent.handle_email(email)
        user_content = mock_chat_model.structured.invoke.call_args.args[0][1].content
        # HTML text was converted and reached the prompt.
        assert "¥1,198" in user_content
        assert "スターバックス 渋谷店" in user_content
        assert "Order Confirmation" in user_content
        # Snippet was NOT used as fallback (HTML came first).
        assert "short preview" not in user_content

    def test_body_cleaned_but_urls_kept(self, agent, mock_chat_model):
        # openspec fix-classifier-input-text D4: analyze gets
        # clean_text but NOT shorten_urls — the calendar vertical needs
        # the full meeting link.
        email = EmailMessage(
            id="msg-clean",
            thread_id="t-c",
            history_id=500,
            from_address="x@y.com",
            subject="Invite",
            snippet="snippet",
            body_plain=(
                "\u034f\u200c\u00ad " * 50
                + "Join&nbsp;here: https://meet.google.com/abc-defg-hij"
                + "\nPay: https://pay.example/c?id=1&region=jp&currency=JPY"
            ),
            received_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        )
        agent.handle_email(email)
        user_content = mock_chat_model.structured.invoke.call_args.args[0][1].content
        assert "Join here: https://meet.google.com/abc-defg-hij" in user_content
        assert "?id=1&region=jp&currency=JPY" in user_content
        assert "\u034f" not in user_content
        assert "&nbsp;" not in user_content

    def test_plain_preferred_over_html_when_both_present(
        self, agent, mock_chat_model
    ):
        # multipart/alternative — plain wins to keep prompt clean.
        email = EmailMessage(
            id="msg-both",
            thread_id="t-b",
            history_id=400,
            from_address="x@y.com",
            subject="Both",
            snippet="snippet",
            body_plain="PLAIN BODY",
            body_html="<p>HTML BODY VERSION</p>",
            received_at=datetime(2026, 6, 22, tzinfo=timezone.utc),
        )
        agent.handle_email(email)
        user_content = mock_chat_model.structured.invoke.call_args.args[0][1].content
        assert "PLAIN BODY" in user_content
        assert "HTML BODY VERSION" not in user_content


# ---------- None / graceful handling ----------


class TestNoneAnalysis:
    def test_no_persist_when_analysis_is_none(
        self, monkeypatch, session_factory, fake_email
    ):
        structured = MagicMock()
        structured.invoke.return_value = None
        model = MagicMock()
        model.with_structured_output.return_value = structured
        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model",
            lambda *a, **kw: model,
        )

        agent = EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=MagicMock(),
            client=MagicMock(),
        )

        # Must not raise
        agent.handle_email(fake_email)
        assert _count_analyses(session_factory) == 0


# ---------- telegram notify node ----------


class TestNotifyNode:
    def test_notifier_called_once_per_email(
        self, agent, fake_email, mock_notifier
    ):
        agent.handle_email(fake_email)
        assert mock_notifier.send_message.call_count == 1

    def test_message_contains_category_and_importance(
        self, agent, fake_email, mock_notifier
    ):
        agent.handle_email(fake_email)
        text = mock_notifier.send_message.call_args.args[0]
        # New format: [category] in header, ★ for importance
        assert "[會議邀請]" in text
        assert "★" * 4 + "☆" in text  # importance=4 → 4 stars + 1 empty
        # urgency Chinese label
        assert "緊急" in text

    def test_message_contains_from_subject_summary(
        self, agent, fake_email, mock_notifier
    ):
        agent.handle_email(fake_email)
        text = mock_notifier.send_message.call_args.args[0]
        assert "alice@example.com" in text
        assert "Quarterly report" in text
        assert "needs review by Friday" in text

    def test_message_escapes_html_in_user_fields(
        self, agent, mock_chat_model, mock_notifier
    ):
        from zashiki_warasi.core.schemas import EmailAnalysis

        # Inject analysis whose summary has HTML special chars.
        mock_chat_model.structured.invoke.return_value = EmailAnalysis(
            importance=2,
            urgency="none",
            category="其他",
            summary="Review <code> blocks & semicolons",
            keywords=[],
        )
        email = EmailMessage(
            id="msg-html",
            thread_id="t",
            history_id=1,
            from_address="<script>@x.com",
            subject="<b>injected</b>",
            received_at=datetime(2026, 6, 22, tzinfo=timezone.utc),
        )
        agent.handle_email(email)

        text = mock_notifier.send_message.call_args.args[0]
        assert "<script>@x.com" not in text
        assert "&lt;script&gt;@x.com" in text
        assert "<b>injected</b>" not in text
        assert "&lt;b&gt;injected&lt;/b&gt;" in text
        assert "&lt;code&gt; blocks &amp; semicolons" in text

    def test_notifier_failure_blocks_persistence(
        self, agent, fake_email, session_factory, mock_notifier
    ):
        mock_notifier.send_message.side_effect = RuntimeError(
            "telegram unreachable"
        )

        with pytest.raises(RuntimeError, match="telegram unreachable"):
            agent.handle_email(fake_email)

        # No analysis row written — handler exception aborts handle_email
        # before _persist runs. Next tick will retry and (because the
        # checkpoint cached analyze) skip LLM but re-run notify.
        assert _count_analyses(session_factory) == 0

    def test_second_call_after_notify_success_does_not_resend(
        self, agent, fake_email, mock_notifier
    ):
        agent.handle_email(fake_email)
        agent.handle_email(fake_email)
        # Idempotency: LangGraph checkpoint short-circuits both analyze
        # and notify on the second call.
        assert mock_notifier.send_message.call_count == 1

    def test_notify_runs_after_analyze_in_graph(
        self, agent, fake_email, mock_chat_model, mock_notifier
    ):
        # Order assertion via MagicMock parent: attach both as children
        # of a shared parent and inspect mock_calls.
        parent = MagicMock()
        parent.attach_mock(mock_chat_model.structured.invoke, "analyze")
        parent.attach_mock(mock_notifier.send_message, "notify")

        agent.handle_email(fake_email)

        method_order = [c[0] for c in parent.mock_calls]
        assert method_order.index("analyze") < method_order.index("notify")


# ---------- routing: analyze -> expense_sg vs notify ----------


class TestRouting:
    def test_non_expense_category_skips_expense_subgraph(
        self, agent, fake_email, mock_notifier, mock_client
    ):
        # fixed_analysis uses category="會議邀請" (non-expense).
        agent.handle_email(fake_email)
        # Expense subgraph would call client.get_attachment for any PDF
        # attachments; with no PDFs and a non-expense category, the
        # subgraph never runs and get_attachment is never called.
        mock_client.get_attachment.assert_not_called()
        # notify still happens
        mock_notifier.send_message.assert_called_once()

    @pytest.mark.parametrize(
        "category", ["消費支出", "帳單通知"]
    )
    def test_expense_like_categories_route_to_expense(self, category):
        # Direct unit check on the router. Avoids the full subgraph
        # scaffolding — used by the integration test below — since the
        # dispatch logic is the whole point here.
        agent = EmailAgent.__new__(EmailAgent)
        state = {
            "analysis": EmailAnalysis(
                importance=3,
                urgency="normal",
                category=category,
                summary="s",
                keywords=[],
            )
        }
        assert agent._route_by_category(state) == "expense"

    @pytest.mark.parametrize(
        "category",
        [
            "廣告",
            "促銷",
            "點數資訊彙整",
            "消費資訊彙整",
            "訂閱服務",
            "會議邀請",
            "其他",
        ],
    )
    def test_non_expense_categories_route_to_notify(self, category):
        # Regression guard: adding 帳單通知 must NOT also grab 消費資訊
        # 彙整 (multi-txn digests, no per-line detail) or 點數資訊彙整
        # (point notifications, deliberately excluded from expense).
        agent = EmailAgent.__new__(EmailAgent)
        state = {
            "analysis": EmailAnalysis(
                importance=3,
                urgency="normal",
                category=category,
                summary="s",
                keywords=[],
            )
        }
        assert agent._route_by_category(state) == "notify"

    def test_missing_analysis_routes_to_notify(self):
        agent = EmailAgent.__new__(EmailAgent)
        assert agent._route_by_category({"analysis": None}) == "notify"

    def test_expense_category_invokes_expense_subgraph(
        self, monkeypatch, session_factory, fake_email,
        mock_notifier, mock_client,
    ):
        from decimal import Decimal
        from zashiki_warasi.core.schemas import (
            EmailAnalysis,
            ExpenseDraft,
            ExpenseLogged,
        )

        # Analyze returns category="消費支出" → routes to expense_sg.
        expense_analysis = EmailAnalysis(
            importance=3,
            urgency="normal",
            category="消費支出",
            summary="Amazon 訂單確認",
            keywords=["Amazon"],
        )
        draft = ExpenseDraft(
            amount=Decimal("3200"),
            currency="JPY",
            vendor="Amazon.co.jp",
        )

        # mock_chat_model fixture builds ONE structured runnable;
        # analyze and the subgraph each call with_structured_output()
        # → different runnable per call. We need a model where each
        # call returns a distinct mock.
        analyze_runnable = MagicMock(name="analyze_structured")
        analyze_runnable.invoke.return_value = expense_analysis
        extract_runnable = MagicMock(name="extract_structured")
        extract_runnable.invoke.return_value = draft

        model = MagicMock(name="chat_model")
        # First call wraps EmailAnalysis (in EmailAgent.__init__),
        # second wraps ExpenseDraft (in ExpenseSubgraph).
        model.with_structured_output.side_effect = [
            analyze_runnable,
            extract_runnable,
        ]
        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model",
            lambda *a, **kw: model,
        )

        agent = EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )

        agent.handle_email(fake_email)

        # Both LLM runnables invoked exactly once.
        analyze_runnable.invoke.assert_called_once()
        extract_runnable.invoke.assert_called_once()

        # Notify message contains the ExpenseLogged block markers.
        text = mock_notifier.send_message.call_args.args[0]
        assert "已記帳" in text
        assert "3200 JPY" in text
        assert "Amazon.co.jp" in text


# ---------- prompt content regression guards ----------


class TestAnalyzePromptRules:
    """These tests pin specific rules into the analyze prompt so a
    future rewrite cannot silently drop them. Each rule was added in
    response to a concrete misclassification observed in production;
    the comment above each assertion is the incident it guards."""

    def test_boilerplate_disclaimer_rule_present(self):
        # An SMBC Olive デビット notification (single transaction at
        # SEVEN-ELEVEN for 280 JPY) had a boilerplate line about
        # overseas ATM fees (110 JPY). The LLM listed the 110 as a
        # second transaction in the summary. Rule must remind the
        # model that boilerplate disclaimers ≠ transactions.
        from zashiki_warasi.agents.email_agent import ANALYZE_SYSTEM_PROMPT

        assert "反幻想" in ANALYZE_SYSTEM_PROMPT
        assert "boilerplate" in ANALYZE_SYSTEM_PROMPT
        assert "手續費說明" in ANALYZE_SYSTEM_PROMPT

    def test_single_txn_with_boilerplate_stays_expense_category(self):
        # Same SMBC Olive incident: the mail was misclassified as
        # `消費資訊彙整` (multi-transaction digest) because the
        # boilerplate line about ATM fees was interpreted as a second
        # transaction. Rule must clarify that single-transaction +
        # boilerplate stays `消費支出`.
        from zashiki_warasi.agents.email_agent import ANALYZE_SYSTEM_PROMPT

        assert "SMBC Olive" in ANALYZE_SYSTEM_PROMPT
        assert "承認番号" in ANALYZE_SYSTEM_PROMPT
        # Cross-reference the specific number so a rewrite that keeps
        # "SMBC Olive" but loses the concrete example still trips.
        assert "110" in ANALYZE_SYSTEM_PROMPT

    def test_rakuten_flash_notification_stays_digest_category(self):
        # After the SMBC rule was strengthened, the local LLM started
        # over-applying "one amount = one transaction = 消費支出" to
        # a 楽天カード 【速報版】カード利用のお知らせ mail that has
        # ONE aggregate amount but NO vendor and NO 承認番号 — the
        # classic digest pattern. The rule must define "real
        # transaction" strictly enough (all 4 signals: date + vendor
        # + amount + transaction_id) that this mail lands in
        # 消費資訊彙整, not 消費支出.
        from zashiki_warasi.agents.email_agent import ANALYZE_SYSTEM_PROMPT

        assert "速報版" in ANALYZE_SYSTEM_PROMPT
        assert "楽天カード" in ANALYZE_SYSTEM_PROMPT
        # The 4-signal definition — pin the specific phrasing so a
        # rewrite can't relax the vendor/transaction_id requirement.
        assert "四項" in ANALYZE_SYSTEM_PROMPT or "全部四項" in ANALYZE_SYSTEM_PROMPT
        assert "本人利用" in ANALYZE_SYSTEM_PROMPT  # generic-vendor callout


class TestExpenseExtractPromptRules:
    def test_boilerplate_vs_transaction_rule_present(self):
        # If the classification is fixed but a similar mail slips
        # through, we still don't want the extractor to fill
        # `amount=110` from the ATM-fee disclaimer. Rule must guide
        # the LLM to distinguish transaction fields from disclaimer
        # text.
        from zashiki_warasi.agents.verticals.expense import (
            EXPENSE_EXTRACT_SYSTEM_PROMPT,
        )

        assert "條款" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        assert "boilerplate" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        assert "SMBC Olive" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        assert "承認番号" in EXPENSE_EXTRACT_SYSTEM_PROMPT

    def test_positive_amount_extraction_markers_present(self):
        # A first pass at rule 10 was too defensive ("boilerplate
        # 通常只有金額 → 這種數字不是這筆消費的金額") — the local
        # LLM over-applied it and returned amount=None for a valid
        # 803 JPY SMBC Olive charge. The fix reframes rule 10 as
        # positive pattern-matching: show the model the four ◇
        # field mapping and require it to extract each one. These
        # pins guard the positive markers.
        from zashiki_warasi.agents.verticals.expense import (
            EXPENSE_EXTRACT_SYSTEM_PROMPT,
        )

        assert "◇利用金額" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        assert "◇利用日" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        assert "◇利用先" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        # The '必須' word specifically guards against the over-cautious
        # "回 null" default the previous phrasing invited.
        assert "必須" in EXPENSE_EXTRACT_SYSTEM_PROMPT
        # Concrete 803 example so a rewrite that keeps only the
        # abstract mapping still trips.
        assert "803" in EXPENSE_EXTRACT_SYSTEM_PROMPT


# ---------- analyze-model max_tokens wiring ----------


class TestNodeTracing:
    """Every LangGraph node in EmailAgent wraps its body with
    `node_trace(log, name)` and binds `message_id` on the adapter, so
    `grep 'message_id=<id>'` finds one email's entire graph lifecycle
    across module boundaries at DEBUG."""

    def test_analyze_emits_debug_enter_exit_with_message_id(
        self, agent, fake_email, caplog
    ):
        with caplog.at_level(
            logging.DEBUG, logger="zashiki_warasi.agents.email_agent"
        ):
            agent.handle_email(fake_email)
        analyze_records = [
            r for r in caplog.records if "node=analyze" in r.getMessage()
        ]
        # Both enter and exit at DEBUG.
        assert any("enter" in r.getMessage() for r in analyze_records)
        assert any(
            "exit" in r.getMessage() and "elapsed_ms=" in r.getMessage()
            for r in analyze_records
        )
        # message_id propagates onto each record.
        assert all(
            getattr(r, "message_id", None) == fake_email.id
            for r in analyze_records
        )

    def test_notify_emits_debug_enter_exit_with_message_id(
        self, agent, fake_email, caplog
    ):
        with caplog.at_level(
            logging.DEBUG, logger="zashiki_warasi.agents.email_agent"
        ):
            agent.handle_email(fake_email)
        notify_records = [
            r for r in caplog.records if "node=notify" in r.getMessage()
        ]
        assert any("enter" in r.getMessage() for r in notify_records)
        assert any(
            "exit" in r.getMessage() and "elapsed_ms=" in r.getMessage()
            for r in notify_records
        )
        assert all(
            getattr(r, "message_id", None) == fake_email.id
            for r in notify_records
        )

    def test_info_classified_line_carries_message_id(
        self, agent, fake_email, caplog
    ):
        """INFO catalog: analyze emits `classified as <category>` at INFO
        and it must carry the message_id context so operators can grep
        `message_id=... classified as` for a single decision."""
        with caplog.at_level(
            logging.INFO, logger="zashiki_warasi.agents.email_agent"
        ):
            agent.handle_email(fake_email)
        classified = [
            r for r in caplog.records if "classified as" in r.getMessage()
        ]
        assert len(classified) == 1
        assert classified[0].message_id == fake_email.id


class TestAnalyzeMaxTokensWiring:
    """`EmailAgent.__init__` must build TWO chat model instances:

    - analyze: capped by `LLM_ANALYZE_MAX_TOKENS` so a degenerate JSON
      loop tripping `finish_reason=length` fires in ~1s instead of
      after the whole context window is chewed through.
    - expense extraction: uncapped — extract JSON can legitimately be
      long and shouldn't share the analyze cap.

    Regression driver: JAL Pay mail, prompt=1745, completion=31023
    (whole 32k-1745 context window consumed by a summary loop).
    """

    def _spy_get_chat_model(self, monkeypatch):
        calls: list[dict] = []

        def spy(settings=None, *, max_tokens=None):
            calls.append({"settings": settings, "max_tokens": max_tokens})
            model = MagicMock(name=f"chat_model_call{len(calls)}")
            model.with_structured_output.return_value = MagicMock(
                name="structured_output"
            )
            return model

        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model", spy
        )
        return calls

    def test_two_chat_model_instances_constructed(
        self, monkeypatch, session_factory, mock_notifier, mock_client
    ):
        calls = self._spy_get_chat_model(monkeypatch)
        EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )
        assert len(calls) == 2, (
            "expected one capped call (analyze) and one uncapped call "
            f"(expense extract), got: {calls}"
        )

    def test_one_call_carries_the_analyze_cap(
        self, monkeypatch, session_factory, mock_notifier, mock_client
    ):
        calls = self._spy_get_chat_model(monkeypatch)
        EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )
        capped = [c for c in calls if c["max_tokens"] is not None]
        assert len(capped) == 1
        # Must be a positive number — silently 0 would truncate every
        # completion and mask real failures as LengthFinishReasonError.
        assert capped[0]["max_tokens"] > 0

    def test_one_call_is_uncapped_for_extract(
        self, monkeypatch, session_factory, mock_notifier, mock_client
    ):
        calls = self._spy_get_chat_model(monkeypatch)
        EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )
        uncapped = [c for c in calls if c["max_tokens"] is None]
        assert len(uncapped) == 1, (
            "expense extraction must NOT inherit the analyze cap — its "
            "JSON can be legitimately larger (multi-item, PDF-derived) "
            f"than {calls}"
        )

    def test_cap_reads_from_llm_settings_env(
        self, monkeypatch, session_factory, mock_notifier, mock_client
    ):
        """`LLM_ANALYZE_MAX_TOKENS` env override propagates all the way
        through — user can shrink the cap without a code change."""
        monkeypatch.setenv("LLM_ANALYZE_MAX_TOKENS", "512")
        calls = self._spy_get_chat_model(monkeypatch)
        EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )
        capped = [c for c in calls if c["max_tokens"] is not None]
        assert capped[0]["max_tokens"] == 512


# ---------- LLM analyze failure handling ----------


class TestAnalyzeFailure:
    """`_analyze` must not let an `openai.LengthFinishReasonError`
    escape the graph — it'd surface as an unhandled poller-tick
    error and re-fire on every retry until Gmail history retention
    kicks in. Instead the node emits an `AnalysisFailed` side_effect
    so notify still pings the user for manual review."""

    @pytest.fixture
    def agent_with_length_error(
        self, monkeypatch, session_factory, mock_notifier, mock_client
    ):
        # Structured runnable raises LengthFinishReasonError on invoke.
        structured = MagicMock(name="structured_output")
        structured.invoke.side_effect = _make_length_finish_error()
        model = MagicMock(name="chat_model")
        model.with_structured_output.return_value = structured
        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model",
            lambda *a, **kw: model,
        )
        return EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )

    def test_length_error_does_not_escape_handle_email(
        self, agent_with_length_error, fake_email
    ):
        # No pytest.raises — the graph must return normally.
        agent_with_length_error.handle_email(fake_email)

    def test_length_error_sends_notify_message(
        self, agent_with_length_error, fake_email, mock_notifier
    ):
        agent_with_length_error.handle_email(fake_email)

        mock_notifier.send_message.assert_called_once()
        text = mock_notifier.send_message.call_args.args[0]
        assert "LLM 分析失敗" in text
        # New reason-specific wording — names the physical failure
        # (finish_reason=length output truncation) so operator
        # remediation is distinct from the prompt-overflow variant.
        assert "產出被截斷" in text
        assert "finish_reason=length" in text
        # Detail (prompt/completion token counts) is surfaced so the
        # user can eyeball whether it's a genuinely huge email or a
        # runaway generation.
        assert "31059" in text
        assert "1709" in text
        # Subject and sender still rendered so the user can locate the
        # offending mail without cross-referencing an id.
        assert fake_email.subject in text
        assert fake_email.from_address in text

    def test_length_error_does_not_persist_analysis(
        self, agent_with_length_error, fake_email, session_factory
    ):
        # Persistence guard: without an EmailAnalysis object we must
        # NOT write a placeholder row — analyzer failures shouldn't
        # pollute the analytics table.
        agent_with_length_error.handle_email(fake_email)
        assert _count_analyses(session_factory) == 0

    def test_length_error_only_calls_llm_once(
        self, agent_with_length_error, fake_email
    ):
        # Regression guard: the graph must not retry the analyze node
        # after catching the error (a retry would just re-raise).
        agent_with_length_error.handle_email(fake_email)
        structured = (
            agent_with_length_error._analyze_model
        )
        structured.invoke.assert_called_once()


class TestAnalyzePromptOverflow:
    """`_analyze` must catch the prompt-context-overflow flavor of
    `openai.BadRequestError` (input alone > model context) and emit
    `AnalysisFailed(reason="prompt_too_long")`, parallel to how it
    already handles `LengthFinishReasonError`. Any OTHER 400 must
    propagate — swallowing a real bug (auth, tool schema) as
    AnalysisFailed would silently mask it forever."""

    def _agent_that_raises(
        self, monkeypatch, session_factory, mock_notifier, mock_client,
        exc,
    ):
        structured = MagicMock(name="structured_output")
        structured.invoke.side_effect = exc
        model = MagicMock(name="chat_model")
        model.with_structured_output.return_value = structured
        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model",
            lambda *a, **kw: model,
        )
        return EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )

    def test_llama_cpp_context_overflow_produces_analysis_failed(
        self, monkeypatch, session_factory, mock_notifier,
        mock_client, fake_email,
    ):
        """08-02 verbatim payload — llama-cpp-server 400 with
        structured n_prompt_tokens/n_ctx."""
        exc = _make_bad_request_error({
            "error": {
                "code": 400,
                "message": "request (58245 tokens) exceeds the "
                           "available context size (32768 tokens)",
                "type": "exceed_context_size_error",
                "n_prompt_tokens": 58245,
                "n_ctx": 32768,
            }
        })
        agent = self._agent_that_raises(
            monkeypatch, session_factory, mock_notifier, mock_client, exc,
        )
        # Must not raise — graph completes with AnalysisFailed side_effect.
        agent.handle_email(fake_email)

        # Telegram was called with the prompt_too_long-flavored body.
        mock_notifier.send_message.assert_called_once()
        text = mock_notifier.send_message.call_args.args[0]
        assert "58245" in text
        assert "32768" in text
        # Formatter picked the prompt_too_long branch, not content_too_long.
        # If detail bled through without the reason-specific line, this
        # would fail — proves the plumbing not just the message shape.
        assert "上下文" in text
        assert "產出被截斷" not in text

    def test_openai_context_overflow_produces_analysis_failed(
        self, monkeypatch, session_factory, mock_notifier,
        mock_client, fake_email,
    ):
        """OpenAI-official code path (no n_prompt_tokens field)."""
        exc = _make_bad_request_error({
            "error": {
                "code": "context_length_exceeded",
                "message": "This model's maximum context length is "
                           "8192 tokens. However, your messages "
                           "resulted in 12345 tokens.",
                "type": "invalid_request_error",
            }
        })
        agent = self._agent_that_raises(
            monkeypatch, session_factory, mock_notifier, mock_client, exc,
        )
        agent.handle_email(fake_email)

        mock_notifier.send_message.assert_called_once()
        text = mock_notifier.send_message.call_args.args[0]
        # Falls back to message text, which carries the counts.
        assert "8192" in text or "12345" in text

    def test_unrelated_400_propagates(
        self, monkeypatch, session_factory, mock_notifier,
        mock_client, fake_email,
    ):
        """Auth-style 400 must NOT be swallowed — silently treating
        it as AnalysisFailed would mask a real credential/config bug
        forever."""
        from openai import BadRequestError

        exc = _make_bad_request_error({
            "error": {
                "code": "invalid_api_key",
                "message": "Incorrect API key provided",
                "type": "invalid_request_error",
            }
        })
        agent = self._agent_that_raises(
            monkeypatch, session_factory, mock_notifier, mock_client, exc,
        )
        with pytest.raises(BadRequestError):
            agent.handle_email(fake_email)

        # No AnalysisFailed emission → no Telegram.
        mock_notifier.send_message.assert_not_called()

    def test_prompt_overflow_does_not_persist_analysis(
        self, monkeypatch, session_factory, mock_notifier,
        mock_client, fake_email,
    ):
        """Analyze failure must not pollute email_analyses — same
        guarantee as LengthFinishReasonError path."""
        exc = _make_bad_request_error({
            "error": {
                "type": "exceed_context_size_error",
                "n_prompt_tokens": 58245,
                "n_ctx": 32768,
                "message": "request exceeds context",
            }
        })
        agent = self._agent_that_raises(
            monkeypatch, session_factory, mock_notifier, mock_client, exc,
        )
        agent.handle_email(fake_email)
        assert _count_analyses(session_factory) == 0

    def test_prompt_overflow_only_calls_llm_once(
        self, monkeypatch, session_factory, mock_notifier,
        mock_client, fake_email,
    ):
        """Regression guard: graph must not retry the analyze node
        after the 400 — a retry would just re-raise the same 400
        every ~30 s until Gmail retention rolls the mail off."""
        exc = _make_bad_request_error({
            "error": {
                "type": "exceed_context_size_error",
                "n_prompt_tokens": 58245,
                "n_ctx": 32768,
                "message": "request exceeds context",
            }
        })
        agent = self._agent_that_raises(
            monkeypatch, session_factory, mock_notifier, mock_client, exc,
        )
        agent.handle_email(fake_email)
        agent._analyze_model.invoke.assert_called_once()


class TestFormatAnalysisFailed:
    """Direct tests on the formatter — subject / sender injection
    guard and reason text coverage."""

    def _email(self, **overrides) -> EmailMessage:
        base = dict(
            id="m1",
            thread_id="t",
            history_id=1,
            from_address="billing@gcp.example",
            subject="Your invoice is attached",
            received_at=datetime(2026, 7, 2, tzinfo=timezone.utc),
        )
        base.update(overrides)
        return EmailMessage(**base)

    def test_content_too_long_reason_renders(self):
        """Output-truncation flavor: message names finish_reason=length
        so operator distinguishes from prompt-overflow at a glance."""
        from zashiki_warasi.agents.email_agent import (
            _format_analysis_failed,
        )

        effect = AnalysisFailed(
            reason="content_too_long",
            detail="prompt=31059 completion=1709",
        )
        text = _format_analysis_failed(self._email(), effect)
        assert "⚠️" in text
        assert "LLM 分析失敗" in text
        assert "產出被截斷" in text
        assert "finish_reason=length" in text
        assert "prompt=31059" in text
        assert "手動" in text

    def test_prompt_too_long_reason_renders(self):
        """Input-overflow flavor: distinct message so operator knows
        the mail is too big rather than the LLM misbehaving."""
        from zashiki_warasi.agents.email_agent import (
            _format_analysis_failed,
        )

        effect = AnalysisFailed(
            reason="prompt_too_long",
            detail="prompt=58245 n_ctx=32768",
        )
        text = _format_analysis_failed(self._email(), effect)
        assert "⚠️" in text
        assert "LLM 分析失敗" in text
        assert "上下文" in text
        assert "HTTP 400" in text
        assert "58245" in text
        assert "32768" in text
        assert "手動" in text
        # Must NOT bleed the content_too_long phrasing into this case.
        assert "產出被截斷" not in text

    def test_unknown_reason_still_produces_readable_message(self):
        """Fall-through path: a future reason variant added in code
        but not yet in the formatter's if/elif must still produce a
        Telegram body that names the reason string so operator has
        something to grep on."""
        from zashiki_warasi.agents.email_agent import (
            _format_analysis_failed,
        )

        # Construct via .model_construct to skip Literal validation —
        # simulates the "code drifted ahead of formatter" scenario.
        effect = AnalysisFailed.model_construct(
            kind="analysis_failed",
            reason="future_variant_xyz",  # type: ignore[arg-type]
            detail="something",
        )
        text = _format_analysis_failed(self._email(), effect)
        assert "future_variant_xyz" in text
        assert "手動" in text

    def test_html_special_chars_in_subject_are_escaped(self):
        from zashiki_warasi.agents.email_agent import (
            _format_analysis_failed,
        )

        effect = AnalysisFailed(reason="content_too_long")
        email = self._email(
            subject="<script>x</script>",
            from_address="<b>a</b>@x.com",
        )
        text = _format_analysis_failed(email, effect)
        assert "<script>x</script>" not in text
        assert "&lt;script&gt;" in text
        assert "<b>a</b>@x.com" not in text

    def test_detail_omitted_when_none(self):
        from zashiki_warasi.agents.email_agent import (
            _format_analysis_failed,
        )

        effect = AnalysisFailed(reason="content_too_long", detail=None)
        text = _format_analysis_failed(self._email(), effect)
        assert "用量:" not in text


# ---------- needs_review side_effect rendering ----------


class TestNeedsReviewNotify:
    def test_image_pdf_unreadable_message_contains_warning_and_filename(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_needs_review,
        )
        from zashiki_warasi.core.schemas import ExpenseNeedsReview

        effect = ExpenseNeedsReview(
            reason="image_pdf_unreadable",
            unreadable_attachments=["scan_receipt.pdf"],
        )
        text = _format_expense_needs_review(effect)
        assert "⚠️" in text
        assert "影像格式" in text
        assert "scan_receipt.pdf" in text
        assert "人工" in text

    def test_extraction_yielded_nulls_message_explains_reason(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_needs_review,
        )
        from zashiki_warasi.core.schemas import ExpenseNeedsReview

        effect = ExpenseNeedsReview(reason="extraction_yielded_nulls")
        text = _format_expense_needs_review(effect)
        assert "信件內容不足" in text


# ---------- expense_logged rendering ----------


class TestExpenseLoggedNotify:
    def test_all_fields_present(self):
        from decimal import Decimal
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title="Kindle Paperwhite",
            amount=Decimal("3200"),
            currency="JPY",
            vendor="Amazon.co.jp",
            location="東京都渋谷区",
            category="購物",
            transacted_at=datetime(2026, 6, 27, 14, 32, tzinfo=timezone.utc),
            payment_method="SMBC Olive",
            transaction_id="250-1234567",
        )
        text = _format_expense_logged(effect)
        assert "已記帳" in text
        assert "Kindle Paperwhite" in text  # title in headline
        assert "3200 JPY" in text
        assert "Amazon.co.jp" in text
        assert "東京都渋谷区" in text
        assert "購物" in text
        assert "2026-06-27 14:32" in text
        assert "SMBC Olive" in text
        assert "250-1234567" in text
        # Real id (no AUTO- prefix) doesn't get the "(自動編號)" suffix
        assert "(自動編號)" not in text

    def test_auto_transaction_id_marked_in_message(self):
        from decimal import Decimal
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title=None,
            amount=Decimal("100"),
            currency="JPY",
            vendor="V",
            location=None,
            category=None,
            transacted_at=None,
            payment_method=None,
            transaction_id="AUTO-deadbeef1234",
        )
        text = _format_expense_logged(effect)
        assert "AUTO-deadbeef1234" in text
        assert "(自動編號)" in text

    def test_title_renders_in_headline(self):
        from decimal import Decimal
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title="拿鐵 + 摩卡星冰樂",
            amount=Decimal("1198"),
            currency="JPY",
            vendor="Starbucks",
            location=None,
            category="飲食",
            transacted_at=None,
            payment_method="現金",
            transaction_id=None,
        )
        text = _format_expense_logged(effect)
        # Title is appended to the "💰 已記帳" headline (HTML tag
        # closes before the colon).
        assert "💰 <b>已記帳</b>: 拿鐵 + 摩卡星冰樂" in text

    def test_no_title_keeps_plain_headline(self):
        from decimal import Decimal
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title=None,  # LLM didn't extract one
            amount=Decimal("100"),
            currency="JPY",
            vendor="V",
            location=None,
            category=None,
            transacted_at=None,
            payment_method=None,
            transaction_id=None,
        )
        text = _format_expense_logged(effect)
        assert "已記帳:" not in text  # no trailing colon when no title
        assert "💰 <b>已記帳</b>" in text


class TestNotionLinkInNotify:
    """`_format_expense_logged` renders Notion status from the
    SideEffect: a clickable link on success, a warning line on failure,
    nothing when Notion is not configured."""

    def _logged(self, **overrides):
        from decimal import Decimal
        from zashiki_warasi.core.schemas import ExpenseLogged

        base = dict(
            record_id="uuid-x",
            title=None,
            amount=Decimal("100"),
            currency="JPY",
            vendor="V",
            location=None,
            category=None,
            transacted_at=None,
            payment_method=None,
            transaction_id="AUTO-deadbeef1234",
            notion_page_id=None,
            notion_sync_error=None,
        )
        base.update(overrides)
        return ExpenseLogged(**base)

    def test_notion_page_id_renders_as_link(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )

        # Notion page ids in API responses come with dashes; the public
        # URL is the same id with dashes stripped.
        effect = self._logged(
            notion_page_id="1234abcd-5678-ef90-1234-567890abcdef"
        )
        text = _format_expense_logged(effect)
        assert "https://notion.so/1234abcd5678ef901234567890abcdef" in text
        assert "🔗" in text

    def test_notion_sync_error_renders_as_warning(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )

        effect = self._logged(
            notion_sync_error="connection reset by peer"
        )
        text = _format_expense_logged(effect)
        assert "⚠️ Notion 同步失敗" in text
        assert "connection reset by peer" in text

    def test_long_error_message_truncated(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )

        long_err = "x" * 500
        effect = self._logged(notion_sync_error=long_err)
        text = _format_expense_logged(effect)
        # Truncated to 80 chars in the formatter to keep Telegram tidy.
        assert "x" * 80 in text
        assert "x" * 200 not in text

    def test_neither_field_renders_nothing(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )

        text = _format_expense_logged(self._logged())
        assert "https://notion.so" not in text
        assert "Notion 同步失敗" not in text

    def test_page_id_takes_precedence_over_error(self):
        # Defensive: in normal operation only one is set, but if both
        # somehow appear we prefer the success link.
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )

        effect = self._logged(
            notion_page_id="abcd1234",
            notion_sync_error="should be ignored",
        )
        text = _format_expense_logged(effect)
        assert "https://notion.so/abcd1234" in text
        assert "Notion 同步失敗" not in text

    def test_missing_amount_displays_buming(self):
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title=None,
            amount=None,
            currency=None,
            vendor="某店",
            location=None,
            category=None,
            transacted_at=None,
            payment_method=None,
            transaction_id=None,
        )
        text = _format_expense_logged(effect)
        # Every nullable field should fall back to 不明
        assert text.count("不明") >= 6  # amount, location, category,
                                        # time, payment, transaction_id

    def test_other_payment_method_shown_with_warning(self):
        from decimal import Decimal
        from zashiki_warasi.agents.email_agent import (
            _format_expense_logged,
        )
        from zashiki_warasi.core.schemas import ExpenseLogged

        effect = ExpenseLogged(
            record_id="uuid-x",
            title=None,
            amount=Decimal("100"),
            currency="JPY",
            vendor="V",
            location=None,
            category=None,
            transacted_at=None,
            payment_method="其他",
            transaction_id=None,
        )
        text = _format_expense_logged(effect)
        assert "⚠️ 其他" in text
        assert "請檢查信件確認" in text


# ---------- prompt-context-overflow detection helpers ----------


class TestIsContextLengthError:
    """`_is_context_length_error` is the narrow allowlist that decides
    whether a 400 becomes AnalysisFailed vs. propagates. False
    positives = silently swallowed real bugs; false negatives =
    infinite retry on doomed request. Pin all three signal paths."""

    def test_llama_cpp_type_field_matches(self):
        """The 2026-08-02 verbatim payload — llama-cpp-server's
        structured `exceed_context_size_error` type field."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {
                "code": 400,
                "message": "request (58245 tokens) exceeds the "
                           "available context size (32768 tokens)",
                "type": "exceed_context_size_error",
                "n_prompt_tokens": 58245,
                "n_ctx": 32768,
            }
        })
        assert _is_context_length_error(exc)

    def test_openai_code_field_matches(self):
        """OpenAI-official code for the same failure mode."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {
                "code": "context_length_exceeded",
                "message": "This model's maximum context length is 8192 tokens.",
                "type": "invalid_request_error",
            }
        })
        assert _is_context_length_error(exc)

    def test_message_text_fallback_matches(self):
        """Generic fallback for other OpenAI-compatible endpoints that
        use their own wording — needs BOTH 'context' and a length
        word to reduce false positives."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {
                "message": "Prompt exceeds maximum context window",
                "type": "some_other_type",
            }
        })
        assert _is_context_length_error(exc)

    def test_unrelated_400_rejected(self):
        """Auth-style 400 must NOT match — would silently swallow a
        real credential/config bug."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {
                "code": "invalid_api_key",
                "message": "Incorrect API key provided",
                "type": "invalid_request_error",
            }
        })
        assert not _is_context_length_error(exc)

    def test_tool_schema_error_rejected(self):
        """Tool/schema violations are real bugs — must propagate,
        not become AnalysisFailed."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {
                "code": "invalid_request_error",
                "message": "Invalid tools[0].function.parameters",
                "type": "invalid_request_error",
            }
        })
        assert not _is_context_length_error(exc)

    def test_message_only_context_without_length_word_rejected(self):
        """Fallback needs BOTH signals — 'context' alone isn't enough
        to justify treating a 400 as prompt overflow."""
        from zashiki_warasi.agents.email_agent import _is_context_length_error

        exc = _make_bad_request_error({
            "error": {"message": "invalid context id"}
        })
        assert not _is_context_length_error(exc)


class TestExtractContextLengthDetail:
    """`_extract_context_length_detail` produces the string that ends
    up in Telegram via AnalysisFailed.detail. Different payload shapes
    → different-but-informative output."""

    def test_llama_cpp_shape_uses_structured_token_counts(self):
        from zashiki_warasi.agents.email_agent import (
            _extract_context_length_detail,
        )

        exc = _make_bad_request_error({
            "error": {
                "type": "exceed_context_size_error",
                "n_prompt_tokens": 58245,
                "n_ctx": 32768,
                "message": "request (58245 tokens) exceeds context",
            }
        })
        detail = _extract_context_length_detail(exc)
        assert detail == "prompt=58245 n_ctx=32768"

    def test_openai_shape_falls_back_to_message(self):
        """No `n_prompt_tokens` / `n_ctx` structured fields on
        openai-official errors — fall back to the message text so the
        operator at least sees what the server said."""
        from zashiki_warasi.agents.email_agent import (
            _extract_context_length_detail,
        )

        exc = _make_bad_request_error({
            "error": {
                "code": "context_length_exceeded",
                "message": "This model's maximum context length is "
                           "8192 tokens. However, your messages "
                           "resulted in 12345 tokens.",
                "type": "invalid_request_error",
            }
        })
        detail = _extract_context_length_detail(exc)
        assert "8192" in detail
        assert "12345" in detail

    def test_detail_truncated_to_bound_telegram_payload(self):
        """A pathological server error message shouldn't blow up the
        Telegram body. Cap at 200 chars."""
        from zashiki_warasi.agents.email_agent import (
            _extract_context_length_detail,
        )

        huge = "x" * 1000
        exc = _make_bad_request_error({
            "error": {"message": huge}
        })
        detail = _extract_context_length_detail(exc)
        assert len(detail) <= 200


class TestEndToEndObservation:
    """§5 (v1.5.0): `_observe_email_e2e` computes duration from Gmail
    `internalDate` and records into the end-to-end histogram with the
    correct category + outcome labels."""

    def _make_email(self, received_at: datetime) -> EmailMessage:
        return EmailMessage(
            id="msg-e2e-1",
            thread_id="t-1",
            history_id=1,
            from_address="sender@example.com",
            subject="test",
            received_at=received_at,
        )

    def _read_e2e_count(self, category: str, outcome: str) -> float:
        from prometheus_client import generate_latest

        from zashiki_warasi.observability import REGISTRY

        family = "zashiki_email_end_to_end_duration_seconds_count"
        selector = f'category="{category}",outcome="{outcome}",taxonomy="v1"'
        total = 0.0
        for line in generate_latest(REGISTRY).decode().splitlines():
            if line.startswith(family) and selector in line:
                total += float(line.rsplit(" ", 1)[1])
        return total

    def _read_e2e_sum(self, category: str, outcome: str) -> float:
        from prometheus_client import generate_latest

        from zashiki_warasi.observability import REGISTRY

        family = "zashiki_email_end_to_end_duration_seconds_sum"
        selector = f'category="{category}",outcome="{outcome}",taxonomy="v1"'
        total = 0.0
        for line in generate_latest(REGISTRY).decode().splitlines():
            if line.startswith(family) and selector in line:
                total += float(line.rsplit(" ", 1)[1])
        return total

    def test_positive_duration_recorded_from_internal_date(self):
        from datetime import timedelta

        from zashiki_warasi.agents.email_agent import _observe_email_e2e

        past = datetime.now(tz=timezone.utc) - timedelta(seconds=30)
        email = self._make_email(past)
        before_count = self._read_e2e_count("廣告", "success")
        before_sum = self._read_e2e_sum("廣告", "success")

        _observe_email_e2e(email, "廣告", "success", "v1")

        after_count = self._read_e2e_count("廣告", "success")
        after_sum = self._read_e2e_sum("廣告", "success")
        assert after_count == before_count + 1.0
        # ~30s elapsed; allow some slack for test scheduler variance
        assert 29.0 < (after_sum - before_sum) < 35.0

    def test_negative_duration_clamped_to_zero(self):
        """Clock skew guard: if Gmail's clock ran ahead of ours,
        received_at may be in the future. The observation is clamped
        to 0 rather than injecting a negative bucket that would break
        histogram invariants."""
        from datetime import timedelta

        from zashiki_warasi.agents.email_agent import _observe_email_e2e

        future = datetime.now(tz=timezone.utc) + timedelta(seconds=60)
        email = self._make_email(future)
        before_count = self._read_e2e_count("其他", "success")
        before_sum = self._read_e2e_sum("其他", "success")

        _observe_email_e2e(email, "其他", "success", "v1")

        after_count = self._read_e2e_count("其他", "success")
        after_sum = self._read_e2e_sum("其他", "success")
        assert after_count == before_count + 1.0
        # Duration clamped to 0 — sum should not increase
        assert after_sum == pytest.approx(before_sum)

    def test_naive_received_at_treated_as_utc(self):
        """Defensive: if a checkpointer round-trip strips tzinfo, the
        helper treats the value as UTC rather than raising TypeError
        on the aware-minus-naive subtraction."""
        from datetime import timedelta

        from zashiki_warasi.agents.email_agent import _observe_email_e2e

        naive_past = (
            datetime.now(tz=timezone.utc) - timedelta(seconds=10)
        ).replace(tzinfo=None)
        email = self._make_email(naive_past)
        before_count = self._read_e2e_count("技術文章", "success")

        _observe_email_e2e(email, "技術文章", "success", "v1")

        after_count = self._read_e2e_count("技術文章", "success")
        assert after_count == before_count + 1.0

    def test_unknown_category_and_error_outcome_pair(self):
        """When analyze fails outright, notify records
        category='unknown', outcome='error'."""
        from datetime import timedelta

        from zashiki_warasi.agents.email_agent import _observe_email_e2e

        past = datetime.now(tz=timezone.utc) - timedelta(seconds=5)
        email = self._make_email(past)
        before = self._read_e2e_count("unknown", "error")
        _observe_email_e2e(email, "unknown", "error", "v1")
        after = self._read_e2e_count("unknown", "error")
        assert after == before + 1.0


class TestAnalyzeGraphSpanOutcomes:
    """§ 7 (v1.5.0): pin the outcome-label branches at `_analyze`.

    Regression guard: if someone removes a `gs.outcome = "error"` in
    the exception handlers, aggregate dashboards would silently lose
    the LLM-failure signal for analyze."""

    def _read_analyze_count(self, outcome: str) -> float:
        from prometheus_client import generate_latest

        from zashiki_warasi.observability import REGISTRY

        family = "zashiki_graph_node_duration_seconds_count"
        selector = (
            f'node="analyze",outcome="{outcome}",vertical="email"'
        )
        total = 0.0
        for line in generate_latest(REGISTRY).decode().splitlines():
            if line.startswith(family) and selector in line:
                total += float(line.rsplit(" ", 1)[1])
        return total

    def test_success_outcome_on_happy_analyze(
        self, agent, fake_email
    ):
        before = self._read_analyze_count("success")
        agent.handle_email(fake_email)
        after = self._read_analyze_count("success")
        assert after == before + 1.0

    def test_error_outcome_on_length_finish_error(
        self,
        session_factory,
        mock_chat_model,
        mock_notifier,
        mock_client,
        fake_email,
    ):
        # Force the LLM to raise LengthFinishReasonError so the
        # AnalysisFailed(reason="content_too_long") branch fires,
        # which sets gs.outcome = "error" per §2.
        mock_chat_model.structured.invoke.side_effect = (
            _make_length_finish_error()
        )
        agent = EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
        )

        before = self._read_analyze_count("error")
        agent.handle_email(fake_email)
        after = self._read_analyze_count("error")
        assert after == before + 1.0


# ---------- taxonomy v2 (adopt-email-taxonomy-v2) ----------


class TestTaxonomyV2:
    @staticmethod
    def _analysis(category: str, version: str) -> EmailAnalysis:
        return EmailAnalysis(
            importance=3, urgency="normal", category=category,
            summary="s", keywords=[], taxonomy_version=version,
        )

    @pytest.mark.parametrize(
        ("category", "route"),
        [
            ("交易收據", "expense"),
            ("帳單通知", "expense"),
            ("帳務彙整", "notify"),
            ("職涯", "notify"),
            ("行銷", "notify"),
        ],
    )
    def test_v2_routing(self, category, route):
        agent = EmailAgent.__new__(EmailAgent)
        state = {"analysis": self._analysis(category, "v2")}
        assert agent._route_by_category(state) == route

    def test_v2_calendar_event_routes_to_calendar(self):
        agent = EmailAgent.__new__(EmailAgent)
        agent._calendar_subgraph = object()
        state = {"analysis": self._analysis("行事曆事件", "v2")}
        assert agent._route_by_category(state) == "calendar"

    def test_v1_analysis_keeps_v1_routing_under_any_setting(self):
        # Routing follows the analysis' own version: a v1 analysis
        # resumed from a checkpoint after cutover still reaches expense.
        agent = EmailAgent.__new__(EmailAgent)
        state = {"analysis": self._analysis("消費支出", "v1")}
        assert agent._route_by_category(state) == "expense"

    def test_analyze_under_v2_uses_v2_prompt_schema_and_version(
        self, monkeypatch, session_factory, fake_email,
        mock_notifier, mock_client,
    ):
        from zashiki_warasi.core.config import TaxonomySettings
        from zashiki_warasi.core.schemas import AnalysisOutputV2

        structured = MagicMock(name="structured_output")
        structured.invoke.return_value = AnalysisOutputV2(
            importance=3, urgency="normal", category="職涯",
            summary="s", keywords=[],
        )
        model = MagicMock(name="chat_model")
        model.with_structured_output.return_value = structured
        monkeypatch.setattr(
            "zashiki_warasi.agents.email_agent.get_chat_model",
            lambda *a, **kw: model,
        )
        agent = EmailAgent(
            checkpointer=InMemorySaver(),
            session_factory=session_factory,
            notifier=mock_notifier,
            client=mock_client,
            taxonomy_settings=TaxonomySettings(version="v2"),
        )

        targets = [c.args[0] for c in model.with_structured_output.call_args_list]
        assert AnalysisOutputV2 in targets

        from prometheus_client import generate_latest

        from zashiki_warasi.observability import REGISTRY

        assert 'zashiki_taxonomy_active_info{version="v2"} 1.0' in (
            generate_latest(REGISTRY).decode()
        )

        result = agent._analyze({"email": fake_email})
        assert result["analysis"].category == "職涯"
        assert result["analysis"].taxonomy_version == "v2"
        prompt = structured.invoke.call_args.args[0][0].content
        assert "「職涯」" in prompt and "「消費支出」" not in prompt
