// 诊断：加载 index.html，收集控制台错误，用 capturePage 抓页面位图。
// 用于区分「页面没渲染」和「桌面透明合成失败」。
const { app, BrowserWindow } = require('electron');
const path = require('path');
const fs = require('fs');

const ROOT = path.join(__dirname, '..');
const OUT = path.join(ROOT, 'qa');

app.whenReady().then(async () => {
  const win = new BrowserWindow({
    width: 700, height: 460, show: false,
    frame: false, transparent: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false,
    },
  });

  const logs = [];
  win.webContents.on('console-message', (_e, level, message, line, src) => {
    logs.push(`[console:${level}] ${message} (${path.basename(src || '')}:${line})`);
  });
  win.webContents.on('did-fail-load', (_e, code, desc, url) => {
    logs.push(`[did-fail-load] ${code} ${desc} ${url}`);
  });
  win.webContents.on('preload-error', (_e, p, err) => {
    logs.push(`[preload-error] ${p} ${err}`);
  });

  await win.loadFile(path.join(__dirname, 'index.html'));
  await new Promise(r => setTimeout(r, 3500));

  // 查渲染层的真实状态
  const probe = await win.webContents.executeJavaScript(`(() => {
    const imgs = [...document.querySelectorAll('#pet img')];
    return {
      petApiPresent: typeof window.pet === 'object',
      imgCount: imgs.length,
      imgs: imgs.map(i => ({
        name: i.dataset.name,
        complete: i.complete,
        w: i.naturalWidth, h: i.naturalHeight,
        on: i.classList.contains('on'),
        src: i.getAttribute('src'),
      })),
      petRect: (() => { const r = document.getElementById('pet').getBoundingClientRect();
                        return {x:r.x, y:r.y, w:r.width, h:r.height}; })(),
      hitmaskLoaded: !!window.__hm,
    };
  })()`).catch(e => ({ error: String(e) }));

  fs.mkdirSync(OUT, { recursive: true });
  const img = await win.webContents.capturePage();
  fs.writeFileSync(path.join(OUT, 'page.png'), img.toPNG());

  console.log(JSON.stringify(probe, null, 2));
  console.log('--- logs ---');
  console.log(logs.join('\n') || '(无)');
  app.quit();
});
