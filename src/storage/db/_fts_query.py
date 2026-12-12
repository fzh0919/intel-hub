"""CJK/ASCII-aware FTS5 trigram and LIKE tokenization helpers (L1 internal)."""

from __future__ import annotations

import re
from typing import Any

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_STOP_RE = re.compile(
    r"(?:最近|什么|怎样|怎么样|如何|为什么|哪些|有什么|的|了|吗|呢|是|在|和|与|及|对|把|被|让|给|向|从|到|关于|\s|[？?！!，,。.\(\)（）])+"
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{4,}")
# Paired punctuation is a phrase boundary; ticker grams like "BARC.L" / "C++" stay intact.
_PUNCT_SEPARATOR_RE = re.compile(r"[,;:!?()\[\]{}，。！？；：、（）【】「」《》]+")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _append_like_clauses(short_terms: list[str], target: list[str], params: list[Any]) -> None:
    clause = "(e.title_zh LIKE ? ESCAPE '\\' OR e.summary_zh LIKE ? ESCAPE '\\' OR e.entities_text LIKE ? ESCAPE '\\')"
    for term in short_terms:
        pat = f"%{_escape_like(term)}%"
        target.append(clause)
        params.extend((pat, pat, pat))


def _quote_fts_term(term: str) -> str:
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _expand_cjk_ngrams(token: str) -> list[str]:
    if not _CJK_RUN_RE.fullmatch(token):
        return [token]
    return [token[i : i + 3] for i in range(len(token) - 2)]


def _split_script_runs(text: str) -> list[str]:
    """Split one whitespace-delimited phrase into CJK and non-CJK script runs."""
    runs: list[str] = []
    buf: list[str] = []
    buf_is_cjk: bool | None = None
    for ch in _PUNCT_SEPARATOR_RE.sub(" ", text):
        if ch.isspace():
            if buf:
                runs.append("".join(buf))
                buf, buf_is_cjk = [], None
            continue
        is_cjk = bool(_CJK_CHAR_RE.match(ch))
        if buf and is_cjk != buf_is_cjk:
            runs.append("".join(buf))
            buf = []
        buf.append(ch)
        buf_is_cjk = is_cjk
    if buf:
        runs.append("".join(buf))
    return runs


def _split_query_tokens(query: str, *, expand_cjk_phrases: bool = False) -> tuple[list[str], list[str]]:
    """Return (fts_terms, short_terms) split along CJK/ASCII and punctuation boundaries."""
    raw_parts: list[str] = []
    for part in re.split(r"\s+", query.strip()):
        if part:
            raw_parts.extend(_split_script_runs(part))
    if expand_cjk_phrases:
        expanded: list[str] = []
        for part in raw_parts:
            if not _CJK_CHAR_RE.search(part):
                expanded.append(part)
                continue
            sub = [s.strip() for s in _CJK_STOP_RE.split(part) if s.strip()]
            for piece in (sub if sub else [part]):
                expanded.extend(_expand_cjk_ngrams(piece))
        raw_parts = list(dict.fromkeys(expanded))
    fts_terms = [tok for tok in raw_parts if len(tok) >= 3]
    short_terms = [tok for tok in raw_parts if len(tok) < 3]
    return fts_terms, short_terms
