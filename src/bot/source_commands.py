"""Inspect, test, switch and add sources from the chat (L5)."""

from __future__ import annotations

import hashlib
import html
from typing import Any
from urllib.parse import urlsplit

from src.bot.replies import Button, Buttons, CommandPlan, in_rows
from src.collectors.base import FetchError, SSRFError
from src.common.schemas import CollectedItem, SourceHealthRecord
from src.common.topics import ACTIVE_TOPICS, TOPIC_LABELS
from src.common.time_utils import ms_to_iso_uk, now_utc_ms
from src.config import SourceConfig
from src.pipeline.digest_synthesizer import format_html_link, split_telegram_html
from src.source_registry import ManagedSource, SourceRegistry

_PAGE_SIZE = 10
_SHORT_TEXT = 500
_USAGE = (
    "<code>/sources</code> 看状态，<code>/sources add 网址</code> 添加。\n"
    "网址可以是网站首页、RSS、YouTube 频道或 Reddit 版块。"
)


def subscribe_button(url: str) -> Button:
    """Offer to follow the site behind a link; a long link falls back to the site's home page."""
    button = Button("订阅这个网站", f"/sources add {url}")
    if button.fits:
        return button
    parts = urlsplit(url)
    return Button(button.label, f"/sources add {parts.scheme}://{parts.netloc}/")


def _state(source: SourceConfig, health: SourceHealthRecord | None, now_ms: int) -> str:
    if not source.enabled:
        return "⚪ 已停用"
    if health is None:
        return "⚪ 还没抓取过"
    if health.cooldown_until_ms and now_ms < health.cooldown_until_ms:
        return f"🟠 暂停到 {html.escape(ms_to_iso_uk(health.cooldown_until_ms))}"
    if health.consecutive_failures > 0:
        return f"🟡 连续失败 {health.consecutive_failures} 次"
    return "🟢 正常"


def _is_troubled(source: SourceConfig, health: SourceHealthRecord | None) -> bool:
    return source.enabled and health is not None and health.consecutive_failures > 0


def _samples(items: list[CollectedItem]) -> list[str]:
    return [
        f"• {format_html_link(item.title[:90], item.url)}\n<i>{html.escape(ms_to_iso_uk(item.published_at_ms))}"
        f" · 正文 {len(item.raw_text)} 字</i>"
        for item in items
    ]


class SourceCommands:
    """Everything behind /sources."""

    def __init__(self, registry: SourceRegistry, collector_manager: Any, raw_repo: Any) -> None:
        self._registry = registry
        self._collectors = collector_manager
        self._raw_repo = raw_repo
        self._drafts: dict[str, SourceConfig] = {}

    @staticmethod
    def is_slow(arg: str) -> bool:
        """True for actions that fetch from the network."""
        return arg.split()[:1] in (["add"], ["test"])

    async def run(self, arg: str) -> CommandPlan:
        """Handle '/sources [action] [argument]'."""
        action, _, value = arg.strip().partition(" ")
        value = value.strip()
        if not action:
            return await self._overview()
        if action == "all":
            return await self._list(int(value) if value.isdigit() else 1)
        if action == "add" and value:
            return await self._propose(value.split()[0])
        if action == "save":
            token, _, topic = value.partition(" ")
            return await self._save(token, topic)
        item = self._registry.get(value)
        if action not in {"show", "on", "off", "test", "del"}:
            return CommandPlan([_USAGE])
        if item is None:
            return CommandPlan(["没有这个信源。发送 /sources all 查看全部。"])
        if action == "test":
            return await self._test(item)
        if action == "del":
            removed = await self._registry.remove(value)
            return CommandPlan(["已删除。它以前收进来的内容还在。" if removed else "配置文件里的信源只能停用。"])
        if action != "show":
            await self._registry.set_enabled(value, action == "on")
        return await self._show(value)

    async def _health(self) -> dict[str, SourceHealthRecord]:
        return {record.source_id: record for record in await self._raw_repo.list_health()}

    async def _overview(self) -> CommandPlan:
        health, now_ms = await self._health(), now_utc_ms()
        sources = [item.config for item in self._registry.list_all()]
        enabled = [source for source in sources if source.enabled]
        troubled = [source for source in enabled if _is_troubled(source, health.get(source.source_id))]
        lines = [
            f"<b>信源健康状态</b>\n启用 {len(enabled)} 个，停用 {len(sources) - len(enabled)} 个，异常 {len(troubled)} 个"]
        for source in troubled[:15]:
            record = health[source.source_id]
            lines.append(
                f"<code>{html.escape(source.source_id)}</code> {_state(source, record, now_ms)}\n"
                f"<i>{html.escape((record.last_error or '')[:160])}</i>")
        buttons = in_rows((Button(s.source_id, f"/sources show {s.source_id}") for s in troubled[:10]), 2)
        buttons.append([Button("全部信源", "/sources all")])
        lines.append("添加：<code>/sources add 网址</code>")
        return CommandPlan(split_telegram_html(lines), buttons=buttons, in_place=True)

    async def _list(self, page: int) -> CommandPlan:
        health, now_ms = await self._health(), now_utc_ms()
        items = sorted(self._registry.list_all(), key=lambda item: item.config.source_id)
        pages = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(max(1, page), pages)
        shown = items[(page - 1) * _PAGE_SIZE : page * _PAGE_SIZE]
        lines = [
            f"<code>{html.escape(item.config.source_id)}</code> "
            f"{_state(item.config, health.get(item.config.source_id), now_ms)}"
            for item in shown
        ]
        steps = [Button("‹ 上一页", f"/sources all {page - 1}")] if page > 1 else []
        steps += [Button("下一页 ›", f"/sources all {page + 1}")] if page < pages else []
        buttons: Buttons = in_rows(
            (Button(item.config.source_id, f"/sources show {item.config.source_id}") for item in shown), 2)
        return CommandPlan(
            split_telegram_html(["\n".join(lines)], header=f"<b>全部信源 {page}/{pages}</b>"),
            buttons=[*buttons, steps], in_place=True)

    async def _show(self, source_id: str) -> CommandPlan:
        item = self._registry.get(source_id)
        assert item is not None
        source, record = item.config, (await self._health()).get(source_id)
        address = source.url or source.subreddit or source.channel_id or source.source_type
        lines = [
            f"<b>{html.escape(source_id)}</b> {_state(source, record, now_utc_ms())}",
            f"类型 {source.source_type} · 主题 {html.escape(TOPIC_LABELS.get(source.topic_hint, source.topic_hint))}",
            f"<code>{html.escape(address)}</code>",
        ]
        if record is not None:
            last = ms_to_iso_uk(record.last_success_at_ms) if record.last_success_at_ms else "从未"
            lines.append(f"累计 {record.items_ingested_total} 条 · 最近成功 {html.escape(last)}")
            if record.consecutive_failures > 0 and record.last_error:
                lines.append(f"<i>{html.escape(record.last_error[:300])}</i>")
        switch = Button("停用", f"/sources off {source_id}") if source.enabled else Button(
            "启用", f"/sources on {source_id}")
        row = [switch, Button("抓取测试", f"/sources test {source_id}")]
        if item.added:
            row.append(Button("删除", f"/sources del {source_id}"))
        return CommandPlan(
            split_telegram_html(["\n".join(lines)]), buttons=[row, [Button("全部信源", "/sources all")]], in_place=True)

    async def _test(self, item: ManagedSource) -> CommandPlan:
        name = html.escape(item.config.source_id)
        try:
            items = await self._collectors.preview(item.config)
        except (FetchError, SSRFError, TimeoutError) as exc:
            return CommandPlan([f"❌ <code>{name}</code> 抓取失败：{html.escape(str(exc) or '超时')[:300]}"])
        if not items:
            return CommandPlan([f"<code>{name}</code> 能连上，但现在没有可用的内容。"])
        return CommandPlan(split_telegram_html(_samples(items), header=f"✅ <code>{name}</code> 最新内容"))

    async def _preview_new(self, url: str) -> tuple[SourceConfig, list[CollectedItem]]:
        source = await self._collectors.discover(url)
        items = await self._collectors.preview(source)
        if source.source_type == "rss" and max((len(item.raw_text) for item in items), default=0) < _SHORT_TEXT:
            full = source.model_copy(update={"fetch_full_text": True})
            longer = await self._collectors.preview(full)
            if sum(len(item.raw_text) for item in longer) > sum(len(item.raw_text) for item in items):
                return full, longer
        return source, items

    async def _propose(self, url: str) -> CommandPlan:
        """Find the feed behind a link, show samples and ask for the topic."""
        try:
            source, items = await self._preview_new(url if "://" in url else f"https://{url}")
        except (FetchError, SSRFError, TimeoutError) as exc:
            return CommandPlan([f"❌ 没法订阅这个网址：{html.escape(str(exc) or '超时')[:300]}"])
        if not items:
            return CommandPlan(["找到了订阅源，但里面没有可用的内容，所以没有添加。"])
        if self._registry.get(source.source_id) is not None:
            return await self._show(source.source_id)
        token = hashlib.sha256(source.source_id.encode()).hexdigest()[:8]
        self._drafts[token] = source
        buttons = in_rows((Button(TOPIC_LABELS[name], f"/sources save {token} {name}") for name in ACTIVE_TOPICS), 2)
        return CommandPlan(
            split_telegram_html([*_samples(items), "选一个主题就开始订阅："], header="<b>最新内容是这些</b>"), buttons=buttons)

    async def _save(self, token: str, topic: str) -> CommandPlan:
        source = self._drafts.pop(token, None)
        if source is None or topic not in ACTIVE_TOPICS:
            return CommandPlan(["这个预览已经过期，请重新发送 <code>/sources add 网址</code>。"])
        await self._registry.add(source.model_copy(update={"topic_hint": topic}))
        plan = await self._show(source.source_id)
        return CommandPlan([f"✅ 已订阅，下一轮采集开始抓取。\n\n{plan.chunks[0]}"], buttons=plan.buttons)
