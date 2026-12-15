"""Body cleaning for model input (openspec fix-classifier-input-text D4).

Marketing mail pads its text/plain part with invisible preheader
characters, literal HTML entities and long tracking URLs. Left in,
they eat the classifier's 1500-char budget before any real content.

- `clean_text` is safe for every consumer: it only drops characters a
  reader cannot see and normalizes whitespace. The analyze LLM path
  uses it too.
- `shorten_urls` loses information (the URL path), so only the
  classifier input applies it — calendar and expense verticals need
  full links.
"""

from __future__ import annotations

import html
import re

# U+034F combining grapheme joiner, U+200B-U+200D zero-width space /
# non-joiner / joiner, U+2007 figure space, U+2060 word joiner,
# U+FEFF BOM / ZWNBSP, U+00AD soft hyphen.
_INVISIBLE = re.compile("[\u034f\u200b-\u200d\u2007\u2060\ufeff\u00ad]")
# Horizontal whitespace: any whitespace except newline (NBSP, tabs,
# thin spaces, ...). `\r` is normalized away before this runs.
_HSPACE = re.compile(r"[^\S\n]+")
_SPACE_AROUND_NL = re.compile(r" ?\n ?")
# Table residue: html2text renders layout tables as Markdown (`---|---`,
# `| |`), and some senders' text/plain parts carry the same. A line made
# only of pipes, dashes, colons and spaces says nothing; edge pipes on a
# content line are dropped, inner ones kept as cell separators.
_RULE_LINE = re.compile(r"^[ |:\-]*[|\-][ |:\-]*(?:\n|$)", re.MULTILINE)
_EDGE_PIPES = re.compile(r"^ ?\| ?| ?\| ?$", re.MULTILINE)
_BLANK_RUN = re.compile(r"\n{3,}")
# Host, then an optional path that never ends on sentence punctuation,
# so "see https://x.example/a, then" keeps its comma.
# Only `;`-terminated references. `html.unescape` alone follows HTML5
# and also expands legacy names without `;`, so a query string such as
# `?a=1&region=jp` would turn into `?a=1®ion=jp`.
_ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
_URL = re.compile(
    r"https?://([^/\s()<>\"'?#,;!]+?)"
    r"(?:[/?#][^\s()<>\"']*?)?"
    r"(?=[.,;:!?]*(?:[\s()<>\"']|$))"
)


def clean_text(text: str) -> str:
    """Drop invisible characters, unescape HTML entities, drop table
    residue lines (only `|`, `-`, `:`), collapse horizontal whitespace
    to one space and blank-line runs to one blank line. Other visible
    characters and URLs are left untouched."""
    text = _ENTITY.sub(lambda m: html.unescape(m.group()), text)
    text = _INVISIBLE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _HSPACE.sub(" ", text)
    text = _SPACE_AROUND_NL.sub("\n", text)
    text = _RULE_LINE.sub("", text)
    text = _EDGE_PIPES.sub("", text)
    text = _BLANK_RUN.sub("\n\n", text)
    return text.strip()


def shorten_urls(text: str) -> str:
    """Replace each `http(s)://host/...` with `(host)`."""
    return _URL.sub(lambda m: f"({m.group(1)})", text)
