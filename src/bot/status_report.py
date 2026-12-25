"""Say in plain words whether everything works, and what to do when it does not (L5)."""

from __future__ import annotations

import html
import logging
from typing import Any

from src.briefing_service import BriefingService
from src.bot.replies import Button, CommandPlan
from src.common.issue_clock import zone_label
from src.common.time_utils import ms_to_uk_date, ms_to_uk_dt, now_utc_ms
from src.source_registry import SourceRegistry

logger = logging.getLogger(__name__)

_EDITIONS = {"am": "早报", "pm": "晚报"}
_SHOWN_SOURCES = 5


def _clock(ts_ms: int, now_ms: int) -> str:
    """Return a moment as '今天 08:15' or '12-24 21:03'."""
    moment = ms_to_uk_dt(ts_ms)
    offset = (moment.date() - ms_to_uk_dt(now_ms).date()).days
    day = {-1: "昨天", 0: "今天", 1: "明天"}.get(offset, f"{moment:%m-%d}")
    return f"{day} {moment:%H:%M}"


def _issue_name(run_key: str) -> str:
    return f"{run_key[5:10]} {_EDITIONS.get(run_key[11:], '简报')}"


class StatusReport:
    """Renders /status and /quota."""

    def __init__(
        self, *, raw_repo: Any, digest_repo: Any, query_service: Any, rate_limiter: Any, db: Any,
        web_search: Any, web_mode: str, briefings: BriefingService | None, source_registry: SourceRegistry | None,
    ) -> None:
        self._raw = raw_repo
        self._digests = digest_repo
        self._query = query_service
        self._limiter = rate_limiter
        self._db = db
        self._web = web_search
        self._web_mode = web_mode
        self._briefings = briefings
        self._sources = source_registry

    async def status(self, arg: str = "") -> CommandPlan:
        """Report problems first, then how each part is doing."""
        note = ""
        if arg.strip() in {"retry", "skip"}:
            count = await (self._raw.requeue_failed() if arg.strip() == "retry" else self._raw.dismiss_failed())
            note = f"已{'重新排队' if arg.strip() == 'retry' else '忽略'} {count} 条内容。\n\n"
        now_ms = now_utc_ms()
        counts = await self._raw.count_by_status()
        quota = await self._limiter.get_quota_snapshot()
        latest = await self._query.get_latest_digest()
        broken = await self._broken_sources()
        failed = int(counts.get("FAILED", 0))
        problems = [*self._quota_problem(quota), *self._delivery_problem(latest)]
        if failed:
            problems.append(f"{failed} 条内容多次处理失败，已跳过，不影响其他内容。可以重试或忽略。")
        if broken:
            names = "、".join(html.escape(name) for name in broken[:_SHOWN_SOURCES])
            more = f" 等 {len(broken)} 个" if len(broken) > _SHOWN_SOURCES else ""
            problems.append(f"信源 {names}{more} 连续失败。系统会自动重试；长期失败的可以在 /sources 停用。")
        head = "<b>一切正常</b>" if not problems else (
            f"<b>有 {len(problems)} 处需要留意</b>\n" + "\n".join(f"⚠️ {problem}" for problem in problems))
        waiting = int(counts.get("PENDING", 0)) + int(counts.get("TRIAGED", 0))
        lines = [
            *self._issue_lines(latest, now_ms),
            f"• 排队处理：{waiting} 条" if waiting else "• 排队处理：没有积压",
            *await self._merge_line(now_ms),
            f"• 今天的模型额度：用了 {self._used_percent(quota)}%",
            *await self._web_line(),
            f"• 数据库：{await self._db.db_size_bytes() / 1_048_576:.0f} MB" if self._db else "",
        ]
        buttons = [[Button("重试失败条目", "/status retry"), Button("忽略", "/status skip")]] if failed else []
        return CommandPlan([f"{note}{head}\n\n" + "\n".join(filter(None, lines))], buttons=buttons, in_place=bool(note))

    @staticmethod
    def _used_percent(quota: dict[str, Any]) -> int:
        return round(100 * max(
            quota["requests_used"] / quota["daily_request_budget"], quota["tokens_used"] / quota["daily_token_budget"]))

    @staticmethod
    def _quota_problem(quota: dict[str, Any]) -> list[str]:
        if quota["state"] == "THROTTLED":
            return [f"模型服务暂时限流，约 {int(quota['cooldown_remaining_sec'])} 秒后自动恢复，不用处理。"]
        if quota["state"] == "BUDGET_EXHAUSTED":
            return ["今天的模型额度已用完，简报和问答要到 UTC 零点后恢复。急用可以调高 LLM_DAILY_TOKEN_BUDGET。"]
        if quota["state"] == "BUDGET_PAUSED_GENERAL":
            return ["今天的模型额度快用完了，后台处理先暂停，剩下的留给简报。UTC 零点自动恢复。"]
        return []

    @staticmethod
    def _delivery_problem(latest: dict[str, Any] | None) -> list[str]:
        if not latest or latest.get("status") == "SENT":
            return []
        name = _issue_name(str(latest["uk_date"]))
        if latest.get("status") == "FAILED":
            return [f"{name}多次发送失败，已停止重试。发 <code>/digest text</code> 可以直接看正文。"]
        return [f"{name}已写好，还没送达，系统会自动重试。"]

    def _issue_lines(self, latest: dict[str, Any] | None, now_ms: int) -> list[str]:
        lines = []
        if latest and latest.get("telegram_sent_at_ms"):
            lines.append(
                f"• 上一期：{_issue_name(str(latest['uk_date']))}，"
                f"{_clock(int(latest['telegram_sent_at_ms']), now_ms)} 送达")
        if self._briefings is not None:
            edition, due_ms = self._briefings.next_issue(now_ms)
            state = "正在生成" if self._briefings.busy else _clock(due_ms, now_ms)
            lines.append(f"• 下一期：{_EDITIONS[edition]}，{state}")
        return lines

    async def _broken_sources(self) -> list[str]:
        if self._sources is None:
            return []
        enabled = {item.config.source_id for item in self._sources.list_all() if item.config.enabled}
        return [
            record.source_id for record in await self._raw.list_health()
            if record.source_id in enabled and record.consecutive_failures > 2]

    async def _merge_line(self, now_ms: int) -> list[str]:
        stats = await self._query.merge_stats(now_ms - 3 * 86_400_000)
        if not stats.get("entries"):
            return []
        return [f"• 近 3 天 {stats['entries']} 条报道归为 {stats['events']} 件事，其中转载 {stats['reprints']} 条"]

    async def _web_usage(self) -> dict[str, Any] | None:
        if self._web is None or not getattr(self._web, "enabled", False):
            return None
        try:
            return dict(await self._web.get_usage_snapshot())
        except Exception as exc:  # noqa: BLE001 - a status view must never fail as a whole
            logger.warning("Tavily usage snapshot unavailable: %s", type(exc).__name__)
            return {}

    async def _web_line(self) -> list[str]:
        usage = await self._web_usage()
        return [f"• 本月联网搜索：{usage['total_used']}/{usage['total_limit']} 次"] if usage else []

    async def quota(self) -> CommandPlan:
        """Show the raw counters behind the budgets."""
        snap = await self._limiter.get_quota_snapshot()
        lines = [
            f"<b>LLM 配额状态 ({html.escape(str(snap['state']))})</b>",
            f"• UTC 日期：<code>{html.escape(str(snap['utc_date']))}</code> "
            f"({zone_label()}: <code>{ms_to_uk_date(now_utc_ms())}</code>)",
            f"• 请求数：{snap['requests_used']} / {snap['daily_request_budget']} "
            f"(通用剩余 {snap['general_remaining_requests']} · 预留剩余 {snap['reserved_remaining_requests']})",
            f"• Token：{snap['tokens_used']:,} / {snap['daily_token_budget']:,} "
            f"(通用剩余 {snap['general_remaining_tokens']:,})",
            f"• 80% 通用暂停：<code>{snap['general_paused']}</code> · 冷却：{snap['cooldown_remaining_sec']}s",
        ]
        usage = await self._web_usage()
        if usage:
            keys = [
                f"{html.escape(str(key['label']))} {key['used']}/{key['limit']}"
                + (" (已满)" if key.get("exhausted") else "") + (" (无效)" if key.get("invalid") else "")
                for key in usage.get("keys") or []]
            lines.append(
                f"• Tavily 联网 ({html.escape(str(usage['month']))})：{' · '.join(keys)} "
                f"（合计 {usage['total_used']}/{usage['total_limit']} · 模式 <code>{html.escape(self._web_mode)}</code>）")
        elif usage is not None:
            lines.append("• Tavily 联网：计数暂不可用（可继续使用 LLM 配额）")
        return CommandPlan(["\n".join(lines)])
