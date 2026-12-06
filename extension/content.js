// 刘看山桌宠 · 知乎阅读进度上报
//
// 滚轮推断只能给 0.5~0.85 的置信度：窗口标题无法确认用户真的读完了，
// 用空格/PageDown 翻页的人甚至不产生滚轮事件。
// 这段脚本直接读 DOM 的真实滚动进度，把「看完一篇」变成 0.95 的高置信判定。
//
// 只往 127.0.0.1 发「标题 + 百分比」，不采集正文、不采集账号信息。

(() => {
  const ENDPOINT = 'http://127.0.0.1:8765/progress';
  const TICK_MS = 1000;
  const MIN_DELTA = 2;          // 进度变化小于 2% 不上报，避免刷接口

  let lastPct = -1;
  let lastTitle = '';
  let failed = 0;

  // 优先用正文容器的高度算进度；知乎回答页正文之后还有大段推荐和评论，
  // 用整页高度算会导致「读完正文」永远到不了 95%。
  function readingProgress() {
    const sel = [
      '.Post-RichTextContainer',       // 专栏文章
      '.QuestionAnswer-content',       // 问题页回答
      '.AnswerCard',
      '.RichContent-inner',
    ];
    let box = null;
    for (const s of sel) {
      const el = document.querySelector(s);
      if (el && el.getBoundingClientRect().height > 200) { box = el; break; }
    }

    if (box) {
      const r = box.getBoundingClientRect();
      const total = r.height;
      const seen = Math.min(total, Math.max(0, window.innerHeight - r.top));
      return total > 0 ? Math.round((seen / total) * 100) : 0;
    }

    const h = document.documentElement;
    const denom = h.scrollHeight - window.innerHeight;
    if (denom <= 0) return 0;
    return Math.round((h.scrollTop / denom) * 100);
  }

  function cleanTitle(t) {
    return (t || '').replace(/\s*-\s*知乎\s*$/, '').trim();
  }

  function report() {
    if (document.hidden) return;              // 后台标签页不上报
    const pct = Math.max(0, Math.min(100, readingProgress()));
    const title = cleanTitle(document.title);
    if (!title) return;
    if (title === lastTitle && Math.abs(pct - lastPct) < MIN_DELTA) return;
    lastTitle = title;
    lastPct = pct;

    fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, percent: pct, url: location.href }),
    }).then(() => { failed = 0; })
      .catch(() => {
        // 桌宠没开着是正常情况，连续失败就降频，别一直刷控制台
        failed += 1;
      });
  }

  setInterval(() => {
    if (failed > 5 && failed % 10 !== 0) { failed += 1; return; }
    report();
  }, TICK_MS);

  document.addEventListener('visibilitychange', () => { lastPct = -1; });
})();
