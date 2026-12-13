"""pyproject.toml, requirements.txt and container config guardrails."""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

import yaml

from src.version import USER_AGENT, __version__

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
REQUIREMENTS = ROOT / "requirements.txt"
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"


class PackagingTest(unittest.TestCase):
    def test_pyproject_version_matches_package(self) -> None:
        data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["version"], __version__)

    def test_user_agent_carries_version(self) -> None:
        self.assertEqual(USER_AGENT, f"intel-hub/{__version__}")

    def test_requirements_match_pyproject(self) -> None:
        data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        req_lines = [
            line.strip()
            for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(req_lines, data["project"]["dependencies"])

    def test_dockerfile_runs_as_non_root(self) -> None:
        users = [
            line.strip().split(None, 1)[1].strip()
            for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
            if line.strip().upper().startswith("USER ")
        ]
        self.assertTrue(users, "Dockerfile must declare a non-root USER")
        self.assertNotIn(users[-1].lower(), {"root", "0", "0:0"})

    def test_compose_hardens_runtime_privileges(self) -> None:
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        svc = compose["services"]["intel-hub"]
        self.assertIn("ALL", svc.get("cap_drop", []))
        self.assertIn("no-new-privileges:true", svc.get("security_opt", []))


if __name__ == "__main__":
    unittest.main()
