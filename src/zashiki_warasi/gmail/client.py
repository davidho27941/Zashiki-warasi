"""Gmail API wrapper.

Public methods return pydantic models (JSON-serializable) and are
documented for use both as Python APIs and as LangGraph LLM tools.
"""

from __future__ import annotations

import base64
import codecs
import logging
from datetime import datetime, timezone
from email.utils import getaddresses
from typing import Iterable, Iterator

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError

from zashiki_warasi.core.config import GmailSettings
from zashiki_warasi.core.schemas import (
    AttachmentMeta,
    EmailMessage,
    ProfileInfo,
)
from zashiki_warasi.gmail.exceptions import (
    HistoryExpiredError,
    MessageNotFoundError,
)
from zashiki_warasi.observability import (
    api_call,
    gmail_api_calls_total,
    gmail_api_latency_seconds,
    gmail_body_decode_total,
)
from zashiki_warasi.observability.instrumentation import record_call

logger = logging.getLogger(__name__)

# Declared charset label → codec (openspec fix-classifier-input-text
# D2). Gmail's `format=full` body data is already transcoded to UTF-8
# while part headers keep the original label, so the label is only a
# fallback; base labels map to their compatible supersets because
# senders emit superset-only characters (①, extended hanzi) under
# them. Anything unlisted resolves to utf-8 — `bytes.decode` never
# sees labels like `undefined` or `unicode_escape`.
_CHARSET_CODECS = {
    "utf-8": "utf-8", "utf8": "utf-8", "unicode-1-1-utf-8": "utf-8",
    "us-ascii": "cp1252", "ascii": "cp1252",
    "iso-8859-1": "cp1252", "latin-1": "cp1252", "latin1": "cp1252",
    "windows-1252": "cp1252", "cp1252": "cp1252",
    "iso-8859-15": "iso8859_15",
    "windows-1250": "cp1250", "windows-1251": "cp1251",
    "koi8-r": "koi8_r",
    "iso-2022-jp": "iso2022_jp_ext",
    "shift_jis": "cp932", "shift-jis": "cp932", "x-sjis": "cp932",
    "sjis": "cp932", "windows-31j": "cp932", "cp932": "cp932",
    "euc-jp": "euc_jp",
    "big5": "cp950", "x-big5": "cp950", "cp950": "cp950",
    "big5-hkscs": "big5hkscs",
    "gb2312": "gb18030", "gbk": "gb18030", "x-gbk": "gb18030",
    "gb18030": "gb18030",
    "euc-kr": "cp949", "ks_c_5601-1987": "cp949", "cp949": "cp949",
    "iso-2022-kr": "iso2022_kr",
}


def _latin1_for_undefined(exc: UnicodeError):
    # cp1252 leaves 0x81/8D/8F/90/9D undefined; map them like latin-1
    # so a single-byte label never fails strict decoding.
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    bad = exc.object[exc.start:exc.end]
    return bad.decode("latin-1"), exc.end


codecs.register_error("zashiki_latin1", _latin1_for_undefined)

# Bounded set of `operation` label values for the gmail_api_* metrics.
# Adding one? Also add it to the metric family's documented labelset
# and the dashboard query — dashboards fingerprint the enum.
_OP_HISTORY = "history"
_OP_MESSAGE_GET = "message_get"
_OP_ATTACHMENT_GET = "attachment_get"
_OP_PROFILE = "profile"


class GmailClient:
    """Thin wrapper over the Gmail v1 REST API.

    Holds an authenticated `googleapiclient` service and exposes
    high-level methods that return parsed `EmailMessage` /
    `AttachmentMeta` / `ProfileInfo` models. Does not touch the
    database — persistence lives in the poller.
    """

    def __init__(
        self,
        credentials: Credentials,
        http_timeout_seconds: float | None = None,
        settings: GmailSettings | None = None,
    ) -> None:
        # Build the HTTP transport ourselves so we can pin an explicit
        # socket timeout. httplib2's default is `None`, meaning a dead
        # TCP connection blocks the entire poller loop for the ~13min
        # OS-level RTO before surfacing as ConnectionResetError.
        self._settings = settings or GmailSettings()
        self._http_timeout_seconds = (
            http_timeout_seconds
            if http_timeout_seconds is not None
            else self._settings.http_timeout_seconds
        )
        self._user_id = "me"
        self._credentials = credentials
        self._service: Resource = self._build_service(credentials)

    # ---------- Credentials + reload ----------

    def _build_service(self, credentials: Credentials) -> Resource:
        http = AuthorizedHttp(
            credentials, http=httplib2.Http(timeout=self._http_timeout_seconds)
        )
        return build("gmail", "v1", http=http, cache_discovery=False)

    @property
    def credentials(self) -> Credentials:
        """The Credentials object currently backing every API call.

        Read-only from the outside: mutation happens through
        `reload_credentials()` so the internal `Resource` and this
        cached reference stay in sync.
        """
        return self._credentials

    def reload_credentials(self) -> None:
        """Re-read the token file from disk and rebuild the internal
        Gmail service with the fresh Credentials.

        Called by `/auth/callback` after the OAuth web flow writes a
        new token, and safe to call at any time (idempotent — no state
        change if the on-disk token is identical to the cached one).
        Raises `FileNotFoundError` if the token file has been deleted;
        the caller (usually the callback handler) can surface that.
        """
        from zashiki_warasi.gmail.auth import _load_cached

        creds = _load_cached(self._settings.token_path, self._settings.scopes)
        if creds is None:
            raise FileNotFoundError(
                f"cannot reload credentials: {self._settings.token_path} "
                "does not exist"
            )
        self._credentials = creds
        self._service = self._build_service(creds)

    # ---------- Tool-facing methods (also used internally) ----------

    def get_message(self, message_id: str) -> EmailMessage:
        """Fetch a single Gmail message by ID and return it parsed.

        Args:
            message_id: The Gmail message ID (e.g. from a search result
                or a history event).

        Returns:
            An `EmailMessage` with headers, decoded plain/HTML bodies,
            label IDs, and attachment metadata. Attachment bytes are NOT
            included — call `get_attachment` to download them.

        Raises:
            MessageNotFoundError: The message was deleted or is no
                longer accessible.
        """
        try:
            with record_call(
                counter=gmail_api_calls_total,
                histogram=gmail_api_latency_seconds,
                counter_labels={"operation": _OP_MESSAGE_GET},
                histogram_labels={"operation": _OP_MESSAGE_GET},
            ), api_call("gmail", "message_get") as _ac:
                raw = (
                    self._service.users()
                    .messages()
                    .get(userId=self._user_id, id=message_id, format="full")
                    .execute()
                )
                _ac.status_code = 200
        except HttpError as exc:
            if exc.resp.status == 404:
                raise MessageNotFoundError(message_id) from exc
            raise
        return self._parse_message(raw)

    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        """Download attachment bytes for a given message.

        Use the `attachment_id` from `EmailMessage.attachments`. Only
        call this when the agent has decided it needs the attachment
        contents — it can be large.

        Args:
            message_id: The owning message's Gmail ID.
            attachment_id: The attachment's ID from `AttachmentMeta`.

        Returns:
            Raw attachment bytes (caller is responsible for any further
            decoding such as PDF extraction).
        """
        with record_call(
            counter=gmail_api_calls_total,
            histogram=gmail_api_latency_seconds,
            counter_labels={"operation": _OP_ATTACHMENT_GET},
            histogram_labels={"operation": _OP_ATTACHMENT_GET},
        ), api_call("gmail", "attachment_get") as _ac:
            raw = (
                self._service.users()
                .messages()
                .attachments()
                .get(
                    userId=self._user_id,
                    messageId=message_id,
                    id=attachment_id,
                )
                .execute()
            )
            _ac.status_code = 200
        return base64.urlsafe_b64decode(raw["data"] + "==")

    # ---------- Infrastructure (used by poller) ----------

    def get_profile(self) -> ProfileInfo:
        """Return the authenticated user's email and current historyId.

        Used to baseline the history cursor on first run.
        """
        with record_call(
            counter=gmail_api_calls_total,
            histogram=gmail_api_latency_seconds,
            counter_labels={"operation": _OP_PROFILE},
            histogram_labels={"operation": _OP_PROFILE},
        ), api_call("gmail", "profile") as _ac:
            raw = (
                self._service.users()
                .getProfile(userId=self._user_id)
                .execute()
            )
            _ac.status_code = 200
        return ProfileInfo(
            email=raw["emailAddress"],
            history_id=int(raw["historyId"]),
        )

    def list_history(
        self,
        start_history_id: int,
        history_types: tuple[str, ...] = ("messageAdded",),
    ) -> Iterator[str]:
        """Yield message IDs added since `start_history_id`.

        Lazily paginates over Gmail's history.list. Yields each message
        ID exactly once across pages (de-duplicating within a single
        call).

        Args:
            start_history_id: The historyId from the last successful
                tick (or from `get_profile` on first run).
            history_types: Which history event types to subscribe to.
                Defaults to ("messageAdded",) — new messages only.

        Raises:
            HistoryExpiredError: `start_history_id` is older than
                Gmail's ~7-day retention window. Caller must re-baseline.
        """
        seen: set[str] = set()
        page_token: str | None = None
        history_api = self._service.users().history()
        while True:
            try:
                kwargs = {
                    "userId": self._user_id,
                    "startHistoryId": str(start_history_id),
                    "historyTypes": list(history_types),
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                # One metric observation per page fetch. Multi-page
                # ticks emit multiple observations; rate() over the
                # counter reflects real API call rate, not caller-
                # visible list_history invocations.
                with record_call(
                    counter=gmail_api_calls_total,
                    histogram=gmail_api_latency_seconds,
                    counter_labels={"operation": _OP_HISTORY},
                    histogram_labels={"operation": _OP_HISTORY},
                ), api_call("gmail", "history") as _ac:
                    response = history_api.list(**kwargs).execute()
                    _ac.status_code = 200
            except HttpError as exc:
                if exc.resp.status == 404:
                    raise HistoryExpiredError(start_history_id) from exc
                raise

            for record in response.get("history", []):
                for added in record.get("messagesAdded", []):
                    msg_id = added["message"]["id"]
                    if msg_id not in seen:
                        seen.add(msg_id)
                        yield msg_id

            page_token = response.get("nextPageToken")
            if not page_token:
                return

    # ---------- Parsing helpers ----------

    def _parse_message(self, raw: dict) -> EmailMessage:
        payload = raw.get("payload", {})
        headers = self._parse_headers(payload.get("headers", []))
        leaves = list(self._walk_parts(payload))
        body_plain, body_html = self._extract_bodies(leaves)
        attachments = self._extract_attachments(leaves)
        ics_inline = self._extract_inline_ics(leaves)
        return EmailMessage(
            id=raw["id"],
            thread_id=raw["threadId"],
            history_id=int(raw["historyId"]),
            from_address=self._first_address(headers.get("from", "")),
            to_addresses=self._parse_addresses(headers.get("to", "")),
            cc_addresses=self._parse_addresses(headers.get("cc", "")),
            subject=headers.get("subject", ""),
            snippet=raw.get("snippet", ""),
            body_plain=body_plain,
            body_html=body_html,
            received_at=datetime.fromtimestamp(
                int(raw["internalDate"]) / 1000, tz=timezone.utc
            ),
            labels=list(raw.get("labelIds", [])),
            attachments=attachments,
            raw_headers=headers,
            ics_inline=ics_inline,
        )

    @staticmethod
    def _parse_headers(headers: list[dict]) -> dict[str, str]:
        """Gmail headers list -> case-insensitive lowercase-keyed dict.

        Duplicate header names are joined with ", " (last value wins for
        most headers, but joining preserves Received chains etc.).
        """
        out: dict[str, str] = {}
        for h in headers:
            key = h["name"].lower()
            value = h.get("value", "")
            if key in out:
                out[key] = f"{out[key]}, {value}"
            else:
                out[key] = value
        return out

    @classmethod
    def _walk_parts(cls, payload: dict) -> Iterator[dict]:
        """DFS over the payload tree yielding leaf parts."""
        parts = payload.get("parts")
        if not parts:
            yield payload
            return
        for part in parts:
            yield from cls._walk_parts(part)

    @staticmethod
    def _extract_bodies(
        leaves: Iterable[dict],
    ) -> tuple[str | None, str | None]:
        plain: str | None = None
        html: str | None = None
        for part in leaves:
            mime = part.get("mimeType", "")
            data = part.get("body", {}).get("data")
            if not data:
                continue
            if mime == "text/plain" and plain is None:
                plain = GmailClient._decode_body(data, part)
            elif mime == "text/html" and html is None:
                html = GmailClient._decode_body(data, part)
        return plain, html

    @staticmethod
    def _extract_inline_ics(leaves: Iterable[dict]) -> str | None:
        """First inline `text/calendar` part's decoded content, or None.

        Google Calendar invites carry their .ics as an INLINE part
        (`body.data` present, no `attachmentId`) which the attachments
        list can't represent. A text/calendar part that IS a real
        attachment has `attachmentId` and no `data` — it stays on the
        attachment path and is skipped here (v1.7.0, design D7).
        """
        for part in leaves:
            mime = part.get("mimeType", "").lower()
            if not mime.startswith("text/calendar"):
                continue
            data = part.get("body", {}).get("data")
            if data:
                return GmailClient._decode_body(data, part)
        return None

    @staticmethod
    def _extract_attachments(leaves: Iterable[dict]) -> list[AttachmentMeta]:
        out: list[AttachmentMeta] = []
        for part in leaves:
            body = part.get("body", {})
            attachment_id = body.get("attachmentId")
            filename = part.get("filename") or ""
            if not attachment_id or not filename:
                continue
            out.append(
                AttachmentMeta(
                    attachment_id=attachment_id,
                    filename=filename,
                    mime_type=part.get("mimeType", "application/octet-stream"),
                    size=int(body.get("size", 0)),
                )
            )
        return out

    @staticmethod
    def _decode_body(data: str, part: dict) -> str:
        raw = base64.urlsafe_b64decode(data + "==")
        declared = GmailClient._charset_from_part(part)
        text, step = decode_text(raw, declared)
        gmail_body_decode_total.labels(step=step).inc()
        if step == "best_effort":
            logger.warning(
                f"body decoded lossily: declared={declared!r} "
                f"replacements={text.count(chr(0xFFFD))}"
            )
        return text

    @staticmethod
    def _charset_from_part(part: dict) -> str | None:
        for h in part.get("headers", []):
            if h.get("name", "").lower() == "content-type":
                for token in h.get("value", "").split(";"):
                    token = token.strip()
                    if token.lower().startswith("charset="):
                        return token.split("=", 1)[1].strip().strip('"')
        return None

    @staticmethod
    def _parse_addresses(raw: str) -> list[str]:
        if not raw:
            return []
        return [addr for _, addr in getaddresses([raw]) if addr]

    @classmethod
    def _first_address(cls, raw: str) -> str:
        addrs = cls._parse_addresses(raw)
        return addrs[0] if addrs else ""


def resolve_charset(label: str | None) -> str:
    """Codec for a declared charset label; unknown labels → utf-8."""
    if not label:
        return "utf-8"
    return _CHARSET_CODECS.get(label.strip().strip('"\'').lower(), "utf-8")


def decode_text(raw: bytes, declared: str | None) -> tuple[str, str]:
    """Decode a text part; returns (text, step).

    1. Non-ASCII bytes that are strictly valid UTF-8 → UTF-8. Gmail's
       `format=full` data is already UTF-8 whatever the label says,
       and legacy CJK bytes are practically never valid UTF-8.
    2. The declared label (resolved, strict).
    3. Both fail → each with errors="replace"; fewer U+FFFD wins
       (declared on a tie). Pure 7-bit bytes (e.g. ISO-2022-JP with a
       vendor extension such as ①) keep the declared decode: as UTF-8
       they would "succeed" as raw escape sequences. Never raises.
    """
    non_ascii = any(b >= 0x80 for b in raw)
    if non_ascii:
        try:
            return raw.decode("utf-8"), "utf8"
        except UnicodeDecodeError:
            pass
    codec = resolve_charset(declared)
    strict = "zashiki_latin1" if codec == "cp1252" else "strict"
    try:
        return raw.decode(codec, errors=strict), "declared"
    except UnicodeDecodeError:
        pass
    by_label = raw.decode(codec, errors="replace")
    if not non_ascii:
        return by_label, "best_effort"
    as_utf8 = raw.decode("utf-8", errors="replace")
    if as_utf8.count("\ufffd") < by_label.count("\ufffd"):
        return as_utf8, "best_effort"
    return by_label, "best_effort"
