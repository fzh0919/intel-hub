"""Compare the article extractors on saved pages.

    python scripts/compare_extractors.py page.html another.html
    python scripts/compare_extractors.py --show page.html     # print both texts

Save a page with the browser ("HTML only") or with curl first; the script does not go online.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.collectors.url_fetcher import extract_article_text  # noqa: E402


def compare(html_text: str) -> dict[str, str]:
    """Return the text each engine extracts."""
    return {"auto": extract_article_text(html_text, "auto"), "builtin": extract_article_text(html_text, "builtin")}


def main() -> None:
    """Print one line per page and engine."""
    parser = argparse.ArgumentParser(description="Compare article extractors on saved pages.")
    parser.add_argument("pages", nargs="+", type=Path)
    parser.add_argument("--show", action="store_true", help="print the extracted texts")
    args = parser.parse_args()
    for page in args.pages:
        texts = compare(page.read_text(encoding="utf-8", errors="replace"))
        shared = set(texts["auto"].splitlines()) & set(texts["builtin"].splitlines())
        print(f"{page.name}: auto {len(texts['auto'])} chars, builtin {len(texts['builtin'])} chars, "
              f"{len(shared)} identical lines")
        if args.show:
            for engine, text in texts.items():
                print(f"\n--- {engine} ---\n{text}")


if __name__ == "__main__":
    main()
