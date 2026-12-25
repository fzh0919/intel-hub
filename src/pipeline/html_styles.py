"""Print-editorial CSS of the offline HTML edition (L4).

Zero cards, zero shadows, zero radius (except timeline dots), three hairline
weights. Everything here is inlined into the offline single-file document; no
external stylesheet, script or webfont is referenced.
"""

EDITORIAL_CSS = """
:root {
  color-scheme: light;
  --paper: #FAF6F0;
  --paper-2: #F2ECE1;
  --ink: #141210;
  --ink-2: #38322B;
  --ink-3: #645B50;
  --rule: #DDD4C4;
  --rule-strong: #9C917F;
  --rule-ink: #141210;
  --accent: #8E2420;
  --up: #196B45;
  --down: #A82820;
  --mono: ui-monospace, "SFMono-Regular", Consolas, monospace;
  --body-rem: 1rem;
}
:root[data-accent="navy"] { --accent: #1F4E6B; }
:root[data-theme="dark"] {
  color-scheme: dark;
  --paper: #151310;
  --paper-2: #1D1A16;
  --ink: #EFE9DC;
  --ink-2: #CBC3B4;
  --ink-3: #968D7E;
  --rule: #2F2A22;
  --rule-strong: #5E5649;
  --rule-ink: #EFE9DC;
  --accent: #D67C72;
  --up: #5FBF8A;
  --down: #E57A6E;
}
@media (prefers-color-scheme: dark) {
:root:not([data-theme]) {
  color-scheme: dark;
  --paper: #151310;
  --paper-2: #1D1A16;
  --ink: #EFE9DC;
  --ink-2: #CBC3B4;
  --ink-3: #968D7E;
  --rule: #2F2A22;
  --rule-strong: #5E5649;
  --rule-ink: #EFE9DC;
  --accent: #D67C72;
  --up: #5FBF8A;
  --down: #E57A6E;
}
:root:not([data-theme])[data-accent="navy"] { --accent: #8DB4CE; }
}
:root[data-theme="dark"][data-accent="navy"] { --accent: #8DB4CE; }
:root[data-font="md"] { --body-rem: 1.09375rem; }
:root[data-font="lg"] { --body-rem: 1.1875rem; }

* { box-sizing: border-box; }
html { scroll-behavior: smooth; -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  background: var(--paper);
  color: var(--ink-2);
  font-family: var(--font-body);
  font-size: var(--body-rem);
  line-height: 1.78;
  font-variant-numeric: tabular-nums;
  text-rendering: optimizeLegibility;
}

.read-progress {
  position: fixed; top: 0; left: 0; height: 2px; width: 0%;
  background: var(--accent); z-index: 60; pointer-events: none;
}

.shell { max-width: 41rem; margin: 0 auto; padding: 16px 20px 64px; }

/* Works-in-Progress architectural masthead */
.mast {
  border-top: 2px solid var(--rule-ink);
  border-bottom: 1px solid var(--rule-ink);
  padding: 10px 0 12px;
}
.mast-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3);
  border-bottom: 1px solid var(--rule); padding-bottom: 4px; margin-bottom: 10px;
}
.mast-brand { font-weight: 700; letter-spacing: 0.12em; color: var(--accent); }
.mast-tools { display: flex; align-items: center; gap: 2px; }
.tool-btn {
  appearance: none; border: 0; background: transparent; color: var(--ink-3);
  font-family: var(--font-ui); font-size: 0.75rem; padding: 0 7px;
  min-height: 44px; min-width: 40px; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center;
}
.tool-btn:hover { color: var(--ink); }
.tool-sep { color: var(--rule-strong); font-size: 0.75rem; user-select: none; }
.mast-title {
  margin: 0 0 6px; font-family: var(--font-display); font-size: 1.75rem;
  font-weight: 600; line-height: 1.2; color: var(--ink); letter-spacing: 0;
}
.mast-sub {
  display: flex; flex-wrap: wrap; gap: 4px 14px; font-family: var(--font-ui);
  font-size: 0.76rem; color: var(--ink-3); align-items: center;
}
.mast-sub a { color: var(--accent); min-height: 44px; display: inline-flex; align-items: center; }

/* Front-page Top-3 lead highlights */
.brief-lead { padding: 14px 0 12px; border-bottom: 1px solid var(--rule); }
.lead-kicker {
  margin: 0 0 8px; font-family: var(--font-ui); font-size: 0.75rem;
  font-weight: 700; letter-spacing: 0.08em; color: var(--accent);
}
.lead-list { list-style: none; margin: 0; padding: 0; }
.lead-list li { padding: 5px 0; border-top: 1px solid var(--rule); }
.lead-list li:first-child { border-top: 0; padding-top: 0; }
.lead-list a {
  display: grid; grid-template-columns: 2.2rem 1fr; gap: 6px; align-items: baseline;
  text-decoration: none; color: var(--ink); font-size: 0.94rem; line-height: 1.5; min-height: 44px;
}
.lead-list b { display: block; font-weight: 600; }
.lead-text { display: block; margin-top: 2px; font-size: 0.875rem; color: var(--ink-3); }
.lead-list a:hover { color: var(--accent); }
.lead-no { font-family: var(--mono); font-size: 0.75rem; font-weight: 700; color: var(--accent); }

/* Plain-text section jump line (non-sticky, single row on mobile) */
.jump-line {
  display: flex; flex-wrap: wrap; align-items: center; gap: 2px 16px;
  padding: 6px 0; border-bottom: 1px solid var(--rule-ink);
  font-family: var(--font-ui); font-size: 0.8rem;
}
.jump-line a {
  color: var(--ink-2); text-decoration: none; padding: 6px 0; min-height: 44px;
  display: inline-flex; align-items: center;
}
.jump-line a:hover { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.jump-line .j-cnt { color: var(--ink-3); font-size: 0.75rem; margin-left: 3px; }

.rail-nav { display: none; }

/* Section head */
.topic-sec { margin-top: 32px; }
.topic-sec:first-of-type { margin-top: 22px; }
.sec-head {
  display: flex; align-items: baseline; justify-content: space-between;
  border-top: 2px solid var(--rule-ink); padding: 9px 0 6px; margin-bottom: 6px;
}
.sec-head h2 {
  margin: 0; font-family: var(--font-display); font-size: 1.25rem;
  font-weight: 600; color: var(--ink); letter-spacing: 0;
}
.sec-head span { font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3); }

/* Story article: zero cards, Quanta-inspired kicker & deck */
.story { padding: 22px 0 26px; border-top: 1px solid var(--rule); scroll-margin-top: 18px; }
.topic-sec .story:first-of-type { border-top: 1px solid var(--rule-strong); padding-top: 18px; }

.kicker {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 8px; font-family: var(--font-ui); font-size: 0.75rem;
  color: var(--ink-3); line-height: 1.3;
}
.code { font-family: var(--mono); font-size: 0.8rem; font-weight: 700; color: var(--accent); }
.kicker-prior { color: var(--ink-3); }
.kicker-flag { color: var(--accent); font-weight: 600; }

.story h3 {
  margin: 0 0 10px; font-family: var(--font-display); font-size: 1.35rem;
  font-weight: 600; line-height: 1.35; color: var(--ink); letter-spacing: 0;
  text-wrap: pretty;
}
.morning-story h3 { font-size: 1.15rem; line-height: 1.4; margin-bottom: 9px; }

/* Quanta-inspired light standfirst with a short 36px accent tick */
.deck {
  position: relative; margin: 12px 0 18px; padding-top: 10px;
  font-size: 0.96rem; line-height: 1.72; color: var(--ink-2); opacity: 0.88;
}
.deck::before {
  content: ""; position: absolute; top: 0; left: 0; width: 36px; height: 2px;
  background: var(--accent);
}

/* Key figures: 3-column hairline strip with display serif numbers */
.figs-wrap { margin: 18px 0 22px; }
.figs {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(0, 1fr));
  border-top: 1px solid var(--rule-ink); border-bottom: 1px solid var(--rule);
  padding: 12px 0 11px;
}
.fig { padding: 0 10px; min-width: 0; }
.fig:first-child { padding-left: 0; }
.fig + .fig { border-left: 1px solid var(--rule); }
.fig b {
  display: block; font-family: var(--font-display); font-size: 1.4rem;
  font-weight: 600; line-height: 1.15; color: var(--ink); white-space: nowrap;
}
.fig b small {
  font-family: var(--font-ui); font-size: 0.75rem; font-weight: 400;
  color: var(--ink-3); margin-left: 2px;
}
.fig.up b { color: var(--up); }
.fig.down b { color: var(--down); }
.fig span {
  display: block; margin-top: 5px; font-family: var(--font-ui);
  font-size: 0.75rem; line-height: 1.45; color: var(--ink-3);
}
.fig-note { margin: 6px 0 0; font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3); }

/* Editorial figures */
.ed-fig {
  margin: 22px 0 24px; padding: 13px 0 11px;
  border-top: 1px solid var(--rule-ink); border-bottom: 1px solid var(--rule);
}
.ed-fig h4 {
  margin: 0 0 3px; font-family: var(--font-display); font-size: 0.96rem;
  font-weight: 600; color: var(--ink); line-height: 1.4;
}
.fig-sub { margin: 0 0 12px; font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3); }
.ed-fig figcaption {
  margin-top: 9px; font-family: var(--font-ui); font-size: 0.75rem;
  color: var(--ink-3); line-height: 1.5;
}

.prop-bar { position: relative; display: flex; height: 13px; margin: 8px 0 7px; }
.prop-bar.has-mark { margin-top: 24px; }
.prop-bar i { display: block; height: 100%; }
.seg-solid { background: var(--accent); }
.seg-hatch {
  background: repeating-linear-gradient(135deg, var(--accent) 0 2px, transparent 2px 5px);
  outline: 1px solid var(--accent); outline-offset: -1px;
}
.seg-muted { background: var(--rule); }
.bar-mark { position: absolute; top: -5px; bottom: -5px; width: 1px; background: var(--ink); }
.bar-mark em {
  position: absolute; bottom: 100%; left: 50%; transform: translateX(-50%);
  white-space: nowrap; font-style: normal; font-family: var(--font-ui);
  font-size: 0.75rem; font-weight: 700; color: var(--ink); padding-bottom: 3px;
}
.prop-labs { display: flex; gap: 6px; font-family: var(--font-ui); font-size: 0.75rem; line-height: 1.4; color: var(--ink-3); }
.prop-labs b { display: block; font-family: var(--font-display); font-size: 0.9rem; color: var(--ink); font-weight: 600; }

/* Editorial blocks */
.ed-block { margin: 22px 0; }
.block-head {
  margin: 0 0 8px; padding-bottom: 5px; border-bottom: 1px solid var(--rule-ink);
  font-family: var(--font-ui); font-size: 0.76rem; font-weight: 700;
  letter-spacing: 0.06em; color: var(--ink);
}

.pos-list { list-style: none; margin: 0; padding: 0; }
.pos-list li {
  display: grid; grid-template-columns: 5.5rem minmax(0, 1fr); gap: 0 14px;
  padding: 10px 0; border-bottom: 1px solid var(--rule);
  font-size: 0.88rem; line-height: 1.68;
}
.pos-who b { display: block; font-family: var(--font-ui); font-size: 0.82rem; font-weight: 700; color: var(--ink); line-height: 1.45; }
.pos-who em { display: block; font-style: normal; font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3); margin-top: 2px; }
.pos-what { color: var(--ink-2); }
.pos-gap .pos-who b, .pos-gap .pos-what { color: var(--ink); font-weight: 600; }

.tl-list {
  list-style: none; margin: 10px 0 0; padding: 0 0 0 16px;
  border-left: 1px solid var(--rule-strong);
}
.tl-list li { position: relative; padding: 0 0 12px; }
.tl-list li:last-child { padding-bottom: 0; }
.tl-list li::before {
  content: ""; position: absolute; left: -20px; top: 0.45em;
  width: 7px; height: 7px; border-radius: 50%; background: var(--ink);
}
.tl-list li.upcoming::before { background: var(--paper); border: 1.5px solid var(--accent); }
.tl-list time { display: block; font-family: var(--font-ui); font-size: 0.75rem; color: var(--ink-3); font-weight: 600; }
.tl-list li.upcoming time { color: var(--accent); }
.tl-list p { margin: 2px 0 0; font-size: 0.88rem; line-height: 1.68; color: var(--ink-2); }

.cas-list { list-style: none; margin: 8px 0 0; padding: 0; }
.cas-list li { padding: 9px 0; border-bottom: 1px solid var(--rule); }
.cas-list li.inferred { border-bottom-style: dashed; }
.cas-no { display: block; font-family: var(--font-ui); font-size: 0.75rem; font-weight: 700; color: var(--accent); margin-bottom: 3px; }
.cas-list li.inferred .cas-no { color: var(--ink-3); }
.cas-list p { margin: 0; padding-left: 1.1em; font-size: 0.88rem; line-height: 1.68; color: var(--ink-2); }

/* Narrative prose */
.prose p { margin: 0 0 0.95em; }
.prose p:last-child { margin-bottom: 0; }
.prose-kicker {
  margin: 20px 0 8px; font-family: var(--font-ui); font-size: 0.76rem;
  font-weight: 700; letter-spacing: 0.06em; color: var(--ink);
  padding-bottom: 4px; border-bottom: 1px solid var(--rule);
}

/* Community voices */
.comm-block blockquote {
  margin: 0 0 9px; padding: 0 0 0 13px; border-left: 1px solid var(--rule-strong);
  font-size: 0.88rem; line-height: 1.7; color: var(--ink-2);
}
.comm-block blockquote:last-child { margin-bottom: 0; }

/* Story footer: Rest of World accent-tinted link underlines */
.story-foot {
  margin-top: 18px; padding-top: 9px; border-top: 1px solid var(--rule);
  display: flex; align-items: baseline; justify-content: space-between; gap: 6px 16px;
  flex-wrap: wrap; font-family: var(--font-ui); font-size: 0.75rem;
  color: var(--ink-3); line-height: 1.65;
}
.foot-meta { display: flex; flex-direction: column; gap: 2px; }
.story-foot a {
  color: var(--ink-2); text-decoration: underline;
  text-decoration-color: var(--accent); text-underline-offset: 3px;
}
.story-foot a:hover { color: var(--accent); }
.foot-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0 18px; width: 100%; }
.story-foot .foot-meta a { display: inline-block; padding: 4px 0; }
.story-foot .foot-actions a, .ask-copy {
  display: inline-flex; align-items: center; min-height: 44px; min-width: 44px; text-decoration: none;
}
.story-foot .ask-link { color: var(--accent); font-weight: 700; }
.ask-copy {
  appearance: none; border: 0; background: transparent; color: var(--ink-3); padding: 0;
  font-family: var(--font-ui); font-size: inherit; cursor: pointer;
}
.ask-copy:hover { color: var(--accent); }
.ask-copy.copied { color: var(--up); }
.story-steps { display: flex; gap: 18px; margin-left: auto; }

/* Short view that opens into the full story */
.story-lead { margin: 0 0 4px; }
.more > summary {
  display: inline-flex; align-items: center; min-height: 44px; cursor: pointer; list-style: none;
  font-family: var(--font-ui); font-size: 0.85rem; font-weight: 700; color: var(--accent);
}
.more > summary::-webkit-details-marker { display: none; }
.more > summary::after { content: "+"; margin-left: 8px; font-family: var(--mono); }
.more[open] > summary::after { content: "−"; }
.more-close, .more[open] .more-open { display: none; }
.more[open] .more-close { display: inline; }
.story:has(.more[open]) .story-lead { display: none; }

/* Weekly review */
.week-call { margin: 14px 0 0; padding-left: 12px; border-left: 2px solid var(--accent); }
.week-call b { margin-right: 10px; color: var(--accent); }
.kicker .verdict-wrong { color: var(--accent); border-color: var(--accent); }
.kicker .verdict-right { color: var(--up); border-color: var(--up); }

/* Reachable and visible from the keyboard */
.skip-link { position: absolute; left: -999px; top: 0; background: var(--paper); color: var(--accent); padding: 12px; z-index: 70; }
.skip-link:focus { left: 8px; }
a:focus-visible, button:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.expand-all {
  appearance: none; border: 0; background: transparent; margin-left: auto; padding: 0; min-height: 44px; min-width: 44px;
  font-family: var(--font-ui); font-size: inherit; font-weight: 700; color: var(--accent); cursor: pointer;
}
.rail-nav .expand-all { display: block; margin: 0 0 8px; }
@media (prefers-reduced-motion: reduce) { html { scroll-behavior: auto; } }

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
