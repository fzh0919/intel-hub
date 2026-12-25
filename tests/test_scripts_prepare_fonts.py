"""The font download of the image build survives a busy server."""

from __future__ import annotations

import io
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from scripts import prepare_fonts


def _reply(body: bytes, length: int) -> MagicMock:
    stream = io.BytesIO(body)
    reply = MagicMock()
    reply.__enter__.return_value = MagicMock(read=stream.read, headers={"Content-Length": str(length)})
    return reply


def _status(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://fonts.example.com", code, "x", Message(), None)


class DownloadTests(unittest.TestCase):
    def fetch(self, *answers: Any) -> tuple[bytes, int]:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(prepare_fonts.urllib.request, "urlopen", side_effect=answers),
            patch.object(prepare_fonts.time, "sleep") as sleep,
        ):
            target = Path(tmp) / "font.ttf"
            prepare_fonts._download("https://fonts.example.com", target)
            return target.read_bytes(), sleep.call_count

    def test_a_busy_server_and_a_cut_off_file_are_tried_again(self) -> None:
        self.assertEqual(self.fetch(_status(503), _reply(b"fo", 4), _reply(b"font", 4)), (b"font", 2))

    def test_a_wrong_address_and_a_lasting_outage_fail(self) -> None:
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch(_status(404))
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch(*[_status(503)] * 5)


if __name__ == "__main__":
    unittest.main()
