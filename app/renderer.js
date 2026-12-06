// 刘看山桌宠 · 渲染层
// 两个职责：按 alpha 掩码做鼠标穿透仲裁；把大脑进程的 NDJSON 渲染成气泡和动画。

const ANIMS = ['idle', 'greet', 'working', 'sway', 'sleepy', 'play'];
const PET = document.getElementById('pet');
const BUBBLE = document.getElementById('bubble');
const BTEXT = document.getElementById('btext');
const CHIPS = document.getElementById('chips');
const QINFO = document.getElementById('qinfo');
const TOAST = document.getElementById('toast');

let hitmask = null;      // { grid, masks: { name: ["0101...", ...] } }
let current = 'idle';
let curRule = '';
let streaming = false;
let overPet = false;

// ---------------------------------------------------------------
// 动画：6 个 GIF 全部预载并叠在一起，切换只改 opacity。
// 这样不会每次切换都重新解码 GIF，也不会出现首帧白闪。
// ---------------------------------------------------------------
const layers = {};
for (const name of ANIMS) {
  const img = document.createElement('img');
  img.src = `../assets/anim/${name}.gif`;
  img.dataset.name = name;
  PET.appendChild(img);
  layers[name] = img;
}
layers.idle.classList.add('on');

function setAnim(name) {
  if (!layers[name] || name === current) return;
  layers[current]?.classList.remove('on');
  layers[name].classList.add('on');
  current = name;
}

// ---------------------------------------------------------------
// 鼠标穿透仲裁
// 窗口整体是穿透的（forward:true 仍能收到 mousemove）。
// 指针压在刘看山不透明像素上，或移到气泡上时，才临时关掉穿透。
// ---------------------------------------------------------------
fetch('../assets/hitmask.json')
  .then(r => r.json())
  .then(m => { hitmask = m; })
  .catch(() => { hitmask = null; });

function petHit(clientX, clientY) {
  const r = PET.getBoundingClientRect();
  if (clientX < r.left || clientX > r.right || clientY < r.top || clientY > r.bottom) return false;
  if (!hitmask) return true;                       // 掩码没载入就按整块算，宁可能点也别点不动
  const rows = hitmask.masks[current] || hitmask.masks.idle;
  if (!rows) return true;
  const g = hitmask.grid;
  const gx = Math.min(g - 1, Math.max(0, Math.floor((clientX - r.left) / r.width * g)));
  const gy = Math.min(g - 1, Math.max(0, Math.floor((clientY - r.top) / r.height * g)));
  return rows[gy] && rows[gy][gx] === '1';
}

function bubbleHit(x, y) {
  if (!BUBBLE.classList.contains('on')) return false;
  const r = BUBBLE.getBoundingClientRect();
  return x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
}

let lastThrough = true;
window.addEventListener('mousemove', (e) => {
  const onPet = petHit(e.clientX, e.clientY);
  const interactive = onPet || bubbleHit(e.clientX, e.clientY);
  if (onPet !== overPet) {
    overPet = onPet;
    PET.classList.toggle('hot', onPet);
  }
  if (interactive !== !lastThrough) {
    lastThrough = !interactive;
    window.pet.setClickThrough(lastThrough);
  }
});

// 指针离开窗口时务必恢复穿透，否则会留下一块“看不见但点不动”的死区
window.addEventListener('mouseleave', () => {
  overPet = false;
  PET.classList.remove('hot');
  if (!lastThrough) { lastThrough = true; window.pet.setClickThrough(true); }
});

PET.addEventListener('click', (e) => {
  if (!petHit(e.clientX, e.clientY)) return;
  window.pet.send({ cmd: 'click' });
});

PET.addEventListener('dblclick', (e) => {
  if (petHit(e.clientX, e.clientY)) window.pet.send({ cmd: 'play' });
});

PET.addEventListener('contextmenu', (e) => {
  e.preventDefault();
  if (petHit(e.clientX, e.clientY)) window.pet.send({ cmd: 'quota' });
});

// ---------------------------------------------------------------
// 气泡
// ---------------------------------------------------------------
function showBubble() { BUBBLE.classList.add('on'); }
function hideBubble() {
  BUBBLE.classList.remove('on');
  CHIPS.innerHTML = '';
  streaming = false;
}

function renderChips(chips) {
  CHIPS.innerHTML = '';
  for (const c of chips || []) {
    const el = document.createElement('div');
    el.className = 'chip' + (c.tier === 'L2' ? ' l2' : '');
    el.textContent = c.label;
    if (!c.enabled) {
      el.setAttribute('disabled', '');
      el.title = c.reason || '当前不可用';
    } else {
      el.onclick = () => {
        CHIPS.innerHTML = '';
        window.pet.send({ cmd: 'chip', id: c.id });
      };
    }
    CHIPS.appendChild(el);
  }
}

function toast(text) {
  TOAST.textContent = text;
  TOAST.classList.add('on');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => TOAST.classList.remove('on'), 2200);
}

document.getElementById('close').onclick = () => window.pet.send({ cmd: 'dismiss' });
document.getElementById('wrong').onclick = () => {
  if (curRule) window.pet.send({ cmd: 'feedback', rule: curRule });
};

// ---------------------------------------------------------------
// 协议处理
// ---------------------------------------------------------------
window.pet.onBrain((msg) => {
  switch (msg.ev) {
    case 'ready':
      toast(msg.offline ? '离线演示模式' : '看山上线了');
      break;

    case 'anim':
      setAnim(msg.name);
      break;

    case 'bubble':
      curRule = msg.rule || '';
      BTEXT.textContent = msg.text || '';
      renderChips(msg.chips);
      showBubble();
      break;

    case 'stream_begin':
      streaming = true;
      BTEXT.textContent = '';
      BTEXT.innerHTML = '<span class="cursor">&nbsp;</span>';
      showBubble();
      break;

    case 'stream': {
      // 逐字追加，光标始终留在末尾
      const cur = BTEXT.querySelector('.cursor');
      const node = document.createTextNode(msg.delta || '');
      if (cur) BTEXT.insertBefore(node, cur);
      else BTEXT.appendChild(node);
      BTEXT.scrollTop = BTEXT.scrollHeight;
      break;
    }

    case 'stream_end':
      BTEXT.querySelector('.cursor')?.remove();
      streaming = false;
      break;

    case 'dismiss':
      hideBubble();
      break;

    case 'toast':
      toast(msg.text || '');
      break;

    case 'quota': {
      const d = msg.data || {};
      if (d.offline) { QINFO.textContent = '离线演示'; break; }
      const z = d.zhida_openai, s = d.zhihu_search;
      QINFO.textContent = z && s
        ? `直答 ${z.left}/${z.total} · 搜索 ${s.left}/${s.total}`
        : '';
      break;
    }

    case 'signal':
      // 信号本身不打扰用户，只在控制台留痕，方便调阈值
      console.log('[signal]', msg.rule, msg.confidence, msg.detail);
      break;
  }
});
