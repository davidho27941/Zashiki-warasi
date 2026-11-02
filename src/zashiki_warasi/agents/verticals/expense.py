"""Expense vertical: extract structured payment info, persist, set SideEffect."""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from zashiki_warasi.agents.verticals.pdf import collect_text
from zashiki_warasi.core.logging import bind_message_context, node_trace
from zashiki_warasi.core.models import ExpenseRecord
from zashiki_warasi.core.schemas import (
    EmailAnalysis,
    EmailMessage,
    ExpenseDraft,
    ExpenseLogged,
    ExpenseNeedsReview,
    SideEffect,
)
from zashiki_warasi.gmail.client import GmailClient
from zashiki_warasi.notifications.notion import (
    NotionExpenseRecorder,
    NotionSyncError,
)
from zashiki_warasi.observability import (
    graph_span,
    llm_call,
    llm_calls_total,
    llm_latency_seconds,
)
from zashiki_warasi.observability.instrumentation import (
    record_call,
    set_gen_ai_attributes,
)

logger = logging.getLogger(__name__)


AUTO_TRANSACTION_ID_PREFIX = "AUTO-"


DEDUP_WINDOW_MINUTES = 15


def find_duplicate(
    draft: ExpenseDraft,
    session: Session,
    window_minutes: int = DEDUP_WINDOW_MINUTES,
) -> ExpenseRecord | None:
    """Locate an existing ExpenseRecord that matches `draft`.

    Two-stage match:

    1. Real `transaction_id` collision (the email's order/receipt
       number is identical to one we already stored). Strongest
       signal; immediately conclusive.
    2. Amount + currency + a narrow time window around
       `transacted_at`. Catches the cross-system case where a single
       transaction generates two emails with different identifiers —
       e.g. SMBC Olive's `承認番号` plus Starbucks's order receipt
       for the same purchase, arriving seconds apart with the same
       amount.

    Returns None when no decisive match is found. Multiple Stage-2
    candidates within the window is treated as "ambiguous, accept as
    new" rather than risk merging into the wrong record.
    """
    # Stage 1: real transaction_id match. AUTO- ids are per-email
    # deterministic so they can never coincide across distinct emails;
    # we still skip them here to make the intent explicit.
    if (
        draft.transaction_id
        and not draft.transaction_id.startswith(AUTO_TRANSACTION_ID_PREFIX)
    ):
        match = session.scalar(
            select(ExpenseRecord).where(
                ExpenseRecord.transaction_id == draft.transaction_id,
            )
        )
        if match is not None:
            logger.info(
                f"dedup: Stage 1 hit on transaction_id="
                f"{draft.transaction_id!r} → existing {match.id}"
            )
            return match
        logger.debug(
            f"dedup: Stage 1 miss (transaction_id="
            f"{draft.transaction_id!r} not in DB)"
        )
    else:
        logger.debug(
            f"dedup: Stage 1 skipped (transaction_id="
            f"{draft.transaction_id!r}, AUTO or null)"
        )

    # Stage 2: (amount, currency, transacted_at ± window). Skip if any
    # of the three required signals is missing — we'd be guessing.
    if not (
        draft.amount is not None
        and draft.currency
        and draft.transacted_at is not None
    ):
        logger.info(
            f"dedup: Stage 2 skipped (amount={draft.amount}, "
            f"currency={draft.currency!r}, "
            f"transacted_at={draft.transacted_at})"
        )
        return None

    delta = timedelta(minutes=window_minutes)
    lo = draft.transacted_at - delta
    hi = draft.transacted_at + delta
    candidates = list(
        session.scalars(
            select(ExpenseRecord).where(
                ExpenseRecord.amount == draft.amount,
                ExpenseRecord.currency == draft.currency,
                ExpenseRecord.transacted_at.between(lo, hi),
            )
        ).all()
    )
    if len(candidates) == 1:
        logger.info(
            f"dedup: Stage 2 hit → existing {candidates[0].id} "
            f"(amount={draft.amount} {draft.currency}, "
            f"window ±{window_minutes}min around "
            f"{draft.transacted_at.isoformat()})"
        )
        return candidates[0]
    elif len(candidates) == 0:
        logger.info(
            f"dedup: Stage 2 no candidates (amount={draft.amount} "
            f"{draft.currency}, window "
            f"[{lo.isoformat()}, {hi.isoformat()}])"
        )
    else:
        logger.warning(
            f"dedup: Stage 2 ambiguous — {len(candidates)} candidates "
            f"in window [{lo.isoformat()}, {hi.isoformat()}], "
            f"inserting as new"
        )
    return None


def auto_transaction_id(message_id: str) -> str:
    """Deterministic stand-in for transaction_id when the email itself
    carries no order/receipt number.

    Derived from a SHA256 of the Gmail message ID so a retry / LangGraph
    resume always produces the same value (no risk of a second
    persist attempt picking a different id and looking like a new
    expense). The `AUTO-` prefix lets the user distinguish at a glance
    between numbers we read from the email and numbers we made up.
    """
    digest = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:12]
    return f"{AUTO_TRANSACTION_ID_PREFIX}{digest}"


EXPENSE_EXTRACT_SYSTEM_PROMPT = """\
你是消費支出 / 帳單資訊擷取助理。閱讀使用者提供的電子郵件
(可能含 PDF 附件文字),找出與消費支出或帳單付款相關的結構化
欄位並輸出。可能的來源包含個人消費收據、雲端服務發票 (GCP、
AWS 等)、水電瓦斯電信帳單、訂閱服務扣款等。

規則:

1. 信件可能是繁體中文、簡體中文、英文或日文。

2. 任何欄位若信件未明確提及,請回傳 null,不要猜測或編造。
   唯一例外:幣別可從金額符號或上下文推斷
   (¥/円→JPY、NT$/新台幣→TWD、$/USD→USD、S$→SGD;其他用 ISO 4217 三碼)。

3. transacted_at 用 ISO 8601 (YYYY-MM-DD HH:MM:SS):
   - 信件有完整日期時間→直接用
   - 只有日期沒有時間→時間部分用 00:00:00
   - 連日期都沒有→回傳 null

4. payment_method 的判斷邏輯:
   - 信件「沒提到」支付方式 → null
   - 信件提到支付方式,且符合以下品牌之一 → 填對應字串:
     · Rakuten Pay
     · SMBC Olive (含「SMBC Oliveフレキシブルペイ」等變體)
     · 三菱UFJ-JCB (含「三菱UFJデビット」等變體)
     · PayPay
   - 信件提到「信用卡」、「クレジットカード」、「credit card」等
     一般信用卡敘述,但品牌不屬於上述四種 → "信用卡"
   - 信件提到「現金」、「cash」、「代引き」(貨到付款的現金部分)
     → "現金"
   - 提到了支付方式但都不屬於以上類別 (e.g. LINE Pay、銀行轉帳、
     コンビニ後払い) → "其他"

5. 「伝票番号」、「注文番号」、「order id」、「transaction id」、
   「訂單編號」等都歸 transaction_id。

6. vendor 是消費場所/商家 (e.g. ファミリーマート、Amazon);
   location 是物理地址 (e.g. 東京都渋谷区)。兩者可同時存在,
   通常 vendor 必有、location 常缺。

7. category 用簡短中文標籤 (e.g. 餐飲、交通、購物、訂閱、水電)。

8. title 是這筆消費的「名稱」,30 字以內中文簡短描述:
   - 優先用實際購買的商品為主 (e.g. 「拿鐵 + 摩卡星冰樂」、
     「Kindle Paperwhite」、「悠遊卡儲值 500 元」)
   - 若無法判斷具體商品,用「商家 + 性質」
     (e.g. 「Amazon 訂單」、「JR 車票」、「便利商店消費」)
   - 不要重複 amount / currency 已涵蓋的金額資訊
   - 連商家都不知道則回 null

9. 反幻想規則(極重要):
   - 若你看到的內容只是模糊提示而非具體支出資料
     (e.g.「您有新訂單,詳見附件」但附件本身未附在以下提供的文字中)
     → 所有欄位回 null。
   - 不要根據寄件者 (e.g. Amazon)、主旨關鍵字或一般常識去猜測
     金額、商家、時間。
   - 若你不確定某個欄位的值,寧可回 null 也不要編造。
   - 只有當該欄位的資訊「明確出現在以下提供的信件或附件文字中」
     才填寫。

10. 條款 vs. 實際交易(重要):
    信件下方常有 boilerplate 條款/說明,不是這筆消費的資訊。
    典型 boilerplate:
    - 手續費說明(「海外ATMでの引き出しは...ATM利用手数料
      110円を加えて引き落とし致します」、「送金手数料 無料」)
    - 假設情境條款(「為替影響で変更があった場合...」)
    - 客服/活動/注意事項連結與說明

    處理原則:真實交易通常集中出現在信件上方,有具體的
    日期時間 + 店家 + 金額;boilerplate 是條件性或說明性敘述,
    通常沒有實際發生的時間或店家。**只從真實交易的欄位抽取**
    amount / vendor / transaction_id / transacted_at。

    典型範本 — SMBC Olive デビット的「ご利用のお知らせ」:

        ◇利用日  ：2026/07/03 12:45:37  ← transacted_at
        ◇利用先  ：SEVEN-ELEVEN         ← vendor
        ◇利用金額：803円                ← amount = 803 (currency=JPY)
        ◇承認番号：746034               ← transaction_id

        ※海外ATMでの現地通貨の引き出しは...
          ATM利用手数料110円を加えて引き落とし致します
                                        ← boilerplate,忽略 110

    上方四個「◇」欄位是這筆消費本身,**必須**全部抽出(尤其
    amount 一定要填,不要漏掉 or 回 null);下方「※」開頭的
    說明是條件敘述,不是這筆消費的金額。

只輸出結構化結果,不要任何說明文字。
"""


class ExpenseState(TypedDict):
    """Subgraph state. Overlapping fields with parent AgentState
    (email, analysis, side_effect) are merged back when the subgraph
    exits; `extracted` stays internal to the subgraph."""

    email: EmailMessage
    analysis: EmailAnalysis | None
    side_effect: SideEffect | None
    extracted: ExpenseDraft | None


class ExpenseSubgraph:
    """Expense vertical packaged as a class for symmetry with EmailAgent.

    Builds its own compiled StateGraph in `__init__`; consumers wire
    `.graph` into the parent graph via `add_node("expense_sg", sg.graph)`.
    """

    def __init__(
        self,
        *,
        checkpointer: PostgresSaver | None,
        session_factory: sessionmaker,
        client: GmailClient,
        model: BaseChatModel,
        notion: NotionExpenseRecorder | None = None,
        llm_model_name: str = "unknown",
        llm_system: str = "unknown",
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._notion = notion
        self._structured_model = model.with_structured_output(ExpenseDraft)
        # Kept for GenAI span attributes (`gen_ai.request.model` /
        # `gen_ai.system`). `unknown` defaults let older tests
        # construct without wiring settings; production always passes
        # both from LLMSettings.
        self._llm_model_name = llm_model_name
        self._llm_system = llm_system
        self.graph = self._build_graph(checkpointer)

    def _build_graph(self, checkpointer: PostgresSaver | None):
        builder = StateGraph(ExpenseState)
        builder.add_node("extract", self._extract_node)
        builder.add_node("persist", self._persist_node)
        builder.add_edge(START, "extract")
        builder.add_edge("extract", "persist")
        builder.add_edge("persist", END)
        return builder.compile(checkpointer=checkpointer)

    # ----- nodes -----

    def _log(
        self, state: ExpenseState
    ) -> logging.Logger | logging.LoggerAdapter:
        """Bind message_id from state for uniform per-message tracing."""
        email = state.get("email")
        if email is None:
            return logger
        return bind_message_context(logger, message_id=email.id)

    def _extract_node(self, state: ExpenseState) -> dict:
        log = self._log(state)
        with node_trace(log, "expense.extract"), graph_span(
            "extract", "expense_sg"
        ) as gs:
            email = state["email"]
            text, unreadable_pdfs = collect_text(email, self._client)

            # Early bail: PDF present but unreadable AND no body text —
            # no signal to extract from; do not hallucinate.
            if not text and unreadable_pdfs:
                log.info("expense: only unreadable PDFs → needs_review")
                gs.outcome = "skipped"
                return {
                    "side_effect": ExpenseNeedsReview(
                        reason="image_pdf_unreadable",
                        unreadable_attachments=unreadable_pdfs,
                    ),
                    "extracted": None,
                }

            if not text:
                log.info("expense: no text extractable → needs_review")
                gs.outcome = "skipped"
                return {
                    "side_effect": ExpenseNeedsReview(
                        reason="extraction_yielded_nulls",
                    ),
                    "extracted": None,
                }

            user_prompt = self._build_user_prompt(email, text)
            with llm_call(
                "expense_extract", model=self._llm_model_name
            ) as _lc, record_call(
                counter=llm_calls_total,
                histogram=llm_latency_seconds,
                counter_labels={"node": "expense_extract"},
                histogram_labels={"node": "expense_extract"},
            ):
                set_gen_ai_attributes(
                    _lc.span,
                    system=self._llm_system,
                    model=self._llm_model_name,
                )
                draft: ExpenseDraft = self._structured_model.invoke(
                    [
                        SystemMessage(content=EXPENSE_EXTRACT_SYSTEM_PROMPT),
                        HumanMessage(content=user_prompt),
                    ]
                )
                set_gen_ai_attributes(
                    _lc.span,
                    system=self._llm_system,
                    model=self._llm_model_name,
                    response=draft,
                )
            log.info(
                f"expense: extracted vendor={draft.vendor} "
                f"amount={draft.amount} currency={draft.currency}"
            )
            return {"extracted": draft}

    def _persist_node(self, state: ExpenseState) -> dict:
        log = self._log(state)
        with node_trace(log, "expense.persist"), graph_span(
            "persist", "expense_sg"
        ) as gs:
            # If extract already set a side_effect (needs_review),
            # nothing to persist — pass through.
            if state.get("side_effect") is not None:
                gs.outcome = "skipped"
                return {}

            draft = state.get("extracted")
            if draft is None or (draft.amount is None and draft.vendor is None):
                log.info(
                    "expense: LLM extraction too sparse "
                    "(no amount & no vendor) → needs_review"
                )
                gs.outcome = "skipped"
                return {
                    "side_effect": ExpenseNeedsReview(
                        reason="extraction_yielded_nulls",
                    )
                }

            transaction_id = draft.transaction_id or auto_transaction_id(
                state["email"].id
            )

            with self._session_factory() as session:
                # Cross-email dedup: detect "different email, same
                # actual transaction" (e.g. SMBC Olive confirmation +
                # Starbucks merchant receipt) before writing a second
                # row.
                existing = find_duplicate(draft, session)
                is_new_record = existing is None
                if existing is not None:
                    log.info(
                        f"expense: matches existing record {existing.id} "
                        "(duplicate transaction) → skip persist"
                    )
                    record = existing
                else:
                    record = ExpenseRecord(
                        message_id=state["email"].id,
                        title=draft.title,
                        amount=draft.amount,
                        currency=draft.currency,
                        transacted_at=draft.transacted_at,
                        vendor=draft.vendor,
                        location=draft.location,
                        category=draft.category,
                        transaction_id=transaction_id,
                        payment_method=draft.payment_method,
                        raw_extraction=draft.model_dump(mode="json"),
                    )
                    session.add(record)
                    try:
                        session.commit()
                        log.info(f"expense: persisted record {record.id}")
                    except IntegrityError:
                        # message_id UNIQUE collided — already
                        # persisted on a prior tick (LangGraph resume
                        # scenario, NOT cross-email dedup which is
                        # handled above). Use the existing row for
                        # the SideEffect.
                        session.rollback()
                        record = session.scalar(
                            select(ExpenseRecord).where(
                                ExpenseRecord.message_id
                                == state["email"].id
                            )
                        )
                        is_new_record = False
                        log.info(
                            f"expense: resumed existing record {record.id} "
                            "(idempotent replay)"
                        )

                # Best-effort Notion sync. Attempted whenever the
                # chosen record has no successful sync yet — covers
                # both new inserts AND dedup hits whose original
                # write failed Notion (so we self-heal historical
                # failures the moment a second email about the same
                # transaction arrives). Successfully-synced records
                # are not re-attempted.
                if (
                    self._notion is not None
                    and record.notion_page_id is None
                ):
                    try:
                        record.notion_page_id = self._notion.record_expense(
                            record
                        )
                        # Clear any stale error from a prior failed
                        # attempt so the SideEffect / Telegram message
                        # reflects the current successful state.
                        record.notion_sync_error = None
                        log.info(
                            f"expense: synced {record.id} to Notion page "
                            f"{record.notion_page_id}"
                        )
                    except NotionSyncError as exc:
                        err = str(exc)[:500]  # keep DB row size sane
                        record.notion_sync_error = err
                        log.warning(
                            f"expense: Notion sync failed for "
                            f"{record.id}: {err}"
                        )
                    # record is attached to the open session; commit
                    # flushes whichever of notion_page_id /
                    # notion_sync_error we set.
                    session.commit()

            return {
                "side_effect": ExpenseLogged(
                    record_id=str(record.id),
                    title=record.title,
                    amount=record.amount,
                    currency=record.currency,  # type: ignore[arg-type]
                    vendor=record.vendor,
                    location=record.location,
                    category=record.category,
                    transacted_at=record.transacted_at,
                    payment_method=record.payment_method,  # type: ignore[arg-type]
                    transaction_id=record.transaction_id,
                    notion_page_id=record.notion_page_id,
                    notion_sync_error=record.notion_sync_error,
                )
            }

    # ----- prompt construction -----

    @staticmethod
    def _build_user_prompt(email: EmailMessage, combined_text: str) -> str:
        return (
            f"寄件者: {email.from_address}\n"
            f"主旨: {email.subject}\n"
            f"收件時間: {email.received_at.isoformat()}\n"
            f"\n"
            f"信件內容 (含 PDF 附件抽出文字,若有):\n"
            f"{combined_text}"
        )
