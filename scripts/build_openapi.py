"""Write docs/openapi.json from the code, or check that it is current: python scripts/build_openapi.py [--check]."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.api.openapi import build_openapi  # noqa: E402

TARGET = ROOT / "docs" / "openapi.json"


def main() -> int:
    """Return 1 when --check finds an outdated file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if docs/openapi.json does not match the code")
    text = json.dumps(build_openapi(), ensure_ascii=False, indent=2) + "\n"
    if not parser.parse_args().check:
        TARGET.write_text(text, encoding="utf-8")
        return 0
    if TARGET.is_file() and TARGET.read_text(encoding="utf-8") == text:
        return 0
    print("docs/openapi.json is outdated; run: python scripts/build_openapi.py", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
