"""Telegram bot command handlers with strict HTML escaping and URL validation (L5)."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from src.bot.assistant import Assistant
from src.bot.browse import Browser, story_buttons
from src.bot.conversation import Conversation, StateStore
from src.bot.preference_commands import PreferenceCommands
from src.bot.status_report import StatusReport
from src.storage.db.preference_repo import PreferenceRepo
from src.bot.replies import CommandPlan, RequestContext
from src.bot.source_commands import SourceCommands, subscribe_button
from src.briefing_service import BriefingService, Edition
from src.collectors.base import FetchError, SSRFError
from src.common.topics import ACTIVE_TOPICS, TOPIC_FALLBACK, TopicType, topics_enum
from src.common.time_utils import ms_to_iso_uk, ms_to_uk_date, now_utc_ms
from src.source_registry import SourceRegistry
from src.pipeline.digest_synthesizer import format_html_link, safe_http_url, split_telegram_html

logger = logging.getLogger(__name__)

_URL_PREFIX_RE = re.compile(r"^https?://\S+", re.IGNORECASE)
_START_LINK_RE = re.compile(r"^((\d{4}-\d{2}-\d{2})-(?:am|pm))(?:_([EM]\d{1,2}))?$")
_DIGEST_USAGE = (
    "用法：<code>/digest [am|pm|topic]</code>、<code>/digest text [am|pm]</code> "
    "或 <code>/digest run [am|pm]</code>"
)


def _coerce_topic(raw: str | None) -> TopicType:
    if raw and raw.strip().lower() in ACTIVE_TOPICS:
        return raw.strip().lower()  # type: ignore[return-value]
    return TOPIC_FALLBACK


def _edition_token(raw: str) -> Edition | None:
    if raw in {"am", "morning"}:
        return "am"
    if raw in {"pm", "evening"}:
        return "pm"
    return None


# Shown in Telegram's menu. Everything here also works from buttons or plain text.
BOT_MENU: list[tuple[str, str]] = [
    ("today", "最新简报，点编号看详情"),
    ("find", "找旧闻，可带时间和主题"),
    ("follow", "关注公司、人物或主题"),
    ("weekly", "最新周报"),
    ("sources", "信源状态与管理"),
    ("settings", "关注、少看、突发提醒"),
    ("status", "现在一切正常吗"),
    ("new", "换个话题，不参考前面的对话"),
    ("help", "使用说明"),
]

Handler = Callable[[str, RequestContext], Awaitable[CommandPlan]]


class BotCommands:
    """Command router for authorized operator Telegram messages."""

    def __init__(
        self,
        *,
        collector_manager: Any,
        query_service: Any,
        raw_repo: Any,
        digest_repo: Any,
        rate_limiter: Any,
        llm_client: Any,
        db: Any,
        briefings: BriefingService | None = None,
        web_search: Any = None,
        qa_web_mode: str = "auto",
        state: StateStore | None = None,
        source_registry: SourceRegistry | None = None,
        preferences: PreferenceRepo | None = None,
    ) -> None:
        self._collector_manager = collector_manager
        self._query_service = query_service
        self._raw_repo = raw_repo
        self._digest_repo = digest_repo
        self._rate_limiter = rate_limiter
        self._llm_client = llm_client
        self._db = db
        self._briefings = briefings
        self._web_search = web_search
        self._qa_web_mode = qa_web_mode
        self._sources = (
            SourceCommands(source_registry, collector_manager, raw_repo) if source_registry is not None else None)
        self._browser = Browser(query_service, digest_repo)
        self._assistant = Assistant(
            llm_client=llm_client, query_service=query_service, rate_limiter=rate_limiter,
            conversation=Conversation(state), web_search=web_search, web_mode=qa_web_mode)
        self._status = StatusReport(
            raw_repo=raw_repo, digest_repo=digest_repo, query_service=query_service, rate_limiter=rate_limiter, db=db,
            web_search=web_search, web_mode=qa_web_mode, briefings=briefings, source_registry=source_registry)
        self._reader = (
            PreferenceCommands(
                preferences, query_service, state,
                is_source=lambda name: source_registry is not None and source_registry.get(name) is not None)
            if preferences is not None and state is not None else None)
        self._handlers: dict[str, Handler] = self._build_handlers()

    def _preference_handlers(self, plan: Callable[[Callable[[str], Awaitable[CommandPlan]]], Handler]) -> dict[str, Handler]:
        if self._reader is None:
            return {}
        return {
            "/follow": plan(self._reader.follow), "/mute": plan(self._reader.mute),
            "/rate": plan(self._reader.rate), "/settings": plan(self._reader.settings)}

    def _build_handlers(self) -> dict[str, Handler]:
        def _text(render: Callable[[str], Awaitable[str]]) -> Handler:
            async def _run(arg: str, _context: RequestContext) -> CommandPlan:
                return CommandPlan([await render(arg)])
            return _run

        def _plan(render: Callable[[str], Awaitable[CommandPlan]]) -> Handler:
            async def _run(arg: str, _context: RequestContext) -> CommandPlan:
                return await render(arg)
            return _run

        return {
            "/start": _plan(self._cmd_start),
            "/help": _text(self._help_text),
            "/add": _plan(self._cmd_add),
            "/ask": self._cmd_ask,
            "/web": self._assistant.ask_web,
            "/new": _plan(lambda _arg: self._assistant.start_over()),
            "/today": _plan(self._browser.today),
            "/story": _plan(self._browser.story),
            "/line": _plan(self._browser.storyline),
            "/find": _plan(self._browser.find),
            "/entry": _plan(self._browser.entry),
            "/split": _plan(self._browser.split),
            "/weekly": _plan(lambda _arg: self._browser.weekly()),
            "/digest": _plan(self._cmd_digest),
            "/entity": _plan(self._cmd_entity),
            "/sources": _plan(self._cmd_sources),
            "/quota": _plan(lambda _arg: self._status.quota()),
            "/status": _plan(self._status.status),
            **self._preference_handlers(_plan),
        }

    async def dispatch(self, raw_text: str) -> list[str]:
        """Run a message and return only its HTML-escaped message chunks."""
        return (await self.dispatch_plan(raw_text)).chunks

    @staticmethod
    def _split(raw_text: str) -> tuple[str, str]:
        """Split a message into command and argument; links and plain text count as commands too."""
        text = raw_text.strip()
        if _URL_PREFIX_RE.match(text):
            return "/add", text
        if not text.startswith("/"):
            return ("/ask", text) if text else ("/help", "")
        first, _, rest = text.partition(" ")
        return first.split("@", 1)[0].lower(), rest.strip()

    @classmethod
    def is_slow(cls, raw_text: str) -> bool:
        """True for requests that call a model or fetch a page and therefore must not block others."""
        command, arg = cls._split(raw_text)
        return (
            command in {"/ask", "/web", "/add"}
            or (command == "/digest" and arg.lower().split()[:1] == ["run"])
            or (command == "/sources" and SourceCommands.is_slow(arg)))

    async def dispatch_plan(self, raw_text: str, context: RequestContext | None = None) -> CommandPlan:
        """Run a typed message or a pressed button."""
        command, arg = self._split(raw_text)
        handler = self._handlers.get(command)
        if handler is None:
            return CommandPlan([f"未知指令 <code>{html.escape(command, quote=True)}</code>，发送 /help 查看用法。"])
        return await handler(arg, context or RequestContext())

    async def _cmd_start(self, arg: str) -> CommandPlan:
        """Open what a link in the HTML edition points to, or say hello."""
        link = _START_LINK_RE.match(arg)
        if link is None:
            return CommandPlan([await self._help_text("")])
        run_key, day, code = link.groups()
        if code:
            return await self._browser.story(f"{day} {code}")
        digest = await self._digest_repo.get_digest(run_key)
        return await self._saved_digest_plan(digest, topic_filter=None) if digest else CommandPlan(["那一期没有找到。"])

    async def _help_text(self, _arg: str) -> str:
        return (
            "<b>直接打字提问就行</b>\n"
            "例如“昨天英伟达怎么了”。接着问“那对股价呢”，我会接上文；回复某条消息，就是追问那条消息。\n\n"
            "<b>看</b>\n"
            "/today 最新简报，点编号看详情\n"
            "/find 找旧闻，例如 <code>/find 上周 关税</code>\n"
            "/weekly 最新周报\n\n"
            "<b>问某一条</b>\n"
            "<code>E6 影响谁</code> 问最新一期；<code>12-18 晚 E6</code> 问那一期\n\n"
            "<b>按你的口味</b>\n"
            "<code>/follow 英伟达</code> 往前排，<code>/mute 7天 加密货币</code> 先别给我看\n"
            "/settings 查看和撤销关注、少看、评分，开关突发提醒\n\n"
            "<b>管理</b>\n"
            "直接发链接就会收进档案\n"
            "/sources 信源状态，添加、停用、测试\n"
            "/status 状态 · /quota 用量\n"
            "/new 换个话题 · /cancel 停止正在处理的请求\n\n"
            "<b>其他</b>\n"
            "<code>/digest am|pm</code> 重发早报或晚报，<code>/digest run am|pm</code> 现在生成一份\n"
            "<code>/entity NVDA 30</code> 某个公司或人物近 30 天的动态"
        )

    async def _cmd_ask(self, arg: str, context: RequestContext) -> CommandPlan:
        return await self._assistant.ask(arg, context)

    async def _cmd_add(self, arg: str) -> CommandPlan:
        parts = arg.split()
        if not parts:
            return CommandPlan([f"用法：<code>/add &lt;url&gt; [{topics_enum()}]</code>"])
        text = await self._handle_add(parts[0], _coerce_topic(parts[1] if len(parts) > 1 else None))
        offer = self._sources is not None and safe_http_url(parts[0]) is not None
        return CommandPlan([text], buttons=[[subscribe_button(parts[0])]] if offer else [])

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
            return await self._saved_digest_plan(latest, topic_filter=None)
        topic_filter = cleaned if cleaned in ACTIVE_TOPICS else None
        if cleaned and topic_filter is None:
            return CommandPlan([_DIGEST_USAGE])
        latest = await self._query_service.get_latest_digest()
        return await self._saved_digest_plan(latest, topic_filter=topic_filter)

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

    async def _run_digest_edition(self, edition: Edition) -> CommandPlan:
        """Produce a briefing now; the service delivers it, so only the outcome is reported here."""
        if self._briefings is None:
            return CommandPlan(["当前实例未启用简报服务。"])
        if self._briefings.busy:
            return CommandPlan(["已有一份简报正在生成，完成后会自动发给你。"])
        res = await self._briefings.run_manual(edition)
        if res.get("telegram_sent") is False:
            hint = "请稍后重新运行。" if res.get("preview") else "系统会自动重试发送。"
            return CommandPlan([f"⚠️ 简报已生成，但发送失败。{hint}"])
        if res.get("status") == "already_sent":
            return await self._saved_digest_plan(
                await self._query_service.get_latest_digest(str(res["uk_date"])), topic_filter=None)
        return CommandPlan([])

    @staticmethod
    def _existing_html_path(digest: dict[str, Any] | None) -> str | None:
        raw = str((digest or {}).get("html_archive_path") or "").strip()
        if not raw:
            return None
        try:
            return raw if Path(raw).is_file() else None
        except OSError:
            return None

    async def _saved_digest_plan(
        self, digest: dict[str, Any] | None, *, topic_filter: str | None
    ) -> CommandPlan:
        html_path = None if topic_filter else self._existing_html_path(digest)
        if not digest or html_path is None:
            return CommandPlan(self._render_saved_digest(digest, topic_filter=topic_filter))
        uk_date = str(digest.get("uk_date") or "")
        header = (
            f"<b>Intel Hub 日报存档 · {html.escape(uk_date)}</b>\n"
            "<i>📎 完整排版与图表见下方离线网页附件 · 发送 /digest text 查看纯文本</i>")
        return CommandPlan(
            [header], html_path=html_path, doc_filename=f"intel-hub-{uk_date}.html",
            buttons=story_buttons(await self._query_service.list_issue_stories(uk_date)))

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

    async def _cmd_entity(self, arg: str) -> CommandPlan:
        parts = arg.split()
        if not parts:
            return CommandPlan(["用法：<code>/entity &lt;实体或Ticker&gt; [days]</code>"])
        days = 30
        if len(parts) > 1 and parts[-1].isdigit():
            days = max(1, min(180, int(parts.pop())))
        entity_id = " ".join(parts)

        timeline = await self._query_service.get_entity_timeline(entity_id, days=days, min_score=1, limit=10)
        if not timeline or not timeline.get("entries"):
            return CommandPlan(
                [f"近 {days} 天内未找到实体 <code>{html.escape(entity_id, quote=True)}</code> 的高信号记录。"])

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
        return CommandPlan(split_telegram_html(lines, max_chars=3800))

    async def _cmd_sources(self, arg: str) -> CommandPlan:
        if self._sources is None:
            return CommandPlan(["当前实例未启用信源管理。"])
        return await self._sources.run(arg)
