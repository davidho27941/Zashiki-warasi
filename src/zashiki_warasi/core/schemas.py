"""Shared data models passed between Gmail layer and agents."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


# ----- Gmail layer -----


class AttachmentMeta(BaseModel):
    """Metadata for an attachment; bytes fetched on demand via GmailClient."""

    model_config = ConfigDict(frozen=True)

    attachment_id: str
    filename: str
    mime_type: str
    size: int


class EmailMessage(BaseModel):
    """Parsed Gmail message ready for agent consumption."""

    model_config = ConfigDict(frozen=True)

    id: str
    thread_id: str
    history_id: int
    from_address: str
    to_addresses: list[str] = Field(default_factory=list)
    cc_addresses: list[str] = Field(default_factory=list)
    subject: str = ""
    snippet: str = ""
    body_plain: str | None = None
    body_html: str | None = None
    received_at: datetime
    labels: list[str] = Field(default_factory=list)
    attachments: list[AttachmentMeta] = Field(default_factory=list)
    raw_headers: dict[str, str] = Field(default_factory=dict)
    ics_inline: str | None = Field(
        default=None,
        description=(
            "Decoded content of the first inline text/calendar MIME "
            "part, when present. Google Calendar invites ship their "
            ".ics this way (body.data, no attachmentId), invisible to "
            "the attachments list. v1.7.0 — see calendar-vertical spec."
        ),
    )


class ProfileInfo(BaseModel):
    """Gmail account profile used to baseline history polling."""

    model_config = ConfigDict(frozen=True)

    email: str
    history_id: int


class TickResult(BaseModel):
    """Structured outcome of a single `tick_once()` invocation.

    Returned to callers (FastAPI `POST /poll`, CLI `tick` subcommand)
    so debugging a cron run doesn't require tailing the log. `error`
    is populated ONLY for in-tick failures the code caught internally
    (HistoryExpiredError → rebaseline, CredentialRefreshError →
    notified + logged); uncaught exceptions propagate as HTTP 500.
    """

    model_config = ConfigDict(frozen=True)

    duration_ms: int = Field(ge=0)
    messages_processed: int = Field(ge=0)
    cursor_before: int | None = None
    cursor_after: int | None = None
    rebaselined: bool = False
    error: str | None = None


# ----- Analysis -----


Urgency = Literal["very_urgent", "urgent", "normal", "none"]

CategoryV1 = Literal[
    "消費支出",
    "消費資訊彙整",
    "點數資訊彙整",
    "訂閱服務",
    "技術文章",
    "講座資訊",
    "會議邀請",
    "帳單通知",
    "廣告",
    "促銷",
    "社交",
    "新聞",
    "安全通知",
    "股票資訊",
    "問卷調查",
    "其他",
]

# Taxonomy v2 (issue #12): shared by the LLM and laya, no super-class.
CategoryV2 = Literal[
    "交易收據",
    "帳務彙整",
    "帳單通知",
    "服務通知",
    "行事曆事件",
    "安全通知",
    "公共警報",
    "投資帳戶通知",
    "內容電子報",
    "行銷",
    "社交",
    "職涯",
    "問卷調查",
    "其他",
]

# Legacy alias — the laya v1 questions dict validates against it.
Category = CategoryV1

TaxonomyVersion = Literal["v1", "v2"]

CATEGORIES_BY_VERSION: dict[str, tuple[str, ...]] = {
    "v1": get_args(CategoryV1),
    "v2": get_args(CategoryV2),
}


class _AnalysisFields(BaseModel):
    """Fields shared by the LLM output models and the domain analysis.

    `category` is declared here (as `str`) so subclasses that narrow it
    to a version Literal keep its position in the JSON schema the LLM
    sees: importance, urgency, category, summary, keywords.
    """

    model_config = ConfigDict(frozen=True)

    importance: int = Field(
        ..., ge=1, le=5,
        description="重要度 1(非常不重要) 到 5(非常重要)",
    )
    urgency: Urgency = Field(description="急迫性等級")
    category: str = Field(description="內容分類")
    summary: str = Field(
        ...,
        description="50-200 字以內的 5W1H 高層次摘要,不含具體支付資訊",
    )
    keywords: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="至多 5 個關鍵字",
    )

    @field_validator("importance", mode="before")
    @classmethod
    def _coerce_importance_validator(cls, value: object) -> object:
        return coerce_importance(value)


# LLM structured-output schema under taxonomy v1. The docstring
# and title become the tool description / name the LLM sees, so they
# stay identical to the pre-v2 `EmailAnalysis` schema.
class AnalysisOutputV1(_AnalysisFields):
    """High-level analysis produced by the analyze node.

    Importance / urgency / category / summary / keywords come from a
    single LLM call. Payment-specific details (amount, vendor, etc.)
    are handled by the expense subgraph and surface via SideEffect —
    they are intentionally NOT duplicated in `summary` to avoid
    inconsistency between the two extraction paths.
    """

    model_config = ConfigDict(frozen=True, title="EmailAnalysis")

    category: CategoryV1 = Field(description="內容分類")


# LLM structured-output schema under taxonomy v2. The docstring
# and title become the tool description / name the LLM sees, so they
# stay identical to the pre-v2 `EmailAnalysis` schema.
class AnalysisOutputV2(_AnalysisFields):
    """High-level analysis produced by the analyze node.

    Importance / urgency / category / summary / keywords come from a
    single LLM call. Payment-specific details (amount, vendor, etc.)
    are handled by the expense subgraph and surface via SideEffect —
    they are intentionally NOT duplicated in `summary` to avoid
    inconsistency between the two extraction paths.
    """

    model_config = ConfigDict(frozen=True, title="EmailAnalysis")

    category: CategoryV2 = Field(description="內容分類")


class EmailAnalysis(_AnalysisFields):
    """High-level analysis produced by the analyze node.

    Importance / urgency / category / summary / keywords come from a
    single LLM call. Payment-specific details (amount, vendor, etc.)
    are handled by the expense subgraph and surface via SideEffect —
    they are intentionally NOT duplicated in `summary` to avoid
    inconsistency between the two extraction paths.

    `taxonomy_version` names the vocabulary `category` belongs to;
    analyses checkpointed before the field existed load as v1.
    """

    taxonomy_version: TaxonomyVersion = "v1"

    @model_validator(mode="after")
    def _category_in_version(self) -> "EmailAnalysis":
        if self.category not in CATEGORIES_BY_VERSION[self.taxonomy_version]:
            raise ValueError(
                f"category {self.category!r} is not in taxonomy "
                f"{self.taxonomy_version}"
            )
        return self


_IMPORTANCE_LABEL_MAP: dict[str, int] = {
    "非常不重要": 1, "不重要": 2, "普通": 3,
    "重要": 4, "非常重要": 5,
    "very low": 1, "low": 2, "medium": 3,
    "high": 4, "very high": 5,
}


def coerce_importance(value: object) -> object:
    """Best-effort coercion of an `importance` value to int 1-5.

    Used both by EmailAnalysis's field_validator (catches values at
    construction time) AND by downstream consumers like notify
    formatting (catches values that bypassed validation, e.g. state
    loaded from a LangGraph checkpoint via `model_construct` which
    skips validators).

    Returns the value unchanged if it cannot be coerced — callers
    that need a guaranteed int should int() the result themselves.
    """
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        head = stripped.split()[0]
        if head.isdigit():
            return int(head)
        if stripped in _IMPORTANCE_LABEL_MAP:
            return _IMPORTANCE_LABEL_MAP[stripped]
    return value


# ----- Expense vertical -----


# ISO 4217 code. Open-ended on purpose: a closed Literal made an
# unlisted currency (SGD) fail ExpenseDraft validation, which raised
# out of the poll tick and blocked every later message. JPY / TWD /
# USD are the common cases the prompt and the Notion labels know;
# anything else is stored as its raw code.
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


PaymentMethod = Literal[
    "Rakuten Pay",
    "SMBC Olive",
    "三菱UFJ-JCB",
    "PayPay",
    "信用卡",
    "現金",
    "其他",
]


class ExpenseDraft(BaseModel):
    """LLM extraction of payment info from a single email + its PDF
    attachments. All fields nullable — the LLM must use null when the
    source text does not mention that detail rather than fabricate it.
    """

    model_config = ConfigDict(frozen=True)

    title: str | None = Field(
        default=None,
        description=(
            "這筆消費的「名稱」,30 字以內中文簡短描述。"
            "優先用實際購買的商品為主 (e.g. '拿鐵 + 摩卡星冰樂'、"
            "'Kindle Paperwhite'); 若無法判斷具體商品,用「商家 + "
            "性質」(e.g. 'Amazon 訂單'、'JR 車票'); 連商家都不知道則 null。"
        ),
    )
    amount: Decimal | None = Field(
        default=None,
        description="決済金額。信件未提及請回傳 null。",
    )
    currency: Currency | None = Field(
        default=None,
        description=(
            "幣別,ISO 4217 三碼。可從金額符號或上下文推斷 "
            "(¥/円→JPY、NT$/新台幣→TWD、$/USD→USD、S$→SGD)。"
        ),
    )
    transacted_at: datetime | None = Field(
        default=None,
        description=(
            "消費時間,ISO 8601 (YYYY-MM-DD HH:MM:SS)。"
            "只有日期無時間時時間用 00:00:00;連日期都無則 null。"
        ),
    )
    vendor: str | None = Field(
        default=None,
        description="商家名稱 (e.g. ファミリーマート、Amazon)。",
    )
    location: str | None = Field(
        default=None,
        description="消費地點的物理地址 (e.g. 東京都渋谷区)。",
    )
    category: str | None = Field(
        default=None,
        description="消費類別簡短中文標籤 (e.g. 餐飲、交通、購物、訂閱、水電)。",
    )
    transaction_id: str | None = Field(
        default=None,
        description="交易識別碼:伝票番号、注文番号、order ID 等都歸這一欄。",
    )
    payment_method: PaymentMethod | None = Field(
        default=None,
        description=(
            "支付方式。null = 信件未提及;'其他' = 提及但不在白名單。"
        ),
    )

    # The LLM output is not grammar-constrained, so off-schema values
    # do arrive. Coerce them instead of failing the whole draft: a
    # validation error here aborts the poll tick (see Poller).
    @field_validator("currency", mode="before")
    @classmethod
    def _coerce_currency(cls, value: object) -> object:
        if isinstance(value, str):
            code = value.strip().upper()
            is_iso = len(code) == 3 and code.isascii() and code.isalpha()
            return code if is_iso else None
        return value

    @field_validator("payment_method", mode="before")
    @classmethod
    def _coerce_payment_method(cls, value: object) -> object:
        if isinstance(value, str) and value not in get_args(PaymentMethod):
            return "其他"
        return value


class ExpenseLogged(BaseModel):
    """SideEffect payload when an ExpenseRecord was successfully written.

    Carries every field the notify formatter renders to Telegram so the
    user sees a complete record (with 不明 placeholders for fields the
    LLM could not extract) rather than a sparse subset.

    `notion_page_id` and `notion_sync_error` are mutually exclusive in
    practice: one is set when Notion sync succeeded, the other when it
    failed, both are None when Notion is not configured.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["expense"] = "expense"
    record_id: str  # uuid stringified

    title: str | None
    amount: Decimal | None
    currency: Currency | None
    vendor: str | None
    location: str | None
    category: str | None
    transacted_at: datetime | None
    payment_method: PaymentMethod | None
    transaction_id: str | None

    notion_page_id: str | None = None
    notion_sync_error: str | None = None


class ExpenseNeedsReview(BaseModel):
    """SideEffect payload when expense extraction couldn't proceed.

    Not persisted to the expenses table — that table is only for
    confirmed records. Notify surfaces this so the user can handle
    the email manually.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["expense_needs_review"] = "expense_needs_review"
    reason: Literal[
        "image_pdf_unreadable",
        "extraction_yielded_nulls",
    ]
    unreadable_attachments: list[str] = Field(default_factory=list)


class AnalysisFailed(BaseModel):
    """SideEffect payload when the analyze LLM call blew up before we
    got a structured `EmailAnalysis` back.

    Emitted from the analyze node itself (not any vertical). Notify
    renders this even when `state["analysis"]` is None so the user
    still gets pinged for a manual review instead of the failure
    silently vanishing into the poller's tick retry log.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["analysis_failed"] = "analysis_failed"
    # Distinct failure modes with different operator remediation:
    # - content_too_long: server returned 200 with finish_reason=length
    #   (output was truncated mid-JSON — often local-model degeneracy)
    # - prompt_too_long: server rejected the request with HTTP 400
    #   because the input alone exceeded the context window — this is
    #   a mail-size problem, not a model-tuning problem
    reason: Literal["content_too_long", "prompt_too_long"]
    # Free-form context (e.g. token counts from LengthFinishReasonError
    # or from the 400 body's n_prompt_tokens / n_ctx fields) so the
    # Telegram message shows something actionable.
    detail: str | None = None


# ----- Calendar vertical (v1.4) -----


class CalendarEventDraft(BaseModel):
    """Extraction result for a calendar-worthy email.

    Produced by either .ics parsing (deterministic, RFC 5545) or LLM
    fallback (best-effort). `title`, `start`, `end` are required —
    the vertical skips event creation if any are None. Optional fields
    are for enrichment.
    """

    model_config = ConfigDict(frozen=True)

    title: str
    start: datetime
    end: datetime
    location: str | None = None
    description: str | None = None
    ical_uid: str | None = Field(
        default=None,
        description=(
            "iCalUID from the .ics UID field when present. Absent = "
            "LLM extraction path; the subgraph synthesizes a UID from "
            "message_id in that case."
        ),
    )
    attendee_names: list[str] = Field(default_factory=list)
    timezone_hint: str | None = Field(
        default=None,
        description=(
            "Timezone recovered from .ics VTIMEZONE or LLM guess. "
            "Callers may override with the operator's default when null."
        ),
    )
    has_rrule: bool = Field(
        default=False,
        description=(
            "True if the .ics carried a RRULE — v1.4 handles only the "
            "first occurrence; a WARNING is logged when this fires."
        ),
    )


class CalendarConflict(BaseModel):
    """One overlapping event found during freebusy check."""

    model_config = ConfigDict(frozen=True)

    title: str
    start: datetime
    end: datetime


class CalendarCreated(BaseModel):
    """SideEffect payload when calendar_sg successfully created a tentative event."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["calendar_created"] = "calendar_created"
    event_id: str
    view_url: str
    title: str
    start: datetime
    end: datetime
    location: str | None = None
    conflicts: list[CalendarConflict] = Field(default_factory=list)


class CalendarDuplicate(BaseModel):
    """SideEffect payload for iCalUID collision (idempotent no-op).

    Google returned 409 because an event with this UID already exists.
    Not an error — the tentative is already on the operator's calendar
    from a previous processing of the same (or related) email.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["calendar_duplicate"] = "calendar_duplicate"
    ical_uid: str


class CalendarSkipped(BaseModel):
    """SideEffect payload when calendar_sg did NOT create an event.

    Distinct reasons drive different notify wording:
    - scope_missing: OAuth calendar scope not granted (403); operator
      needs to reauth. Logged once per pod lifetime.
    - extraction_failed: neither .ics nor LLM produced a usable
      {title, start, end}. Better a missed event than a garbage one.
    - disabled: CALENDAR_ENABLED=0 kill switch.
    - no_event_signal: pre-flight regex found no date/time pattern in
      the body — extract short-circuited BEFORE invoking the LLM to
      save the call on obvious non-events (Coursera promos, MOOC
      recommendations, etc.). Second line of defense behind the
      classifier's `講座資訊` boundary.
    - duplicate_by_ical_uid: v1.7.0 dedup Layer 1 — an event with the
      draft's organizer-issued iCalUID already exists on the calendar.
    - duplicate_by_fingerprint: v1.7.0 dedup Layer 2 — an event with
      the same zwFingerprintV1 (normalized title + 5-min start bucket
      + normalized location) already exists near the draft's start.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["calendar_skipped"] = "calendar_skipped"
    reason: Literal[
        "scope_missing",
        "extraction_failed",
        "disabled",
        "no_event_signal",
        "duplicate_by_ical_uid",
        "duplicate_by_fingerprint",
    ]
    detail: str | None = None


SideEffect = Annotated[
    ExpenseLogged
    | ExpenseNeedsReview
    | AnalysisFailed
    | CalendarCreated
    | CalendarDuplicate
    | CalendarSkipped,
    Field(discriminator="kind"),
]
