// 渲染进程与主进程之间的最小桥接。contextIsolation 开启，不暴露 Node。
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('pet', {
  onBrain: (cb) => ipcRenderer.on('from-brain', (_e, msg) => cb(msg)),
  send: (msg) => ipcRenderer.send('to-brain', msg),
  setClickThrough: (through) => ipcRenderer.send('set-click-through', through),
  quit: () => ipcRenderer.send('quit-app'),
  openExternal: (url) => ipcRenderer.send('open-external', url),
});
