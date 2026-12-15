"""List relabel rows whose classifier input is unreadable.

openspec fix-classifier-input-text, task 1.1. Until the inputs are
rebuilt, these rows should not be labeled: either the body was decoded
with the wrong charset (runs of `�`, issue #11) or marketing padding
(invisible characters / spaces) filled the 1500-char prefix before
any real content.

    uv run python scripts/flag_affected_inputs.py \\
        --input data/relabel/v2_testset_candidates.jsonl \\
        --input data/training_pairs.jsonl \\
        --input data/relabel/shadow_inputs.jsonl \\
        --output data/relabel/affected_ids.jsonl

Output rows: {"message_id", "reason": "mojibake"|"padding",
"replacement_chars", "padding_chars", "source"}. Pass the file to
`label_review_web.py --exclude-ids`.

PRIVACY: reads and writes gitignored data/ only; no mail text is
written to the output.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

MOJIBAKE_MIN_REPLACEMENTS = 10
PADDING_MIN_CHARS = 300
INVISIBLE = frozenset(
    "͏​‌‍ ⁠﻿­ "
)


def padding_chars(text: str) -> int:
    return sum(
        1 for ch in text
        if ch in INVISIBLE or (ch.isspace() and ch != "\n")
    )


def classify(text: str) -> dict | None:
    replacements = text.count("�")
    padding = padding_chars(text)
    if replacements >= MOJIBAKE_MIN_REPLACEMENTS:
        reason = "mojibake"
    elif padding >= PADDING_MIN_CHARS:
        reason = "padding"
    else:
        return None
    return {"reason": reason, "replacement_chars": replacements,
            "padding_chars": padding}


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", action="append", required=True,
                    help="JSONL with message_id + input_text; repeatable")
    ap.add_argument("--output", default="data/relabel/affected_ids.jsonl")
    args = ap.parse_args()

    found: dict[str, dict] = {}
    seen = 0
    for path in args.input:
        source = Path(path).stem
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                row = json.loads(line)
                text = row.get("input_text")
                if not text or row["message_id"] in found:
                    continue
                seen += 1
                hit = classify(text)
                if hit:
                    found[row["message_id"]] = {
                        "message_id": row["message_id"], **hit,
                        "source": source,
                    }

    with open(args.output, "w", encoding="utf-8") as out:
        for record in found.values():
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    by_reason: dict[str, int] = {}
    for record in found.values():
        by_reason[record["reason"]] = by_reason.get(record["reason"], 0) + 1
    print(f"{len(found)} / {seen} rows affected {by_reason} → "
          f"{args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
