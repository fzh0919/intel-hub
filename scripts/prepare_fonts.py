"""Build-time font fetcher: download and pre-instance the two briefing fonts.

Usage: ``python scripts/prepare_fonts.py [target_dir]`` (default ``/app/assets/fonts``).

Downloads the official OFL ``NotoSerifSC[wght].ttf`` and instantiates
``NotoSerifSC-Bold.ttf`` (``wght=700``) and ``NotoSerifSC-Regular.ttf`` (``wght=400``)
with fontTools, then removes the raw variable TTF. Only the two lean static TTFs
remain for runtime subsetting.
A busy font server is retried for about a minute.
This is a build-period script: lasting network or fontTools failures exit non-zero loudly.
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

NOTO_URL = (
    "https://raw.githubusercontent.com/google/fonts/main/ofl/notoserifsc/"
    "NotoSerifSC%5Bwght%5D.ttf"
)
RAW_NOTO = "NotoSerifSC[wght].ttf"
DISPLAY_FONT = "NotoSerifSC-Bold.ttf"
BODY_FONT = "NotoSerifSC-Regular.ttf"
RETRY_WAITS_SEC = (5, 10, 20, 30)


def _fetch(url: str, target: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as response, target.open("wb") as handle:
        expected = int(response.headers.get("Content-Length") or 0)
        while chunk := response.read(1 << 16):
            handle.write(chunk)
    if expected and target.stat().st_size != expected:
        raise OSError(f"got {target.stat().st_size} of {expected} bytes")


def _is_passing(exc: OSError) -> bool:
    """True for failures that another try may solve; a wrong address is not one of them."""
    return not isinstance(exc, urllib.error.HTTPError) or exc.code == 429 or exc.code >= 500


def _download(url: str, target: Path) -> None:
    """Download unless an existing non-empty file is already present."""
    if target.is_file() and target.stat().st_size > 0:
        print(f"skip existing {target.name} ({target.stat().st_size} bytes)")
        return
    print(f"downloading {target.name} ...")
    tmp = target.with_suffix(target.suffix + ".part")
    try:
        for wait_sec in (*RETRY_WAITS_SEC, None):
            try:
                _fetch(url, tmp)
                break
            except OSError as exc:  # includes HTTP errors, refused connections and timeouts
                if wait_sec is None or not _is_passing(exc):
                    raise
                print(f"download failed ({exc}), trying again in {wait_sec} s", file=sys.stderr)
                time.sleep(wait_sec)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"saved {target.name} ({target.stat().st_size} bytes)")


def _instantiate_weight(raw: Path, target: Path, weight: int) -> None:
    """Instantiate the variable Noto Serif SC at the given weight into a static TTF."""
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont
    except ImportError as exc:  # fontTools is a hard build-time requirement
        raise RuntimeError(
            "fontTools is required to instance the variable font; "
            "install 'fonttools[woff]>=4.50,<5.0'"
        ) from exc
    print(f"instancing {target.name} (wght={weight}) ...")
    font = TTFont(str(raw), recalcBBoxes=False, recalcTimestamp=False)
    try:
        static = instantiateVariableFont(font, {"wght": weight})
        static.save(str(target))
    finally:
        font.close()
    print(f"saved {target.name} ({target.stat().st_size} bytes)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch and instance briefing fonts")
    parser.add_argument("target_dir", nargs="?", default="/app/assets/fonts")
    args = parser.parse_args(argv)
    target_dir = Path(args.target_dir)
    raw_noto, display = target_dir / RAW_NOTO, target_dir / DISPLAY_FONT
    body = target_dir / BODY_FONT
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        _download(NOTO_URL, raw_noto)
        _instantiate_weight(raw_noto, display, 700)
        _instantiate_weight(raw_noto, body, 400)
    except Exception as exc:  # build must fail loudly, unlike the runtime fallback
        print(f"ERROR: font preparation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    raw_noto.unlink(missing_ok=True)
    missing = [name for name in (display, body) if not name.is_file()]
    if missing:
        print(f"ERROR: expected static fonts missing: {missing}", file=sys.stderr)
        return 1
    print(f"fonts ready in {target_dir}: {display.name}, {body.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
