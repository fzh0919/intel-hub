"""Turn page bytes into text using the declared or detected encoding (L2)."""

from __future__ import annotations

import codecs
import re

from src.collectors.base import FetchError

_CHARSET_PARAM_RE = re.compile(r"charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(rb"<meta[^>]{0,300}?charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(rb"^\s*<\?xml[^>]{0,200}?encoding\s*=\s*[\"']([\w.:-]+)", re.IGNORECASE)
_META_SCAN_BYTES = 4096
_MAX_BAD_CHAR_RATIO = 0.02
_MIN_CJK_SHARE = 0.6
# Pages declare the old name but use characters that only the wider standard has.
_SUPERSETS = {"gb2312": "gb18030", "gbk": "gb18030", "iso8859-1": "cp1252", "ascii": "utf-8"}
_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))


def _codec_name(label: str | None) -> str | None:
    if not label:
        return None
    try:
        name = codecs.lookup(label.strip()).name
    except LookupError:
        return None
    return _SUPERSETS.get(name, name)


def charset_from_content_type(content_type: str | None) -> str | None:
    """Return the charset named in a Content-Type header, if any."""
    match = _CHARSET_PARAM_RE.search(content_type or "")
    return match.group(1) if match else None


def _declared_codecs(body: bytes, content_type: str | None) -> list[str]:
    head = body[:_META_SCAN_BYTES]
    labels = [charset_from_content_type(content_type)]
    for pattern in (_META_CHARSET_RE, _XML_ENCODING_RE):
        match = pattern.search(head)
        labels.append(match.group(1).decode("ascii") if match else None)
    names = [_codec_name(label) for label in labels]
    return list(dict.fromkeys(name for name in names if name))


def _strict(body: bytes, codec: str) -> str | None:
    try:
        return body.decode(codec)
    except (UnicodeDecodeError, LookupError):
        return None


def _looks_chinese(text: str) -> bool:
    foreign = [ch for ch in text if ord(ch) > 0x7F]
    cjk = sum(1 for ch in foreign if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or ch >= "\uff00")
    return bool(foreign) and cjk / len(foreign) >= _MIN_CJK_SHARE


def decode_body(body: bytes, content_type: str | None = None) -> str:
    """Decode bytes, trying what the page declares first; raise when the result would be garbled."""
    for bom, codec in _BOMS:
        if body.startswith(bom):
            return body.decode(codec, errors="replace")
    declared = _declared_codecs(body, content_type)
    # UTF-8 validates itself, so it outranks a wrong single-byte declaration.
    multibyte = [codec for codec in declared if codec != "cp1252"]
    for codec in [*multibyte, "utf-8"]:
        text = _strict(body, codec)
        if text is not None:
            return text
    guess = _strict(body, "gb18030")
    if guess is not None and _looks_chinese(guess):
        return guess
    if not multibyte:
        return body.decode("cp1252", errors="replace")
    # Truncated or slightly damaged pages stay readable; a wrong declaration does not.
    text = body.decode(multibyte[0], errors="replace")
    if text.count("\ufffd") > len(text) * _MAX_BAD_CHAR_RATIO:
        raise FetchError("Page text is unreadable: its encoding could not be determined")
    return text
