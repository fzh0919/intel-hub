"""Write a briefing for real without sending it: python -m src.main --dry-run am|pm|weekly (L5)."""

from __future__ import annotations

import html
import re
from typing import Any, Literal

from src.briefing_service import BriefingService
from src.common.time_utils import now_utc_ms
from src.storage.db.digest_repo import DigestRepo

DryRunEdition = Literal["am", "pm", "weekly"]
_TAG_RE = re.compile(r"<[^>]+>")


def _plain(chunks: list[str]) -> str:
    return "\n\n".join(html.unescape(_TAG_RE.sub("", chunk)) for chunk in chunks)


async def dry_run(briefings: BriefingService, digest_repo: DigestRepo, edition: DryRunEdition) -> str:
    """Produce an issue and return a readable report; nothing is sent and no entry is claimed."""
    started_ms = now_utc_ms()
    res: dict[str, Any] = await briefings.run_dry(edition)
    usage = await digest_repo.get_usage_since(started_ms)
    lines = [
        _plain(res.get("telegram_chunks") or ["没有内容。"]), "", "— 预演结果 —",
        f"状态：{res.get('status')}。没有发送，也没有占用素材。",
        f"用量：{usage['requests']} 次模型请求，输入 {usage['prompt_tokens']:,}、输出 {usage['output_tokens']:,} tokens。"
        "正式运行大致相同，这次的用量计入今日额度。"]
    if res.get("html_archive_path"):
        lines.append(f"网页版：{res['html_archive_path']}")
    return "\n".join(lines)
