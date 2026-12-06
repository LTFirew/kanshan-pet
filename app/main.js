// 刘看山桌宠 · Electron 主进程
// 职责：透明无边框窗口 + 鼠标穿透仲裁 + 拉起 Python 大脑进程并转发 NDJSON。
// 所有判断逻辑都在 Python 侧，这里只做显示和事件转发。

const { app, BrowserWindow, ipcMain, screen, Menu, Tray, shell } = require('electron');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const readline = require('readline');

const ROOT = path.join(__dirname, '..');
const PET_W = 320;
const PET_H = 320;
const PANEL_W = 380;   // 气泡展开时窗口要变宽，否则气泡被裁掉

// Windows 上透明无边框窗口在部分 GPU 驱动下会合成失败：窗口句柄存在、
// 页面也渲染正常，但桌面上什么都看不到。关掉硬件加速是实测有效的修法。
// 桌宠只有 20fps GIF 和少量 DOM，软件合成的开销可以接受。
if (process.platform === 'win32') {
  app.disableHardwareAcceleration();
}

let win = null;
let tray = null;
let brain = null;
let clickThrough = true;

function resolvePython() {
  // 优先用宿主受管 Python，其次 PATH
  const envPy = process.env.BOX_AGENT_PYTHON;
  if (envPy && fs.existsSync(envPy)) return envPy;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function createWindow() {
  const { workArea } = screen.getPrimaryDisplay();
  win = new BrowserWindow({
    width: PET_W + PANEL_W,
    height: PET_H + 140,
    x: workArea.x + workArea.width - (PET_W + PANEL_W) - 24,
    y: workArea.y + workArea.height - (PET_H + 140) - 24,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',   // 显式全透明，别让默认白底把桌宠糊成白块
    resizable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    hasShadow: false,
    focusable: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  win.setAlwaysOnTop(true, 'screen-saver');
  win.loadFile(path.join(__dirname, 'index.html'));

  // 默认全窗穿透：桌宠绝不能挡住用户正常点击。
  // forward:true 让窗口仍能收到 mousemove，渲染层据此做 alpha 命中测试。
  win.setIgnoreMouseEvents(true, { forward: true });

  win.on('closed', () => { win = null; });
}

// 渲染层根据 hitmask 判断指针是否压在刘看山身上，再来开关穿透
ipcMain.on('set-click-through', (_e, through) => {
  if (!win || through === clickThrough) return;
  clickThrough = through;
  win.setIgnoreMouseEvents(through, { forward: true });
});

ipcMain.on('to-brain', (_e, msg) => {
  if (brain && brain.stdin.writable) {
    brain.stdin.write(JSON.stringify(msg) + '\n');
  }
});

ipcMain.on('quit-app', () => app.quit());

ipcMain.on('open-external', (_e, url) => {
  if (/^https?:\/\//.test(url)) shell.openExternal(url);
});

function startBrain() {
  const args = [path.join(ROOT, 'pet_daemon.py')];
  if (process.argv.includes('--demo-preset')) args.push('--preset', 'demo');
  if (process.argv.includes('--offline')) args.push('--offline');

  const env = { ...process.env };
  delete env.ZHIHU_ACCESS_SECRET;   // 本会话约定：用密钥链凭证，不用被覆盖的环境变量

  brain = spawn(resolvePython(), args, { cwd: ROOT, env });

  readline.createInterface({ input: brain.stdout }).on('line', (line) => {
    if (!line.trim().startsWith('{')) return;
    try {
      const msg = JSON.parse(line);
      if (win && !win.isDestroyed()) win.webContents.send('from-brain', msg);
    } catch (_) { /* 忽略非协议行 */ }
  });

  readline.createInterface({ input: brain.stderr }).on('line', (line) => {
    process.stderr.write(line + '\n');
  });

  brain.on('exit', (code) => {
    process.stderr.write(`[main] 大脑进程退出 code=${code}\n`);
    if (win && !win.isDestroyed()) {
      win.webContents.send('from-brain', { ev: 'toast', text: '信号进程已退出' });
    }
  });
}

function buildTray() {
  // 桌宠必须有托盘出口，否则用户想关掉都找不到入口
  const iconPath = path.join(ROOT, 'assets', 'anim', 'idle.gif');
  try {
    tray = new Tray(iconPath);
  } catch (_) {
    return;
  }
  const send = (msg) => brain && brain.stdin.writable && brain.stdin.write(JSON.stringify(msg) + '\n');
  tray.setToolTip('刘看山桌宠');
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '演示：看完一篇', click: () => send({ cmd: 'demo', rule: 'finished_reading' }) },
    { label: '演示：来回翻', click: () => send({ cmd: 'demo', rule: 'backtrack' }) },
    { label: '演示：中断', click: () => send({ cmd: 'demo', rule: 'interrupted' }) },
    { label: '演示：空闲', click: () => send({ cmd: 'demo', rule: 'idle' }) },
    { type: 'separator' },
    { label: '查看额度', click: () => send({ cmd: 'quota' }) },
    { label: '玩一会儿', click: () => send({ cmd: 'play' }) },
    { type: 'separator' },
    { label: '退出', click: () => app.quit() },
  ]));
}

// 本地控制端口：只监听 127.0.0.1，把 JSON 原样转给大脑进程。
// 用途一是自动化 QA，二是路演时用脚本/快捷键稳定触发场景 ——
// 现场很难自然复现「读完一篇」「来回翻」，托盘菜单又要用鼠标点。
function startControlServer(port) {
  const http = require('http');
  http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      try {
        const msg = JSON.parse(body || '{}');
        if (brain && brain.stdin.writable) brain.stdin.write(JSON.stringify(msg) + '\n');
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: true }));
      } catch (e) {
        res.writeHead(400); res.end(JSON.stringify({ ok: false, error: String(e) }));
      }
    });
  }).listen(port, '127.0.0.1', () => {
    process.stderr.write(`[main] 控制端口 http://127.0.0.1:${port}\n`);
  });
}

app.whenReady().then(() => {
  createWindow();
  startBrain();
  buildTray();
  const i = process.argv.indexOf('--control-port');
  if (i > -1 && process.argv[i + 1]) startControlServer(Number(process.argv[i + 1]));
});

app.on('window-all-closed', () => app.quit());

app.on('before-quit', () => {
  if (brain) {
    try { brain.stdin.write(JSON.stringify({ cmd: 'quit' }) + '\n'); } catch (_) {}
    setTimeout(() => brain && brain.kill(), 300);
  }
});
