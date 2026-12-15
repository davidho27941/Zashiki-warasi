"""Rebuild classifier inputs with the fixed decoder (openspec
fix-classifier-input-text, D5 / task 7.1).

Re-fetches every message in the test candidates and the train corpus
from Gmail (read-only), rebuilds `input_text` with the current
`build_classifier_input` (UTF-8-first decoding + input v2 cleaning),
and writes `<name>_r{N}.jsonl` next to each source, N being
`CLASSIFIER_INPUT_VERSION` of the code that runs it (`_r2` for input
v2, `_r3` for v3). Originals are never
modified, and neither is any `*_verified.jsonl` label file.

    caffeinate -i uv run python scripts/rebuild_classifier_inputs.py \\
        --test data/relabel/v2_testset_candidates.jsonl \\
        --train data/training_pairs.jsonl \\
        --train data/relabel/shadow_inputs.jsonl

In the cluster (when the local token is stale), copy the script and
sources into the app pod's /tmp and pass `--rebuild-sha <image tag>`;
the pod's token is read in memory the same way.

Fetching is resumable: each fetched message is appended to `--cache`
(one row per id) and skipped on the next run. `--emit-only` rewrites
the `_r{N}` files from the cache without touching Gmail. The cache is
per input version too (`rebuild_cache_r{N}.jsonl`).

Messages Gmail no longer has: test rows are kept with their old text
and `gmail_missing: true` (evaluated as their own group); train rows
are dropped.

PRIVACY: mail text is written only to gitignored data/. The OAuth
token is loaded in memory and never written back.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

from zashiki_warasi.classifier.truncation import (
    CLASSIFIER_INPUT_VERSION,
    build_classifier_input,
)
from zashiki_warasi.core.config import GmailSettings
from zashiki_warasi.gmail import client as gmail_client
from zashiki_warasi.gmail.client import GmailClient
from zashiki_warasi.gmail.exceptions import MessageNotFoundError

_RETRIES = 4


SUFFIX = f"_r{CLASSIFIER_INPUT_VERSION}"


def rebuilt_path(src: Path, suffix: str = SUFFIX) -> Path:
    return src.with_name(f"{src.stem}{suffix}{src.suffix}")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def rebuild_row(orig: dict, cached: dict, *, is_test: bool) -> dict | None:
    """The rebuilt row for `orig`, or None when a train row must be
    dropped because Gmail no longer has the message."""
    if cached["gmail_missing"]:
        if not is_test:
            return None
        return {**orig, "gmail_missing": True, "input_version": None,
                "decode_steps": []}
    return {
        **orig,
        "input_text": cached["input_text"],
        "input_version": cached["input_version"],
        "decode_steps": cached["decode_steps"],
        "gmail_missing": False,
    }


# --- fetching -------------------------------------------------------------

_local = threading.local()


def _record_steps() -> None:
    """Wrap `decode_text` so each thread can see which decode step every
    body part of the current message took."""
    original = gmail_client.decode_text

    def recording(raw: bytes, declared: str | None) -> tuple[str, str]:
        text, step = original(raw, declared)
        steps = getattr(_local, "steps", None)
        if steps is not None:
            steps.append(step)
        return text, step

    gmail_client.decode_text = recording


def _client(creds: Credentials) -> GmailClient:
    # googleapiclient / httplib2 objects are not thread-safe: one client
    # per worker thread, all sharing the in-memory credentials.
    if not hasattr(_local, "client"):
        _local.client = GmailClient(creds)
    return _local.client


def fetch_one(creds: Credentials, message_id: str) -> dict:
    for attempt in range(_RETRIES):
        _local.steps = []
        try:
            email = _client(creds).get_message(message_id)
        except MessageNotFoundError:
            return {"message_id": message_id, "gmail_missing": True}
        except (HttpError, OSError) as exc:
            if attempt == _RETRIES - 1:
                raise
            status = getattr(getattr(exc, "resp", None), "status", None)
            print(f"retry {message_id}: {type(exc).__name__} {status}",
                  file=sys.stderr)
            time.sleep(2 ** attempt * 2)
            continue
        return {
            "message_id": message_id,
            "gmail_missing": False,
            "input_text": build_classifier_input(email),
            "input_version": CLASSIFIER_INPUT_VERSION,
            "decode_steps": list(_local.steps),
        }
    raise AssertionError("unreachable")


def fetch_all(ids: list[str], cache_path: Path, workers: int) -> int:
    settings = GmailSettings()
    # In memory only: AuthorizedHttp refreshes the access token on the
    # object; nothing calls a save path.
    creds = Credentials.from_authorized_user_file(
        str(settings.token_path), settings.scopes)
    _record_steps()
    lock = threading.Lock()
    failed = 0
    started = time.monotonic()
    with cache_path.open("a", encoding="utf-8") as out, \
            ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_one, creds, m): m for m in ids}
        for n, fut in enumerate(as_completed(futures), 1):
            try:
                row = fut.result()
            except Exception as exc:  # noqa: BLE001 — rerun resumes
                failed += 1
                print(f"FAILED {futures[fut]}: {type(exc).__name__}",
                      file=sys.stderr)
                continue
            with lock:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
            if n % 200 == 0 or n == len(ids):
                rate = n / (time.monotonic() - started)
                print(f"{n}/{len(ids)} fetched ({rate:.1f}/s, "
                      f"{failed} failed)", file=sys.stderr)
    return failed


# --- main -----------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test", action="append", default=[], type=Path,
                    help="test-candidate JSONL; missing rows are kept")
    ap.add_argument("--train", action="append", default=[], type=Path,
                    help="train JSONL; missing rows are dropped")
    ap.add_argument("--cache", type=Path,
                    default=Path(f"data/relabel/rebuild_cache{SUFFIX}.jsonl"))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=None,
                    help="fetch at most N new ids (trial run)")
    ap.add_argument("--rebuild-sha", default=None,
                    help="code version stamped on rows (default: git HEAD); "
                         "pass the image tag when running in the pod")
    ap.add_argument("--emit-only", action="store_true",
                    help=f"write {SUFFIX} files from the cache; no Gmail calls")
    args = ap.parse_args()

    sources = [(p, True) for p in args.test] + [(p, False) for p in args.train]
    if not sources:
        ap.error("give at least one --test or --train file")
    for p, _ in sources:
        if "verified" in p.name:
            ap.error(f"refusing to rebuild a label file: {p}")

    rows_by_src = {p: read_jsonl(p) for p, _ in sources}
    wanted = list(dict.fromkeys(
        r["message_id"] for rows in rows_by_src.values() for r in rows))

    cache = {r["message_id"]: r for r in read_jsonl(args.cache)}
    if not args.emit_only:
        todo = [m for m in wanted if m not in cache]
        if args.limit is not None:
            todo = todo[: args.limit]
        print(f"{len(wanted)} unique ids, {len(cache)} cached, "
              f"{len(todo)} to fetch", file=sys.stderr)
        failed = fetch_all(todo, args.cache, args.workers) if todo else 0
        cache = {r["message_id"]: r for r in read_jsonl(args.cache)}
        if failed:
            print(f"{failed} ids failed; rerun to retry", file=sys.stderr)

    sha = args.rebuild_sha or subprocess.run(
        ["git", "rev-parse", "--short=8", "HEAD"],
        capture_output=True, text=True).stdout.strip()
    for src, is_test in sources:
        out_rows, dropped, pending, missing = [], 0, 0, 0
        for orig in rows_by_src[src]:
            cached = cache.get(orig["message_id"])
            if cached is None:
                pending += 1
                continue
            row = rebuild_row(orig, cached, is_test=is_test)
            if row is None:
                dropped += 1
                continue
            missing += row["gmail_missing"]
            out_rows.append({**row, "rebuild_sha": sha})
        if pending:
            print(f"{src}: {pending} rows not fetched yet; {SUFFIX} not written",
                  file=sys.stderr)
            continue
        dst = rebuilt_path(src)
        with dst.open("w", encoding="utf-8") as f:
            for row in out_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"{dst}: {len(out_rows)} rows ({missing} gmail_missing kept, "
              f"{dropped} dropped)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
