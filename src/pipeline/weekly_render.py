"""Renders the weekly review as Markdown, Telegram messages and an offline page (L4)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from src.common.topics import TOPIC_LABELS
from src.pipeline.briefing_html import format_html_link, split_telegram_html
from src.pipeline.html_blocks import _esc, safe_http_url, source_label_from_url
from src.pipeline.html_i18n import Loc
from src.pipeline.html_page import page

VERDICTS = {"right": "说对了", "wrong": "说错了", "open": "还没有结果"}
SECTIONS = (("changed", "本周变了什么"), ("threads", "三条主线"), ("checks", "我上周说错了什么"), ("outlook", "下周看什么"))
_ZH = Loc()


def verdict_line(review: dict[str, Any]) -> str:
    """Sum up how last week's statements did, or say that there was nothing to check."""
    checks = review.get("checks") or []
    if not checks:
        return "上周没有可以核对的判断，下周开始对账。"
    count = {key: sum(row["verdict"] == key for row in checks) for key in VERDICTS}
    return f"核对了 {len(checks)} 条：说对 {count['right']} 条，说错 {count['wrong']} 条，{count['open']} 条还没有结果。"


def _due(row: dict[str, Any]) -> str:
    return f"（{row['by']}）" if row.get("by") else ""


def _refs(sources: Sequence[dict[str, Any]]) -> str:
    return " · ".join(source["label"] for source in sources)


def render_markdown(week_key: str, review: dict[str, Any]) -> str:
    """Render the archive copy, which /weekly and the search read as well."""
    lines = [f"# Intel Hub 周报 {week_key}", "", f"**{review['headline']}**", "", "## 本周变了什么", ""]
    lines += [f"- {row['text']} 〔{_refs(row['sources'])}〕" for row in review["changed"]]
    lines += ["", "## 三条主线", ""]
    for index, row in enumerate(review["threads"], start=1):
        lines += [f"### {index}. {row['title']}", "", row["story"], ""]
        if row["judgement"]:
            lines += [f"**判断**：{row['judgement']}", ""]
        lines += [f"来源：{_refs(row['sources'])}", ""]
    lines += ["## 我上周说错了什么", "", verdict_line(review), ""]
    lines += [f"- {VERDICTS[row['verdict']]}：{row['text']}{'——' + row['note'] if row['note'] else ''}" for row in review["checks"]]
    lines += ["", "## 下周看什么", ""]
    lines += [f"- {row['text']}{_due(row)}" for row in review["outlook"]]
    return "\n".join(lines) + "\n"


def _telegram_refs(sources: Sequence[dict[str, Any]]) -> str:
    return " · ".join(
        f"<code>{_esc(source['label'])}</code>" if source.get("code") else format_html_link(source["label"], source.get("url"))
        for source in sources)


def render_telegram(week_key: str, review: dict[str, Any], *, has_page: bool) -> list[str]:
    """Render the messages; long parts are folded until they are tapped."""
    blocks = [f"<b>{_esc(review['headline'])}</b>"]
    if review["changed"]:
        blocks.append("<b>本周变了什么</b>\n" + "\n".join(f"• {_esc(row['text'])}" for row in review["changed"]))
    if review["threads"]:
        blocks.append("<b>三条主线</b>")
    for index, row in enumerate(review["threads"], start=1):
        judgement = f"\n<b>判断：</b>{_esc(row['judgement'])}" if row["judgement"] else ""
        blocks.append(
            f"<b>{index}. {_esc(row['title'])}</b>\n<blockquote expandable>{_esc(row['story'])}</blockquote>"
            f"{judgement}\n<i>来源：</i>{_telegram_refs(row['sources'])}")
    wrong = [row for row in review["checks"] if row["verdict"] == "wrong"]
    blocks.append("\n".join([
        "<b>我上周说错了什么</b>", _esc(verdict_line(review)),
        *(f"✗ {_esc(row['text'])}\n   实际：{_esc(row['note'])}" for row in wrong)]))
    if review["outlook"]:
        blocks.append("<b>下周看什么</b>\n" + "\n".join(f"• {_esc(row['text'])}{_esc(_due(row))}" for row in review["outlook"]))
    if has_page:
        blocks.append("<i>完整对账和来源链接见附件。</i>")
    return split_telegram_html(blocks, header=f"<b>Intel Hub 周报 · {_esc(week_key)}</b>")


def _link(label: str, url: str | None) -> str:
    text = _esc(label)
    return f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">{text}</a>' if url else text


def _week_range(week_key: str) -> str:
    try:
        year, week = week_key.split("-W")
        days = [date.fromisocalendar(int(year), int(week), day) for day in (1, 7)]
    except ValueError:
        return week_key
    return f"{days[0].month}-{days[0].day:02d} 至 {days[1].month}-{days[1].day:02d}"


def _page_refs(sources: Sequence[dict[str, Any]], bot_username: str) -> str:
    links: list[str] = []
    for source in sources:
        label, url = str(source["label"]), safe_http_url(source.get("url"))
        if not source.get("code"):
            links.append(_link(label, url))
            continue
        ask = f"https://t.me/{bot_username}?start={source['run_key']}_{source['code']}" if bot_username else None
        links += [_link(label, ask), _link(source_label_from_url(url, ""), url) if url else ""]
    return f'<footer class="story-foot"><div class="foot-meta"><span>来源：{" · ".join(filter(None, links))}</span></div></footer>' if sources else ""


def _article(body: str, anchor: str = "") -> str:
    identity = f' id="{anchor}"' if anchor else ""
    return f'<article class="story brief-story"{identity}>{body}</article>'


def _thread(index: int, row: dict[str, Any], bot_username: str) -> str:
    topic = TOPIC_LABELS.get(row["topic"], row["topic"])
    prose = "".join(f"<p>{_esc(part)}</p>" for part in row["story"].split("\n") if part.strip())
    judgement = f'<p class="week-call"><b>判断</b>{_esc(row["judgement"])}</p>' if row["judgement"] else ""
    return (f'<article class="story" id="story-T{index}"><div class="kicker"><span class="code">{index:02d}</span>'
            f'<span class="kicker-brief">{_esc(topic)}</span></div><h3>{_esc(row["title"])}</h3>'
            f'<div class="prose">{prose}</div>{judgement}{_page_refs(row["sources"], bot_username)}</article>')


def _check(row: dict[str, Any], bot_username: str) -> str:
    note = f"<p>{_esc(row['note'])}</p>" if row["note"] else ""
    return _article(
        f'<div class="kicker"><span class="kicker-brief verdict-{row["verdict"]}">{VERDICTS[row["verdict"]]}</span></div>'
        f'<div class="prose"><p><b>{_esc(row["text"])}</b></p>{note}</div>{_page_refs(row["sources"], bot_username)}')


def render_page(week_key: str, review: dict[str, Any], *, font_css: str, bot_username: str, item_count: int) -> str:
    """Render the review on the same page as the daily editions."""
    parts = {
        "changed": [_article(f'<div class="prose"><p>{_esc(row["text"])}</p></div>{_page_refs(row["sources"], bot_username)}')
                    for row in review["changed"]],
        "threads": [_thread(index, row, bot_username) for index, row in enumerate(review["threads"], start=1)],
        "checks": [f'<p class="lead-text">{verdict_line(review)}</p>', *(_check(row, bot_username) for row in review["checks"])],
        "outlook": [_article(f'<div class="prose"><p>{_esc(row["text"])}{_esc(_due(row))}</p></div>') for row in review["outlook"]],
    }
    shown = [(key, title) for key, title in SECTIONS if parts[key]]
    main = "".join(
        f'<section class="topic-sec" id="sec-{key}"><div class="sec-head"><h2>{title}</h2><span></span></div>'
        f'{"".join(parts[key])}</section>' for key, title in shown)
    links = "".join(f'<a href="#sec-{key}">{title}</a>' for key, title in shown)
    rail = '<div class="rail-group"><div class="rail-sec">三条主线</div>' + "".join(
        f'<a class="rail-link" href="#story-T{index}"><i>{index:02d}</i><span>{_esc(row["title"])}</span></a>'
        for index, row in enumerate(review["threads"], start=1)) + "</div>"
    lead = f'<section class="brief-lead"><p class="deck">{_esc(review["headline"])}</p></section>'
    name = (f"Intel Hub 周报 · {week_key}",) * 2
    return page(
        loc=_ZH, title=name, brand=("INTEL HUB · 周报",) * 2, heading=(f"{week_key.replace('-W', ' 年第 ')} 周",) * 2,
        note=f"<span>{_week_range(week_key)}</span>", lead=lead, nav=f'<nav class="jump-line" aria-label="板块跳转">{links}</nav>',
        rail=rail, main=main, font_css=font_css, colophon=f"<span>本周 {item_count} 条高分记录</span><span>{week_key}</span>")
