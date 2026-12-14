"""Tests for the pure parsing helpers in GmailClient.

These do not hit the network; we exercise the private methods directly
on synthetic Gmail API payloads.
"""

from __future__ import annotations

import base64
from datetime import timezone

import pytest

from zashiki_warasi.gmail.client import GmailClient, decode_text
from zashiki_warasi.observability.metrics import REGISTRY


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


# --- _parse_headers ---


class TestParseHeaders:
    def test_case_insensitive_lowercase_keys(self):
        headers = [
            {"name": "From", "value": "a@x"},
            {"name": "SUBJECT", "value": "hi"},
        ]
        out = GmailClient._parse_headers(headers)
        assert out == {"from": "a@x", "subject": "hi"}

    def test_duplicate_header_values_joined(self):
        headers = [
            {"name": "Received", "value": "by host1"},
            {"name": "Received", "value": "by host2"},
        ]
        out = GmailClient._parse_headers(headers)
        assert out["received"] == "by host1, by host2"

    def test_missing_value_defaults_to_empty(self):
        out = GmailClient._parse_headers([{"name": "X-Empty"}])
        assert out == {"x-empty": ""}

    def test_empty_list(self):
        assert GmailClient._parse_headers([]) == {}


# --- _walk_parts ---


class TestWalkParts:
    def test_flat_payload_yields_self(self):
        payload = {"mimeType": "text/plain", "body": {"data": "abc"}}
        assert list(GmailClient._walk_parts(payload)) == [payload]

    def test_walks_nested_tree_depth_first(self):
        leaf_a = {"mimeType": "text/plain"}
        leaf_b = {"mimeType": "text/html"}
        leaf_c = {"mimeType": "application/pdf"}
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [leaf_a, leaf_b],
                },
                leaf_c,
            ],
        }
        assert list(GmailClient._walk_parts(payload)) == [
            leaf_a,
            leaf_b,
            leaf_c,
        ]


# --- _extract_bodies ---


class TestExtractBodies:
    def test_plain_only(self):
        leaves = [
            {"mimeType": "text/plain", "body": {"data": _b64url("hello")}}
        ]
        plain, html = GmailClient._extract_bodies(leaves)
        assert plain == "hello"
        assert html is None

    def test_plain_and_html(self):
        leaves = [
            {"mimeType": "text/plain", "body": {"data": _b64url("hi")}},
            {"mimeType": "text/html", "body": {"data": _b64url("<p>hi</p>")}},
        ]
        plain, html = GmailClient._extract_bodies(leaves)
        assert plain == "hi"
        assert html == "<p>hi</p>"

    def test_first_body_per_mime_wins(self):
        leaves = [
            {"mimeType": "text/plain", "body": {"data": _b64url("first")}},
            {"mimeType": "text/plain", "body": {"data": _b64url("second")}},
        ]
        plain, _ = GmailClient._extract_bodies(leaves)
        assert plain == "first"

    def test_no_text_parts_returns_none(self):
        leaves = [
            {"mimeType": "application/pdf", "body": {"data": _b64url("xx")}}
        ]
        plain, html = GmailClient._extract_bodies(leaves)
        assert plain is None
        assert html is None

    def test_parts_without_data_skipped(self):
        leaves = [
            {"mimeType": "text/plain", "body": {}},
            {"mimeType": "text/plain", "body": {"data": _b64url("real")}},
        ]
        plain, _ = GmailClient._extract_bodies(leaves)
        assert plain == "real"


# --- _decode_body / charset handling ---


class TestDecodeBody:
    def test_utf8_default(self):
        part = {"body": {"data": _b64url("hello")}, "headers": []}
        out = GmailClient._decode_body(part["body"]["data"], part)
        assert out == "hello"

    def test_charset_from_content_type_header(self):
        raw_bytes = "héllo".encode("latin-1")
        data = base64.urlsafe_b64encode(raw_bytes).decode().rstrip("=")
        part = {
            "headers": [
                {
                    "name": "Content-Type",
                    "value": "text/plain; charset=latin-1",
                }
            ],
        }
        assert GmailClient._decode_body(data, part) == "héllo"

    def test_quoted_charset(self):
        part = {
            "headers": [
                {"name": "Content-Type", "value": 'text/plain; charset="UTF-8"'}
            ],
        }
        assert (
            GmailClient._decode_body(_b64url("hi"), part) == "hi"
        )

    def test_decode_errors_replaced_not_raised(self):
        # Invalid UTF-8 byte 0xff at start
        data = base64.urlsafe_b64encode(b"\xffabc").decode().rstrip("=")
        part = {"headers": []}
        out = GmailClient._decode_body(data, part)
        assert "abc" in out  # replacement char + abc


def _iso2022jp_with_nec_circled_one() -> bytes:
    # NEC row-13 `①` (JIS 0x2D21) inside ISO-2022-JP — Python's
    # iso2022 codecs reject it.
    raw = "日本語".encode("iso2022_jp")
    return raw[:-3] + b"-!" + raw[-3:]


class TestDecodeText:
    """openspec fix-classifier-input-text D1/D2: Gmail's `format=full`
    data is UTF-8 whatever the label says; the label is a fallback."""

    @pytest.mark.parametrize("label", [
        "iso-2022-jp", "ISO-2022-JP", "big5", "shift_jis", "euc-kr", None,
    ])
    def test_utf8_data_wins_over_any_label(self, label):
        # Issue #11: Gmail transcodes to UTF-8 but keeps the label.
        assert decode_text("日本語と繁體中文".encode(), label) == (
            "日本語と繁體中文", "utf8")

    @pytest.mark.parametrize(("text", "codec", "label"), [
        ("日本語です", "iso2022_jp", "iso-2022-jp"),
        ("お知らせ①②", "cp932", "shift_jis"),
        ("お知らせ", "euc_jp", "euc-jp"),
        ("臺灣銀行通知", "big5", "big5"),
        ("中国银行通知", "gb2312", "gb2312"),
        ("中國銀行通知€", "gb18030", "gb18030"),
        ("안내 메일", "euc_kr", "euc-kr"),
        ("Café “quoted”", "cp1252", "iso-8859-1"),
    ])
    def test_correctly_declared_legacy_charsets(self, text, codec, label):
        assert decode_text(text.encode(codec), label) == (text, "declared")

    def test_cp1252_undefined_byte_does_not_fail(self):
        assert decode_text(b"\x81abc", "iso-8859-1") == ("\x81abc", "declared")

    @pytest.mark.parametrize("label", [
        "undefined", "unicode_escape", "idna", "unknown-8bit", "x-nonsense",
    ])
    def test_unknown_or_hazardous_label_falls_back_to_utf8(self, label):
        assert decode_text(b"plain ascii", label) == ("plain ascii", "declared")

    def test_one_bad_byte_in_mislabeled_utf8_costs_one_char(self):
        raw = ("あ" * 200).encode()
        raw = raw[:99] + b"\xff" + raw[99:]  # on a character boundary
        text, step = decode_text(raw, "iso-2022-jp")
        assert step == "best_effort"
        assert text.count("\ufffd") == 1
        assert text.replace("\ufffd", "") == "あ" * 200

    def test_iso2022jp_vendor_extension_stays_readable(self):
        text, step = decode_text(_iso2022jp_with_nec_circled_one(),
                                 "ISO-2022-JP")
        assert step == "best_effort"
        assert text.startswith("日本語")
        assert "\x1b" not in text  # never the raw escape sequences

    def test_decode_body_counts_step(self):
        def count(step):
            return REGISTRY.get_sample_value(
                "zashiki_gmail_body_decode_total", {"step": step}) or 0.0

        before = count("utf8")
        part = {"headers": [{"name": "Content-Type",
                             "value": 'text/plain; charset="iso-2022-jp"'}]}
        data = base64.urlsafe_b64encode("お知らせ".encode()).decode()
        assert GmailClient._decode_body(data, part) == "お知らせ"
        assert count("utf8") == before + 1


# --- _extract_attachments ---


class TestExtractAttachments:
    def test_attachment_metadata_parsed(self):
        leaves = [
            {
                "mimeType": "application/pdf",
                "filename": "doc.pdf",
                "body": {"attachmentId": "att-1", "size": 9000},
            }
        ]
        out = GmailClient._extract_attachments(leaves)
        assert len(out) == 1
        a = out[0]
        assert a.attachment_id == "att-1"
        assert a.filename == "doc.pdf"
        assert a.mime_type == "application/pdf"
        assert a.size == 9000

    def test_parts_without_filename_or_id_skipped(self):
        leaves = [
            {"mimeType": "text/plain", "body": {}},
            {
                "mimeType": "application/pdf",
                "filename": "",  # filename missing
                "body": {"attachmentId": "x"},
            },
            {
                "mimeType": "application/pdf",
                "filename": "x.pdf",
                "body": {},  # no attachmentId (inline)
            },
        ]
        assert GmailClient._extract_attachments(leaves) == []

    def test_default_mime_type_when_missing(self):
        leaves = [
            {
                "filename": "blob",
                "body": {"attachmentId": "a", "size": 1},
            }
        ]
        out = GmailClient._extract_attachments(leaves)
        assert out[0].mime_type == "application/octet-stream"


# --- address parsing ---


class TestParseAddresses:
    def test_single(self):
        assert GmailClient._parse_addresses("a@x.com") == ["a@x.com"]

    def test_display_name(self):
        assert GmailClient._parse_addresses("Alice <a@x.com>") == ["a@x.com"]

    def test_multiple_comma_separated(self):
        out = GmailClient._parse_addresses("Alice <a@x>, b@x, Carol <c@x>")
        assert out == ["a@x", "b@x", "c@x"]

    def test_empty(self):
        assert GmailClient._parse_addresses("") == []

    def test_first_address(self):
        assert (
            GmailClient._first_address("Alice <a@x>, b@x") == "a@x"
        )

    def test_first_address_empty(self):
        assert GmailClient._first_address("") == ""


# --- _parse_message end-to-end ---


class TestParseMessage:
    @pytest.fixture
    def raw_message(self):
        return {
            "id": "msg-1",
            "threadId": "thread-1",
            "historyId": "12345",
            "internalDate": "1718950000000",
            "labelIds": ["INBOX", "UNREAD"],
            "snippet": "preview text",
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": "Alice <alice@example.com>"},
                    {"name": "To", "value": "bob@example.com, carol@example.com"},
                    {"name": "Cc", "value": "dave@example.com"},
                    {"name": "Subject", "value": "Quarterly report"},
                    {"name": "Reply-To", "value": "noreply@example.com"},
                ],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": _b64url("plain body")},
                    },
                    {
                        "mimeType": "text/html",
                        "body": {"data": _b64url("<p>html body</p>")},
                    },
                    {
                        "mimeType": "application/pdf",
                        "filename": "report.pdf",
                        "body": {"attachmentId": "att-1", "size": 12345},
                    },
                ],
            },
        }

    def test_core_fields(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.id == "msg-1"
        assert msg.thread_id == "thread-1"
        assert msg.history_id == 12345
        assert msg.snippet == "preview text"
        assert msg.subject == "Quarterly report"

    def test_addresses(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.from_address == "alice@example.com"
        assert msg.to_addresses == ["bob@example.com", "carol@example.com"]
        assert msg.cc_addresses == ["dave@example.com"]

    def test_bodies_decoded(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.body_plain == "plain body"
        assert msg.body_html == "<p>html body</p>"

    def test_attachments(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert len(msg.attachments) == 1
        assert msg.attachments[0].filename == "report.pdf"
        assert msg.attachments[0].size == 12345

    def test_labels(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.labels == ["INBOX", "UNREAD"]

    def test_received_at_is_utc(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.received_at.tzinfo == timezone.utc

    def test_raw_headers_includes_uncommon(self, raw_message):
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw_message)
        assert msg.raw_headers["reply-to"] == "noreply@example.com"
        assert msg.raw_headers["subject"] == "Quarterly report"

    def test_message_without_parts_uses_payload_body(self):
        raw = {
            "id": "msg-2",
            "threadId": "t-2",
            "historyId": "100",
            "internalDate": "1718950000000",
            "labelIds": [],
            "snippet": "",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "x@y"},
                    {"name": "Subject", "value": "flat"},
                ],
                "body": {"data": _b64url("just text")},
            },
        }
        client = GmailClient.__new__(GmailClient)
        msg = client._parse_message(raw)
        assert msg.body_plain == "just text"
        assert msg.body_html is None
        assert msg.attachments == []


# --- _extract_inline_ics (v1.7.0) ---


_VCAL = (
    "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:real-uid@google.com\r\n"
    "DTSTART:20260930T060000Z\r\nDTEND:20260930T070000Z\r\n"
    "SUMMARY:test event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)


class TestExtractInlineIcs:
    def test_inline_text_calendar_captured(self):
        """Google-invite shape: text/calendar with inline body.data
        and NO attachmentId — must surface as ics_inline."""
        leaves = [
            {"mimeType": "text/plain", "body": {"data": _b64url("hi")}},
            {
                "mimeType": 'text/calendar; charset="UTF-8"; method=REQUEST',
                "body": {"data": _b64url(_VCAL)},
            },
        ]
        out = GmailClient._extract_inline_ics(leaves)
        assert out is not None
        assert "UID:real-uid@google.com" in out

    def test_mislabeled_utf8_ics_decodes_cleanly(self):
        # openspec fix-classifier-input-text 3.4: the inline .ics shares
        # `_decode_body`, so Gmail's UTF-8 data wins over a Big5 label.
        vcal = _VCAL.replace("test event", "期末考說明會")
        leaves = [{
            "mimeType": "text/calendar",
            "headers": [{"name": "Content-Type",
                         "value": 'text/calendar; charset="big5"; method=REQUEST'}],
            "body": {"data": _b64url(vcal)},
        }]
        assert "SUMMARY:期末考說明會" in GmailClient._extract_inline_ics(leaves)

    def test_mime_params_and_case_tolerated(self):
        leaves = [{
            "mimeType": "TEXT/CALENDAR",
            "body": {"data": _b64url(_VCAL)},
        }]
        assert GmailClient._extract_inline_ics(leaves) is not None

    def test_attachment_style_ics_not_captured(self):
        """A REAL .ics attachment (attachmentId, no inline data) stays
        on the attachment path — this helper must return None."""
        leaves = [{
            "mimeType": "text/calendar",
            "filename": "invite.ics",
            "body": {"attachmentId": "att-1", "size": 400},
        }]
        assert GmailClient._extract_inline_ics(leaves) is None

    def test_no_calendar_part_returns_none(self):
        leaves = [
            {"mimeType": "text/plain", "body": {"data": _b64url("hi")}},
            {"mimeType": "text/html", "body": {"data": _b64url("<p>hi</p>")}},
        ]
        assert GmailClient._extract_inline_ics(leaves) is None

    def test_first_calendar_part_wins(self):
        leaves = [
            {"mimeType": "text/calendar", "body": {"data": _b64url("FIRST")}},
            {"mimeType": "text/calendar", "body": {"data": _b64url("SECOND")}},
        ]
        assert GmailClient._extract_inline_ics(leaves) == "FIRST"
