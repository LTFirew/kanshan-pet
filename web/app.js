// 刘看山桌宠 · 网页端
//
// 把桌面版已验证的两层逻辑移植到浏览器，语义保持一致：
//   SignalEngine  四条规则判定（纯状态机，时钟外部注入）
//   Arbiter       气泡归属、芯片编排、额度闸门、退让
//
// 浏览器能拿到的信号与桌面版的差异，页面上的「能力边界」一节已写明：
// 「看完一篇」「来回翻」是完整真信号；「中断」「空闲」受沙箱限制只能近似。

(() => {
  'use strict';

  const CFG = Object.assign({
    oauthAppId: '', oauthRedirectUri: '', apiBase: '',
    desktopDownloadUrl: '', videoUrl: '', repoUrl: '',
  }, window.PET_CONFIG || {});

  const ANIMS = ['idle', 'greet', 'working', 'sway', 'sleepy', 'play'];
  const L0 = 'L0', L1 = 'L1', L2 = 'L2';
  const IDLE = 'idle', PROACTIVE = 'proactive', ENGAGED = 'engaged', ANSWERING = 'answering';

  // 阈值：网页端比桌面端更激进，评委不会在页面上待三分钟
  const RULES = {
    finished_reading: { cooldown: 45, minScroll: 1400, settle: 1.6, finishPct: 92, minPctForScrollPath: 70 },
    backtrack: { cooldown: 60, windowS: 10, minReversals: 3, minTotal: 900, netRatio: 0.35, recentS: 2.0 },
    interrupted: { cooldown: 90, minEngage: 8, awayS: 3, expireS: 240 },
    idle: { cooldown: 120, idleS: 45, graceS: 60 },
  };
  const GLOBAL_MIN_GAP = 12;
  const MIN_CONFIDENCE = 0.4;
  const AUTO_DISMISS = 9;
  const ENGAGED_TIMEOUT = 45;
  const PRIORITY = ['finished_reading', 'backtrack', 'interrupted', 'idle'];

  const PROACTIVE_TEXT = {
    finished_reading: '太棒啦，又看完一篇《{title}》',
    backtrack: '需要帮忙吗？',
    interrupted: '要继续吗？',
    idle: '需要休息一下吗？',
  };

  const ANIM_FOR_RULE = {
    finished_reading: 'greet', backtrack: 'working',
    interrupted: 'sway', idle: 'sleepy',
  };

  // 芯片编排：四条信号 → 四种不同的预填问题。
  // 这是「主动弹窗」和「点击提问」真正的接合点 —— 用户不用打字。
  const CHIP_PLAN = {
    finished_reading: [
      { id: 'related', label: '找找相关的', tier: L1, kind: 'search', query: '{title}', api: 'zhihu_search' },
      { id: 'ask_core', label: '问看山这篇讲了啥', tier: L2, kind: 'answer', query: '《{title}》这篇文章的核心观点是什么', api: 'zhida_openai' },
    ],
    backtrack: [
      { id: 'explain', label: '这段讲什么', tier: L2, kind: 'answer', query: '用通俗的话解释《{title}》里的核心难点', api: 'zhida_openai' },
      { id: 'others', label: '看看别人怎么说', tier: L1, kind: 'search', query: '{title}', api: 'zhihu_search' },
    ],
    interrupted: [
      { id: 'resume', label: '回到刚才', tier: L0, kind: 'focus' },
      { id: 'later', label: '待会儿再说', tier: L0, kind: 'local' },
    ],
    idle: [
      { id: 'ok', label: '好', tier: L0, kind: 'local' },
      { id: 'mute', label: '安静一会儿', tier: L0, kind: 'local' },
    ],
    manual: [
      { id: 'hot', label: '今天知乎在聊什么', tier: L1, kind: 'hot', query: '', api: 'hot_list' },
      { id: 'ask_free', label: '问看山', tier: L2, kind: 'answer', query: '{query}', api: 'zhida_openai' },
      { id: 'nothing', label: '没事', tier: L0, kind: 'local' },
    ],
  };

  // 纯前端演示模式下的样例回答。配了 apiBase 就走真实后端。
  const SAMPLE = {
    answer: '这篇在讲一件事：让 AI 先学会判断「什么时候该说话」。\n先观察阅读状态，再决定开口；同类提醒要有冷却，用户说一次不准就长期闭嘴。',
    search: '知乎上有这些：\n· 如何让桌面助手不打扰人 —— 交互设计实践\n· 从 GetLastInputInfo 到行为推断 —— 一个桌宠的信号层\n· 陪伴型 AI 的边界在哪里',
    hot: '今天知乎在聊：\n· AI 陪伴产品会取代社交吗\n· 一个人住久了会有什么变化\n· 如何评价最新的多模态模型',
  };

  // ------------------------------------------------------------------
  // 工具
  // ------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);
  const now = () => performance.now() / 1000;
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

  function cleanTitle(t) {
    return (t || '').replace(/\s*[-|·]\s*(知乎|知乎黑客松.*)$/, '').trim();
  }

  // ------------------------------------------------------------------
  // 信号采集：滚动、静止、页面可见性
  // ------------------------------------------------------------------
  const sig = {
    scrollHist: [],       // [t, delta]，正 = 向下读
    lastScrollT: -1e9,
    lastDownT: -1e9,
    downPx: 0,
    lastY: window.scrollY,
    lastInputT: now(),
    leftAt: -1e9,         // 页面隐藏/失焦的时刻
    away: false,
  };

  function readingProgress() {
    const h = document.documentElement;
    const denom = h.scrollHeight - window.innerHeight;
    if (denom <= 0) return 0;
    return clamp(Math.round((h.scrollTop / denom) * 100), 0, 100);
  }

  window.addEventListener('scroll', () => {
    const y = window.scrollY;
    const d = y - sig.lastY;
    sig.lastY = y;
    if (Math.abs(d) < 1) return;
    const t = now();
    sig.scrollHist.push([t, d]);
    sig.lastScrollT = t;
    sig.lastInputT = t;
    if (d > 0) { sig.downPx += d; sig.lastDownT = t; }
    const horizon = Math.max(RULES.backtrack.windowS, 30);
    while (sig.scrollHist.length && t - sig.scrollHist[0][0] > horizon) sig.scrollHist.shift();
  }, { passive: true });

  ['mousemove', 'keydown', 'click', 'touchstart', 'wheel'].forEach((e) =>
    window.addEventListener(e, () => { sig.lastInputT = now(); }, { passive: true }));

  // 「中断」在浏览器里只能做到这个精度：知道你离开了本页，不知道去了哪
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { sig.away = true; sig.leftAt = now(); }
    else { sig.away = false; sig.lastInputT = now(); }
  });
  window.addEventListener('blur', () => { if (!sig.away) { sig.away = true; sig.leftAt = now(); } });
  window.addEventListener('focus', () => { sig.away = false; sig.lastInputT = now(); });

  // ------------------------------------------------------------------
  // 规则引擎
  // ------------------------------------------------------------------
  const engine = {
    fired: {},            // rule -> 上次触发时刻
    cooldown: {},         // rule -> 当前冷却（负反馈会翻倍）
    muted: {},
    wrong: {},
    lastAnyFire: -1e9,
    finishedOnce: false,
    idleAnnouncedAt: -1e9,
    pendingInterrupt: null,
    extProgress: null,
  };
  PRIORITY.forEach((r) => {
    engine.fired[r] = -1e9;
    engine.cooldown[r] = RULES[r].cooldown;
    engine.muted[r] = false;
    engine.wrong[r] = 0;
  });

  function ready(rule, t) {
    if (engine.muted[rule]) return false;
    if (t - engine.fired[rule] < engine.cooldown[rule]) return false;
    return t - engine.lastAnyFire >= GLOBAL_MIN_GAP * arbiter.backoff;
  }

  function markWrong(rule) {
    if (!(rule in engine.wrong)) return false;
    engine.wrong[rule] += 1;
    engine.cooldown[rule] *= 2;
    if (engine.wrong[rule] >= 3) engine.muted[rule] = true;
    return engine.muted[rule];
  }

  function checkFinished(t) {
    const R = RULES.finished_reading;
    if (engine.finishedOnce) return null;
    const pct = engine.extProgress !== null ? engine.extProgress : readingProgress();
    // 两条路径的静置基准不同：进度路径看进度何时停变，滚动路径看最后一次向下滚。
    // 桌面版在这里栽过 —— 用键盘翻页的人不产生滚轮事件。
    if (sig.lastDownT < 0) return null;
    const settle = t - sig.lastDownT;
    if (settle < R.settle) return null;

    let conf, basis;
    if (pct >= R.finishPct) {
      conf = 0.95; basis = `阅读进度 ${pct}%`;
    } else if (sig.downPx >= R.minScroll && pct >= R.minPctForScrollPath) {
      // 光看累计滚动量会误判：来回翻同一段也能攒够向下位移。
      // 实测中它真的在用户「来回翻」之后恭喜了一句「看完一篇」，
      // 所以滚动路径必须叠加进度下限 —— 网页端进度始终可读，没有理由不用。
      conf = Math.min(0.85, 0.5 + sig.downPx / 8000);
      basis = `累计向下 ${Math.round(sig.downPx)}px，进度 ${pct}%`;
    } else {
      return null;
    }
    engine.finishedOnce = true;
    return {
      rule: 'finished_reading', confidence: conf,
      detail: { 基于: basis, 静置秒: settle.toFixed(1) },
    };
  }

  function checkBacktrack(t) {
    const R = RULES.backtrack;
    const pts = sig.scrollHist.filter(([ts]) => t - ts <= R.windowS);
    if (pts.length < 2) return null;
    // 必须是「正在翻」，不是翻完走了
    if (t - sig.lastScrollT > R.recentS) return null;

    let total = 0, net = 0, reversals = 0, lastSign = 0;
    for (const [, d] of pts) {
      total += Math.abs(d); net += d;
      const s = d > 0 ? 1 : (d < 0 ? -1 : 0);
      if (s && lastSign && s !== lastSign) reversals += 1;
      if (s) lastSign = s;
    }
    if (total < R.minTotal) return null;
    // 净位移接近 0 才算「来回」，否则只是正常往下读
    if (Math.abs(net) / total > R.netRatio) return null;
    if (reversals < R.minReversals) return null;

    // 这条推断最弱：对照代码、比价、查字典都会来回滚，置信度刻意压低
    return {
      rule: 'backtrack',
      confidence: Math.min(0.7, 0.35 + 0.08 * reversals),
      detail: { 反转次数: reversals, 总位移: Math.round(total) + 'px', '净/总': (Math.abs(net) / total).toFixed(2) },
    };
  }

  function checkInterrupted(t) {
    const R = RULES.interrupted;
    const p = engine.pendingInterrupt;
    if (!p) return null;
    const away = t - p.leftAt;
    if (away > R.expireS) { engine.pendingInterrupt = null; return null; }
    if (away < R.awayS) return null;
    if (sig.away) return null;              // 还没回来，回来了再问
    engine.pendingInterrupt = null;
    return {
      rule: 'interrupted',
      confidence: p.engage >= 2 * R.minEngage ? 0.75 : 0.6,
      detail: { 投入秒: p.engage.toFixed(1), 离开秒: away.toFixed(1) },
    };
  }

  function checkIdle(t) {
    const R = RULES.idle;
    const idleS = t - sig.lastInputT;
    if (idleS < R.idleS) { engine.idleAnnouncedAt = -1e9; return null; }
    if (t - engine.idleAnnouncedAt < R.graceS) return null;
    engine.idleAnnouncedAt = t;
    return { rule: 'idle', confidence: 0.9, detail: { 静止秒: idleS.toFixed(1) } };
  }

  const CHECKS = {
    finished_reading: checkFinished, backtrack: checkBacktrack,
    interrupted: checkInterrupted, idle: checkIdle,
  };

  function feed(t) {
    // 维护中断候选：投入够久后离开本页
    if (sig.away && !engine.pendingInterrupt) {
      const engage = sig.leftAt - (sig.firstSeen || 0);
      if (engage >= RULES.interrupted.minEngage && sig.lastScrollT > 0) {
        engine.pendingInterrupt = { leftAt: sig.leftAt, engage };
      }
    }
    for (const rule of PRIORITY) {
      if (!ready(rule, t)) continue;
      const ev = CHECKS[rule](t);
      if (!ev || ev.confidence < MIN_CONFIDENCE) continue;
      engine.fired[rule] = t;
      engine.lastAnyFire = t;
      return ev;
    }
    return null;
  }

  // ------------------------------------------------------------------
  // 额度账本
  // ------------------------------------------------------------------
  const quota = {
    data: null,            // null = 未知（纯前端演示）
    left(api) {
      if (!this.data || !(api in this.data)) return null;
      return this.data[api].left;
    },
    spend(api) {
      if (!this.data || !(api in this.data)) return;
      this.data[api].left = Math.max(0, this.data[api].left - 1);
      renderQuota();
    },
  };

  // ------------------------------------------------------------------
  // 仲裁器
  // ------------------------------------------------------------------
  const arbiter = {
    state: IDLE,
    bubble: null,
    lastTouch: 0,
    ignored: 0,
    backoff: 1,
    pinUntil: -1e9,

    gate(chips, ctx) {
      return chips.map((c) => {
        const out = Object.assign({ enabled: true, reason: '' }, c);
        if (out.api) {
          const left = quota.left(out.api);
          if (left !== null && left <= 0) {
            out.enabled = false;
            out.reason = out.api === 'zhida_openai'
              ? '今天的直答次数用完了，明天再聊' : '今天这项额度用完了';
          }
        }
        if (out.enabled && (out.query || '').includes('{title}') && !ctx.title) {
          out.enabled = false; out.reason = '没认出在读哪篇';
        }
        return out;
      });
    },

    pin(t, s = 15) { this.pinUntil = t + s; },

    onSignal(rule, ctx, t, pinned = false) {
      if (this.state === ENGAGED || this.state === ANSWERING) return null;
      if (!pinned && t < this.pinUntil) return null;
      if (this.state === PROACTIVE) {
        this.ignored += 1;
        if (this.ignored >= 3) this.backoff = Math.min(8, this.backoff * 2);
      }
      this.bubble = {
        source: 'proactive', rule, context: Object.assign({}, ctx),
        text: (PROACTIVE_TEXT[rule] || '').replace('{title}', ctx.title || ''),
        chips: this.gate(CHIP_PLAN[rule] || [], ctx),
      };
      this.state = PROACTIVE;
      this.lastTouch = t;
      return this.bubble;
    },

    onClick(t, ctx) {
      this.ignored = 0; this.backoff = 1;
      // 主动气泡被点击 -> 原地升级为会话，且保留上下文：
      // 用户点的就是那句话，问题对象不能丢
      if (this.state === PROACTIVE && this.bubble) {
        this.bubble.source = 'user';
        this.bubble.chips = this.gate(CHIP_PLAN[this.bubble.rule] || [], this.bubble.context);
        this.state = ENGAGED; this.lastTouch = t;
        return this.bubble;
      }
      const c = Object.assign({}, ctx || {});
      this.bubble = {
        source: 'user', rule: 'manual', context: c,
        text: '在呢，想问什么？', chips: this.gate(CHIP_PLAN.manual, c),
      };
      this.state = ENGAGED; this.lastTouch = t;
      return this.bubble;
    },

    onChip(id, t, freeText) {
      if (this.state !== ENGAGED && this.state !== PROACTIVE) return null;
      if (!this.bubble) return null;
      const c = this.bubble.chips.find((x) => x.id === id);
      if (!c || !c.enabled) return null;
      const title = this.bubble.context.title || '';
      const query = (c.query || '')
        .replace('{title}', title)
        .replace('{query}', freeText || title).trim();
      this.lastTouch = t;
      if (c.kind === 'answer' || c.kind === 'search' || c.kind === 'hot') this.state = ANSWERING;
      else this.reset(t);
      return { id: c.id, tier: c.tier, kind: c.kind, query, api: c.api || '', rule: this.bubble.rule };
    },

    reset(t) { this.state = IDLE; this.bubble = null; this.lastTouch = t; },

    tick(t) {
      if (this.state === PROACTIVE && t - this.lastTouch >= AUTO_DISMISS) {
        this.ignored += 1;
        if (this.ignored >= 3) this.backoff = Math.min(8, this.backoff * 2);
        this.reset(t); return 'proactive_timeout';
      }
      if (this.state === ENGAGED && t - this.lastTouch >= ENGAGED_TIMEOUT) {
        this.reset(t); return 'engaged_timeout';
      }
      return null;
    },
  };

  // ------------------------------------------------------------------
  // 渲染
  // ------------------------------------------------------------------
  const PET = $('pet'), BUBBLE = $('bubble'), BTEXT = $('btext'),
        CHIPS = $('chips'), BSOURCE = $('bsource'), LOG = $('log');
  const layers = {};
  let curAnim = 'idle';

  ANIMS.forEach((name) => {
    const img = document.createElement('img');
    img.src = `assets/anim/${name}.gif`;
    img.alt = '';
    PET.appendChild(img);
    layers[name] = img;
  });
  layers.idle.classList.add('on');

  function setAnim(name) {
    if (!layers[name] || name === curAnim) return;
    layers[curAnim].classList.remove('on');
    layers[name].classList.add('on');
    curAnim = name;
  }

  function log(rule, text) {
    const d = document.createElement('div');
    const ts = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    d.innerHTML = `<span class="t">${ts}</span> <span class="r">[${rule}]</span> ${text}`;
    LOG.appendChild(d);
    LOG.scrollTop = LOG.scrollHeight;
    while (LOG.children.length > 40) LOG.removeChild(LOG.firstChild);
  }

  function renderChips(chips) {
    CHIPS.innerHTML = '';
    (chips || []).forEach((c) => {
      const el = document.createElement('div');
      el.className = 'chip' + (c.tier === L2 ? ' l2' : '');
      el.textContent = c.label;
      if (!c.enabled) {
        el.setAttribute('disabled', '');
        el.title = c.reason || '当前不可用';
      } else {
        el.onclick = () => onChipClick(c.id);
      }
      CHIPS.appendChild(el);
    });
  }

  function showBubble(b) {
    BTEXT.textContent = b.text;
    renderChips(b.chips);
    BSOURCE.textContent = b.source === 'proactive' ? '看山主动' : '你发起的';
    BUBBLE.classList.add('on');
  }

  function hideBubble() {
    BUBBLE.classList.remove('on');
    CHIPS.innerHTML = '';
  }

  function renderQuota() {
    if (!quota.data) { BSOURCE.dataset.q = ''; return; }
    const z = quota.data.zhida_openai;
    if (z) BSOURCE.textContent += `　直答 ${z.left}/${z.total}`;
  }

  // ------------------------------------------------------------------
  // 回答执行
  // ------------------------------------------------------------------
  let typing = null;

  function typeOut(text, cps = 30) {
    clearInterval(typing);
    BTEXT.textContent = '';
    const cursor = document.createElement('span');
    cursor.className = 'cursor';
    BTEXT.appendChild(cursor);
    let i = 0;
    return new Promise((resolve) => {
      typing = setInterval(() => {
        if (i >= text.length) {
          clearInterval(typing); cursor.remove(); resolve(); return;
        }
        BTEXT.insertBefore(document.createTextNode(text[i++]), cursor);
        BTEXT.scrollTop = BTEXT.scrollHeight;
      }, 1000 / cps);
    });
  }

  async function runAction(action) {
    setAnim('working');
    BUBBLE.classList.add('on');
    CHIPS.innerHTML = '';

    let text = '';
    if (!CFG.apiBase) {
      // 纯前端演示：信号与交互是真的，AI 回答走本地样例。
      // 直答密钥必须留在后端，绝不能放进前端代码。
      text = SAMPLE[action.kind] || SAMPLE.answer;
    } else {
      try {
        const r = await fetch(`${CFG.apiBase.replace(/\/$/, '')}/ask`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({ kind: action.kind, query: action.query }),
        });
        const j = await r.json();
        if (!r.ok || j.error) {
          text = j.error === 'quota_exhausted'
            ? '这项额度今天用完了，明天再聊'
            : `（出了点问题：${j.error || r.status}）`;
        } else {
          text = j.text || '（没有返回内容）';
          if (j.quota) { quota.data = j.quota; }
        }
      } catch (e) {
        text = `（连不上后端：${e.message}）`;
      }
    }

    if (action.api) quota.spend(action.api);
    log(action.rule, `${action.tier} ${action.kind} → ${action.query || '(无参数)'}`);
    await typeOut(text);
    arbiter.state = IDLE;
    arbiter.lastTouch = now();
    setAnim('idle');
  }

  function onChipClick(id) {
    const t = now();
    const action = arbiter.onChip(id, t);
    if (!action) return;

    if (action.kind === 'focus') {
      // 网页版只能滚回阅读位置；桌面版能把原应用窗口切到前台
      window.scrollTo({ top: sig.resumeY || 0, behavior: 'smooth' });
      BTEXT.textContent = '带你回到刚才的位置啦';
      CHIPS.innerHTML = '';
      setAnim('greet');
      setTimeout(() => { hideBubble(); setAnim('idle'); }, 1800);
      log('interrupted', 'L0 focus → 滚回阅读位置，零额度');
      return;
    }
    if (action.kind === 'local') {
      if (id === 'mute') {
        engine.muted.idle = true;
        BTEXT.textContent = '好，我安静一会儿';
        log('idle', '用户选择静音，空闲规则已关闭');
      } else {
        BTEXT.textContent = '好～';
      }
      CHIPS.innerHTML = '';
      setTimeout(() => { hideBubble(); setAnim('idle'); }, 1500);
      return;
    }
    runAction(action);
  }

  // ------------------------------------------------------------------
  // 交互绑定
  // ------------------------------------------------------------------
  function pageContext() {
    return {
      title: cleanTitle(document.title) || '刘看山桌宠',
      process: 'web',
    };
  }

  PET.addEventListener('click', () => {
    const t = now();
    const b = arbiter.onClick(t, pageContext());
    showBubble(b);
    setAnim(b.rule === 'manual' ? 'greet' : ANIM_FOR_RULE[b.rule] || 'idle');
    log('manual', '用户点击刘看山');
  });
  PET.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); PET.click(); }
  });
  PET.addEventListener('dblclick', () => setAnim('play'));

  // 收起 / 呼出。收起后不再弹主动气泡，但信号仍在采集，呼出即可继续。
  const LAYER = $('pet-layer'), TOGGLE = $('pet-toggle');
  let tucked = localStorage.getItem('pet_tucked') === '1';
  function applyTuck() {
    LAYER.classList.toggle('tucked', tucked);
    TOGGLE.textContent = tucked ? '呼出看山' : '收起';
    if (tucked) { arbiter.reset(now()); hideBubble(); }
  }
  TOGGLE.onclick = (e) => {
    e.stopPropagation();
    tucked = !tucked;
    localStorage.setItem('pet_tucked', tucked ? '1' : '0');
    applyTuck();
    log('ui', tucked ? '桌宠已收起，信号仍在采集' : '桌宠已呼出');
  };
  applyTuck();

  $('bclose').onclick = () => { arbiter.reset(now()); hideBubble(); setAnim('idle'); };
  $('bwrong').onclick = () => {
    const rule = arbiter.bubble && arbiter.bubble.rule;
    if (!rule || rule === 'manual') return;
    const muted = markWrong(rule);
    log(rule, `用户反馈不准 → 冷却翻倍${muted ? '，该规则已静音' : ''}`);
    arbiter.reset(now()); hideBubble(); setAnim('idle');
  };

  document.querySelectorAll('[data-demo]').forEach((btn) => {
    btn.onclick = () => {
      const rule = btn.dataset.demo;
      const t = now();
      const ctx = rule === 'idle' ? {} : pageContext();
      const b = arbiter.onSignal(rule, ctx, t, true);
      if (!b) { log(rule, '正忙着，稍后再演示这条'); return; }
      // 锁住气泡，避免真实信号在演示过程中把它顶掉（桌面版实测踩过这个坑）
      arbiter.pin(t, 15);
      showBubble(b);
      setAnim(ANIM_FOR_RULE[rule] || 'idle');
      log(rule, '手动触发（演示锁 15s）');
    };
  });

  // ------------------------------------------------------------------
  // OAuth 登录
  // ------------------------------------------------------------------
  const btnLogin = $('btn-login');
  function setupLogin() {
    if (!CFG.oauthAppId) {
      btnLogin.dataset.disabled = '1';
      btnLogin.textContent = '知乎登录（待配置 App ID）';
      btnLogin.title = 'App ID 由赛事页面创建项目后分配，填入 config.js 即可启用';
      btnLogin.onclick = () => log('oauth', '尚未配置 App ID，登录入口已就绪但未启用');
      return;
    }
    const redirect = CFG.oauthRedirectUri || (location.origin + location.pathname.replace(/\/$/, '') + '/callback');
    btnLogin.onclick = () => {
      const u = new URL('https://openapi.zhihu.com/authorize');
      u.searchParams.set('app_id', CFG.oauthAppId);
      u.searchParams.set('redirect_uri', redirect);
      u.searchParams.set('response_type', 'code');
      location.href = u.toString();
    };
  }

  async function restoreSession() {
    if (!CFG.apiBase) return;
    try {
      const r = await fetch(`${CFG.apiBase.replace(/\/$/, '')}/me`, { credentials: 'include' });
      if (!r.ok) return;
      const j = await r.json();
      if (j.name) {
        btnLogin.textContent = `已登录：${j.name}`;
        btnLogin.onclick = null;
        log('oauth', `会话已恢复：${j.name}`);
      }
      if (j.quota) { quota.data = j.quota; }
    } catch (_) { /* 后端没起来是正常情况 */ }
  }

  // 外链配置
  [['dl-link', 'desktopDownloadUrl'], ['btn-download', 'desktopDownloadUrl'],
   ['repo-link', 'repoUrl'], ['video-link', 'videoUrl']].forEach(([id, key]) => {
    const el = $(id);
    if (!el) return;
    if (CFG[key]) el.href = CFG[key];
    else if (id !== 'btn-download') { el.dataset.disabled = '1'; el.href = 'javascript:void(0)'; }
  });

  // ------------------------------------------------------------------
  // 主循环
  // ------------------------------------------------------------------
  sig.firstSeen = now();

  function updateGauges(t) {
    const pct = readingProgress();
    const idleS = t - sig.lastInputT;
    const pts = sig.scrollHist.filter(([ts]) => t - ts <= RULES.backtrack.windowS);
    let rev = 0, lastSign = 0;
    for (const [, d] of pts) {
      const s = d > 0 ? 1 : (d < 0 ? -1 : 0);
      if (s && lastSign && s !== lastSign) rev += 1;
      if (s) lastSign = s;
    }
    $('g-progress').style.width = pct + '%';
    $('v-progress').textContent = pct + '%';
    $('g-scroll').style.width = clamp(sig.downPx / RULES.finished_reading.minScroll * 100, 0, 100) + '%';
    $('v-scroll').textContent = Math.round(sig.downPx) + 'px';
    $('g-rev').style.width = clamp(rev / RULES.backtrack.minReversals * 100, 0, 100) + '%';
    $('v-rev').textContent = rev + ' 次';
    $('g-idle').style.width = clamp(idleS / RULES.idle.idleS * 100, 0, 100) + '%';
    $('v-idle').textContent = idleS.toFixed(1) + 's';
    if (!sig.away && pct > 5) sig.resumeY = window.scrollY;
  }

  function loop() {
    const t = now();
    updateGauges(t);

    const ev = tucked ? null : feed(t);
    if (ev) {
      const ctx = ev.rule === 'idle' ? {} : pageContext();
      const b = arbiter.onSignal(ev.rule, ctx, t);
      if (b) {
        showBubble(b);
        setAnim(ANIM_FOR_RULE[ev.rule] || 'idle');
        log(ev.rule, `conf=${ev.confidence.toFixed(2)} ${JSON.stringify(ev.detail, null, 0)}`);
      }
    }

    const reason = arbiter.tick(t);
    if (reason) {
      hideBubble(); setAnim('idle');
      log('arbiter', reason === 'proactive_timeout' ? '没人理，气泡自动收起' : '会话发呆过久，收起');
    }
    setTimeout(loop, 250);
  }

  setupLogin();
  restoreSession();
  loop();
  log('ready', `桌宠已上线　模式=${CFG.apiBase ? '接后端' : '纯前端演示'}`);

  // 暴露给自动化验证使用，不影响正常交互
  window.__pet = { engine, arbiter, sig, feed, now, RULES, readingProgress };
})();
