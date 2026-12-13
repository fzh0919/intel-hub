"""Offline v0.3.1 tests for photo discovery, validation and WebP encoding (no network)."""

from __future__ import annotations

import base64
import io
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from src.pipeline.photo_fetcher import (
    MAX_IMAGE_PIXELS,
    crop_and_encode_webp,
    detect_image_magic,
    extract_page_photo_refs,
    fetch_story_photo_candidates,
    rewrite_unbranded_image_url,
    validate_and_build_candidate,
)

_HTML = "text/html"


def image_bytes(fmt: str = "JPEG", size: tuple[int, int] = (800, 450), mode: str = "RGB", **save: object) -> bytes:
    buffer = io.BytesIO()
    color = "red" if mode in ("RGB", "RGBA") else (0, 0, 0, 0)
    Image.new(mode, size, color=color).save(buffer, format=fmt, **save)
    return buffer.getvalue()


def _decode_data_uri(uri: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))


class MagicByteTests(unittest.TestCase):
    def test_accepts_jpeg_png_webp_and_rejects_svg_html_garbage(self) -> None:
        self.assertEqual(detect_image_magic(image_bytes("JPEG")), "jpeg")
        self.assertEqual(detect_image_magic(image_bytes("PNG")), "png")
        self.assertEqual(detect_image_magic(image_bytes("WEBP")), "webp")
        for bad in (b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', b"<html><body>x</body></html>", b"nope"):
            self.assertIsNone(detect_image_magic(bad))


class ExtractRefsTests(unittest.TestCase):
    def test_figure_wins_over_og_image_and_bbc_is_unbranded(self) -> None:
        html = (
            '<html><head>'
            '<meta property="og:image" content="https://ichef.bbci.co.uk/ace/branded_news/1200/og.jpg">'
            '<meta property="og:image:alt" content="Alt caption">'
            '</head><body><figure><img src="/figure.jpg">'
            '<figcaption>Reuters file photo</figcaption></figure></body></html>'
        )
        refs = extract_page_photo_refs(html, "https://www.bbc.co.uk/news/x", article_label="来源")
        self.assertEqual(refs[0]["image_url"], "https://www.bbc.co.uk/figure.jpg")
        self.assertEqual(refs[0]["source_caption"], "Reuters file photo")
        self.assertEqual(refs[0]["credit"], "Reuters / BBC")
        self.assertEqual(refs[1]["image_url"], "https://ichef.bbci.co.uk/ace/standard/1024/og.jpg")
        self.assertIn("ichef.bbci.co.uk/ace/branded_news/1200/og.jpg", refs[2]["image_url"])

    def test_skips_logo_and_avatar_urls(self) -> None:
        html = (
            '<figure><img src="/logo.png"><figcaption>x</figcaption></figure>'
            '<meta property="og:image" content="/avatar.jpg">'
        )
        self.assertEqual(extract_page_photo_refs(html, "https://example.com/a"), [])

    def test_wire_credit_ap_and_rewrite_helper(self) -> None:
        html = '<figure><img src="/a.jpg"><figcaption>AP Photo / X</figcaption></figure>'
        refs = extract_page_photo_refs(html, "https://www.aljazeera.com/a", article_label="")
        self.assertTrue(refs[0]["credit"].startswith("AP / "))
        self.assertEqual(
            rewrite_unbranded_image_url("https://ichef.bbci.co.uk/ace/branded_news/1200/a.jpg"),
            "https://ichef.bbci.co.uk/ace/standard/1024/a.jpg")
        self.assertIsNone(rewrite_unbranded_image_url("https://example.com/a.jpg"))


class ValidateCandidateTests(unittest.TestCase):
    def _candidate(self, raw: bytes):
        return validate_and_build_candidate(
            raw, image_url="https://example.com/a.jpg", article_url="https://example.com/a",
            credit="BBC", source_caption="caption")

    def test_accepts_landscape_and_builds_512_jpeg_thumb(self) -> None:
        cand = self._candidate(image_bytes(size=(800, 450)))
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual((cand.width, cand.height), (800, 450))
        thumb = Image.open(io.BytesIO(base64.b64decode(cand.thumb_b64)))
        self.assertEqual((thumb.format, thumb.width), ("JPEG", 512))

    def test_rejects_small_vertical_overpixel_and_non_image(self) -> None:
        self.assertIsNone(self._candidate(image_bytes(size=(400, 200))))
        self.assertIsNone(self._candidate(image_bytes(size=(500, 800))))
        with patch("src.pipeline.photo_fetcher.MAX_IMAGE_PIXELS", 1000):
            self.assertIsNone(self._candidate(image_bytes(size=(800, 450))))
        self.assertIsNone(self._candidate(b"<svg></svg>"))

    def test_handles_rgba_cmyk_and_exif_orientation(self) -> None:
        self.assertIsNotNone(self._candidate(image_bytes("PNG", (800, 450), "RGBA")))
        self.assertIsNotNone(self._candidate(image_bytes("JPEG", (800, 450), "CMYK")))
        exif = Image.Exif()
        exif[274] = 6  # rotate 90 degrees -> 500x900 becomes vertical and must be rejected
        oriented = image_bytes(size=(900, 500), exif=exif)
        self.assertIsNone(self._candidate(oriented))


class CropEncodeTests(unittest.TestCase):
    def test_exact_16x9_crop_resize_and_no_upscale(self) -> None:
        uri, b64_len, width, height = crop_and_encode_webp(image_bytes(size=(1200, 800)))
        self.assertEqual((width, height), (960, 540))
        self.assertEqual(b64_len, len(uri.split(",", 1)[1]))
        decoded = _decode_data_uri(uri)
        self.assertEqual((decoded.format, decoded.size), ("WEBP", (960, 540)))

        _uri, _len, small_w, small_h = crop_and_encode_webp(image_bytes(size=(640, 480)))
        self.assertEqual((small_w, small_h), (640, 360))

    def test_focal_crop_and_exif_stripped(self) -> None:
        exif = Image.Exif()
        exif[274] = 3
        uri, _len, _w, _h = crop_and_encode_webp(image_bytes(size=(1200, 800), exif=exif), focal_x=1.0, focal_y=0.0)
        self.assertEqual(len(_decode_data_uri(uri).getexif()), 0)

    def test_rejects_non_allowlisted_pillow_format(self) -> None:
        bmp = image_bytes("BMP", (800, 450))
        with self.assertRaises(OSError):
            crop_and_encode_webp(bmp)
        with patch("src.pipeline.photo_fetcher.detect_image_magic", return_value="jpeg"):
            cand = validate_and_build_candidate(
                bmp, image_url="https://example.com/a.bmp", article_url="https://example.com/a",
                credit="BBC", source_caption="caption")
        self.assertIsNone(cand)


class FetchCandidatesTests(unittest.IsolatedAsyncioTestCase):
    def _handler(self, image_mime: str = "image/jpeg"):
        page = ('<html><body><figure><img src="/photo.jpg">'
                '<figcaption>Reuters photo</figcaption></figure></body></html>')

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith(".jpg"):
                return httpx.Response(200, headers={"content-type": image_mime}, content=image_bytes())
            return httpx.Response(200, headers={"content-type": _HTML}, text=page)

        return handler

    async def test_fetches_deduplicates_and_respects_mime_allowlist(self) -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self._handler())) as client:
            rows = await fetch_story_photo_candidates(
                [("BBC", "https://news.example.com/a"), ("BBC", "https://news.example.com/a")], client=client)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].credit, "Reuters / BBC")

        async with httpx.AsyncClient(transport=httpx.MockTransport(self._handler("image/svg+xml"))) as client:
            with self.assertLogs("src.pipeline.photo_fetcher", level="WARNING"):
                rows = await fetch_story_photo_candidates(
                    [("BBC", "https://news.example.com/a")], client=client)
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
