"""scripts/rebuild_classifier_inputs.py (fix-classifier-input-text 7.1)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "rebuild_classifier_inputs.py"
_spec = importlib.util.spec_from_file_location("rebuild_classifier_inputs", _PATH)
rebuild = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rebuild)

ORIG = {"message_id": "m1", "input_text": "old", "category": "促銷"}
FETCHED = {"message_id": "m1", "gmail_missing": False, "input_text": "new",
           "input_version": 2, "decode_steps": ["utf8", "declared"]}
MISSING = {"message_id": "m1", "gmail_missing": True}


def test_rebuilt_path_sits_next_to_source():
    assert rebuild.rebuilt_path(Path("data/relabel/x.jsonl"), "_r3") == Path(
        "data/relabel/x_r3.jsonl")


def test_suffix_follows_input_version():
    from zashiki_warasi.classifier.truncation import CLASSIFIER_INPUT_VERSION
    assert rebuild.SUFFIX == f"_r{CLASSIFIER_INPUT_VERSION}"


def test_fetched_row_replaces_text_and_keeps_other_fields():
    row = rebuild.rebuild_row(ORIG, FETCHED, is_test=False)
    assert row["input_text"] == "new"
    assert row["category"] == "促銷"
    assert row["input_version"] == 2
    assert row["decode_steps"] == ["utf8", "declared"]
    assert row["gmail_missing"] is False


def test_missing_test_row_kept_with_old_text():
    row = rebuild.rebuild_row(ORIG, MISSING, is_test=True)
    assert row["input_text"] == "old"
    assert row["gmail_missing"] is True


def test_missing_train_row_dropped():
    assert rebuild.rebuild_row(ORIG, MISSING, is_test=False) is None


def test_decode_steps_recorded_per_thread():
    # The wrapper hooks the module global that _decode_body calls.
    from zashiki_warasi.gmail import client
    original = client.decode_text
    try:
        rebuild._record_steps()
        rebuild._local.steps = []
        client.GmailClient._decode_body("44GC", {"headers": []})  # "あ" in UTF-8
        assert rebuild._local.steps == ["utf8"]
    finally:
        client.decode_text = original
        rebuild._local.steps = None
