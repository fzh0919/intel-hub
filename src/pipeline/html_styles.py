"""Locked Refined B2 print-editorial CSS and vanilla JS for HTML briefings (L4).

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
  --body-rem: 0.9375rem;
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
:root[data-theme="dark"][data-accent="navy"] { --accent: #8DB4CE; }
:root[data-font="md"] { --body-rem: 1.03125rem; }
:root[data-font="lg"] { --body-rem: 1.15625rem; }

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
  font-family: var(--font-ui); font-size: 0.72rem; color: var(--ink-3);
  border-bottom: 1px solid var(--rule); padding-bottom: 4px; margin-bottom: 10px;
}
.mast-brand { font-weight: 700; letter-spacing: 0.12em; color: var(--accent); }
.mast-tools { display: flex; align-items: center; gap: 2px; }
.tool-btn {
  appearance: none; border: 0; background: transparent; color: var(--ink-3);
  font-family: var(--font-ui); font-size: 0.75rem; padding: 0 7px;
  min-height: 38px; min-width: 34px; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center;
}
.tool-btn:hover, .tool-btn:focus-visible { color: var(--ink); outline: none; }
.tool-sep { color: var(--rule-strong); font-size: 0.7rem; user-select: none; }
.mast-title {
  margin: 0 0 6px; font-family: var(--font-display); font-size: 1.75rem;
  font-weight: 600; line-height: 1.2; color: var(--ink); letter-spacing: 0;
}
.mast-sub {
  display: flex; flex-wrap: wrap; gap: 4px 14px; font-family: var(--font-ui);
  font-size: 0.76rem; color: var(--ink-3);
}

/* Front-page Top-3 lead highlights */
.brief-lead { padding: 14px 0 12px; border-bottom: 1px solid var(--rule); }
.lead-kicker {
  margin: 0 0 8px; font-family: var(--font-ui); font-size: 0.72rem;
  font-weight: 700; letter-spacing: 0.08em; color: var(--accent);
}
.lead-list { list-style: none; margin: 0; padding: 0; }
.lead-list li { padding: 5px 0; border-top: 1px solid var(--rule); }
.lead-list li:first-child { border-top: 0; padding-top: 0; }
.lead-list a {
  display: grid; grid-template-columns: 2.2rem 1fr; gap: 6px; align-items: baseline;
  text-decoration: none; color: var(--ink); font-size: 0.88rem; line-height: 1.5;
}
.lead-list a:hover { color: var(--accent); }
.lead-no { font-family: var(--mono); font-size: 0.72rem; font-weight: 700; color: var(--accent); }

/* Plain-text section jump line (non-sticky, single row on mobile) */
.jump-line {
  display: flex; flex-wrap: wrap; align-items: center; gap: 2px 16px;
  padding: 6px 0; border-bottom: 1px solid var(--rule-ink);
  font-family: var(--font-ui); font-size: 0.8rem;
}
.jump-line a {
  color: var(--ink-2); text-decoration: none; padding: 6px 0; min-height: 36px;
  display: inline-flex; align-items: center;
}
.jump-line a:hover { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.jump-line .j-cnt { color: var(--ink-3); font-size: 0.72rem; margin-left: 3px; }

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
.sec-head span { font-family: var(--font-ui); font-size: 0.74rem; color: var(--ink-3); }

/* Story article: zero cards, Quanta-inspired kicker & deck */
.story { padding: 22px 0 26px; border-top: 1px solid var(--rule); scroll-margin-top: 18px; }
.topic-sec .story:first-of-type { border-top: 1px solid var(--rule-strong); padding-top: 18px; }

.kicker {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-bottom: 8px; font-family: var(--font-ui); font-size: 0.74rem;
  color: var(--ink-3); line-height: 1.3;
}
.code-tap {
  appearance: none; border: 0; background: transparent; padding: 6px 0; margin: -6px 0;
  font-family: var(--mono); font-size: 0.76rem; font-weight: 700; color: var(--accent);
  cursor: pointer; min-height: 36px; display: inline-flex; align-items: center;
}
.code-tap.copied { color: var(--up); }
.kicker-topic {
  font-weight: 600; color: var(--ink-2);
  padding-bottom: 2px; border-bottom: 1.5px solid var(--accent);
}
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
  font-family: var(--font-ui); font-size: 0.72rem; font-weight: 400;
  color: var(--ink-3); margin-left: 2px;
}
.fig.up b { color: var(--up); }
.fig.down b { color: var(--down); }
.fig span {
  display: block; margin-top: 5px; font-family: var(--font-ui);
  font-size: 0.72rem; line-height: 1.45; color: var(--ink-3);
}
.fig-note { margin: 6px 0 0; font-family: var(--font-ui); font-size: 0.72rem; color: var(--ink-3); }

/* Editorial figures */
.ed-fig {
  margin: 22px 0 24px; padding: 13px 0 11px;
  border-top: 1px solid var(--rule-ink); border-bottom: 1px solid var(--rule);
}
.ed-fig h4 {
  margin: 0 0 3px; font-family: var(--font-display); font-size: 0.96rem;
  font-weight: 600; color: var(--ink); line-height: 1.4;
}
.fig-sub { margin: 0 0 12px; font-family: var(--font-ui); font-size: 0.74rem; color: var(--ink-3); }
.ed-fig figcaption {
  margin-top: 9px; font-family: var(--font-ui); font-size: 0.72rem;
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
  font-size: 0.72rem; font-weight: 700; color: var(--ink); padding-bottom: 3px;
}
.prop-labs { display: flex; gap: 6px; font-family: var(--font-ui); font-size: 0.72rem; line-height: 1.4; color: var(--ink-3); }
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
.pos-who em { display: block; font-style: normal; font-family: var(--font-ui); font-size: 0.72rem; color: var(--ink-3); margin-top: 2px; }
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
.tl-list time { display: block; font-family: var(--font-ui); font-size: 0.72rem; color: var(--ink-3); font-weight: 600; }
.tl-list li.upcoming time { color: var(--accent); }
.tl-list p { margin: 2px 0 0; font-size: 0.88rem; line-height: 1.68; color: var(--ink-2); }

.cas-list { list-style: none; margin: 8px 0 0; padding: 0; }
.cas-list li { padding: 9px 0; border-bottom: 1px solid var(--rule); }
.cas-list li.inferred { border-bottom-style: dashed; }
.cas-no { display: block; font-family: var(--font-ui); font-size: 0.74rem; font-weight: 700; color: var(--accent); margin-bottom: 3px; }
.cas-list li.inferred .cas-no { color: var(--ink-3); }
.cas-list p { margin: 0; padding-left: 1.1em; font-size: 0.88rem; line-height: 1.68; color: var(--ink-2); }

/* Narrative prose: fully expanded, zero folding */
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
  flex-wrap: wrap; font-family: var(--font-ui); font-size: 0.74rem;
  color: var(--ink-3); line-height: 1.65;
}
.foot-meta { display: flex; flex-direction: column; gap: 2px; }
.story-foot a {
  color: var(--ink-2); text-decoration: underline;
  text-decoration-color: var(--accent); text-underline-offset: 3px;
}
.story-foot a:hover { color: var(--accent); }
.ask-inline {
  appearance: none; border: 0; border-bottom: 1px solid var(--rule-strong);
  background: transparent; color: var(--ink-2); font-family: var(--mono);
  font-size: 0.72rem; padding: 8px 0 2px; min-height: 36px; cursor: pointer;
}
.ask-inline.copied { color: var(--up); border-bottom-color: var(--up); }

.colophon {
  margin-top: 32px; padding-top: 12px; border-top: 2px solid var(--rule-ink);
  font-family: var(--font-ui); font-size: 0.74rem; color: var(--ink-3);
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
  .rail-link i { font-style: normal; font-family: var(--mono); color: var(--accent); font-size: 0.7rem; }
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
.story-photo figcaption { margin-top: 8px; padding: 1px 0 1px 10px; border-left: 2px solid var(--accent); font-family: var(--font-ui); font-size: 0.72rem; line-height: 1.52; color: var(--ink-3); } .photo-credit { display: block; margin-top: 2px; font-size: 0.68rem; opacity: 0.82; }
.brief-group-head{margin:18px 0 6px;padding-top:10px;border-top:1px solid var(--rule-strong);font-family:var(--font-ui);font-size:.72rem;font-weight:700;letter-spacing:.06em;color:var(--ink-3)}
.topic-sec .brief-group-head + .brief-story{border-top:0}
.brief-story{padding:13px 0 15px;border-top:1px dashed var(--rule)}
.brief-story h3{font-size:1.02rem;margin:.15em 0 .35em}
.brief-story .kicker-topic{border-bottom:0;color:var(--ink-3);font-weight:400}
.kicker-brief{font-size:.68rem;color:var(--ink-3);border:1px solid var(--rule-strong);padding:0 5px}
.rail-link.is-brief{opacity:.75;font-size:.7rem}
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
.lang-fallback-note { margin: 0 0 10px; font-family: var(--font-ui); font-size: 0.74rem; font-style: italic; color: var(--ink-3); }
"""

EDITORIAL_JS = """
(function(){
  var root = document.documentElement;
  var LS_THEME = 'ih_theme_v3', LS_ACCENT = 'ih_accent_v3', LS_FONT = 'ih_font_v3', LS_LANG = 'ih_lang_v1';
  function safeGet(k){ try { return localStorage.getItem(k); } catch(e){ return null; } }
  function safeSet(k,v){ try { localStorage.setItem(k,v); } catch(e){ return; } }

  var savedTheme = safeGet(LS_THEME) || 'light';
  var savedAccent = safeGet(LS_ACCENT) || 'oxblood';
  var savedFont = safeGet(LS_FONT) || 'sm';
  root.setAttribute('data-theme', savedTheme);
  root.setAttribute('data-accent', savedAccent);
  root.setAttribute('data-font', savedFont);

  var btnTheme = document.getElementById('btn-theme');
  var btnAccent = document.getElementById('btn-accent');
  var btnFont = document.getElementById('btn-font');
  var btnLang = document.getElementById('btn-lang');
  // A pure-Chinese issue has no toggle and must never hide its text.
  root.setAttribute('data-lang', btnLang && safeGet(LS_LANG) === 'en' ? 'en' : 'zh');

  function isEn(){ return root.getAttribute('data-lang') === 'en'; }
  function syncLabels(){
    var en = isEn();
    function t(zh, enText){ return en ? enText : zh; }
    if (btnTheme) btnTheme.textContent = root.getAttribute('data-theme') === 'dark' ? t('纸白', 'Light') : t('夜间', 'Dark');
    if (btnAccent) btnAccent.textContent = root.getAttribute('data-accent') === 'navy' ? t('朱砂', 'Oxblood') : t('墨蓝', 'Navy');
    var f = root.getAttribute('data-font');
    if (btnFont) btnFont.textContent = f === 'lg' ? t('字·大', 'A+') : (f === 'md' ? t('字·中', 'A') : t('字·小', 'A-'));
    if (!btnLang) return;
    var lang = en ? 'en' : 'zh';
    btnLang.querySelector('.lang-label').textContent = t('EN', '中');
    btnLang.setAttribute('title', t('Switch to English', '切换为中文'));
    root.setAttribute('lang', en ? 'en' : 'zh-CN');
    document.title = root.getAttribute('data-title-' + lang) || document.title;
    ['title', 'aria-label', 'alt'].forEach(function(name){
      document.querySelectorAll('[data-i18n-' + name + '-en]').forEach(function(el){
        el.setAttribute(name, el.getAttribute('data-i18n-' + name + '-' + lang));
      });
    });
  }
  syncLabels();

  if (btnLang) btnLang.addEventListener('click', function(){
    var next = isEn() ? 'zh' : 'en';
    root.setAttribute('data-lang', next); safeSet(LS_LANG, next); syncLabels();
  });

  if (btnTheme) btnTheme.addEventListener('click', function(){
    var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-theme', next); safeSet(LS_THEME, next); syncLabels();
  });
  if (btnAccent) btnAccent.addEventListener('click', function(){
    var next = root.getAttribute('data-accent') === 'navy' ? 'oxblood' : 'navy';
    root.setAttribute('data-accent', next); safeSet(LS_ACCENT, next); syncLabels();
  });
  if (btnFont) btnFont.addEventListener('click', function(){
    var cur = root.getAttribute('data-font');
    var next = cur === 'sm' ? 'md' : (cur === 'md' ? 'lg' : 'sm');
    root.setAttribute('data-font', next); safeSet(LS_FONT, next); syncLabels();
  });

  document.querySelectorAll('[data-cmd]').forEach(function(el){
    el.addEventListener('click', function(){
      var cmd = el.getAttribute('data-cmd');
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(cmd).then(function(){
          var old = el.textContent;
          el.textContent = isEn() ? 'Copied' : '已复制';
          el.classList.add('copied');
          setTimeout(function(){ el.textContent = old; el.classList.remove('copied'); }, 1300);
        });
      }
    });
  });

  var bar = document.getElementById('read-progress');
  var railLinks = Array.prototype.slice.call(document.querySelectorAll('.rail-link'));
  var articles = Array.prototype.slice.call(document.querySelectorAll('article.story'));
  function onScroll(){
    if (bar) {
      var max = document.documentElement.scrollHeight - window.innerHeight;
      var pct = max > 0 ? Math.min(100, Math.max(0, window.scrollY / max * 100)) : 0;
      bar.style.width = pct.toFixed(1) + '%';
    }
    if (railLinks.length && window.innerWidth >= 768) {
      var activeId = articles[0] ? articles[0].id : '';
      var threshold = window.scrollY + 140;
      for (var i = 0; i < articles.length; i++) {
        if (articles[i].offsetTop <= threshold) activeId = articles[i].id;
      }
      railLinks.forEach(function(a){
        a.classList.toggle('active', a.getAttribute('href') === '#' + activeId);
      });
    }
  }
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();
})();
"""
