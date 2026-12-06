#!/usr/bin/env node
// 刘看山桌宠 · 最小后端
//
// 只做三件必须在服务端完成的事：
//   1. OAuth 换 Token    —— app_key 绝不能进浏览器
//   2. 直答 / 搜索中转    —— Access Secret 绝不能进浏览器
//   3. 会话管理          —— 浏览器只持有随机会话 ID（HttpOnly Cookie）
//
// 零三方依赖，Node 18+ 直接跑：node server.js
//
// 环境变量（不要写进代码或提交到仓库）：
//   ZHIHU_OAUTH_APP_ID        赛事页面分配，可公开
//   ZHIHU_OAUTH_APP_KEY       仅服务端使用
//   ZHIHU_OAUTH_REDIRECT_URI  必须与赛事页面登记值完全一致
//   ZHIHU_CLI                 zhihu-cli 可执行文件路径（用于直答/搜索/热榜）
//   PORT                      默认 8788
//   WEB_ORIGIN                前端来源，用于 CORS，默认 http://127.0.0.1:8080

const http = require('http');
const crypto = require('crypto');
const { execFile } = require('child_process');

const PORT = Number(process.env.PORT || 8788);
const WEB_ORIGIN = process.env.WEB_ORIGIN || 'http://127.0.0.1:8080';
const APP_ID = process.env.ZHIHU_OAUTH_APP_ID || '';
const APP_KEY = process.env.ZHIHU_OAUTH_APP_KEY || '';
const REDIRECT_URI = process.env.ZHIHU_OAUTH_REDIRECT_URI || '';
const CLI = process.env.ZHIHU_CLI || '';

// 单进程 Demo 用进程内 Map；多实例或 Serverless 换共享会话存储。
// OAuth Token 只留在这里，不下发给浏览器。
const sessions = new Map();

// 回答缓存：同一问题不重复消耗额度
const answerCache = new Map();

function cliEnv() {
  const env = { ...process.env };
  // 本机约定：屏蔽可能被注入的旧环境变量，用密钥链里的凭证
  delete env.ZHIHU_ACCESS_SECRET;
  return env;
}

function runCli(args, timeout = 60000) {
  return new Promise((resolve, reject) => {
    if (!CLI) return reject(new Error('ZHIHU_CLI 未配置'));
    execFile(CLI, args, { timeout, env: cliEnv(), maxBuffer: 4 << 20 },
      (err, stdout, stderr) => {
        if (err && !stdout) return reject(new Error(stderr?.slice(0, 200) || err.message));
        resolve(stdout);
      });
  });
}

function json(res, code, obj, extraHeaders = {}) {
  const body = Buffer.from(JSON.stringify(obj), 'utf8');
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': body.length,
    'Access-Control-Allow-Origin': WEB_ORIGIN,
    'Access-Control-Allow-Credentials': 'true',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Cache-Control': 'no-store',
    ...extraHeaders,
  });
  res.end(body);
}

function readBody(req, limit = 64 * 1024) {
  return new Promise((resolve, reject) => {
    let n = 0;
    const chunks = [];
    req.on('data', (c) => {
      n += c.length;
      if (n > limit) { reject(new Error('body too large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => {
      try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')); }
      catch (e) { reject(e); }
    });
    req.on('error', reject);
  });
}

function sidFrom(req) {
  const raw = req.headers.cookie || '';
  const m = raw.match(/(?:^|;\s*)pet_sid=([A-Za-z0-9_-]+)/);
  return m ? m[1] : null;
}

function sessionOf(req) {
  const sid = sidFrom(req);
  if (!sid) return null;
  const s = sessions.get(sid);
  if (!s) return null;
  if (s.expiresAt && Date.now() > s.expiresAt) { sessions.delete(sid); return null; }
  return s;
}

// ---------------------------------------------------------------
// 额度
// ---------------------------------------------------------------
async function fetchQuota() {
  try {
    const out = await runCli(['quota'], 30000);
    const data = JSON.parse(out).Data || [];
    const q = {};
    for (const it of data) q[it.APIID] = { left: it.RemainingQuota, total: it.TotalQuota };
    return q;
  } catch (e) {
    return null;
  }
}

// ---------------------------------------------------------------
// 回答
// ---------------------------------------------------------------
async function doAsk(kind, query) {
  const key = `${kind}|${query}`;
  if (answerCache.has(key)) return { text: answerCache.get(key), cached: true };

  let text = '';
  if (kind === 'answer') {
    // 非流式：后端一次拿全，前端用打字机呈现。
    // 想做真流式就把 --stream 的 stdout 用 SSE 透传给前端。
    const out = await runCli(['answer', '--query', query, '--output', 'text'], 120000);
    text = out.trim();
  } else if (kind === 'search') {
    const out = await runCli(['search', 'zhihu', '--query', query, '--count', '3']);
    const d = JSON.parse(out).Data || {};
    const items = d.Items || d.items || [];
    text = items.length
      ? ['知乎上有这些：', ...items.slice(0, 3).map((it) =>
          `· ${(it.Title || '').trim()}${it.AuthorName ? ' —— ' + it.AuthorName : ''}`)].join('\n')
      : '没搜到合适的内容';
  } else if (kind === 'hot') {
    const out = await runCli(['hot', '--limit', '5']);
    const d = JSON.parse(out).Data || {};
    const items = Array.isArray(d) ? d : (d.Items || d.items || []);
    text = items.length
      ? ['今天知乎在聊：', ...items.slice(0, 5)
          .map((it) => `· ${it.Title || it.title || ''}`).filter((s) => s.length > 2)].join('\n')
      : '热榜暂时拿不到';
  } else {
    throw new Error('未知的 kind');
  }

  if (text) answerCache.set(key, text);
  return { text, cached: false };
}

const API_OF_KIND = { answer: 'zhida_openai', search: 'zhihu_search', hot: 'hot_list' };

// ---------------------------------------------------------------
// 路由
// ---------------------------------------------------------------
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`);
  const path = url.pathname.replace(/\/+$/, '') || '/';

  if (req.method === 'OPTIONS') return json(res, 204, {});

  // 健康检查：同时报告配置完整度，便于部署时自查
  if (req.method === 'GET' && path === '/health') {
    return json(res, 200, {
      ok: true,
      oauthConfigured: Boolean(APP_ID && APP_KEY && REDIRECT_URI),
      cliConfigured: Boolean(CLI),
      sessions: sessions.size,
      cachedAnswers: answerCache.size,
    });
  }

  // OAuth 回调：实测回调参数是 authorization_code，token 接口的表单字段是 code
  if (req.method === 'GET' && path === '/callback') {
    const code = url.searchParams.get('authorization_code') || url.searchParams.get('code');
    if (!code) return json(res, 400, { error: 'missing_authorization_code' });
    if (!APP_ID || !APP_KEY || !REDIRECT_URI) return json(res, 500, { error: 'oauth_not_configured' });

    try {
      const form = new URLSearchParams({
        app_id: APP_ID, app_key: APP_KEY,
        grant_type: 'authorization_code',
        redirect_uri: REDIRECT_URI, code,
      });
      const tr = await fetch('https://openapi.zhihu.com/access_token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: form.toString(),
      });
      const tj = await tr.json();
      // 业务字段 code:20000 表示成功，优先检查 access_token 是否存在
      if (!tj.access_token) return json(res, 502, { error: 'token_exchange_failed' });

      const ur = await fetch('https://openapi.zhihu.com/user', {
        headers: { Authorization: `Bearer ${tj.access_token}` },
      });
      const uj = await ur.json();
      const user = uj.data || uj.user || uj;

      const sid = crypto.randomBytes(24).toString('base64url');
      sessions.set(sid, {
        token: tj.access_token,                       // 只留在服务端
        expiresAt: Date.now() + (tj.expires_in || 3600) * 1000,
        name: user?.name || user?.nickname || '知乎用户',
        avatar: user?.avatar_url || '',
      });

      res.writeHead(302, {
        Location: WEB_ORIGIN,
        'Set-Cookie': `pet_sid=${sid}; HttpOnly; SameSite=Lax; Path=/; Max-Age=${tj.expires_in || 3600}`,
      });
      return res.end();
    } catch (e) {
      return json(res, 502, { error: String(e.message || e) });
    }
  }

  if (req.method === 'GET' && path === '/me') {
    const s = sessionOf(req);
    const quota = await fetchQuota();
    return json(res, 200, s ? { name: s.name, avatar: s.avatar, quota } : { quota });
  }

  if (req.method === 'POST' && path === '/logout') {
    const sid = sidFrom(req);
    if (sid) sessions.delete(sid);
    return json(res, 200, { ok: true }, { 'Set-Cookie': 'pet_sid=; HttpOnly; Path=/; Max-Age=0' });
  }

  if (req.method === 'POST' && path === '/ask') {
    let body;
    try { body = await readBody(req); }
    catch (e) { return json(res, 400, { error: 'bad_json' }); }

    const kind = String(body.kind || '');
    const query = String(body.query || '').slice(0, 300);
    if (!API_OF_KIND[kind]) return json(res, 400, { error: 'bad_kind' });
    if (kind !== 'hot' && !query) return json(res, 400, { error: 'empty_query' });

    // 额度闸门：没额度就明确告知，不要让前端点了才报错
    const api = API_OF_KIND[kind];
    const cacheKey = `${kind}|${query}`;
    if (!answerCache.has(cacheKey)) {
      const q = await fetchQuota();
      if (q && q[api] && q[api].left <= 0) {
        return json(res, 200, { error: 'quota_exhausted', quota: q });
      }
    }

    try {
      const { text, cached } = await doAsk(kind, query);
      const quota = await fetchQuota();
      return json(res, 200, { text, cached, quota });
    } catch (e) {
      return json(res, 200, { error: String(e.message || e).slice(0, 180) });
    }
  }

  return json(res, 404, { error: 'not_found' });
});

server.listen(PORT, () => {
  console.log(`[api] http://127.0.0.1:${PORT}`);
  console.log(`[api] CORS 允许来源 ${WEB_ORIGIN}`);
  console.log(`[api] OAuth ${APP_ID && APP_KEY && REDIRECT_URI ? '已配置' : '未配置（登录不可用）'}`);
  console.log(`[api] zhihu-cli ${CLI || '未配置（AI 回答不可用）'}`);
});
