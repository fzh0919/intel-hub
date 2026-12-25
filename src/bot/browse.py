"""Read briefings and the archive without a model call: /today, /find, item details, /weekly (L5)."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

from src.bot.preference_commands import story_actions
from src.bot.replies import Button, Buttons, CommandPlan, in_rows
from src.common.date_window import find_date_window
from src.common.topics import ACTIVE_TOPICS, TOPIC_LABELS
from src.common.story_ref import parse_story_ref
from src.common.time_utils import ms_to_uk_dt, now_utc_ms
from src.pipeline.evidence import evidence_labels, follow_note
from src.pipeline.digest_synthesizer import format_html_link, split_telegram_html

_PAGE_SIZE = 6
_EDITION_NAMES = {"morning": "早报", "evening": "晚报"}
_PAGE_RE = re.compile(r"^p(\d{1,3})$")
_MARKUP_RE = re.compile(r"\s*\[(?:#\d+|W\d+)\]|\*\*")


def _esc(value: Any, limit: int = 300) -> str:
    text = _MARKUP_RE.sub("", str(value or "")).strip()
    return html.escape(text if len(text) <= limit else f"{text[: limit - 1]}…", quote=True)


def _day(published_at_ms: Any) -> str:
    moment = ms_to_uk_dt(int(published_at_ms))
    return f"{moment.month}-{moment.day:02d}"


def _folded(title: str, text: Any, limit: int) -> str:
    """A section that Telegram shows collapsed until it is tapped."""
    body = _esc(text, limit)
    return f"<b>{title}</b>\n<blockquote expandable>{body}</blockquote>" if body else ""


def _desk_line(story: dict[str, Any]) -> str:
    """Say how the editor desk rated a story; empty for stories written without it."""
    desk = (story.get("enrichment_stats") or {}).get("desk")
    if not desk:
        return ""
    ratings = " · ".join(
        f"{label} {_esc(str(desk.get(key, 0)))}"
        for label, key in (("世界", "world"), ("本地", "reader"), ("兴趣", "interest"), ("新进展", "novelty")))
    factor = float(desk.get("factor") or 1)
    discount = f" · 折扣 ×{factor:g}" if factor < 1 else ""
    major = " · 重大" if desk.get("hot") else ""
    return f"<i>评分 {float(desk.get('score') or 0):.0f}：{ratings}{discount}{major}</i>"


def story_buttons(stories: list[dict[str, Any]]) -> Buttons:
    """One button per briefing item; each stays tied to its own issue."""
    return in_rows(
        (Button(str(story["story_code"]), f"/story {story['uk_date']} {story['story_code']}") for story in stories), 5)


def weekly_buttons(review: dict[str, Any] | None) -> Buttons:
    """One button per briefing item that the main lines of a weekly review rest on."""
    sources = [source for thread in (review or {}).get("threads") or [] for source in thread["sources"] if source.get("code")]
    labels = {f"/story {source['run_key'][:10]} {source['code']}": str(source["label"]) for source in sources}
    return in_rows((Button(label, command) for command, label in list(labels.items())[:12]), 3)


class Browser:
    """Renders stored briefings and archive entries as chat messages with buttons."""

    def __init__(self, query_service: Any, digest_repo: Any) -> None:
        self._query = query_service
        self._digest_repo = digest_repo

    # --- Briefings --------------------------------------------------------------------

    async def today(self, arg: str) -> CommandPlan:
        """List the items of the latest day that has a briefing, newest issue first."""
        topic = arg.strip().lower()
        if topic and topic not in ACTIVE_TOPICS:
            return CommandPlan(["用法：<code>/today</code> 或 <code>/today finance</code>"])
        stories = await self._query.list_latest_stories()
        if not stories:
            return CommandPlan(["还没有简报。可以发 <code>/digest run</code> 现在生成一份，或直接提问。"])
        shown = [story for story in stories if not topic or story["topic"] == topic]
        blocks: list[str] = []
        for edition in dict.fromkeys(str(story["edition"]) for story in stories):
            for name in ACTIVE_TOPICS:
                rows = [s for s in shown if s["edition"] == edition and s["topic"] == name]
                if rows:
                    lines = [f"<code>{_esc(row['story_code'])}</code> {_esc(row['headline'])}" for row in rows]
                    label = f"{_EDITION_NAMES.get(edition, edition)} · {TOPIC_LABELS[name]}"
                    blocks.append(f"<b>{html.escape(label)}</b>\n" + "\n".join(lines))
        if not blocks:
            blocks.append("这一天的简报里没有这个主题的内容。")
        topics = [Button("全部" if topic else "· 全部 ·", "/today")]
        topics += [
            Button(f"· {TOPIC_LABELS[name]} ·" if name == topic else TOPIC_LABELS[name], f"/today {name}")
            for name in ACTIVE_TOPICS
        ]
        header = f"<b>简报 {html.escape(str(stories[0]['uk_date']))}</b>"
        return CommandPlan(
            split_telegram_html(blocks, header=header), buttons=[*story_buttons(shown), *in_rows(topics, 3)],
            in_place=True)

    async def story(self, arg: str) -> CommandPlan:
        """Show one briefing item in full."""
        ref = parse_story_ref(arg, now_utc_ms())
        story = await self._query.get_story_for_deep_ask(ref.code, uk_date=ref.date) if ref else None
        if ref is None or not story:
            return CommandPlan(["没有找到这条内容。发送 /today 查看最新一期的编号。"])
        edition = _EDITION_NAMES.get(str(story.get("edition")), "简报")
        place = f"{edition} {story['uk_date']} · {story['story_code']}"
        blocks = [
            f"<b>{_esc(story.get('headline'))}</b>",
            _esc(story.get("facts_text"), 1100),
            _folded("各方说法", story.get("perspectives_text"), 700),
            _folded("社区与专家", story.get("community_text"), 500),
            _desk_line(story),
            self._sources(story),
        ]
        reference = f"{story['uk_date']} {story['story_code']}"
        row = [Button("问最新进展", f"/ask {reference}")]
        if len(await self._query.list_storyline(ref.code, uk_date=str(story["uk_date"]))) > 1:
            row.append(Button("故事线", f"/line {reference}"))
        evidence = evidence_labels(story)[0]
        place = " · ".join(filter(None, [place, evidence, follow_note(story)]))
        return CommandPlan(
            split_telegram_html(blocks, header=f"<i>{html.escape(place)}</i>"),
            buttons=[row, *story_actions(story), [Button("回到列表", "/today")]])

    async def storyline(self, arg: str) -> CommandPlan:
        """Show how a story developed from issue to issue."""
        ref = parse_story_ref(arg, now_utc_ms())
        stories = await self._query.list_storyline(ref.code, uk_date=ref.date) if ref else []
        if len(stories) < 2:
            return CommandPlan(["这条内容目前只报道过一次，还没有故事线。"])
        blocks = []
        for story in stories:
            first = str(story.get("facts_text") or "").partition("。")[0]
            turn = "（重大进展）" if story.get("major_turn") else ""
            blocks.append(
                f"<b>{story['uk_date'][5:]} {_EDITION_NAMES.get(str(story['edition']), '')}{turn}</b> "
                f"<code>{_esc(story['story_code'])}</code>\n{_esc(story['headline'])}\n<i>{_esc(first, 160)}</i>")
        buttons = [
            Button(f"{story['uk_date'][5:]} {story['story_code']}", f"/story {story['uk_date']} {story['story_code']}")
            for story in stories]
        header = f"<b>故事线 · {len(stories)} 次报道</b>"
        return CommandPlan(split_telegram_html(blocks, header=header), buttons=in_rows(buttons, 3))

    @staticmethod
    def _sources(story: dict[str, Any]) -> str:
        links: dict[str, str] = {}
        for row in [*(story.get("linked_entries") or []), *(story.get("web_sources") or [])]:
            url = str(row.get("url") or "")
            if url and len(url) <= 300:
                links.setdefault(url, str(row.get("title_zh") or row.get("title") or url)[:60])
        lines = [f"• {format_html_link(title, url)}" for url, title in list(links.items())[:5]]
        return "<b>来源</b>\n" + "\n".join(lines) if lines else ""

    async def weekly(self) -> CommandPlan:
        """Show the latest weekly review."""
        review = await self._digest_repo.get_latest_weekly()
        if not review:
            return CommandPlan(["还没有周报，每周日生成。"])
        week_key, page = str(review["week_key"]), str(review.get("html_archive_path") or "")
        try:
            chunks = [str(chunk) for chunk in json.loads(review.get("telegram_chunks_json") or "[]")]
            content = json.loads(review.get("review_json") or "{}")
        except ValueError:
            chunks, content = [], {}
        return CommandPlan(
            chunks or [f"周报 {html.escape(week_key)} 没有保存可显示的内容。"], buttons=weekly_buttons(content),
            html_path=page if page and Path(page).is_file() else None, doc_filename=f"intel-hub-{week_key}.html")

    # --- Archive ----------------------------------------------------------------------

    async def find(self, arg: str) -> CommandPlan:
        """Search the archive by keyword, topic and period, one page at a time."""
        words = arg.split()
        page_match = _PAGE_RE.match(words[0]) if words else None
        page = max(1, int(page_match.group(1))) if page_match else 1
        words = words[1:] if page_match else words
        topic = next((word.lower() for word in words if word.lower() in ACTIVE_TOPICS), None)
        text = " ".join(word for word in words if word.lower() not in ACTIVE_TOPICS)
        if not text and topic is None:
            return CommandPlan([
                "发关键词就能找旧闻，可以带上时间和主题：\n"
                "<code>/find 英伟达</code>\n<code>/find 上周 关税</code>\n<code>/find 芯片 finance</code>"])
        window, keywords = find_date_window(text, now_utc_ms())
        total, rows = await self._query.find_entries(
            keywords, topic=topic, since_ms=window.start_ms if window else None,
            until_ms=window.end_ms - 1 if window else None, limit=_PAGE_SIZE, offset=(page - 1) * _PAGE_SIZE)
        described = " · ".join(filter(None, [text, TOPIC_LABELS.get(topic) if topic else None]))
        if not rows:
            return CommandPlan([
                f"没有找到「{_esc(described, 80)}」。可以换个说法、放宽时间，或直接把问题发给我。"], in_place=page > 1)
        return self._result_page(text, topic, described, page=page, total=total, rows=rows)

    @staticmethod
    def _result_page(
        text: str, topic: str | None, described: str, *, page: int, total: int, rows: list[dict[str, Any]]
    ) -> CommandPlan:
        first = (page - 1) * _PAGE_SIZE + 1
        lines = [
            f"{number}. {format_html_link(str(row['title_zh'])[:100], row.get('url'))}\n"
            f"<i>{_day(row['published_at_ms'])} · {_esc(row.get('source_id'), 40)}</i>"
            for number, row in enumerate(rows, start=first)
        ]
        buttons: Buttons = [[
            Button(str(number), f"/entry {row['id']}") for number, row in enumerate(rows, start=first)]]

        def _to(label: str, target: int, wanted: str | None) -> Button:
            return Button(label, " ".join(filter(None, [f"/find p{target}", wanted, text])))

        pages = (total + _PAGE_SIZE - 1) // _PAGE_SIZE
        steps = [_to("‹ 上一页", page - 1, topic)] if page > 1 else []
        steps += [_to("下一页 ›", page + 1, topic)] if page < pages else []
        if topic is None:
            filters = [_to(TOPIC_LABELS[name], 1, name) for name in ACTIVE_TOPICS]
        else:
            filters = [_to("不限主题", 1, None)] if text else []
        buttons += [steps, *in_rows(filters, 2)]
        footer = f"第 {page}/{pages} 页，点编号看摘要" if pages > 1 else "点编号看摘要"
        if steps and not all(button.fits for button in steps):
            footer = f"还有更多结果；关键词太长，无法翻页，缩短后再查。{footer}"
        header = f"<b>「{_esc(described, 80)}」共 {total} 条</b>"
        return CommandPlan(
            split_telegram_html([*lines, f"<i>{footer}</i>"], header=header), buttons=buttons, in_place=True)

    async def entry(self, arg: str) -> CommandPlan:
        """Show the stored summary of one archive entry."""
        number = arg.strip().lstrip("#")
        entry = await self._query.get_entry_for_deep_ask(int(number)) if number.isdigit() else None
        if not entry:
            return CommandPlan(["没有找到这条记录。"])
        claims = "\n".join(f"• {_esc(claim, 200)}" for claim in (entry.get("key_claims") or [])[:5])
        meta = f"#{entry['id']} · {_day(entry['published_at_ms'])} · {entry.get('source_id') or ''}"
        blocks = [
            f"<b>{format_html_link(str(entry['title_zh']), entry.get('url'))}</b>",
            _esc(entry.get("summary_zh"), 1500),
            claims,
        ]
        row = [Button("展开分析", f"/ask #{entry['id']}")]
        reports = [other for other in await self._query.list_reports(entry["id"]) if other["id"] != entry["id"]]
        if reports:
            listed = "\n".join(
                f"• {format_html_link(str(other['title_zh'])[:80], other['url'])} "
                f"<i>{_esc(other['source_id'], 40)}{'，转载' if other['reprint_of'] else ''}</i>" for other in reports[:6])
            blocks.append(f"<b>同一事件的其他报道（{len(reports)}）</b>\n{listed}")
            row.append(Button("这条不是同一件事", f"/split {entry['id']}"))
        return CommandPlan(split_telegram_html(blocks, header=f"<i>{html.escape(meta)}</i>"), buttons=[row])

    async def split(self, arg: str) -> CommandPlan:
        """Undo a wrong merge."""
        done = arg.strip().isdigit() and await self._query.split_report(int(arg))
        return CommandPlan(["已分开，它现在是单独的一件事。" if done else "这条没有和别的报道合并在一起。"])
