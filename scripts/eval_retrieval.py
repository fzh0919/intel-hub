"""Measure whether archive search finds the right entries for a set of questions.

    python scripts/eval_retrieval.py                          # bundled sample, no network, no model
    python scripts/eval_retrieval.py --cases my.json --db data/intel_hub.db

A cases file has the layout of evals/retrieval_sample.json. With --db the "entries" part is not
needed and "expect"/"forbid" hold entry numbers (the #123 shown by the bot).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import AliasEntry  # noqa: E402
from src.engine.query_service import QueryService  # noqa: E402
from src.storage.db.core import IntelDatabase  # noqa: E402
from src.storage.db.digest_repo import DigestRepo  # noqa: E402
from src.storage.db.entity_repo import EntityRepo  # noqa: E402
from src.storage.db.intel_repo import IntelRepo  # noqa: E402

SAMPLE = ROOT / "evals" / "retrieval_sample.json"


def _to_ms(moment: str) -> int:
    return int(datetime.fromisoformat(moment).timestamp() * 1000)


async def load_entries(db: IntelDatabase, entries: list[dict[str, Any]]) -> dict[str, int]:
    """Store sample entries and return their numbers by key."""
    numbers: dict[str, int] = {}
    async with db.write_tx() as conn:
        for number, entry in enumerate(entries, start=1):
            at_ms = _to_ms(entry["at"])
            conn.execute(
                "INSERT INTO raw_items(id, source_type, source_id, external_id, url, title, published_at_ms, "
                "ingested_at_ms, char_count, status, content_hash) VALUES (?, 'rss', 'sample', ?, ?, ?, ?, ?, 1, "
                "'EXTRACTED', ?)",
                (number, entry["key"], f"https://example.com/{entry['key']}", entry["title"], at_ms, at_ms, entry["key"]))
            conn.execute(
                "INSERT INTO intel_entries(id, raw_item_id, topic, importance_score, stance, title_zh, summary_zh, "
                "entities_text, model_name, prompt_version, published_at_ms, extracted_at_ms) "
                "VALUES (?, ?, ?, ?, 'INFO', ?, ?, ?, 'sample', 'sample', ?, ?)",
                (number, number, entry["topic"], entry["score"], entry["title"], entry["summary"],
                 entry["entities"], at_ms, at_ms))
            numbers[entry["key"]] = number
    return numbers


async def evaluate(dataset: dict[str, Any], db: IntelDatabase, *, top_k: int = 8) -> dict[str, Any]:
    """Run every question and score found, missing and out-of-period entries."""
    numbers: dict[Any, int] = {}
    if dataset.get("entries"):
        numbers = dict(await load_entries(db, dataset["entries"]))
    aliases = {
        name: AliasEntry(entity_type="COMPANY", canonical_id=target, display_name=target)
        for name, target in (dataset.get("aliases") or {}).items()
    }
    service = QueryService(IntelRepo(db), EntityRepo(db), DigestRepo(db), alias_lookup=aliases)
    now_ms = _to_ms(dataset["now"])
    results: list[dict[str, Any]] = []
    for case in dataset["cases"]:
        rows = await service.retrieve_for_ask(case["question"], top_k=top_k, now_ms=now_ms)
        found = [int(row["id"]) for row in rows]
        expected = [numbers.get(key, key) for key in case["expect"]]
        forbidden = {numbers.get(key, key) for key in case.get("forbid", [])}
        ranks = [found.index(number) + 1 for number in expected if number in found]
        results.append({
            "question": case["question"],
            "recall": len(ranks) / len(expected),
            "reciprocal_rank": 1 / min(ranks) if ranks else 0.0,
            "wrong": len(forbidden & set(found)),
        })
    count = len(results)
    return {
        "cases": results,
        "recall": sum(result["recall"] for result in results) / count,
        "mrr": sum(result["reciprocal_rank"] for result in results) / count,
        "wrong": sum(result["wrong"] for result in results),
    }


async def _run(cases: Path, db_path: Path | None, top_k: int) -> dict[str, Any]:
    dataset = json.loads(cases.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        if db_path is not None:
            dataset.pop("entries", None)
        db = IntelDatabase(db_path or Path(tmp) / "eval.db")
        await db.init()
        try:
            return await evaluate(dataset, db, top_k=top_k)
        finally:
            await db.close()


def main() -> int:
    """Print one line per question and the totals."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, default=SAMPLE)
    parser.add_argument("--db", type=Path, help="copy of an existing database; the sample entries are not loaded")
    parser.add_argument("--top-k", type=int, default=8)
    args = parser.parse_args()
    if args.db is not None and not args.db.is_file():
        parser.error(f"database not found: {args.db}")
    report = asyncio.run(_run(args.cases, args.db, args.top_k))
    for case in report["cases"]:
        mark = "ok  " if case["recall"] == 1 and not case["wrong"] else "MISS"
        print(f"{mark} recall={case['recall']:.2f} rank={case['reciprocal_rank']:.2f} wrong={case['wrong']} {case['question']}")
    print(f"recall={report['recall']:.3f} mrr={report['mrr']:.3f} wrong={report['wrong']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
