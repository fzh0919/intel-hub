"""pyproject.toml must stay in step with the single version source."""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

from src.version import USER_AGENT, __version__

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


class PackagingTest(unittest.TestCase):
    def test_pyproject_version_matches_package(self) -> None:
        data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["version"], __version__)

    def test_user_agent_carries_version(self) -> None:
        self.assertEqual(USER_AGENT, f"intel-hub/{__version__}")


if __name__ == "__main__":
    unittest.main()
