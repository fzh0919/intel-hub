"""SSRF-safe editorial photo discovery, validation and WebP encoding (L4)."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from src.collectors.http_safe import safe_get_with_redirects
from src.pipeline.html_blocks import source_label_from_url

logger = logging.getLogger(__name__)

try:  # Pillow is optional: missing it degrades cleanly to text-only briefings.
    from PIL import Image, ImageOps
    PILLOW_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only in Pillow-less environments
    Image = ImageOps = None  # type: ignore[assignment]
    PILLOW_AVAILABLE = False

IMAGE_ALLOWED_MIMES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp"})
_ALLOWED_PIL_FORMATS = ("JPEG", "PNG", "WEBP")
MAX_ARTICLE_HTML_BYTES, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS = 1_500_000, 3 * 1024 * 1024, 40_000_000
MIN_IMAGE_WIDTH, MIN_IMAGE_HEIGHT, MIN_ASPECT, MAX_ASPECT = 480, 270, 1.0, 2.6
_REJECT_URL_TOKENS = ("logo", "avatar", "favicon", "badge", "icon", "placeholder", "default-share", "sprite")
_WIRE_CREDITS = ("Getty Images", "Reuters", "AFP", "AP")
_BBC_BRANDED_RE = re.compile(r"/ace/branded_news/\d+/")


@dataclass(slots=True)
class PhotoCandidate:
    image_url: str
    article_url: str
    credit: str
    source_caption: str
    raw_bytes: bytes
    width: int
    height: int
    thumb_b64: str


def detect_image_magic(raw: bytes) -> str | None:
    """Return jpeg/png/webp strictly from magic bytes; reject SVG, HTML and garbage."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def rewrite_unbranded_image_url(url: str) -> str | None:
    """Return BBC's unbranded 1024px variant for branded-news URLs, else None."""
    if "ichef.bbci.co.uk" not in url or "/ace/branded_news/" not in url:
        return None
    return _BBC_BRANDED_RE.sub("/ace/standard/1024/", url)


def _reject_url(url: str) -> bool:
    lowered = url.lower()
    return not url or lowered.startswith("data:") or any(token in lowered for token in _REJECT_URL_TOKENS)


def _credit_for(base_url: str, article_label: str, caption: str) -> str:
    label = source_label_from_url(base_url, article_label)
    lowered = caption.lower()
    for wire in _WIRE_CREDITS:
        found = re.search(r"\bap\b", lowered) if wire == "AP" else wire.lower() in lowered
        if found and wire.lower() not in label.lower():
            return f"{wire} / {label}"
    return label


def _make_ref(image_url: str, caption: str, base_url: str, article_label: str) -> dict[str, str]:
    clean_caption = re.sub(r"\s+", " ", str(caption or "")).strip()[:280]
    return {
        "image_url": image_url,
        "source_caption": clean_caption,
        "credit": _credit_for(base_url, article_label, clean_caption),
    }


def _figure_ref(soup: BeautifulSoup, base_url: str, article_label: str) -> dict[str, str] | None:
    for figure in soup.find_all("figure"):
        img = figure.find("img")
        if img is None:
            continue
        src = str(img.get("src") or img.get("data-src") or "").strip()
        if _reject_url(src):
            continue
        figcaption = figure.find("figcaption")
        caption = figcaption.get_text(" ", strip=True) if figcaption else str(img.get("alt") or "")
        return _make_ref(urljoin(base_url, src), caption, base_url, article_label)
    return None


def _meta_ref(soup: BeautifulSoup, base_url: str, article_label: str) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    specs: tuple[tuple[dict[str, Any], dict[str, Any]], ...] = (
        ({"property": "og:image"}, {"property": "og:image:alt"}),
        ({"name": "twitter:image"}, {"name": "twitter:image:alt"}),
    )
    for attrs, alt_attrs in specs:
        meta = soup.find("meta", attrs=attrs)
        if meta is None:
            continue
        src = str(meta.get("content") or "").strip()
        if _reject_url(src):
            continue
        alt = soup.find("meta", attrs=alt_attrs)
        caption = str(alt.get("content") or "") if alt else ""
        absolute = urljoin(base_url, src)
        unbranded = rewrite_unbranded_image_url(absolute)
        if unbranded:
            refs.append(_make_ref(unbranded, caption, base_url, article_label))
        refs.append(_make_ref(absolute, caption, base_url, article_label))
    return refs


def extract_page_photo_refs(html_text: str, base_url: str, *, article_label: str = "") -> list[dict[str, str]]:
    """Return ordered figure/og:image candidate refs, figure wins over social card."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    refs: list[dict[str, str]] = []
    figure = _figure_ref(soup, base_url, article_label)
    if figure:
        refs.append(figure)
    refs.extend(_meta_ref(soup, base_url, article_label))
    seen: set[str] = set()
    unique: list[dict[str, str]] = []
    for ref in refs:
        if ref["image_url"] not in seen:
            seen.add(ref["image_url"])
            unique.append(ref)
    return unique


def _thumb_b64(image: Any) -> str:
    thumb = image.copy()
    if thumb.width > 512:
        height = max(1, int(round(thumb.height * 512 / thumb.width)))
        thumb = thumb.resize((512, height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO(); thumb.save(buffer, format="JPEG", quality=75)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def validate_and_build_candidate(
    raw_bytes: bytes, *, image_url: str, article_url: str, credit: str, source_caption: str) -> PhotoCandidate | None:
    """Validate magic bytes, dimensions, aspect and decode safety; build a thumbnail."""
    if not PILLOW_AVAILABLE or detect_image_magic(raw_bytes) is None:
        return None
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        buffer = io.BytesIO(raw_bytes)
        buffer.seek(0)
        with Image.open(buffer, formats=_ALLOWED_PIL_FORMATS) as im:
            width, height = im.size
            if width * height > MAX_IMAGE_PIXELS:
                logger.debug("Photo rejected (over pixel limit): %s", image_url[:80])
                return None
            im.seek(0)
            oriented = ImageOps.exif_transpose(im)
            width, height = oriented.size
            if width < MIN_IMAGE_WIDTH or height < MIN_IMAGE_HEIGHT:
                return None
            if not MIN_ASPECT <= width / height <= MAX_ASPECT:
                return None
            rgb = oriented.convert("RGB")
            thumb = _thumb_b64(rgb)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.debug("Photo decode failed for %s: %s", image_url[:80], type(exc).__name__)
        return None
    return PhotoCandidate(
        image_url=image_url, article_url=article_url, credit=credit,
        source_caption=source_caption[:280], raw_bytes=raw_bytes,
        width=width, height=height, thumb_b64=thumb,
    )


def crop_and_encode_webp(
    raw_bytes: bytes, *, focal_x: float = 0.5, focal_y: float = 0.4, target_w: int = 960,
    aspect: tuple[int, int] = (16, 9), quality: int = 64) -> tuple[str, int, int, int]:
    """Focal-crop to an exact aspect ratio, downscale and return a WebP data URI."""
    if not PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is not installed")
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    buffer = io.BytesIO(raw_bytes)
    buffer.seek(0)
    with Image.open(buffer, formats=_ALLOWED_PIL_FORMATS) as im:
        if im.width * im.height > MAX_IMAGE_PIXELS:
            raise ValueError("image exceeds pixel limit")
        im.seek(0)
        image = ImageOps.exif_transpose(im).convert("RGB")
    width, height = image.size
    ratio = aspect[0] / aspect[1]
    if width / height > ratio:
        crop_h, crop_w = height, max(1, int(round(height * ratio)))
    else:
        crop_w, crop_h = width, max(1, int(round(width / ratio)))
    left = min(max(0, int(round(focal_x * width - crop_w / 2))), width - crop_w)
    top = min(max(0, int(round(focal_y * height - crop_h / 2))), height - crop_h)
    cropped = image.crop((left, top, left + crop_w, top + crop_h))
    out_w = max(1, min(int(target_w), crop_w))
    out_h = max(1, int(round(out_w * aspect[1] / aspect[0])))
    resized = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    resized.save(out, format="WEBP", quality=int(quality), method=5)
    encoded = base64.b64encode(out.getvalue()).decode("ascii")
    return f"data:image/webp;base64,{encoded}", len(encoded), out_w, out_h


async def fetch_story_photo_candidates(
    article_urls: list[tuple[str, str]], *, client: httpx.AsyncClient,
    max_articles: int = 3, max_candidates: int = 3) -> list[PhotoCandidate]:
    """Fetch page photo refs and validated image bytes for up to N deduplicated articles."""
    seen_articles: set[str] = set()
    seen_images: set[str] = set()
    candidates: list[PhotoCandidate] = []
    for label, url in article_urls:
        if len(seen_articles) >= max_articles or len(candidates) >= max_candidates:
            break
        if not url or url in seen_articles:
            continue
        seen_articles.add(url)
        try:
            final_url, _, _, body, _ = await safe_get_with_redirects(
                client, url, max_bytes=MAX_ARTICLE_HTML_BYTES)
        except Exception as exc:  # network/SSRF failures must never abort the photo stage
            logger.warning("Photo page fetch failed for %s: %s", url[:80], type(exc).__name__)
            continue
        html_text = body.decode("utf-8", errors="ignore")
        for ref in extract_page_photo_refs(html_text, final_url or url, article_label=label):
            if len(candidates) >= max_candidates:
                return candidates
            image_url = ref["image_url"].split("#", 1)[0]
            if image_url in seen_images:
                continue
            seen_images.add(image_url)
            try:
                _, _, _, raw, _ = await safe_get_with_redirects(
                    client, image_url, max_bytes=MAX_IMAGE_BYTES, allowed_mimes=IMAGE_ALLOWED_MIMES,
                    headers={
                        "Referer": final_url or url,
                        "Accept": "image/webp,image/jpeg,image/png,*/*;q=0.8",
                    })
            except Exception as exc:
                logger.warning("Photo download failed for %s: %s", image_url[:80], type(exc).__name__)
                continue
            candidate = await asyncio.to_thread(
                validate_and_build_candidate, raw, image_url=image_url,
                article_url=final_url or url, credit=ref["credit"],
                source_caption=ref["source_caption"])
            if candidate is not None:
                candidates.append(candidate)
    return candidates
