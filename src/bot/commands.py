"""Telegram bot command handlers with strict HTML escaping and URL validation (L5)."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.collectors.base import FetchError, SSRFError
from src.common.schemas import TOPIC_FALLBACK, VALID_TOPICS, TopicType
from src.common.time_utils import ms_to_iso_uk, ms_to_uk_date, now_utc_ms
from src.config import PipelineConfig
from src.pipeline.digest_synthesizer import format_html_link, run_daily_digest, safe_http_url, split_telegram_html
from src.pipeline.morning_digest import run_morning_brief
from src.pipeline.qa_agent import answer_question
from src.ops_notifier import alert_brief_fallback

logger = logging.getLogger(__name__)

_URL_PREFIX_RE = re.compile(r"^https?://\S+", re.IGNORECASE)
_DIGEST_USAGE = (
    "用法：<code>/digest [am|pm|topic]</code>、<code>/digest text [am|pm]</code> "
    "或 <code>/digest run [am|pm]</code>"
)


def _coerce_topic(raw: str | None) -> TopicType:
    if raw and raw.strip().lower() in VALID_TOPICS:
        return raw.strip().lower()  # type: ignore[return-value]
    return TOPIC_FALLBACK


def _edition_token(raw: str) -> str | None:
    if raw in {"am", "morning"}:
        return "am"
    if raw in {"pm", "evening"}:
        return "pm"
    return None


@dataclass(slots=True)
class CommandPlan:
    """Outbound message chunks plus optional delivery progress/success callbacks."""

    chunks: list[str]
    on_sent: Callable[[], Awaitable[None]] | None = None
    start_at: int = 0
    on_chunk_sent: Callable[[int], Awaitable[None]] | None = None
    hold_lock: asyncio.Lock | None = None
    html_path: str | None = None
    doc_filename: str = ""
    doc_already_sent: bool = False
    on_doc_sent: Callable[[], Awaitable[None]] | None = None


class BotCommands:
    """Command router for authorized operator Telegram messages."""

    def __init__(
        self,
        *,
        collector_manager: Any,
        query_service: Any,
        raw_repo: Any,
        intel_repo: Any,
        digest_repo: Any,
        rate_limiter: Any,
        llm_client: Any,
        markdown_archive: Any,
        db: Any,
        digest_min_score: int = 6,
        web_search: Any = None,
        qa_web_mode: str = "always",
        story_repo: Any | None = None,
        pipeline_config: Any | None = None,
        digest_lock: asyncio.Lock | None = None,
        digest_excluded_source_ids: tuple[str, ...] = (),
        fonts_dir: Path | None = None,
        ops_notifier: Any | None = None,
    ) -> None:
        self._collector_manager = collector_manager
        self._query_service = query_service
        self._raw_repo = raw_repo
        self._intel_repo = intel_repo
        self._digest_repo = digest_repo
        self._rate_limiter = rate_limiter
        self._llm_client = llm_client
        self._markdown_archive = markdown_archive
        self._db = db
        self._digest_min_score = digest_min_score
        self._web_search = web_search
        self._qa_web_mode = qa_web_mode
        self._story_repo = story_repo
        self._pipeline_config = pipeline_config or PipelineConfig()
        self._digest_lock = digest_lock or asyncio.Lock()
        self._digest_excluded_source_ids = tuple(digest_excluded_source_ids)
        self._fonts_dir = fonts_dir
        self._ops = ops_notifier

    async def dispatch(self, raw_text: str) -> list[str]:
        """Route command or bare URL to handler and return HTML-escaped message chunks."""
        plan = await self.dispatch_with_hook(raw_text)
        if plan.hold_lock is not None and plan.hold_lock.locked():
            plan.hold_lock.release()
        return plan.chunks

    async def dispatch_with_hook(self, raw_text: str) -> CommandPlan:
        """Route command and return chunks plus optional post-send/progress callbacks."""
        text = raw_text.strip()
        if not text:
            return CommandPlan([self._help_text()])

        if _URL_PREFIX_RE.match(text):
            parts = text.split(maxsplit=1)
            topic = _coerce_topic(parts[1] if len(parts) > 1 else None)
            return CommandPlan([await self._handle_add(parts[0], topic)])

        if not text.startswith("/"):
            return CommandPlan([self._help_text()])

        cmd_token, _, rest = text.partition(" ")
        cmd = cmd_token.split("@", 1)[0].lower()
        arg = rest.strip()

        if cmd in {"/start", "/help"}:
            return CommandPlan([self._help_text()])
        if cmd == "/add":
            return CommandPlan([await self._cmd_add(arg)])
        if cmd == "/ask":
            ans, _ = await answer_question(
                llm_client=self._llm_client,
                query_service=self._query_service,
                rate_limiter=self._rate_limiter,
                question=arg,
                web_search=self._web_search,
                web_mode=self._qa_web_mode,
            )
            return CommandPlan([ans])
        if cmd == "/digest":
            return await self._cmd_digest(arg)
        if cmd == "/entity":
            return CommandPlan(await self._cmd_entity(arg))
        if cmd == "/sources":
            return CommandPlan(await self._cmd_sources())
        if cmd == "/quota":
            return CommandPlan([await self._cmd_quota()])
        if cmd == "/status":
            return CommandPlan([await self._cmd_status()])
        return CommandPlan([f"未知指令 <code>{html.escape(cmd, quote=True)}</code>，发送 /help 查看用法。"])

    def _help_text(self) -> str:
        return (
            "<b>Intel Hub 指令手册</b>\n"
            "• 直接发送 <code>https://...</code> 或 <code>/add &lt;url&gt; [headlines|politics|finance|tech_ai]</code>：立即抓取入库\n"
            "• <code>/ask &lt;问题&gt;</code> · <code>/ask #&lt;id&gt;</code> · <code>/ask E1</code> · <code>/ask M1</code>："
            "本地档案与实时联网问答，支持早晚报条目追问\n"
            "• <code>/digest</code> · <code>/digest am|pm</code> · <code>/digest text [am|pm]</code> · "
            "<code>/digest &lt;headlines|politics|finance|tech_ai&gt;</code>：最新简报、纯文本存档或主题过滤\n"
            "• <code>/digest run [am|pm]</code>：手动触发早报（07:15）或晚报（20:00）\n"
            "• <code>/entity &lt;id&gt; [days]</code> · <code>/sources</code> · <code>/quota</code> · <code>/status</code>："
            "实体时间线与系统状态"
        )

    async def _cmd_add(self, arg: str) -> str:
        parts = arg.split()
        if not parts:
            return "用法：<code>/add &lt;url&gt; [headlines|politics|finance|tech_ai|general]</code>"
        return await self._handle_add(parts[0], _coerce_topic(parts[1] if len(parts) > 1 else None))

    async def _handle_add(self, url: str, topic: TopicType) -> str:
        if safe_http_url(url) is None:
            return "❌ 仅支持有效的 <code>http://</code> 或 <code>https://</code> 链接。"
        try:
            item, (status, raw_id, matched_by) = await self._collector_manager.fetch_and_ingest_url(
                url, topic_hint=topic
            )
        except (SSRFError, FetchError, ValueError) as exc:
            return f"❌ 抓取失败：{html.escape(str(exc), quote=True)}"

        link = format_html_link(item.title[:100], item.url)
        if status == "created":
            return (
                f"✅ <b>已入库排队蒸馏</b> (#{raw_id})\n"
                f"标题：{link}\n"
                f"主题：<code>{html.escape(topic, quote=True)}</code> · 字数：{len(item.raw_text)}"
            )
        return (
            f"♻️ <b>去重命中</b> (#{raw_id}, <code>{html.escape(str(matched_by), quote=True)}</code>)\n"
            f"标题：{link}"
        )

    async def _cmd_digest(self, arg: str) -> CommandPlan:
        cleaned = arg.strip().lower()
        parts = cleaned.split()
        if parts and parts[0] == "run":
            edition = _edition_token(parts[1] if len(parts) > 1 else "pm")
            if edition is None or len(parts) > 2:
                return CommandPlan([_DIGEST_USAGE])
            return await self._run_digest_edition(edition)
        if parts and parts[0] == "text":
            edition = _edition_token(parts[1]) if len(parts) > 1 else None
            if len(parts) > 2 or (len(parts) > 1 and edition is None):
                return CommandPlan([_DIGEST_USAGE])
            if edition is not None:
                latest = await self._latest_saved_by_suffix(f"-{edition}")
            else:
                latest = await self._query_service.get_latest_digest()
            return CommandPlan(self._render_saved_digest(latest, topic_filter=None))
        if cleaned in {"am", "morning", "pm", "evening"}:
            suffix = "-am" if cleaned in {"am", "morning"} else "-pm"
            latest = await self._latest_saved_by_suffix(suffix)
            return self._saved_digest_plan(latest, topic_filter=None)
        topic_filter = cleaned if cleaned in VALID_TOPICS else None
        if cleaned and topic_filter is None:
            return CommandPlan([_DIGEST_USAGE])
        latest = await self._query_service.get_latest_digest()
        return self._saved_digest_plan(latest, topic_filter=topic_filter)

    async def _latest_saved_by_suffix(self, suffix: str) -> dict[str, Any] | None:
        lister = getattr(self._digest_repo, "list_recent_digests", None)
        if lister is not None:
            try:
                rows = await lister(since_uk_date=ms_to_uk_date(now_utc_ms() - 30 * 86_400_000), limit=30)
            except Exception as exc:  # edition lookup must degrade, never break /digest
                logger.warning("/digest list_recent_digests failed: %s", type(exc).__name__)
                rows = []
            for row in rows:
                if str(row.get("uk_date") or "").endswith(suffix) and row.get("status") != "FAILED":
                    return row
        unsent = getattr(self._digest_repo, "get_latest_unsent_digest", None)
        return await unsent(suffix) if unsent is not None else None

    async def _run_digest_edition(self, edition: str) -> CommandPlan:
        suffix = f"-{edition}"
        await self._digest_lock.acquire()
        try:
            pending = await self._digest_repo.get_latest_unsent_digest(suffix)
            target = str(pending["uk_date"]) if pending else ms_to_uk_date(now_utc_ms())
            common = dict(llm_client=self._llm_client, intel_repo=self._intel_repo, digest_repo=self._digest_repo,
                          markdown_archive=self._markdown_archive, story_repo=self._story_repo,
                          web_search=self._web_search, digest_min_score=self._digest_min_score, uk_date=target,
                          html_briefing_enabled=self._pipeline_config.html_briefing_enabled,
                          html_embed_fonts=self._pipeline_config.html_embed_fonts, html_bilingual_enabled=self._pipeline_config.html_bilingual_enabled,
                          fonts_dir=self._fonts_dir, raw_repo=self._raw_repo)
            if edition == "am":
                res = await run_morning_brief(**common, window_hours=self._pipeline_config.morning_window_hours,
                                              tavily_budget=self._pipeline_config.morning_tavily_budget,
                                              max_total_stories=self._pipeline_config.morning_max_total_stories,
                                              exclude_source_ids=self._digest_excluded_source_ids)
            else:
                res = await run_daily_digest(**common, tavily_budget=self._pipeline_config.evening_tavily_budget,
                                             html_evening_images_enabled=self._pipeline_config.html_evening_images_enabled,
                                             html_evening_max_photos=self._pipeline_config.html_evening_max_photos,
                                             min_per_topic=self._pipeline_config.evening_stories_per_topic_min,
                                             max_per_topic=self._pipeline_config.evening_stories_per_topic_max,
                                             max_total_stories=self._pipeline_config.evening_max_total_stories, brief_max_per_topic=self._pipeline_config.evening_brief_per_topic_max, deep_max_total=self._pipeline_config.evening_deep_max_total,
                                             candidate_max_age_hours=self._pipeline_config.evening_candidate_max_age_hours,
                                             concurrency=self._pipeline_config.evening_concurrency,
                                             candidate_pool_per_topic=self._pipeline_config.evening_candidate_pool_per_topic, source_soft_cap=self._pipeline_config.evening_source_soft_cap,
                                             exclude_source_ids=self._digest_excluded_source_ids)
        except BaseException:
            self._digest_lock.release()
            raise
        if edition == "pm":
            await alert_brief_fallback(self._ops, res)
        elif res.get("planner_fallback") and self._ops is not None:
            await self._ops.send(
                f"Morning brief {res.get('uk_date')} planner fallback: deterministic plan used",
                severity="WARN",
                alert_key=f"morning_plan_fallback_{res.get('uk_date')}",
            )
        chunks = res.get("telegram_chunks") or []
        html_path = res.get("html_archive_path")
        if res.get("status") in {"synthesized", "synthesized_pending_send", "empty"} and (chunks or html_path):
            uk_date = str(res["uk_date"])

            async def _mark_chunk(sent_count: int) -> None:
                await self._digest_repo.update_digest_progress(uk_date, sent_count)

            async def _mark_doc() -> None:
                await self._digest_repo.mark_digest_doc_sent(uk_date)

            async def _mark_sent() -> None:
                if html_path:
                    await self._digest_repo.mark_digest_sent(
                        uk_date, now_utc_ms(), len(chunks), doc_sent=True)
                else:
                    await self._digest_repo.mark_digest_sent(uk_date, now_utc_ms(), len(chunks))

            return CommandPlan(chunks, _mark_sent,
                               start_at=min(int(res.get("sent_chunks") or 0), len(chunks)),
                               on_chunk_sent=_mark_chunk, hold_lock=self._digest_lock,
                               html_path=html_path, doc_filename=f"intel-hub-{uk_date}.html",
                               doc_already_sent=bool(res.get("telegram_doc_sent")),
                               on_doc_sent=_mark_doc if html_path else None)
        self._digest_lock.release()
        if res.get("status") == "already_sent":
            latest = await self._query_service.get_latest_digest(str(res["uk_date"]))
            return self._saved_digest_plan(latest, topic_filter=None)
        return CommandPlan(["今日日报暂未生成内容。"])

    @staticmethod
    def _existing_html_path(digest: dict[str, Any] | None) -> str | None:
        raw = str((digest or {}).get("html_archive_path") or "").strip()
        if not raw:
            return None
        try:
            return raw if Path(raw).is_file() else None
        except OSError:
            return None

    def _saved_digest_plan(self, digest: dict[str, Any] | None, *, topic_filter: str | None) -> CommandPlan:
        html_path = None if topic_filter else self._existing_html_path(digest)
        if not digest or html_path is None:
            return CommandPlan(self._render_saved_digest(digest, topic_filter=topic_filter))
        uk_date = str(digest.get("uk_date") or "")
        header = (
            f"<b>Intel Hub 日报存档 · {html.escape(uk_date)}</b>\n"
            "<i>📎 完整排版与图表见下方离线网页附件 · 发送 /digest text 查看纯文本</i>")
        return CommandPlan(
            [header], html_path=html_path, doc_filename=f"intel-hub-{uk_date}.html",
            doc_already_sent=False)

    def _render_saved_digest(self, digest: dict[str, Any] | None, *, topic_filter: str | None) -> list[str]:
        if not digest:
            return ["暂无已生成的日报，可发送 <code>/digest run</code> 立即触发。"]
        uk_date = str(digest.get("uk_date") or "")
        md_text = str(digest.get("digest_markdown") or "")
        if topic_filter:
            marker = f"(`{topic_filter}`)"
            lines = md_text.splitlines()
            section: list[str] = []
            capturing = False
            for line in lines:
                if line.startswith("## "):
                    capturing = marker in line
                if capturing:
                    section.append(line)
            if not section:
                return [f"日报 <code>{html.escape(uk_date)}</code> 中暂无 <code>{html.escape(topic_filter)}</code> 主题内容。"]
            md_text = "\n".join(section)
        blocks = [html.escape(line, quote=True) for line in md_text.splitlines() if line.strip()]
        header = f"<b>Intel Hub 日报存档 · {html.escape(uk_date)}</b>"
        return split_telegram_html(blocks, header=header, max_chars=3800)

    async def _cmd_entity(self, arg: str) -> list[str]:
        parts = arg.split()
        if not parts:
            return ["用法：<code>/entity &lt;实体或Ticker&gt; [days]</code>"]
        entity_id = parts[0]
        days = 30
        if len(parts) > 1 and parts[1].isdigit():
            days = max(1, min(180, int(parts[1])))

        timeline = await self._query_service.get_entity_timeline(entity_id, days=days, min_score=1, limit=10)
        if not timeline or not timeline.get("entries"):
            return [f"近 {days} 天内未找到实体 <code>{html.escape(entity_id, quote=True)}</code> 的高信号记录。"]

        cid = html.escape(str(timeline["canonical_id"]), quote=True)
        breakdown = timeline.get("stance_breakdown") or {}
        stats = " · ".join(f"{html.escape(k)}:{v}" for k, v in breakdown.items() if v)
        lines = [f"<b>{cid} · 近 {days} 天时间线</b>", f"观点分布：{stats or '无'}", ""]
        for entry in timeline["entries"]:
            link = format_html_link(str(entry.get("title_zh") or "Untitled"), entry.get("url"))
            pub = html.escape(ms_to_iso_uk(int(entry["published_at_ms"])), quote=True)
            stance = html.escape(str(entry.get("stance") or "INFO"), quote=True)
            score = int(entry.get("importance_score") or 0)
            lines.append(f"• [{stance} {score}/10] {link} ({pub})")
        return split_telegram_html(lines, max_chars=3800)

    async def _cmd_sources(self) -> list[str]:
        records = await self._raw_repo.list_health()
        if not records:
            return ["暂无信源运行记录。"]
        now_ms = now_utc_ms()

        def _rank(r: Any) -> tuple[int, str]:
            in_cooldown = bool(r.cooldown_until_ms and now_ms < r.cooldown_until_ms)
            if in_cooldown:
                return 0, r.source_id
            if r.consecutive_failures > 0:
                return 1, r.source_id
            return 2, r.source_id

        lines = ["<b>信源健康状态</b>", ""]
        for r in sorted(records, key=_rank):
            if r.cooldown_until_ms and now_ms < r.cooldown_until_ms:
                state = f"🟠 冷却中 ({html.escape(ms_to_iso_uk(r.cooldown_until_ms))})"
            elif r.consecutive_failures > 0:
                state = f"🟡 异常 x{r.consecutive_failures}"
            else:
                state = "🟢 正常"
            last_ok = ms_to_iso_uk(r.last_success_at_ms) if r.last_success_at_ms else "未成功"
            entry = (
                f"• <code>{html.escape(r.source_id, quote=True)}</code> ({html.escape(r.source_type)}) {state}\n"
                f"  累计入库: {r.items_ingested_total} · 最近成功: {html.escape(last_ok)}"
            )
            if (r.consecutive_failures > 0 or (r.cooldown_until_ms and now_ms < r.cooldown_until_ms)) and r.last_error:
                entry += f"\n  原因: <code>{html.escape(r.last_error[:120], quote=True)}</code>"
            lines.append(entry)
        return split_telegram_html(lines, max_chars=3800)

    async def _cmd_quota(self) -> str:
        snap = await self._rate_limiter.get_quota_snapshot()
        lines = [
            f"<b>LLM 配额状态 ({html.escape(str(snap['state']))})</b>",
            f"• UTC 日期：<code>{html.escape(str(snap['utc_date']))}</code> (UK: <code>{html.escape(str(snap['uk_date']))}</code>)",
            f"• 请求数：{snap['requests_used']} / {snap['daily_request_budget']} "
            f"(通用剩余 {snap['general_remaining_requests']} · 预留剩余 {snap['reserved_remaining_requests']})",
            f"• Token：{snap['tokens_used']:,} / {snap['daily_token_budget']:,} "
            f"(通用剩余 {snap['general_remaining_tokens']:,})",
            f"• 80% 通用暂停：<code>{snap['general_paused']}</code> · 冷却：{snap['cooldown_remaining_sec']}s",
        ]
        if self._web_search is not None and getattr(self._web_search, "enabled", False):
            try:
                ws = await self._web_search.get_usage_snapshot()
            except Exception as exc:  # noqa: BLE001 - quota view must never fail the whole command
                logger.warning("/quota Tavily snapshot unavailable: %s", type(exc).__name__)
                lines.append("• Tavily 联网：计数暂不可用（可继续使用 LLM 配额）")
            else:
                key_parts = [
                    f"{html.escape(str(k['label']))} {k['used']}/{k['limit']}"
                    + (" (已满)" if k.get("exhausted") else "")
                    + (" (无效)" if k.get("invalid") else "")
                    for k in ws.get("keys") or []
                ]
                lines.append(
                    f"• Tavily 联网 ({html.escape(str(ws['month']))})：{' · '.join(key_parts)} "
                    f"（合计 {ws['total_used']}/{ws['total_limit']} · 模式 <code>{html.escape(self._qa_web_mode)}</code>）"
                )
        return "\n".join(lines)

    async def _cmd_status(self) -> str:
        counts = await self._raw_repo.count_by_status()
        db_bytes = await self._db.db_size_bytes() if self._db else 0
        db_mb = db_bytes / (1024.0 * 1024.0)
        latest = await self._query_service.get_latest_digest()
        last_digest = f"{latest['uk_date']} ({latest.get('status')})" if latest else "无"
        return (
            "<b>Intel Hub 系统状态</b>\n"
            f"• 队列：PENDING={counts.get('PENDING', 0)} · TRIAGED={counts.get('TRIAGED', 0)} · "
            f"EXTRACTED={counts.get('EXTRACTED', 0)} · REJECTED={counts.get('REJECTED', 0)} · "
            f"FAILED={counts.get('FAILED', 0)}\n"
            f"• SQLite 体积：<code>{db_mb:.2f} MiB</code>\n"
            f"• 最新日报：<code>{html.escape(last_digest, quote=True)}</code>"
        )
