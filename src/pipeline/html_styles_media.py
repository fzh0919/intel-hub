"""Print, phone, wide-screen, dark and language rules of the offline HTML edition (L4)."""

MEDIA_CSS = """\
@media print {
  :root, :root[data-theme="dark"], :root:not([data-theme]) {
    color-scheme: light; --paper: #fff; --ink: #000; --ink-2: #222; --ink-3: #444; --rule: #ccc; --accent: #8E2420;
  }
  .read-progress, .mast-tools, .rail-nav, .jump-line, .foot-actions, .more > summary, .skip-link { display: none !important; }
  .more::details-content { content-visibility: visible; display: block; }
  .shell { max-width: none; padding: 0; }
  .layout-grid { display: block; }
  .story h3, .sec-head, .kicker { break-after: avoid; }
  .ed-fig, .figs, blockquote, .story-photo { break-inside: avoid; }
}

.colophon {
  margin-top: 32px; padding-top: 12px; border-top: 2px solid var(--rule-ink);
  font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3);
  line-height: 1.7; display: flex; flex-wrap: wrap; justify-content: space-between;
  gap: 6px 20px;
}

@media (max-width: 390px) {
  .shell { padding: 12px 15px 52px; }
  .mast-title { font-size: 1.5rem; }
  .jump-line { gap: 2px 12px; font-size: 0.76rem; }
  .story h3 { font-size: 1.2rem; }
  .pos-list li { grid-template-columns: 4.6rem minmax(0, 1fr); gap: 0 10px; }
  .fig b { font-size: 1.2rem; }
}

@media (min-width: 768px) {
  .shell { max-width: 55rem; padding: 34px 32px 84px; }
  .mast-title { font-size: 2.15rem; }
  .layout-grid {
    display: grid;
    grid-template-columns: 12rem minmax(0, 34rem);
    column-gap: 44px;
    align-items: start;
    margin-top: 22px;
  }
  .jump-line { display: none; }
  .rail-nav {
    display: block; position: sticky; top: 24px;
    max-height: calc(100vh - 48px); overflow-y: auto; padding-right: 12px;
    font-family: var(--font-ui); font-size: 0.75rem; line-height: 1.48;
  }
  .rail-group { margin-bottom: 15px; }
  .rail-sec {
    font-weight: 700; color: var(--ink); letter-spacing: 0.05em;
    padding-bottom: 4px; margin-bottom: 5px; border-bottom: 1px solid var(--rule-ink);
  }
  .rail-link {
    display: grid; grid-template-columns: 2rem 1fr; gap: 4px;
    text-decoration: none; color: var(--ink-3); padding: 4px 0 4px 6px;
    border-left: 2px solid transparent;
  }
  .rail-link:hover { color: var(--ink); }
  .rail-link.active { color: var(--ink); font-weight: 600; border-left-color: var(--accent); }
  .rail-link i { font-style: normal; font-family: var(--mono); color: var(--accent); font-size: 0.75rem; }
  .main-col .topic-sec:first-of-type { margin-top: 0; }
  .story h3 { font-size: 1.65rem; }
  .morning-story h3 { font-size: 1.25rem; }
  .fig b { font-size: 1.75rem; }
  .pos-list li { grid-template-columns: 7rem minmax(0, 1fr); gap: 0 20px; }
  .cas-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr)); gap: 18px; }
  .cas-list li { border-bottom: 0; border-top: 2px solid var(--rule-ink); padding: 9px 0 0; }
  .cas-list li.inferred { border-top: 2px dashed var(--rule-strong); }
  .cas-list p { padding-left: 0; }
}
.story-photo { margin: 14px 0 20px; }
.story-photo img { display: block; width: 100%; height: auto; border: 1px solid var(--rule); background: var(--paper-2); }
:root[data-theme="dark"] .story-photo img { filter: brightness(0.88); }
.story-photo figcaption { margin-top: 8px; padding: 1px 0 1px 10px; border-left: 2px solid var(--accent); font-family: var(--font-ui); font-size: 0.75rem; line-height: 1.52; color: var(--ink-3); } .photo-credit { display: block; margin-top: 2px; font-size: 0.75rem; }
.brief-group-head{margin:18px 0 6px;padding-top:10px;border-top:1px solid var(--rule-strong);font-family:var(--font-ui);font-size: 0.75rem;font-weight:700;letter-spacing:.06em;color:var(--ink-3)}
.topic-sec .brief-group-head + .brief-story{border-top:0}
.brief-story{padding:13px 0 15px;border-top:1px dashed var(--rule)}
.brief-story h3{font-size:1.02rem;margin:.15em 0 .35em}
.kicker-brief{font-size: 0.75rem;color:var(--ink-3);border:1px solid var(--rule-strong);padding:0 5px}
.rail-link.is-brief{font-size: 0.75rem}
@media (min-width: 768px) { .brief-story h3 { font-size: 1.08rem; } }
:root[data-lang="zh"] .lang-en,
:root[data-lang="en"] .lang-zh { display: none !important; }
:root[data-lang="en"] {
  --font-display: "Iowan Old Style", Georgia, "Palatino Linotype", "Times New Roman", serif;
  --font-body: "Iowan Old Style", Georgia, "Palatino Linotype", "Times New Roman", serif;
}
:root[data-lang="en"] body { line-height: 1.62; }
:root[data-lang="en"] .deck { line-height: 1.58; }
:root[data-lang="en"] .pos-list li { grid-template-columns: 6.5rem minmax(0, 1fr); }
@media (min-width: 768px) {
  :root[data-lang="en"] .pos-list li { grid-template-columns: 8.5rem minmax(0, 1fr); }
}
.tool-btn svg { width: 13px; height: 13px; margin-right: 4px; flex-shrink: 0; stroke: currentColor; fill: none; stroke-width: 1.6; }
.lang-fallback-note { margin: 0 0 10px; font-family: var(--font-ui); font-size: 0.75rem; font-style: italic; color: var(--ink-3); }
"""
