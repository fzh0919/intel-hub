"""Follow, mute, rate and review it all: /follow, /mute, /rate, /settings (L5)."""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any

from src.bot.replies import Button, Buttons, CommandPlan, in_rows
from src.common.story_ref import parse_story_ref
from src.common.time_utils import ms_to_uk_dt, now_utc_ms
from src.common.topics import ACTIVE_TOPICS, TOPIC_LABELS
from src.engine.preferences import MUTE_EXCEPTION_SCORE, VOTE_FADE_MS
from src.source_registry import StateStore
from src.storage.db.preference_repo import PreferenceRepo

ALERTS_KEY = "setting:alerts"
_DAY_MS = 86_400_000
_MAX_LABEL_CHARS = 40
_MUTE_RE = re.compile(r"^(?:(\d{1,3})\s*天|(永久))\s+(\S.*)$")
_FOLLOW_HELP = (
    "发 <code>/follow 英伟达</code> 关注公司、人物或任何关键词，也可以写主题名。\n"
    "关注的内容会往前排，并注明原因；每期仍至少保留 3 条你没关注的重要新闻。")


def _describe(preference: dict[str, Any]) -> str:
    label = html.escape(str(preference["label"]))
    kind = {"topic": "主题 ", "source": "信源 "}.get(str(preference["target_type"]), "")
    if preference["kind"] == "follow":
        return f"• {kind}{label}"
    if preference["until_ms"] is None:
        return f"• {kind}{label}，永久"
    until = ms_to_uk_dt(int(preference["until_ms"]))
    return f"• {kind}{label}，到 {until.month} 月 {until.day} 日"


def story_actions(story: dict[str, Any]) -> Buttons:
    """Buttons for rating a story and following or muting what it is about."""
    reference = f"{story['uk_date']} {story['story_code']}"
    rows = [[Button("有用", f"/rate up {reference}"), Button("没用", f"/rate down {reference}")]]
    names = (
        str(entity.get("display_name") or "").strip()
        for entry in story.get("linked_entries") or [] for entity in entry.get("entities") or [])
    name = next(filter(None, names), "")
    if name:
        rows.append([Button(f"关注 {name}", f"/follow {name}"), Button(f"少看 {name}", f"/mute {name}")])
    return rows


class PreferenceCommands:
    """Everything the reader can say about what they want to see."""

    def __init__(
        self, preferences: PreferenceRepo, query_service: Any, state: StateStore,
        *, is_source: Callable[[str], bool] = lambda _name: False,
    ) -> None:
        self._preferences = preferences
        self._query = query_service
        self._state = state
        self._is_source = is_source

    def _target(self, text: str) -> tuple[str, str, str]:
        """Return (type, stored target, label) of a typed name."""
        label = " ".join(text.split())[:_MAX_LABEL_CHARS]
        for key in ACTIVE_TOPICS:
            if label.lower() in {key, TOPIC_LABELS[key].lower()}:
                return "topic", key, TOPIC_LABELS[key]
        if self._is_source(label):
            return "source", label, label
        return "term", self._query.entity_id(label) or label, label

    async def follow(self, arg: str) -> CommandPlan:
        """Follow a name, or list what is followed."""
        if not arg.strip():
            follows = [row for row in await self._preferences.list_active(now_utc_ms()) if row["kind"] == "follow"]
            listed = "\n".join(map(_describe, follows)) or "还没有关注任何内容。"
            buttons = in_rows((Button(f"取消 {row['label']}", f"/settings del {row['id']}") for row in follows), 2)
            return CommandPlan([f"<b>你的关注</b>\n{listed}\n\n{_FOLLOW_HELP}"], buttons=buttons)
        return await self._save("follow", arg, None)

    async def mute(self, arg: str) -> CommandPlan:
        """Mute a name for a while; without a period, offer the choices."""
        text = arg.strip()
        if not text:
            return CommandPlan(["用法：<code>/mute 7天 名称</code>，可以是公司、关键词、主题名或信源编号。"])
        period = _MUTE_RE.match(text)
        if period is None:
            choices = [Button(label, f"/mute {label} {text}") for label in ("7天", "30天", "永久")]
            if not all(choice.fits for choice in choices):
                return CommandPlan(["名称太长了，请缩短后再试。"])
            return CommandPlan([f"少看「{html.escape(text)}」多久？"], buttons=[choices], in_place=True)
        days, _, name = period.groups()
        return await self._save("mute", name, now_utc_ms() + int(days) * _DAY_MS if days else None)

    async def _save(self, kind: str, name: str, until_ms: int | None) -> CommandPlan:
        target_type, target, label = self._target(name)
        await self._preferences.save(
            kind=kind, target_type=target_type, target=target, label=label, until_ms=until_ms, now_ms=now_utc_ms())
        saved = next(
            row for row in await self._preferences.list_active(now_utc_ms())
            if (row["target_type"], row["target"]) == (target_type, target))
        shown = html.escape(label)
        undo = Button("撤销", f"/settings del {saved['id']}")
        if kind == "follow":
            return CommandPlan([f"已关注「{shown}」。从下一期简报起，它会往前排，并注明是因为你关注。"], buttons=[[undo]])
        return CommandPlan(
            [f"好，简报里不再出现「{shown}」。只有 {MUTE_EXCEPTION_SCORE} 分以上的大事会留一行。"],
            buttons=[[undo]], in_place=True)

    async def rate(self, arg: str) -> CommandPlan:
        """Rate one story as useful or not."""
        word, _, reference = arg.strip().partition(" ")
        ref = parse_story_ref(reference, now_utc_ms())
        story = await self._query.get_story_for_deep_ask(ref.code, uk_date=ref.date) if ref else None
        if word not in {"up", "down"} or not story:
            return CommandPlan(["没有找到这条内容，打不了分。"])
        await self._preferences.rate(
            run_key=str(story["run_key"]), story=story, vote=1 if word == "up" else -1, now_ms=now_utc_ms())
        change = "多" if word == "up" else "少"
        return CommandPlan([f"记下了：{story['story_code']} 这类内容会稍微{change}一些，30 天内逐渐失效。"])

    async def settings(self, arg: str) -> CommandPlan:
        """Show every preference and change it."""
        action, _, value = arg.strip().partition(" ")
        if action == "del" and value.isdigit():
            await self._preferences.delete(int(value))
        elif action == "alerts" and value in {"on", "off"}:
            await self._state.set(ALERTS_KEY, value)
        elif action == "clear" and value != "yes":
            return CommandPlan(
                ["清空全部关注、静音和评分？清空后无法恢复。"],
                buttons=[[Button("清空", "/settings clear yes"), Button("算了", "/settings")]], in_place=True)
        elif action == "clear":
            await self._preferences.clear()
        return await self._overview()

    async def _overview(self) -> CommandPlan:
        now_ms = now_utc_ms()
        rows = await self._preferences.list_active(now_ms)
        votes = await self._preferences.list_votes(now_ms - VOTE_FADE_MS)
        alerts = await self._state.get(ALERTS_KEY) == "on"
        useful = sum(1 for vote in votes if vote["vote"] > 0)
        sections = ["<b>设置</b>"]
        for kind, title, empty in (("follow", "关注", "还没有，发 /follow 名称 添加"), ("mute", "少看", "没有")):
            listed = "\n".join(_describe(row) for row in rows if row["kind"] == kind)
            sections.append(f"<b>{title}</b>\n{listed or empty}")
        sections.append(f"<b>近 30 天评分</b>\n有用 {useful} 次，没用 {len(votes) - useful} 次")
        sections.append(
            f"<b>突发提醒</b>：{'开' if alerts else '关'}\n"
            "9 分以上、至少两家独立来源、与你的关注有关或属于全球头条才提醒。每天最多 3 条，夜里不打扰。")
        buttons = in_rows(
            (Button(f"✕ {row['label']}", f"/settings del {row['id']}") for row in rows), 2)
        buttons.append([Button("关闭提醒" if alerts else "打开提醒", f"/settings alerts {'off' if alerts else 'on'}")])
        if rows or votes:
            buttons.append([Button("全部清空", "/settings clear")])
        return CommandPlan(["\n\n".join(sections)], buttons=buttons, in_place=True)
