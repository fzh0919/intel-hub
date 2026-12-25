"""The page every HTML edition is printed on: masthead, reading tools, contents and footer (L4)."""

from __future__ import annotations

from src.pipeline.html_blocks import _esc
from src.pipeline.html_i18n import Loc
from src.pipeline.html_script import EDITORIAL_JS, THEME_JS
from src.pipeline.html_styles import EDITORIAL_CSS


def expand_button(loc: Loc) -> str:
    """The button that opens or closes every story at once."""
    return f'<button type="button" class="expand-all" aria-pressed="false">{loc.ui("全部展开", "Expand all")}</button>'


def page(*, loc: Loc, title: tuple[str, str], brand: tuple[str, str], heading: tuple[str, str], note: str, lead: str,
         nav: str, rail: str, main: str, colophon: str, font_css: str) -> str:
    """Return a complete offline document; text pairs are Chinese and English, the other parts are finished HTML."""
    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-accent="oxblood" data-font="sm"{loc.html_attrs(*title)}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{_esc(title[0])}</title>
<style>{font_css}
{EDITORIAL_CSS}</style>
<script>{THEME_JS}</script>
</head>
<body>
<a class="skip-link" href="#main">{loc.ui("跳到正文", "Skip to stories")}</a>
<div class="read-progress" id="read-progress" aria-hidden="true"></div>
<div class="shell">
<header class="mast">
  <div class="mast-bar">
    <span class="mast-brand">{loc.ui(*brand)}</span>
    <div class="mast-tools" role="group"{loc.attr("aria-label", "阅读设置", "Reading settings")}>
      <button type="button" class="tool-btn" id="btn-accent"{loc.attr("title", "切换主强调色（朱砂 / 墨蓝）", "Switch accent colour")}>{loc.ui("墨蓝", "Navy")}</button>
      <span class="tool-sep" aria-hidden="true">/</span>
      <button type="button" class="tool-btn" id="btn-font"{loc.attr("title", "切换字号", "Change text size")}>{loc.ui("字·小", "A-")}</button>
      <span class="tool-sep" aria-hidden="true">/</span>
      <button type="button" class="tool-btn" id="btn-theme"{loc.attr("title", "切换暖纸白 / 夜间", "Switch light / dark")}>{loc.ui("夜间", "Dark")}</button>{loc.lang_button()}
    </div>
  </div>
  <h1 class="mast-title">{loc.ui(*heading)}</h1>
  <div class="mast-sub">{note}</div>
</header>
{lead}
{nav}
<div class="layout-grid">
<aside class="rail-nav"{loc.attr("aria-label", "本期目录", "In this issue")}>{rail}</aside>
<main class="main-col" id="main">{main}</main>
</div>
<footer class="colophon">{colophon}</footer>
</div>
<script>{EDITORIAL_JS}</script>
</body>
</html>"""
