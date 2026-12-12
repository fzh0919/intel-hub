"""Offline unit tests for scripts/audit_arch.py static blind spots (B7)."""

from __future__ import annotations

import ast
import importlib.util
import unittest
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "audit_arch.py"
_SPEC = importlib.util.spec_from_file_location("audit_arch_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
audit_arch = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit_arch)


class TestAuditArchBlindSpots(unittest.TestCase):
    def test_from_src_import_submodule_is_checked(self) -> None:
        tree = ast.parse("from src import scheduler\n")
        imports, _ = audit_arch.extract_src_imports(tree, "src.collectors.rss")
        self.assertIn("src", imports)
        self.assertIn("src.scheduler", imports)
        self.assertEqual(audit_arch.classify_layer("src.scheduler"), "L5")

    def test_silent_except_variants_are_detected(self) -> None:
        tree = ast.parse(
            "try:\n"
            "    run()\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    run()\n"
            "except (Exception, ValueError):\n"
            "    ...\n"
            "try:\n"
            "    run()\n"
            "except:\n"
            "    ...\n"
        )
        errors = audit_arch.check_silent_excepts(tree, "src/x.py")
        self.assertEqual(len(errors), 3)
        self.assertTrue(all("silent 'except ...: pass/...'" in err for err in errors))

    def test_specific_except_pass_is_allowed(self) -> None:
        tree = ast.parse("try:\n    run()\nexcept ValueError:\n    pass\n")
        self.assertEqual(audit_arch.check_silent_excepts(tree, "src/x.py"), [])

    def test_non_silent_except_with_logging_is_allowed(self) -> None:
        tree = ast.parse("try:\n    run()\nexcept Exception as exc:\n    raise RuntimeError(str(exc))\n")
        self.assertEqual(audit_arch.check_silent_excepts(tree, "src/x.py"), [])


if __name__ == "__main__":
    unittest.main()
