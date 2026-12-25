"""The bundled retrieval sample must stay solved."""

from __future__ import annotations

import json
import unittest

from scripts.eval_retrieval import SAMPLE, evaluate
from src.storage.db.core import IntelDatabase


class RetrievalSampleTest(unittest.IsolatedAsyncioTestCase):
    async def test_sample(self) -> None:
        db = IntelDatabase(":memory:")
        await db.init()
        self.addAsyncCleanup(db.close)
        report = await evaluate(json.loads(SAMPLE.read_text(encoding="utf-8")), db)
        missed = [case["question"] for case in report["cases"] if case["recall"] < 1 or case["wrong"]]
        self.assertEqual(missed, [])


if __name__ == "__main__":
    unittest.main()
