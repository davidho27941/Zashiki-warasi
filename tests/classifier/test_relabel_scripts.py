"""Relabel helper scripts (openspec fix-classifier-input-text, task 1)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str):
    # label_review_web imports its sibling `label_review`.
    sys.path.insert(0, str(_SCRIPTS))
    try:
        path = _SCRIPTS / f"{name}.py"
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(_SCRIPTS))


flag = _load("flag_affected_inputs")
web = _load("label_review_web")

PADDED = "Subject\n\n" + "͏ ‌ ­ " * 60 + "Course titles"


class TestClassify:
    def test_mojibake(self):
        hit = flag.classify("件名\n\n" + "�" * 30)
        assert hit["reason"] == "mojibake"
        assert hit["replacement_chars"] == 30

    def test_padding(self):
        assert flag.classify(PADDED)["reason"] == "padding"

    def test_mojibake_wins_over_padding(self):
        text = PADDED + "�" * 10
        assert flag.classify(text)["reason"] == "mojibake"

    def test_clean_text_is_not_flagged(self):
        assert flag.classify("領収書\n\n" + "ご利用ありがとうございます。" * 50) is None

    def test_newlines_are_not_padding(self):
        assert flag.classify("a" + "\n" * 500 + "b") is None


def test_flag_main_writes_ids_without_text(tmp_path, monkeypatch):
    src = tmp_path / "candidates.jsonl"
    rows = [
        {"message_id": "m1", "input_text": PADDED},
        {"message_id": "m2", "input_text": "正常な本文"},
        {"message_id": "m3", "input_text": "x" + "�" * 12},
        {"message_id": "m1", "input_text": PADDED},  # duplicate id
    ]
    src.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = tmp_path / "affected.jsonl"
    monkeypatch.setattr(sys, "argv", [
        "flag", "--input", str(src), "--output", str(out)])

    assert flag.main() == 0

    records = [json.loads(line) for line in out.read_text().splitlines()]
    assert {r["message_id"]: r["reason"] for r in records} == {
        "m1": "padding", "m3": "mojibake"}
    assert all("input_text" not in r for r in records)
    assert all(r["source"] == "candidates" for r in records)


class TestLoadIds:
    def test_jsonl(self, tmp_path):
        path = tmp_path / "ids.jsonl"
        path.write_text('{"message_id": "a", "reason": "padding"}\n'
                        '\n{"message_id": "b"}\n')
        assert web.load_ids(str(path)) == {"a", "b"}

    def test_plain_lines(self, tmp_path):
        path = tmp_path / "ids.txt"
        path.write_text("a\n b \n\n")
        assert web.load_ids(str(path)) == {"a", "b"}


class TestRequeue:
    """fix-classifier-input-text D6: a requeued id is done only once it
    has a verdict given on the rebuilt (_r2) text."""

    def _write(self, path, *records):
        path.write_text("".join(json.dumps(r) + "\n" for r in records))

    def test_old_verdict_does_not_count_for_requeued_id(self, tmp_path):
        out = tmp_path / "verified.jsonl"
        self._write(out, {"message_id": "a", "verified": "行銷"},
                    {"message_id": "b", "verified": "行銷"})
        assert web._load_done(str(out), frozenset({"a"})) == {"b"}

    def test_versioned_verdict_completes_requeued_id(self, tmp_path):
        out = tmp_path / "verified.jsonl"
        self._write(out, {"message_id": "a", "verified": "行銷"},
                    {"message_id": "a", "verified": "內容電子報",
                     "input_version": 2})
        assert web._load_done(str(out), frozenset({"a"})) == {"a"}

    def test_no_requeue_keeps_old_behavior(self, tmp_path):
        out = tmp_path / "verified.jsonl"
        self._write(out, {"message_id": "a", "verified": "行銷"})
        assert web._load_done(str(out)) == {"a"}

    def test_input_version_passes_through_to_record(self):
        assert "input_version" in web.PASSTHROUGH
