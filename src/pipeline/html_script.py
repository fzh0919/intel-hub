"""Vanilla JavaScript of the offline HTML edition; the page works without it (L4)."""

# Runs before the first paint. Without a saved choice the page follows the system, so nothing is set.
THEME_JS = """
(function(){
  try {
    var root = document.documentElement;
    var theme = localStorage.getItem('ih_theme_v3');
    if (theme) root.setAttribute('data-theme', theme);
    root.setAttribute('data-accent', localStorage.getItem('ih_accent_v3') || 'oxblood');
    root.setAttribute('data-font', localStorage.getItem('ih_font_v3') || 'sm');
  } catch (e) { return; }
})();
"""

EDITORIAL_JS = """
(function(){
  var root = document.documentElement;
  var LS_THEME = 'ih_theme_v3', LS_ACCENT = 'ih_accent_v3', LS_FONT = 'ih_font_v3', LS_LANG = 'ih_lang_v1', LS_OPEN = 'ih_open_v1';
  function safeGet(k){ try { return localStorage.getItem(k); } catch(e){ return null; } }
  function safeSet(k,v){ try { localStorage.setItem(k,v); } catch(e){ return; } }

  var systemDark = window.matchMedia('(prefers-color-scheme: dark)');
  function isDark(){
    var chosen = root.getAttribute('data-theme');
    return chosen ? chosen === 'dark' : systemDark.matches;
  }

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
    if (btnTheme) btnTheme.textContent = isDark() ? t('纸白', 'Light') : t('夜间', 'Dark');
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
  if (systemDark.addEventListener) systemDark.addEventListener('change', syncLabels);

  var folds = Array.prototype.slice.call(document.querySelectorAll('details.more'));
  var expandButtons = document.querySelectorAll('.expand-all');
  function allOpen(){ return folds.length > 0 && folds.every(function(d){ return d.open; }); }
  function setAll(open){ folds.forEach(function(d){ d.open = open; }); }
  function syncExpand(){
    var open = allOpen();
    expandButtons.forEach(function(button){
      button.hidden = folds.length === 0;
      button.setAttribute('aria-pressed', open ? 'true' : 'false');
      button.textContent = open ? (isEn() ? 'Collapse all' : '全部收起') : (isEn() ? 'Expand all' : '全部展开');
    });
  }
  if (safeGet(LS_OPEN) === '1') setAll(true);
  folds.forEach(function(d){ d.addEventListener('toggle', syncExpand); });
  expandButtons.forEach(function(button){
    button.addEventListener('click', function(){
      var open = !allOpen();
      setAll(open); safeSet(LS_OPEN, open ? '1' : '0'); syncExpand();
    });
  });
  // Moving on from an open story opens the next one too.
  document.querySelectorAll('.story-steps a').forEach(function(a){
    a.addEventListener('click', function(){
      var here = a.closest('.story').querySelector('details.more');
      var there = document.querySelector(a.getAttribute('href') + ' details.more');
      if (here && here.open && there) there.open = true;
    });
  });
  var folded = [];
  window.addEventListener('beforeprint', function(){
    folded = folds.filter(function(d){ return !d.open; });
    setAll(true);
  });
  window.addEventListener('afterprint', function(){ folded.forEach(function(d){ d.open = false; }); });

  syncLabels();
  syncExpand();

  if (btnLang) btnLang.addEventListener('click', function(){
    var next = isEn() ? 'zh' : 'en';
    root.setAttribute('data-lang', next); safeSet(LS_LANG, next); syncLabels(); syncExpand();
  });

  if (btnTheme) btnTheme.addEventListener('click', function(){
    var next = isDark() ? 'light' : 'dark';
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
