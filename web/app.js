const GOLDEN = Math.PI * (3 - Math.sqrt(5));
// 星图可用区域：左边让出侧栏，下边让出播放条；侧栏收起或播放条变高时更新
const PANEL_LEFT = 372;
let viewLeft = PANEL_LEFT;
let transportH = 170;

const canvas = document.getElementById("map");
const ctx = canvas.getContext("2d");
const player = document.getElementById("player");
const tip = document.getElementById("tip");

const cam = { x: 0, y: 0, k: 1 };
const state = {
  libraries: [],
  clusters: [],
  bounds: null,
  fitK: 1,
  hidden: new Set(),
  minDur: null,
  maxDur: null,
  query: "",
  searchActive: false,
  hitIds: new Set(),
  hitClusters: new Map(),
  results: null,
  resultsHidden: false,
  saved: { favorites: [], history: [] },
  savedTab: "fav",
  fromList: false,
  clusterById: new Map(),
  fileCache: new Map(),
  inflight: new Set(),
  selected: null,
  detail: null,
  hover: null,
  similarLabel: "",
  tree: new Map(),
  openFolders: new Set(),
  focus: null,
};

const sprites = new Map();
let raf = 0;
let drag = null;
let anim = null;
let searchSeq = 0;
let ensuresThisFrame = 0;
let playing = false;

// 画布尺寸在 resize 时量一次缓存起来；每个星团都要换算坐标，逐次读 clientWidth 很慢
let canvasW = 0;
let canvasH = 0;
function cssSize() {
  if (!canvasW) {
    canvasW = canvas.clientWidth;
    canvasH = canvas.clientHeight;
  }
  return [canvasW, canvasH];
}

function origins() {
  const [w, h] = cssSize();
  return [viewLeft + (w - viewLeft) / 2, (h - transportH) / 2];
}

function worldToScreen(x, y) {
  const [ox, oy] = origins();
  return [(x - cam.x) * cam.k + ox, (y - cam.y) * cam.k + oy];
}

function screenToWorld(sx, sy) {
  const [ox, oy] = origins();
  return [cam.x + (sx - ox) / cam.k, cam.y + (sy - oy) / cam.k];
}

function clampK(k) {
  const fit = state.fitK || 0.01;
  return Math.max(fit * 0.3, Math.min(fit * 80, k));
}

function requestDraw() {
  if (raf) return;
  raf = requestAnimationFrame(() => {
    raf = 0;
    draw();
  });
}

function cancelAnim() {
  anim = null;
}

function animateCam(to) {
  const from = { x: cam.x, y: cam.y, k: cam.k };
  const t0 = performance.now();
  const token = {};
  anim = token;
  function step(now) {
    if (anim !== token) return;
    const t = Math.min(1, (now - t0) / 320);
    const e = 1 - (1 - t) ** 3;
    cam.x = from.x + (to.x - from.x) * e;
    cam.y = from.y + (to.y - from.y) * e;
    cam.k = from.k + (to.k - from.k) * e;
    draw();
    if (t < 1) requestAnimationFrame(step);
    else if (anim === token) anim = null;
  }
  requestAnimationFrame(step);
}

function fitCam(bounds) {
  const w = Math.max(24, bounds.maxX - bounds.minX);
  const h = Math.max(24, bounds.maxY - bounds.minY);
  const [cssW, cssH] = cssSize();
  const k = Math.min((cssW - viewLeft - 80) / w, (cssH - transportH - 36) / h);
  return { x: (bounds.minX + bounds.maxX) / 2, y: (bounds.minY + bounds.maxY) / 2, k };
}

function fitBounds(bounds, animate) {
  const next = fitCam(bounds);
  state.fitK = next.k;
  if (animate) animateCam(next);
  else {
    cam.x = next.x;
    cam.y = next.y;
    cam.k = next.k;
    requestDraw();
  }
}

function zoomToCluster(cluster) {
  const [cssW, cssH] = cssSize();
  const k = clampK(Math.min(cssW - viewLeft - 120, cssH - transportH - 80) * 0.32 / cluster.r);
  animateCam({ x: cluster.x, y: cluster.y, k });
}

function starWorld(cluster, ord, n) {
  const rr = cluster.r * Math.sqrt((ord + 0.5) / Math.max(n, 1)) * 0.9;
  const a = ord * GOLDEN;
  return [cluster.x + Math.cos(a) * rr, cluster.y + Math.sin(a) * rr];
}

function durationOk(duration) {
  const d = duration || 0;
  if (state.minDur != null && d < state.minDur) return false;
  if (state.maxDur != null && d > state.maxDur) return false;
  return true;
}

function clusterShown(cluster) {
  if (state.hidden.has(cluster.db)) return false;
  if (state.minDur != null && cluster.max_d < state.minDur) return false;
  if (state.maxDur != null && cluster.min_d > state.maxDur) return false;
  if (state.searchActive && !(state.hitClusters.get(cluster.id) > 0)) return false;
  return true;
}

function libShown(lib) {
  if (state.hidden.has(lib.name)) return false;
  if (!state.searchActive && state.minDur == null && state.maxDur == null) return true;
  return state.clusters.some((cluster) => cluster.db === lib.name && clusterShown(cluster));
}

const hslaCache = new Map();
function hsla(h, a) {
  const key = Math.round(h) * 1000 + Math.round(a * 1000);
  let s = hslaCache.get(key);
  if (!s) {
    s = `hsla(${Math.round(h)}, 78%, 68%, ${Math.round(a * 1000) / 1000})`;
    if (hslaCache.size > 20000) hslaCache.clear();
    hslaCache.set(key, s);
  }
  return s;
}

function glow(hue, strength) {
  const key = `${hue}:${strength}`;
  const cached = sprites.get(key);
  if (cached) return cached;
  const sprite = document.createElement("canvas");
  sprite.width = sprite.height = 160;
  const g = sprite.getContext("2d");
  const grd = g.createRadialGradient(80, 80, 0, 80, 80, 80);
  grd.addColorStop(0, `hsla(${hue}, 85%, 76%, ${0.5 * strength})`);
  grd.addColorStop(0.25, `hsla(${hue}, 78%, 60%, ${0.2 * strength})`);
  grd.addColorStop(0.6, `hsla(${hue}, 70%, 48%, ${0.06 * strength})`);
  grd.addColorStop(1, `hsla(${hue}, 70%, 40%, 0)`);
  g.fillStyle = grd;
  g.fillRect(0, 0, 160, 160);
  sprites.set(key, sprite);
  return sprite;
}

function resize() {
  const dpr = window.devicePixelRatio || 1;
  canvasW = 0;
  canvas.width = Math.round(canvas.clientWidth * dpr);
  canvas.height = Math.round(canvas.clientHeight * dpr);
  seaResize();
  requestDraw();
}

// ---- 生命感：星星轻微流动 + 深海背景 ----
// 星星的偏移只在绘制时加，命中检测仍用原位置（偏移不到 2 像素，点击容差 11 像素）。
// 整体限 30 帧，页面隐藏时停；系统设了减少动画时只画静态背景。
const reduceMotion = Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
const motionOn = !reduceMotion;
let motionT = 0;
let flowX = 0;
let flowY = 0;

function flow(sx, sy, seed, amp) {
  if (!motionOn) {
    flowX = 0;
    flowY = 0;
    return;
  }
  const a = ((seed * 0.6180339887) % 1) * 6.2832;
  const b = ((seed * 0.4142135623) % 1) * 6.2832;
  const t = motionT;
  // 一层随位置缓慢推进的"水流"，邻近的星一起动；再叠一层每颗星自己的不规则抖动
  const cx = Math.sin(sy * 0.011 + t * 0.55) + 0.6 * Math.sin(sx * 0.007 - t * 0.37);
  const cy = Math.cos(sx * 0.009 + t * 0.43) + 0.6 * Math.sin(sy * 0.006 + t * 0.29);
  const jx = Math.sin(t * 0.83 + a) + 0.5 * Math.sin(t * 1.97 + b * 1.7);
  const jy = Math.cos(t * 0.71 + b) + 0.5 * Math.sin(t * 1.53 + a * 2.3);
  flowX = amp * (0.45 * cx + 0.35 * jx);
  flowY = amp * (0.45 * cy + 0.35 * jy);
}

function twinkle(seed) {
  if (!motionOn) return 1;
  const a = ((seed * 0.7548776662) % 1) * 6.2832;
  const v = 0.84 + 0.16 * Math.sin(motionT * (0.9 + ((seed * 0.31) % 1) * 1.4) + a);
  return Math.round(v * 16) / 16; // 分 16 档，配合 hsla 的字符串缓存
}

// 深海背景：画在半分辨率的 #sea 上。底色和远处的光一次画好缓存，
// 每帧只叠几道缓慢摆动的顶光和往下飘的海雪，开销很小。
const sea = document.getElementById("sea");
const seaCtx = sea.getContext("2d");
const SEA_SCALE = 0.5;
let seaBase = null;
// 背景跟着镜头动：按每帧镜头的变化累加，跨视图切换也不会跳
const bg = { panX: 0, panY: 0, zoom: 0, camX: null, camY: 0, camK: 1, drawnAt: -1 };
let shaftSprite = null;
const shafts = [];
const snow = [];

function seededRandom(seed) {
  return () => {
    seed = (seed * 16807) % 2147483647;
    return (seed - 1) / 2147483646;
  };
}

function makeSeaBase(w, h) {
  const base = document.createElement("canvas");
  base.width = w;
  base.height = h;
  const g = base.getContext("2d");
  // 上面透一点蓝绿，越往下越接近黑
  const depth = g.createLinearGradient(0, 0, 0, h);
  depth.addColorStop(0, "#0b2a3d");
  depth.addColorStop(0.35, "#071a2b");
  depth.addColorStop(0.75, "#040d1a");
  depth.addColorStop(1, "#020610");
  g.fillStyle = depth;
  g.fillRect(0, 0, w, h);
  // 水面方向的一团散射光
  const haze = g.createRadialGradient(w * 0.62, -h * 0.15, 0, w * 0.62, -h * 0.15, h * 0.95);
  haze.addColorStop(0, "rgba(70, 160, 190, 0.22)");
  haze.addColorStop(0.5, "rgba(30, 100, 140, 0.08)");
  haze.addColorStop(1, "rgba(0, 0, 0, 0)");
  g.fillStyle = haze;
  g.fillRect(0, 0, w, h);
  // 底部更深的暗影
  const floor = g.createRadialGradient(w * 0.5, h * 1.25, 0, w * 0.5, h * 1.25, h * 0.9);
  floor.addColorStop(0, "rgba(0, 0, 0, 0.55)");
  floor.addColorStop(1, "rgba(0, 0, 0, 0)");
  g.fillStyle = floor;
  g.fillRect(0, 0, w, h);
  return base;
}

function makeShaftSprite() {
  // 一道竖直的光柱：横向两边淡出，纵向往下淡出
  const c = document.createElement("canvas");
  c.width = 64;
  c.height = 256;
  const g = c.getContext("2d");
  const across = g.createLinearGradient(0, 0, 64, 0);
  across.addColorStop(0, "rgba(120, 210, 230, 0)");
  across.addColorStop(0.5, "rgba(120, 210, 230, 1)");
  across.addColorStop(1, "rgba(120, 210, 230, 0)");
  g.fillStyle = across;
  g.fillRect(0, 0, 64, 256);
  g.globalCompositeOperation = "destination-in";
  const down = g.createLinearGradient(0, 0, 0, 256);
  down.addColorStop(0, "rgba(0, 0, 0, 1)");
  down.addColorStop(0.55, "rgba(0, 0, 0, 0.35)");
  down.addColorStop(1, "rgba(0, 0, 0, 0)");
  g.fillStyle = down;
  g.fillRect(0, 0, 64, 256);
  return c;
}

function seaResize() {
  const w = Math.max(1, Math.round(sea.clientWidth * SEA_SCALE));
  const h = Math.max(1, Math.round(sea.clientHeight * SEA_SCALE));
  if (sea.width === w && sea.height === h && seaBase) return;
  sea.width = w;
  sea.height = h;
  seaBase = makeSeaBase(w, h);
  shaftSprite = shaftSprite || makeShaftSprite();
  const rnd = seededRandom(23);
  shafts.length = 0;
  for (let i = 0; i < 5; i += 1) {
    shafts.push({
      x: (0.3 + 0.13 * i + (rnd() - 0.5) * 0.08) * w,
      width: (0.05 + rnd() * 0.07) * w,
      len: (0.65 + rnd() * 0.35) * h,
      lean: -0.18 - rnd() * 0.1,
      alpha: 0.035 + rnd() * 0.04,
      seed: rnd() * 100,
    });
  }
  snow.length = 0;
  const count = Math.round(Math.min(220, Math.max(80, (w * h) / 900)));
  for (let i = 0; i < count; i += 1) {
    const near = rnd();
    snow.push({
      depth: near,
      x: rnd() * w,
      y: rnd() * h,
      size: near > 0.9 ? 1.5 : 1,
      alpha: 0.12 + near * 0.32,
      fall: 1.2 + near * 3.5,
      seed: rnd() * 100,
    });
  }
  drawSea(0);
}

function trackCamera() {
  if (bg.camX === null) {
    bg.camX = cam.x;
    bg.camY = cam.y;
    bg.camK = cam.k;
    return false;
  }
  if (bg.camX === cam.x && bg.camY === cam.y && bg.camK === cam.k) return false;
  const [w, h] = cssSize();
  const clamp = (v, lim) => Math.max(-lim, Math.min(lim, v));
  bg.panX += clamp((bg.camX - cam.x) * cam.k, w);
  bg.panY += clamp((bg.camY - cam.y) * cam.k, h);
  bg.zoom = Math.max(-2.5, Math.min(4, bg.zoom + clamp(Math.log(cam.k / bg.camK), 0.6)));
  bg.camX = cam.x;
  bg.camY = cam.y;
  bg.camK = cam.k;
  return true;
}

// 星图重画时如果镜头动了，背景同一帧跟着重画，避免背景只有 30 帧而星图 60 帧
function syncSea() {
  if (trackCamera()) drawSea(0);
}

function wrap(v, size) {
  const r = v % size;
  return r < 0 ? r + size : r;
}

function drawSea(dt) {
  const g = seaCtx;
  const w = sea.width;
  const h = sea.height;
  if (!seaBase) return;
  if (dt > 0) trackCamera();
  const S = SEA_SCALE;
  g.setTransform(1, 0, 0, 1, 0, 0);
  g.globalAlpha = 1;
  g.globalCompositeOperation = "source-over";

  // 远处的水：放大时只略微放大，平移时只略微移动，移动量不超出画面边缘
  const bs = Math.exp(Math.max(0, bg.zoom) * 0.07) * 1.04;
  const maxX = ((bs - 1) * w) / 2;
  const maxY = ((bs - 1) * h) / 2;
  const tx = Math.max(-maxX, Math.min(maxX, bg.panX * 0.02 * S));
  const ty = Math.max(-maxY, Math.min(maxY, bg.panY * 0.02 * S));
  g.drawImage(seaBase, (w - w * bs) / 2 + tx, (h - h * bs) / 2 + ty, w * bs, h * bs);
  const t = motionT;

  // 顶光：跟远处的水一起移动
  g.globalCompositeOperation = "lighter";
  for (const s of shafts) {
    const sway = Math.sin(t * 0.07 + s.seed) * 0.06 + Math.sin(t * 0.031 + s.seed * 2) * 0.04;
    const flicker = 0.75 + 0.25 * Math.sin(t * 0.23 + s.seed * 3) * Math.sin(t * 0.13 + s.seed);
    g.save();
    g.translate(w / 2 + (s.x - w / 2) * bs + tx, -h * 0.05 + ty);
    g.rotate(s.lean + sway);
    g.globalAlpha = s.alpha * flicker;
    g.drawImage(shaftSprite, (-s.width * bs) / 2, 0, s.width * bs, s.len * bs);
    g.restore();
  }

  // 海雪：越近的颗粒跟镜头动得越多，放大时从中心往外散开，像在往前游
  g.globalCompositeOperation = "source-over";
  g.fillStyle = "rgb(190, 225, 235)";
  const W = w + 8;
  const H = h + 8;
  for (const p of snow) {
    if (dt > 0) {
      p.y += p.fall * dt;
      p.x += Math.sin(t * 0.4 + p.seed) * 1.6 * dt;
    }
    const zs = Math.max(0.35, Math.min(7, Math.exp(bg.zoom * (0.12 + 0.38 * p.depth))));
    const pf = (0.05 + 0.25 * p.depth) * S;
    const x = wrap((p.x - w / 2) * zs + w / 2 + bg.panX * pf + 4, W) - 4;
    const y = wrap((p.y - h / 2) * zs + h / 2 + bg.panY * pf + 4, H) - 4;
    const size = p.size * Math.min(2.6, Math.sqrt(zs));
    g.globalAlpha = p.alpha * (0.7 + 0.3 * Math.sin(t * 0.9 + p.seed));
    g.fillRect(x, y, size, size);
  }
  g.globalAlpha = 1;
}

// 侧栏/播放条里滚动时暂停背景动画，主线程留给滚动；停下 0.25 秒后恢复
let uiScrollUntil = 0;
document.addEventListener("scroll", (ev) => {
  if (ev.target instanceof Element && ev.target.closest(".panel, .transport")) uiScrollUntil = performance.now() + 250;
}, { capture: true, passive: true });

let lastTick = 0;
function life(now) {
  requestAnimationFrame(life);
  if (document.hidden || now - lastTick < 33) return;
  if (now < uiScrollUntil) {
    lastTick = now;
    return;
  }
  const dt = lastTick ? Math.min(0.1, (now - lastTick) / 1000) : 0;
  lastTick = now;
  motionT = now / 1000;
  drawSea(dt);
  // 镜头动画、过渡、拖动时它们自己会重画，这里不重复
  if (!anim && !state.trans && !raf && state.clusters.length) draw();
}
if (motionOn) requestAnimationFrame(life);

function draw() {
  const dpr = window.devicePixelRatio || 1;
  const [w, h] = cssSize();
  ensuresThisFrame = 0;
  starsLastFrame = starsThisFrame;
  starsThisFrame = 0;
  syncSea();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (state.trans) {
    drawTransition();
    return;
  }
  if (resultsActive()) {
    drawResultsDecor(1);
    drawResultsPoints();
    return;
  }

  ctx.globalCompositeOperation = "lighter";
  for (const lib of state.libraries) {
    if (!libShown(lib)) continue;
    const [sx, sy] = worldToScreen(lib.x, lib.y);
    const sr = lib.r * cam.k;
    if (sr < 12) continue;
    if (sx + sr < viewLeft - 40 || sx - sr > w + 40 || sy + sr < -40 || sy - sr > h + 40) continue;
    ctx.globalAlpha = 0.9;
    ctx.drawImage(glow(lib.hue, 0.65), sx - sr, sy - sr, sr * 2, sr * 2);
  }
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = "source-over";

  const labels = [];
  // 缩得很小时星团是一个个小点，按颜色分桶一次画完，比逐个 fillRect 快很多
  const dots = new Map();
  for (const cluster of state.clusters) {
    if (!clusterShown(cluster)) continue;
    const [sx, sy] = worldToScreen(cluster.x, cluster.y);
    const sr = cluster.r * cam.k;
    if (sx + sr < viewLeft - 30 || sx - sr > w + 30 || sy + sr < -30 || sy - sr > h + 30) continue;
    const hue = (cluster.hue + (cluster.id % 5) * 7) % 360;
    if (sr < 1.6) {
      flow(sx, sy, cluster.id, 0.9);
      const style = hsla(hue, 0.9 * twinkle(cluster.id));
      let list = dots.get(style);
      if (!list) dots.set(style, (list = []));
      list.push(sx + flowX, sy + flowY);
    } else if (sr < 16) {
      flow(sx, sy, cluster.id, 1.1);
      ctx.beginPath();
      ctx.fillStyle = hsla(hue, 0.38 * twinkle(cluster.id));
      ctx.arc(sx + flowX, sy + flowY, Math.max(1.6, sr * 0.62), 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.drawImage(glow(hue, 0.85), sx - sr * 1.65, sy - sr * 1.65, sr * 3.3, sr * 3.3);
    }
    if (state.selected && state.selected.cluster && state.selected.cluster.id === cluster.id && !state.selected.file) {
      ctx.beginPath();
      ctx.strokeStyle = "rgba(255,255,255,0.85)";
      ctx.lineWidth = 1.25;
      ctx.arc(sx, sy, Math.max(sr, 8), 0, Math.PI * 2);
      ctx.stroke();
    }
    if (sr > 22) labels.push({ cluster, sx, sy, sr });
    if (sr > 36) drawStars(cluster, hue);
  }

  for (const [style, list] of dots) {
    ctx.fillStyle = style;
    ctx.beginPath();
    for (let i = 0; i < list.length; i += 2) ctx.rect(list[i], list[i + 1], 1.6, 1.6);
    ctx.fill();
  }

  drawLabels(labels);
  drawLibraryNames();
  drawFocus();
}

function hueFor(db) {
  const lib = state.libraries.find((item) => item.name === db);
  return lib ? lib.hue : 210;
}

function resultsActive() {
  return Boolean(state.searchActive && state.results && !state.resultsHidden);
}

function groupHue(g) {
  const k = state.results ? Math.max(1, state.results.groups.length) : 1;
  return g < 0 ? 48 : Math.round((200 + (g * 360) / k) % 360);
}

function resultPointVisible(point) {
  return !state.hidden.has(point.db) && durationOk(point.duration);
}

function resultStyle(point) {
  const n = Math.max(1, state.results.n);
  const t = point.rank < 0 ? 0 : point.rank / n;
  const dur = point.duration || 0.25;
  const rad = point.rank < 0 ? 7 : Math.max(2.4, Math.min(6.4, 1.9 + Math.sqrt(dur) * 1.2)) * (1.12 - 0.35 * t);
  return { hue: groupHue(point.g), alpha: point.rank < 0 ? 1 : 0.98 - 0.5 * t, rad };
}

function drawResultPoint(point, sx, sy, style, alphaScale, selectedId) {
  ctx.beginPath();
  ctx.fillStyle = point.rank < 0 ? `rgba(255, 244, 214, ${alphaScale})` : hsla(style.hue, style.alpha * alphaScale);
  ctx.arc(sx, sy, style.rad, 0, Math.PI * 2);
  ctx.fill();
  if (point.rank < 0) {
    ctx.drawImage(glow(48, 1), sx - 34, sy - 34, 68, 68);
  }
  if (point.id === selectedId) {
    ctx.beginPath();
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.5;
    ctx.arc(sx, sy, style.rad + 4, 0, Math.PI * 2);
    ctx.stroke();
  }
}

function resultPoints() {
  const r = state.results;
  return r.seed ? [r.seed, ...r.points] : r.points;
}

function drawResultsPoints() {
  const [w, h] = cssSize();
  const selectedId = state.selected && state.selected.file ? state.selected.file.id : null;
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = "source-over";
  const list = resultPoints();
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const point = list[i];
    if (!resultPointVisible(point)) continue;
    let [sx, sy] = worldToScreen(point.x, point.y);
    if (sx < viewLeft - 20 || sx > w + 20 || sy < -20 || sy > h + 20) continue;
    flow(sx, sy, point.id, 1.4);
    sx += flowX;
    sy += flowY;
    drawResultPoint(point, sx, sy, resultStyle(point), 1, selectedId);
  }
}

function drawResultsDecor(alpha) {
  const r = state.results;
  if (!r || alpha <= 0) return;
  const [cx, cy] = worldToScreen(0, 0);
  const R = r.radius * cam.k;
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.lineWidth = 1;
  for (const f of [0.34, 0.67, 1]) {
    ctx.beginPath();
    ctx.strokeStyle = `rgba(190, 205, 255, ${f === 1 ? 0.14 : 0.08})`;
    ctx.setLineDash(f === 1 ? [] : [3, 6]);
    ctx.arc(cx, cy, R * f + 4, 0, Math.PI * 2);
    ctx.stroke();
  }
  ctx.setLineDash([]);
  if (r.groups.length > 1) {
    ctx.strokeStyle = "rgba(190, 205, 255, 0.07)";
    for (const g of r.groups) {
      ctx.beginPath();
      ctx.moveTo(cx + Math.cos(g.a0) * R * 0.1, cy + Math.sin(g.a0) * R * 0.1);
      ctx.lineTo(cx + Math.cos(g.a0) * (R + 4), cy + Math.sin(g.a0) * (R + 4));
      ctx.stroke();
    }
  }
  ctx.font = "11px Segoe UI, Microsoft YaHei, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillStyle = "rgba(200, 210, 240, 0.45)";
  ctx.fillText(r.seed ? "" : "越靠中心越相关", cx, cy + R + 18);
  ctx.font = "600 12px Segoe UI, Microsoft YaHei, sans-serif";
  ctx.shadowColor = "rgba(0,0,0,0.85)";
  ctx.shadowBlur = 6;
  for (const g of r.groups) {
    if (r.groups.length === 1) break;
    const lx = cx + Math.cos(g.angle) * (R + 16);
    const ly = cy + Math.sin(g.angle) * (R + 16);
    const c = Math.cos(g.angle);
    ctx.textAlign = c > 0.25 ? "left" : c < -0.25 ? "right" : "center";
    ctx.fillStyle = `hsla(${groupHue(g.id)}, 80%, 78%, 0.95)`;
    ctx.fillText(`${g.label}  ${g.n}`, lx, ly);
  }
  ctx.restore();
}

function hitTestResults(sx, sy) {
  let best = null;
  let bestD = 11;
  for (const point of resultPoints()) {
    if (!resultPointVisible(point)) continue;
    const [fx, fy] = worldToScreen(point.x, point.y);
    const d = Math.hypot(fx - sx, fy - sy);
    if (d < bestD) {
      bestD = d;
      best = { type: "file", file: point, cluster: clusterInfo(point), sx: fx, sy: fy };
    }
  }
  return best;
}

function clusterInfo(point) {
  const cluster = state.clusterById.get(point.cluster_id);
  if (cluster) return cluster;
  const lib = state.libraries.find((item) => item.name === point.db);
  const label = lib ? lib.label : point.db;
  return { id: point.cluster_id, name: label, label, db: point.db, n: 0, min_d: 0, max_d: 0 };
}

function resultsBounds() {
  const R = state.results.radius * 1.42 + 4;
  return { minX: -R, minY: -R, maxX: R, maxY: R };
}

function screenWith(view, x, y) {
  const [ox, oy] = origins();
  return [(x - view.x) * view.k + ox, (y - view.y) * view.k + oy];
}

// 过渡：星星在屏幕坐标里从旧位置飞到新位置。
function runTransition(items, toCam, decor, onDone) {
  const token = {};
  state.trans = { token, items, t: 0, decor, onDone };
  anim = null;
  cam.x = toCam.x;
  cam.y = toCam.y;
  cam.k = toCam.k;
  const t0 = performance.now();
  function step(now) {
    if (!state.trans || state.trans.token !== token) return;
    state.trans.t = Math.min(1, (now - t0) / 700);
    draw();
    if (state.trans.t < 1) requestAnimationFrame(step);
    else {
      const done = state.trans.onDone;
      state.trans = null;
      if (done) done();
      requestDraw();
    }
  }
  requestAnimationFrame(step);
}

function endTransition() {
  if (!state.trans) return;
  state.trans.t = 1;
  const done = state.trans;
  state.trans = null;
  if (done.onDone) done.onDone();
  requestDraw();
}

function drawTransition() {
  const tr = state.trans;
  const t = tr.t;
  const e = t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2;
  if (tr.decor) drawResultsDecor(Math.max(0, (t - 0.55) / 0.45));
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = "source-over";
  for (const item of tr.items) {
    const sx = item.x0 + (item.x1 - item.x0) * e;
    const sy = item.y0 + (item.y1 - item.y0) * e;
    const style = {
      hue: item.h0 + (item.h1 - item.h0) * e,
      alpha: item.a0 + (item.a1 - item.a0) * e,
      rad: item.r0 + (item.r1 - item.r0) * e,
    };
    drawResultPoint(item.point, sx, sy, style, 1, null);
  }
}

function globalStarScreen(point, view) {
  const cluster = state.clusterById.get(point.cluster_id);
  if (!cluster) return null;
  const files = state.fileCache.get(cluster.id);
  let wx = cluster.x;
  let wy = cluster.y;
  const file = files && files.find((item) => item.id === point.id);
  if (file) [wx, wy] = starWorld(cluster, file.ord, cluster.n || files.length);
  else {
    const a = (point.rank + 1) * GOLDEN;
    const rr = cluster.r * 0.5 * Math.sqrt(((point.rank % 37) + 0.5) / 37);
    wx += Math.cos(a) * rr;
    wy += Math.sin(a) * rr;
  }
  return screenWith(view, wx, wy);
}

function enterResults(view) {
  const prev = state.results && !state.resultsHidden ? state.results : null;
  const prevCam = { x: cam.x, y: cam.y, k: cam.k };
  const prevPos = new Map();
  if (prev) {
    for (const point of prev.seed ? [prev.seed, ...prev.points] : prev.points) {
      const style = resultStyle(point);
      const [sx, sy] = screenWith(prevCam, point.x, point.y);
      prevPos.set(point.id, { sx, sy, style });
    }
  } else if (!state.globalCam) {
    state.globalCam = prevCam;
    state.globalFitK = state.fitK;
  }
  state.results = view;
  state.resultsHidden = false;
  const toCam = fitCam(resultsBounds());
  state.fitK = toCam.k;
  const [w, h] = cssSize();
  const items = [];
  for (const point of resultPoints()) {
    if (!resultPointVisible(point)) continue;
    const style = resultStyle(point);
    const [x1, y1] = screenWith(toCam, point.x, point.y);
    const old = prevPos.get(point.id);
    let x0;
    let y0;
    let r0 = 1.4;
    let a0 = 0.1;
    let h0 = style.hue;
    if (old) {
      [x0, y0] = [old.sx, old.sy];
      [r0, a0, h0] = [old.style.rad, old.style.alpha, old.style.hue];
    } else {
      const from = prev ? null : globalStarScreen(point, prevCam);
      if (from) [x0, y0] = from;
      else {
        const [cx, cy] = screenWith(toCam, 0, 0);
        [x0, y0] = [cx, cy];
      }
      a0 = 0.35;
    }
    if (x0 < -200 || x0 > w + 200 || y0 < -200 || y0 > h + 200) {
      x0 = Math.max(-40, Math.min(w + 40, x0));
      y0 = Math.max(-40, Math.min(h + 40, y0));
    }
    items.push({ point, x0, y0, x1, y1, r0, r1: style.rad, a0, a1: style.alpha, h0, h1: style.hue });
  }
  runTransition(items, toCam, true, null);
}

function leaveResults(animate) {
  const view = state.results;
  const back = state.globalCam || (state.bounds ? fitCam(state.bounds) : { x: cam.x, y: cam.y, k: cam.k });
  const fitK = state.globalFitK || (state.bounds ? fitCam(state.bounds).k : state.fitK);
  const wasShown = resultsActive() || (view && !state.resultsHidden);
  state.results = null;
  state.resultsHidden = false;
  state.globalCam = null;
  state.globalFitK = null;
  updateResultsToggle();
  if (!view || !wasShown || !animate) {
    if (wasShown) {
      cam.x = back.x;
      cam.y = back.y;
      cam.k = back.k;
      state.fitK = fitK;
    }
    requestDraw();
    return;
  }
  const fromCam = { x: cam.x, y: cam.y, k: cam.k };
  const items = [];
  const [w, h] = cssSize();
  for (const point of view.seed ? [view.seed, ...view.points] : view.points) {
    if (state.hidden.has(point.db) || !durationOk(point.duration)) continue;
    const n = Math.max(1, view.n);
    const t = point.rank < 0 ? 0 : point.rank / n;
    const style = { hue: Math.round((200 + (Math.max(0, point.g) * 360) / Math.max(1, view.groups.length)) % 360), alpha: 0.98 - 0.5 * t, rad: 3 };
    const [x0, y0] = screenWith(fromCam, point.x, point.y);
    const to = globalStarScreen(point, back) || [x0, y0];
    const x1 = Math.max(-40, Math.min(w + 40, to[0]));
    const y1 = Math.max(-40, Math.min(h + 40, to[1]));
    items.push({ point, x0, y0, x1, y1, r0: style.rad, r1: 1.4, a0: style.alpha, a1: 0, h0: style.hue, h1: style.hue });
  }
  state.fitK = fitK;
  runTransition(items, back, false, null);
}

function exitSearch() {
  searchSeq += 1;
  endTransition();
  document.getElementById("q").value = "";
  state.query = "";
  state.searchActive = false;
  state.hitIds = new Set();
  state.hitClusters = new Map();
  document.getElementById("search-meta").textContent = "";
  const wasResults = resultsActive();
  leaveResults(wasResults);
  if (!wasResults && state.bounds) fitBounds(state.bounds, true);
  state.similarLabel = "";
  updateResultsToggle();
  updateSaveButton();
}

function updateResultsToggle() {
  const button = document.getElementById("results-toggle");
  if (!button) return;
  const show = Boolean(state.searchActive && state.results);
  button.hidden = !show;
  button.textContent = state.resultsHidden ? "回到结果视图" : "在星图里看";
  document.getElementById("results-bar").hidden = !state.searchActive;
  placeResultsBar();
}

// 找相似时，结果说明和「返回星云 / 在星图里看」放到底栏；普通搜索仍在侧栏搜索框下面
function placeResultsBar() {
  const bar = document.getElementById("results-bar");
  const row = document.getElementById("transport-results");
  const bottom = Boolean(state.searchActive);
  if (bottom && bar.parentElement !== row) row.append(bar);
  if (!bottom && bar.parentElement === row) document.getElementById("search-meta").after(bar);
  if (row.hidden === bottom) {
    row.hidden = !bottom;
    measureTransport();
    requestDraw();
  }
}

function toggleResults() {
  if (!state.results) return;
  endTransition();
  if (state.resultsHidden) {
    state.resultsHidden = false;
    state.globalCam = { x: cam.x, y: cam.y, k: cam.k };
    state.globalFitK = state.fitK;
    fitBounds(resultsBounds(), true);
  } else {
    state.resultsHidden = true;
    if (state.globalCam) {
      cam.x = state.globalCam.x;
      cam.y = state.globalCam.y;
      cam.k = state.globalCam.k;
      state.fitK = state.globalFitK || state.fitK;
    }
    state.globalCam = null;
    fitMatchedClusters();
  }
  updateResultsToggle();
}

function fitMatchedClusters() {
  const matched = state.clusters.filter((cluster) => state.hitClusters.get(cluster.id) > 0 && !state.hidden.has(cluster.db));
  if (matched.length === 1) zoomToCluster(matched[0]);
  else if (matched.length > 1 && matched.length <= 450) {
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const cluster of matched) {
      minX = Math.min(minX, cluster.x - cluster.r);
      maxX = Math.max(maxX, cluster.x + cluster.r);
      minY = Math.min(minY, cluster.y - cluster.r);
      maxY = Math.max(maxY, cluster.y + cluster.r);
    }
    fitBounds({ minX, minY, maxX, maxY }, true);
  } else if (state.bounds) {
    fitBounds(state.bounds, true);
  } else {
    requestDraw();
  }
}

// 同一颜色的星星合成一条路径一次填充；屏幕外的跳过；世界坐标算一次存在文件上。
// 屏幕上星星很多时不做闪烁，每个星团只剩一两次填充。
const starBatch = new Map();
let starsThisFrame = 0;
// 按上一帧画面内的星星总数决定，整屏一起停或一起动
let starsLastFrame = 0;

function drawStars(cluster, hue) {
  const files = state.fileCache.get(cluster.id);
  if (!files) {
    ensureFiles(cluster.id);
    return;
  }
  const n = cluster.n || files.length;
  const selectedId = state.selected && state.selected.file ? state.selected.file.id : null;
  const [w, h] = cssSize();
  const [ox, oy] = origins();
  const busy = starsLastFrame > 3000;
  const base = state.searchActive ? 0.28 : 0.92;
  const plain = hsla(hue, base);
  let selected = null;
  starBatch.clear();
  for (const file of files) {
    if (!durationOk(file.duration)) continue;
    if (file._c !== cluster.id || file._n !== n) {
      const [wx, wy] = starWorld(cluster, file.ord, n);
      file._wx = wx;
      file._wy = wy;
      file._c = cluster.id;
      file._n = n;
      const dur = file.duration || 0.25;
      file._r = Math.max(1.5, Math.min(5.2, 1.25 + Math.sqrt(dur) * 1.15));
    }
    let sx = (file._wx - cam.x) * cam.k + ox;
    let sy = (file._wy - cam.y) * cam.k + oy;
    if (sx < viewLeft - 8 || sx > w + 8 || sy < -8 || sy > h + 8) continue;
    starsThisFrame += 1;
    if (!busy) {
      flow(sx, sy, file.id, 1.6);
      sx += flowX;
      sy += flowY;
    }
    const hot = state.searchActive && state.hitIds.has(file.id);
    const rad = hot ? file._r + 1.1 : file._r;
    const style = hot ? "rgba(255, 236, 196, 0.98)" : busy ? plain : hsla(hue, base * twinkle(file.id));
    let list = starBatch.get(style);
    if (!list) starBatch.set(style, (list = []));
    list.push(sx, sy, rad);
    if (file.id === selectedId) selected = [sx, sy, rad];
  }
  for (const [style, list] of starBatch) {
    ctx.fillStyle = style;
    ctx.beginPath();
    for (let i = 0; i < list.length; i += 3) {
      ctx.moveTo(list[i] + list[i + 2], list[i + 1]);
      ctx.arc(list[i], list[i + 1], list[i + 2], 0, Math.PI * 2);
    }
    ctx.fill();
  }
  if (selected) {
    ctx.beginPath();
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.4;
    ctx.arc(selected[0], selected[1], selected[2] + 4, 0, Math.PI * 2);
    ctx.stroke();
  }
}

function drawLabels(list) {
  list.sort((a, b) => b.cluster.n - a.cluster.n);
  const placed = [];
  ctx.font = "12px Segoe UI, Microsoft YaHei, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  let drawn = 0;
  for (const item of list) {
    if (drawn >= 24) break;
    const y = item.sy - item.sr - 3;
    if (item.sx < viewLeft + 8) continue;
    if (placed.some((p) => Math.hypot(p.x - item.sx, p.y - y) < 48)) continue;
    ctx.shadowColor = "rgba(0,0,0,0.8)";
    ctx.shadowBlur = 6;
    ctx.fillStyle = "rgba(244,247,255,0.92)";
    ctx.fillText(item.cluster.name, item.sx, y);
    placed.push({ x: item.sx, y });
    drawn += 1;
  }
  ctx.shadowBlur = 0;
}

function drawLibraryNames() {
  ctx.font = "600 13px Segoe UI, Microsoft YaHei, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  const [w] = cssSize();
  for (const lib of state.libraries) {
    if (!libShown(lib)) continue;
    const sr = lib.r * cam.k;
    if (sr < 70 || sr > 1100) continue;
    const [sx, sy] = worldToScreen(lib.x, lib.y - lib.r);
    if (sx < viewLeft + 20 || sx > w - 20) continue;
    ctx.shadowColor = "rgba(0,0,0,0.8)";
    ctx.shadowBlur = 8;
    ctx.fillStyle = "rgba(236,242,255,0.94)";
    ctx.fillText(lib.label, sx, sy - 8);
  }
  ctx.shadowBlur = 0;
}

function ensureFiles(id) {
  if (state.fileCache.has(id) || state.inflight.has(id) || ensuresThisFrame >= 6) return;
  ensuresThisFrame += 1;
  state.inflight.add(id);
  fetch(`/api/cluster/${id}`)
    .then((res) => res.json())
    .then((data) => {
      state.fileCache.set(id, data.files || []);
      state.inflight.delete(id);
      requestDraw();
    })
    .catch(() => state.inflight.delete(id));
}

function hitTest(sx, sy) {
  if (state.trans) return null;
  if (resultsActive()) return hitTestResults(sx, sy);
  let best = null;
  let bestD = 10;
  for (const cluster of state.clusters) {
    if (!clusterShown(cluster)) continue;
    const sr = cluster.r * cam.k;
    if (sr < 36 || !state.fileCache.has(cluster.id)) continue;
    const [cx, cy] = worldToScreen(cluster.x, cluster.y);
    if (Math.hypot(cx - sx, cy - sy) > sr + 12) continue;
    const files = state.fileCache.get(cluster.id);
    const n = cluster.n || files.length;
    for (const file of files) {
      if (!durationOk(file.duration)) continue;
      const [wx, wy] = starWorld(cluster, file.ord, n);
      const [fx, fy] = worldToScreen(wx, wy);
      const d = Math.hypot(fx - sx, fy - sy);
      if (d <= 11 && d < bestD) {
        bestD = d;
        best = { type: "file", file, cluster, sx: fx, sy: fy };
      }
    }
  }
  if (best) return best;
  let bestCluster = null;
  let bestCd = Infinity;
  for (const cluster of state.clusters) {
    if (!clusterShown(cluster)) continue;
    const [cx, cy] = worldToScreen(cluster.x, cluster.y);
    const sr = Math.max(12, cluster.r * cam.k);
    const d = Math.hypot(cx - sx, cy - sy);
    if (d <= sr && d < bestCd) {
      bestCd = d;
      bestCluster = { type: "cluster", cluster, sx: cx, sy: cy };
    }
  }
  return bestCluster;
}

function fmtDur(seconds) {
  const s = Number(seconds) || 0;
  const m = Math.floor(s / 60);
  const rest = (s - m * 60).toFixed(3).padStart(6, "0");
  return `${m}:${rest}`;
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString("zh-CN");
}

function showTip(hit, x, y) {
  if (!hit || drag) {
    tip.classList.add("hidden");
    return;
  }
  if (hit.type === "file") {
    let hot = state.searchActive && state.hitIds.has(hit.file.id) ? "匹配" : hit.cluster.name;
    if (resultsActive() && hit.file.rank != null) {
      const group = state.results.groups[hit.file.g];
      hot = hit.file.rank < 0 ? "找相似的起点" : `第 ${hit.file.rank + 1} 相关${group ? ` · ${group.label}` : ""}`;
    }
    tip.innerHTML = `<b></b><span></span>`;
    tip.querySelector("b").textContent = hit.file.name;
    tip.querySelector("span").textContent = `${hit.cluster.label} · ${fmtDur(hit.file.duration)} · ${hot}`;
  } else {
    tip.innerHTML = `<b></b><span></span>`;
    tip.querySelector("b").textContent = hit.cluster.name;
    const hits = state.hitClusters.get(hit.cluster.id);
    const extra = hits ? ` · 匹配 ${fmtNum(hits)}` : "";
    tip.querySelector("span").textContent = `${hit.cluster.label} · ${fmtNum(hit.cluster.n)} 个文件${extra}`;
  }
  tip.classList.remove("hidden");
  tip.style.left = `${Math.min(x + 14, window.innerWidth - tip.offsetWidth - 12)}px`;
  tip.style.top = `${Math.min(y + 16, window.innerHeight - tip.offsetHeight - 12)}px`;
}

function setStatus(text) {
  document.getElementById("status").textContent = text || "";
}

function renderSelection() {
  const kicker = document.getElementById("detail-kicker");
  const name = document.getElementById("detail-name");
  const meta = document.getElementById("detail-meta");
  const desc = document.getElementById("detail-desc");
  const path = document.getElementById("detail-path");
  desc.textContent = "";
  const fileButtons = ["insert", "insert-new", "reveal", "similar", "favorite"];
  const selected = state.selected;
  if (!selected) {
    kicker.textContent = "未选中";
    name.textContent = "点一颗星，或点一个星团";
    meta.textContent = "";
    path.textContent = "";
    for (const id of fileButtons) document.getElementById(id).disabled = true;
    renderFavButton();
    renderSaved();
    syncTransport();
    return;
  }
  if (selected.file) {
    const detail = state.detail && state.detail.id === selected.file.id ? state.detail : null;
    kicker.textContent = detail ? detail.db.replace(/^DB:\s*/, "") : selected.cluster.name;
    name.textContent = selected.file.name;
    const duration = detail && detail.duration ? detail.duration : selected.file.duration;
    const bits = [];
    if (duration > 0) bits.push(fmtDur(duration));
    if (detail && detail.samplerate) bits.push(`${detail.samplerate} Hz`);
    if (detail && detail.channels) bits.push(`${detail.channels} ch`);
    if (detail && detail.album) bits.push(detail.album);
    meta.textContent = bits.join(" · ");
    desc.textContent = detail ? detail.description || "" : "";
    path.textContent = detail ? detail.path : selected.cluster.label;
    for (const id of fileButtons) document.getElementById(id).disabled = false;
    renderFavButton();
    renderSaved();
    syncTransport();
    return;
  }
  kicker.textContent = selected.cluster.db.replace(/^DB:\s*/, "");
  name.textContent = selected.cluster.name;
  const range = selected.cluster.max_d > 0
    ? ` · ${fmtDur(selected.cluster.min_d)} – ${fmtDur(selected.cluster.max_d)}`
    : "";
  meta.textContent = `${fmtNum(selected.cluster.n)} 个文件${range}`;
  path.textContent = selected.cluster.label;
  for (const id of fileButtons) document.getElementById(id).disabled = true;
  renderFavButton();
  renderSaved();
  syncTransport();
}

function selectFile(file, cluster, opts = {}) {
  state.fromList = Boolean(opts.fromList);
  state.selected = { file, cluster };
  state.detail = null;
  renderSelection();
  fetch(`/api/file/${file.id}`)
    .then((res) => res.json())
    .then((data) => {
      if (!state.selected || !state.selected.file || state.selected.file.id !== file.id) return;
      state.detail = data;
      renderSelection();
      if (data.exists === false) setStatus("索引里有这条，但磁盘上找不到文件");
    })
    .catch(() => setStatus("没有读到文件信息"));
  requestDraw();
  loadWaveform(file.id, Boolean(opts.play));
}

function selectCluster(cluster) {
  state.selected = { cluster, file: null };
  state.detail = null;
  renderSelection();
  requestDraw();
  clearWaveform();
}

function clearSelection() {
  state.selected = null;
  state.detail = null;
  renderSelection();
  requestDraw();
  clearWaveform();
}

const waveCanvas = document.getElementById("wave");
const waveCtx = waveCanvas.getContext("2d");
const waveState = { id: null, peaks: null, duration: 0, token: 0, url: "" };
const waveSel = { start: null, end: null };
let waveDrag = null;
let audioCtx = null;

function audioContext() {
  if (!audioCtx) audioCtx = new AudioContext();
  return audioCtx;
}

function syncTransport() {
  const hasFile = Boolean(state.selected && state.selected.file);
  const active = hasFile && player.src && !player.paused;
  const play = document.getElementById("play");
  const stop = document.getElementById("stop");
  play.disabled = !hasFile;
  stop.disabled = !hasFile;
  play.classList.toggle("is-playing", active);
  play.setAttribute("aria-label", active ? "暂停" : "试听");
  paintWave();
}

function setWaveTime() {
  const duration = waveState.duration || player.duration || 0;
  const current = player.currentTime || 0;
  let text = `${fmtDur(current)} / ${fmtDur(duration || 0)}`;
  if (hasWaveSel()) {
    const [a, b] = waveSelRange();
    text += ` · 选区 ${fmtDur(a)}–${fmtDur(b)}`;
  }
  document.getElementById("wave-time").textContent = text;
}

function hasWaveSel() {
  return waveSel.start != null && waveSel.end != null && Math.abs(waveSel.end - waveSel.start) >= 0.01;
}

function waveSelRange() {
  return [Math.min(waveSel.start, waveSel.end), Math.max(waveSel.start, waveSel.end)];
}

function clearWaveSel() {
  waveSel.start = null;
  waveSel.end = null;
}

function waveTimeAt(clientX) {
  const duration = waveState.duration || player.duration;
  if (!duration) return null;
  const rect = waveCanvas.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  return ratio * duration;
}

function resizeWave() {
  const dpr = window.devicePixelRatio || 1;
  const width = waveCanvas.clientWidth;
  const height = waveCanvas.clientHeight;
  waveCanvas.width = Math.max(1, Math.round(width * dpr));
  waveCanvas.height = Math.max(1, Math.round(height * dpr));
  paintWave();
}

function paintWave() {
  const dpr = window.devicePixelRatio || 1;
  const width = waveCanvas.width;
  const height = waveCanvas.height;
  waveCtx.setTransform(1, 0, 0, 1, 0, 0);
  waveCtx.clearRect(0, 0, width, height);
  const mid = height / 2;
  waveCtx.strokeStyle = "rgba(255,255,255,0.12)";
  waveCtx.beginPath();
  waveCtx.moveTo(0, mid);
  waveCtx.lineTo(width, mid);
  waveCtx.stroke();
  const peaks = waveState.peaks;
  if (!peaks) {
    setWaveTime();
    return;
  }
  const duration = waveState.duration || player.duration || 0;
  const played = duration ? Math.min(1, (player.currentTime || 0) / duration) : 0;
  if (duration && hasWaveSel()) {
    const x0 = Math.min(waveSel.start, waveSel.end) / duration * width;
    const x1 = Math.max(waveSel.start, waveSel.end) / duration * width;
    waveCtx.fillStyle = "rgba(255, 214, 140, 0.16)";
    waveCtx.fillRect(x0, 0, Math.max(1, x1 - x0), height);
    waveCtx.strokeStyle = "rgba(255, 214, 140, 0.8)";
    waveCtx.lineWidth = dpr;
    waveCtx.strokeRect(x0, 0.5 * dpr, Math.max(1, x1 - x0), height - dpr);
  }
  const columns = peaks.length;
  for (let i = 0; i < columns; i += 1) {
    const x = (i + 0.5) * width / columns;
    const amp = peaks[i] * (height * 0.42);
    const past = (i + 0.5) / columns <= played;
    waveCtx.strokeStyle = past ? "rgba(213, 227, 255, 0.95)" : "rgba(147, 160, 194, 0.75)";
    waveCtx.lineWidth = Math.max(1, width / columns * 0.7);
    waveCtx.beginPath();
    waveCtx.moveTo(x, mid - amp);
    waveCtx.lineTo(x, mid + amp);
    waveCtx.stroke();
  }
  if (duration) {
    const head = played * width;
    waveCtx.strokeStyle = "#ffffff";
    waveCtx.lineWidth = 1.5 * dpr;
    waveCtx.beginPath();
    waveCtx.moveTo(head, 4 * dpr);
    waveCtx.lineTo(head, height - 4 * dpr);
    waveCtx.stroke();
  }
  setWaveTime();
}

function peaksFromBuffer(buffer, columns) {
  const channel = buffer.getChannelData(0);
  const size = Math.max(1, Math.floor(channel.length / columns));
  const peaks = new Float32Array(columns);
  for (let i = 0; i < columns; i += 1) {
    const start = i * size;
    let max = 0;
    for (let j = start; j < start + size && j < channel.length; j += 1) {
      const value = Math.abs(channel[j]);
      if (value > max) max = value;
    }
    peaks[i] = max;
  }
  return peaks;
}

function clearWaveform() {
  clearWaveSel();
  waveState.token += 1;
  waveState.id = null;
  waveState.peaks = null;
  waveState.duration = 0;
  if (waveState.url) URL.revokeObjectURL(waveState.url);
  waveState.url = "";
  player.pause();
  player.removeAttribute("src");
  player.load();
  playing = false;
  syncTransport();
}

function loadWaveform(id, autoplay) {
  clearWaveSel();
  const token = ++waveState.token;
  waveState.id = id;
  waveState.peaks = null;
  waveState.duration = 0;
  if (waveState.url) URL.revokeObjectURL(waveState.url);
  waveState.url = "";
  paintWave();
  fetch(`/api/audio/${id}`)
    .then((res) => {
      if (!res.ok) throw new Error("missing");
      return res.arrayBuffer();
    })
    .then(async (bytes) => {
      if (token !== waveState.token) return;
      const blobUrl = URL.createObjectURL(new Blob([bytes]));
      waveState.url = blobUrl;
      player.src = blobUrl;
      try {
        const decoded = await audioContext().decodeAudioData(bytes.slice(0));
        if (token !== waveState.token) return;
        const columns = Math.max(180, Math.round(waveCanvas.clientWidth || 800));
        waveState.peaks = peaksFromBuffer(decoded, columns);
        waveState.duration = decoded.duration;
      } catch (err) {
        if (token !== waveState.token) return;
        setStatus("这个格式画不出波形，仍可以试听");
      }
      paintWave();
      if (autoplay) player.play().catch(() => setStatus("浏览器播不了这个格式，可以插入到 REAPER 再听"));
    })
    .catch(() => {
      if (token === waveState.token) setStatus("读不到音频文件");
    });
}

function seekWave(clientX) {
  const duration = waveState.duration || player.duration;
  if (!duration || !player.src) return;
  const rect = waveCanvas.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  player.currentTime = ratio * duration;
  paintWave();
}

// 左右键：只挪播放光标，不开始播放。每次挪总长的 2%，按住 Shift 挪 10%。
function nudgeCursor(dir, big) {
  const duration = waveState.duration || player.duration;
  if (!duration || !player.src) return;
  const stepSec = duration * (big ? 0.1 : 0.02);
  player.currentTime = Math.min(duration, Math.max(0, (player.currentTime || 0) + dir * stepSec));
  setWaveTime();
  paintWave();
}

function preview(id) {
  if (waveState.id === id && player.src) {
    if (player.ended) player.currentTime = 0;
    player.play().catch(() => setStatus("浏览器播不了这个格式，可以插入到 REAPER 再听"));
    return;
  }
  if (!state.selected || !state.selected.file || state.selected.file.id !== id) {
    loadWaveform(id, true);
    return;
  }
  loadWaveform(id, true);
}

function stopPreview() {
  player.pause();
  if (player.src) player.currentTime = 0;
  playing = false;
  syncTransport();
}

function togglePreview() {
  if (!state.selected || !state.selected.file) return;
  if (player.src && !player.paused) {
    player.pause();
    return;
  }
  preview(state.selected.file.id);
}

function insertBody(id, mode) {
  const body = { id, mode };
  if (waveState.id === id && hasWaveSel()) {
    const [a, b] = waveSelRange();
    body.sel_start = a;
    body.sel_end = b;
  }
  return body;
}

// 在 REAPER 的 ReaWebAPI 窗口里时，插入交给启动脚本（Lua）直接做，不需要 reapy
const reaperHost = () => {
  const r = window.reaper;
  return r && r.host && r.events && r.lifecycle ? r : null;
};
const hostWaiting = new Map();
let hostReady = null;
let hostSeq = 0;

function hostListen() {
  const host = reaperHost();
  if (!hostReady) {
    hostReady = host.lifecycle.ready.then(() =>
      host.events.on("message", (payload) => {
        const text = typeof payload === "string" ? payload : payload && (payload.message ?? payload.text ?? payload.data);
        let msg;
        try { msg = typeof text === "string" ? JSON.parse(text) : text; } catch { return; }
        const done = msg && hostWaiting.get(String(msg.req));
        if (done) {
          hostWaiting.delete(String(msg.req));
          done(msg);
        }
      }),
    );
  }
  return hostReady;
}

async function insertViaHost(file, body) {
  await hostListen();
  let path = file.path;
  let duration = file.duration;
  if (!path) {
    const full = await (await fetch(`/api/file/${file.id}`)).json();
    path = full.path;
    duration = full.duration;
  }
  if (!path) return { ok: false, data: { error: "索引里没有这个文件的路径" } };
  const req = String(++hostSeq);
  const num = (v) => (v == null ? "" : String(v));
  const line = ["insert", req, body.mode, num(body.sel_start), num(body.sel_end), num(duration), path].join("\t");
  const reply = new Promise((resolve) => {
    hostWaiting.set(req, resolve);
    setTimeout(() => {
      if (hostWaiting.delete(req)) resolve({ ok: false, error: "REAPER 没有回应。请重新运行「音效星云」动作，再插入" });
    }, 8000);
  });
  await reaperHost().host.send(line);
  const msg = await reply;
  if (!msg.ok) return { ok: false, data: { error: `没能插入 REAPER：${msg.error || "未知错误"}` } };
  fetch("/api/insert_log", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: file.id, mode: body.mode }),
  }).then(() => loadSaved()).catch(() => {});
  return { ok: true, data: msg };
}

async function insertViaServer(body) {
  const res = await fetch("/api/insert", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (res.ok) loadSaved();
  return { ok: res.ok, data };
}

async function insert(mode) {
  if (!state.selected || !state.selected.file) return;
  const file = state.selected.file;
  setStatus("正在插入 REAPER…");
  const body = insertBody(file.id, mode);
  let result;
  try {
    result = reaperHost() ? await insertViaHost(file, body) : await insertViaServer(body);
  } catch (err) {
    result = { ok: false, data: { error: `插入失败：${err && err.message ? err.message : err}` } };
  }
  const data = result.data;
  if (!result.ok) {
    setStatus(data.error || "插入失败");
    return;
  }
  const part = data.offset > 0 || hasWaveSel() ? `选区 ${fmtDur(data.length)}` : "整个文件";
  setStatus(`已插入${part}到「${data.track}」，从光标处开始`);
}

// 收藏 / 最近插入
function loadSaved() {
  return fetch("/api/library")
    .then((res) => res.json())
    .then((data) => {
      state.saved = { favorites: data.favorites || [], history: data.history || [] };
      renderSaved();
    })
    .catch(() => {});
}

function savedItems() {
  return state.savedTab === "fav" ? state.saved.favorites : state.saved.history;
}

function fmtAgo(at) {
  const s = Date.now() / 1000 - at;
  if (s < 60) return "刚刚";
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return `${Math.floor(s / 86400)} 天前`;
}

function renderSaved() {
  const list = document.getElementById("saved-list");
  if (!list) return;
  document.getElementById("tab-fav").textContent = `收藏 ${state.saved.favorites.length || ""}`.trim();
  document.getElementById("tab-hist").textContent = "最近插入";
  document.getElementById("tab-fav").classList.toggle("on", state.savedTab === "fav");
  document.getElementById("tab-hist").classList.toggle("on", state.savedTab === "hist");
  const selectedId = state.selected && state.selected.file ? state.selected.file.id : null;
  list.replaceChildren();
  const items = savedItems();
  if (!items.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = state.savedTab === "fav" ? "还没有收藏。选中一个文件后点「收藏」或按 F" : "还没有插入过";
    list.append(li);
    return;
  }
  for (const item of items) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = item.name;
    const when = document.createElement("span");
    when.className = "when";
    if (item.missing) {
      li.className = "missing";
      li.title = `当前索引里找不到：${item.path}`;
    } else {
      li.title = item.path;
      if (item.id === selectedId) li.classList.add("on");
      li.addEventListener("click", () => selectFile(item, clusterInfo(item), { fromList: true }));
      li.addEventListener("dblclick", () => preview(item.id));
    }
    if (state.savedTab === "hist" && item.at) when.textContent = fmtAgo(item.at);
    else if (item.duration) when.textContent = fmtDur(item.duration);
    li.append(name, when);
    list.append(li);
  }
}

function renderFavButton() {
  const button = document.getElementById("favorite");
  const on = Boolean(state.detail && state.selected && state.selected.file && state.detail.id === state.selected.file.id && state.detail.favorite);
  button.textContent = on ? "已收藏" : "收藏";
  button.classList.toggle("on", on);
}

async function toggleFavorite() {
  if (!state.selected || !state.selected.file) return;
  const id = state.selected.file.id;
  const on = !(state.detail && state.detail.id === id && state.detail.favorite);
  const res = await fetch("/api/favorite", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, on }),
  });
  const data = await res.json();
  if (!res.ok) {
    setStatus(data.error || "收藏失败");
    return;
  }
  if (state.detail && state.detail.id === id) state.detail.favorite = on;
  setStatus(on ? "已收藏" : "已取消收藏");
  renderFavButton();
  loadSaved();
}

// 键盘上一个 / 下一个：在当前列表里按顺序走
function browseList() {
  if (state.fromList) return savedItems().filter((item) => !item.missing);
  if (resultsActive()) return resultPoints().filter(resultPointVisible);
  const sel = state.selected;
  if (!sel || !sel.file) return [];
  const cluster = state.clusterById.get(sel.cluster && sel.cluster.id);
  const files = cluster && state.fileCache.get(cluster.id);
  return files ? files.filter((file) => durationOk(file.duration)) : [];
}

function centerOn(file) {
  let wx = null;
  let wy = null;
  if (resultsActive() && file.x != null) [wx, wy] = [file.x, file.y];
  else {
    const cluster = state.clusterById.get(file.cluster_id != null ? file.cluster_id : state.selected.cluster.id);
    if (!cluster) return;
    const files = state.fileCache.get(cluster.id);
    const own = files && files.find((item) => item.id === file.id);
    [wx, wy] = own ? starWorld(cluster, own.ord, cluster.n || files.length) : [cluster.x, cluster.y];
  }
  const [sx, sy] = worldToScreen(wx, wy);
  const [w, h] = cssSize();
  if (sx > viewLeft + 40 && sx < w - 40 && sy > 40 && sy < h - transportH - 40) return;
  animateCam({ x: wx, y: wy, k: cam.k });
}

function step(delta) {
  const list = browseList();
  if (!list.length) return;
  const cur = state.selected && state.selected.file ? state.selected.file.id : null;
  let i = list.findIndex((item) => item.id === cur);
  i = i < 0 ? (delta > 0 ? 0 : list.length - 1) : Math.max(0, Math.min(list.length - 1, i + delta));
  const next = list[i];
  if (next.id === cur) return;
  const fromList = state.fromList;
  const cluster = fromList || resultsActive() ? clusterInfo(next) : state.selected.cluster;
  selectFile(next, cluster, { fromList, play: true });
  if (!fromList) centerOn(next);
  setStatus(`${i + 1} / ${list.length}`);
}

function renderLibraries() {
  const box = document.getElementById("libs");
  box.replaceChildren();
  for (const lib of state.libraries) {
    const row = document.createElement("div");
    row.className = "lib";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = !state.hidden.has(lib.name);
    input.title = "勾选后在星图和搜索里显示";
    input.addEventListener("change", () => {
      if (input.checked) state.hidden.delete(lib.name);
      else state.hidden.add(lib.name);
      if (state.query.trim()) runSearch();
      else requestDraw();
    });
    const swatch = document.createElement("i");
    swatch.className = "swatch";
    swatch.style.background = `hsl(${lib.hue} 75% 62%)`;
    const name = document.createElement("button");
    name.type = "button";
    name.className = "name";
    name.textContent = lib.label;
    name.title = "在星图里定位这个素材库";
    name.addEventListener("click", () => locateLibrary(lib));
    const count = document.createElement("span");
    count.className = "count";
    count.textContent = fmtNum(lib.n);
    const root = state.tree.get(lib.name);
    const caret = folderCaret(root, lib.name);
    row.append(input, swatch, name, count, caret);
    box.append(row);
    const sub = document.createElement("div");
    sub.className = "folders";
    box.append(sub);
    bindCaret(caret, sub, root, lib.name);
  }
}

// 素材库的子文件夹：按星团的文件夹标签（"A / B / C"）拼成树，展开时才生成。
function buildTree() {
  state.tree = new Map();
  for (const cluster of state.clusters) {
    let node = state.tree.get(cluster.db);
    if (!node) {
      node = { name: "", path: "", children: new Map(), clusters: [], n: 0 };
      state.tree.set(cluster.db, node);
    }
    node.n += cluster.n;
    const parts = String(cluster.label || cluster.name || "").split(" / ").filter(Boolean);
    for (const part of parts) {
      let child = node.children.get(part);
      if (!child) {
        child = { name: part, path: node.path ? `${node.path} / ${part}` : part, children: new Map(), clusters: [], n: 0 };
        node.children.set(part, child);
      }
      child.n += cluster.n;
      node = child;
    }
    node.clusters.push(cluster);
  }
}

function folderCaret(node, db) {
  const caret = document.createElement("button");
  caret.type = "button";
  caret.className = "caret";
  caret.textContent = "▶";
  if (!node || node.children.size === 0) {
    caret.classList.add("blank");
    caret.disabled = true;
    return caret;
  }
  caret.title = "显示子文件夹";
  if (state.openFolders.has(`${db}\u0001${node.path}`)) caret.classList.add("open");
  return caret;
}

function bindCaret(caret, sub, node, db) {
  if (caret.disabled) return;
  const key = `${db}\u0001${node.path}`;
  const fill = () => {
    sub.replaceChildren();
    const kids = [...node.children.values()].sort((a, b) =>
      a.name.localeCompare(b.name, "zh-CN", { numeric: true, sensitivity: "base" }));
    for (const child of kids) {
      const row = document.createElement("div");
      row.className = "folder";
      const childCaret = folderCaret(child, db);
      const name = document.createElement("button");
      name.type = "button";
      name.className = "name";
      name.textContent = child.name;
      name.title = `${child.path}\n在星图里定位`;
      name.addEventListener("click", () => locateFolder(child, db));
      const count = document.createElement("span");
      count.className = "count";
      count.textContent = fmtNum(child.n);
      row.append(childCaret, name, count);
      sub.append(row);
      const childSub = document.createElement("div");
      childSub.className = "folders";
      sub.append(childSub);
      bindCaret(childCaret, childSub, child, db);
    }
  };
  if (state.openFolders.has(key)) fill();
  caret.addEventListener("click", () => {
    if (state.openFolders.has(key)) {
      state.openFolders.delete(key);
      caret.classList.remove("open");
      sub.replaceChildren();
    } else {
      state.openFolders.add(key);
      caret.classList.add("open");
      fill();
    }
  });
}

function subtreeClusters(node, out = []) {
  out.push(...node.clusters);
  for (const child of node.children.values()) subtreeClusters(child, out);
  return out;
}

// 从结果视图回到星图，镜头停在进结果视图之前的位置，再飞向目标。
function backToMap() {
  endTransition();
  if (!resultsActive()) return;
  state.resultsHidden = true;
  if (state.globalCam) {
    cam.x = state.globalCam.x;
    cam.y = state.globalCam.y;
    cam.k = state.globalCam.k;
    state.fitK = state.globalFitK || state.fitK;
  }
  state.globalCam = null;
  updateResultsToggle();
}

function flyTo(bounds, focus) {
  backToMap();
  const next = fitCam(bounds);
  next.k = clampK(next.k * 0.92);
  animateCam(next);
  state.focus = { ...focus, t0: performance.now() };
  requestDraw();
}

function locateLibrary(lib) {
  if (state.hidden.has(lib.name)) setStatus("这个素材库没有勾选，星图里不显示");
  const r = lib.r;
  flyTo({ minX: lib.x - r, minY: lib.y - r, maxX: lib.x + r, maxY: lib.y + r }, { x: lib.x, y: lib.y, r });
}

function locateFolder(node, db) {
  if (state.hidden.has(db)) setStatus("这个素材库没有勾选，星图里不显示");
  const list = subtreeClusters(node);
  if (!list.length) return;
  if (list.length === 1) {
    backToMap();
    const cluster = list[0];
    zoomToCluster(cluster);
    selectCluster(cluster);
    state.focus = { x: cluster.x, y: cluster.y, r: cluster.r, t0: performance.now() };
    return;
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const c of list) {
    minX = Math.min(minX, c.x - c.r);
    maxX = Math.max(maxX, c.x + c.r);
    minY = Math.min(minY, c.y - c.r);
    maxY = Math.max(maxY, c.y + c.r);
  }
  const x = (minX + maxX) / 2;
  const y = (minY + maxY) / 2;
  flyTo({ minX, minY, maxX, maxY }, { x, y, r: Math.hypot(maxX - minX, maxY - minY) / 2 });
}

function drawFocus() {
  const f = state.focus;
  if (!f) return;
  const age = (performance.now() - f.t0) / 1800;
  if (age >= 1) {
    state.focus = null;
    return;
  }
  const [sx, sy] = worldToScreen(f.x, f.y);
  const sr = Math.max(14, f.r * cam.k) * (1 + 0.06 * age);
  ctx.beginPath();
  ctx.strokeStyle = `rgba(255, 255, 255, ${0.7 * (1 - age)})`;
  ctx.lineWidth = 1.5;
  ctx.arc(sx, sy, sr, 0, Math.PI * 2);
  ctx.stroke();
  if (!motionOn) requestDraw();
}

function visibleDbParams(params) {
  if (state.hidden.size === 0) return;
  for (const lib of state.libraries) {
    if (!state.hidden.has(lib.name)) params.append("db", lib.name);
  }
}

// 搜索历史和保存的搜索：搜索词 + 时长上下限 + 没勾选的素材库，存在服务端 library.sqlite 里
let searchStore = { saved: [], history: [] };
let searchLogTimer = 0;

function currentFilters() {
  return {
    min_sec: state.minDur,
    max_sec: state.maxDur,
    hidden: [...state.hidden].sort(),
  };
}

function filterKey(query, filters) {
  return JSON.stringify([
    query.trim(),
    filters.min_sec ?? null,
    filters.max_sec ?? null,
    [...(filters.hidden || [])].map(String).sort(),
  ]);
}

function isSavedSearch(query, filters) {
  const key = filterKey(query, filters);
  return searchStore.saved.some((item) => filterKey(item.query, item.filters) === key);
}

function filterTag(filters) {
  const parts = [];
  const min = filters.min_sec;
  const max = filters.max_sec;
  if (min != null && max != null) parts.push(`${min}–${max}秒`);
  else if (min != null) parts.push(`≥${min}秒`);
  else if (max != null) parts.push(`≤${max}秒`);
  const hidden = (filters.hidden || []).length;
  if (hidden) parts.push(`隐藏${hidden}库`);
  return parts.join(" ");
}

async function postSearches(action, query, filters) {
  try {
    const res = await fetch("/api/searches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, query, filters }),
    });
    const data = await res.json();
    if (!data.error) {
      searchStore = data;
      renderSearchChips();
    }
  } catch (_err) {
    // 服务没响应时不影响搜索本身
  }
}

function loadSearches() {
  fetch("/api/searches")
    .then((res) => res.json())
    .then((data) => {
      if (data.error) return;
      searchStore = data;
      renderSearchChips();
    })
    .catch(() => {});
}

function updateSaveButton() {
  const btn = document.getElementById("save-search");
  const q = state.query.trim();
  btn.hidden = !q;
  const on = q && isSavedSearch(q, currentFilters());
  btn.classList.toggle("on", Boolean(on));
  btn.textContent = on ? "★" : "☆";
  btn.title = on ? "取消保存这次搜索" : "保存这次搜索（连同时长和素材库勾选）";
}

// 搜索历史：收藏的排前面，默认只显示一行，点 ▾ 展开后可以滚动
let histOpen = false;
let clearArmed = 0;

function renderSearchChips() {
  const box = document.getElementById("search-chips");
  box.replaceChildren();
  const savedKeys = new Set(searchStore.saved.map((item) => filterKey(item.query, item.filters)));
  const history = searchStore.history
    .filter((item) => !savedKeys.has(filterKey(item.query, item.filters)))
    .map((item) => ({ ...item, saved: false }));
  const items = [...searchStore.saved.map((item) => ({ ...item, saved: true })), ...history];
  for (const item of items) {
    const chip = document.createElement("span");
    chip.className = item.saved ? "qchip saved" : "qchip";
    const star = document.createElement("button");
    star.type = "button";
    star.className = "star";
    star.textContent = item.saved ? "★" : "☆";
    star.title = item.saved ? "取消收藏" : "收藏这条搜索，清空历史时会保留";
    star.addEventListener("click", () => postSearches(item.saved ? "unsave" : "save", item.query, item.filters || {}));
    const go = document.createElement("button");
    go.type = "button";
    go.className = "go";
    go.textContent = item.query;
    const tag = filterTag(item.filters || {});
    if (tag) {
      const t = document.createElement("span");
      t.className = "tag";
      t.textContent = tag;
      go.append(t);
    }
    go.title = item.saved ? "保存的搜索，点击再搜一次" : "最近搜过，点击再搜一次";
    go.addEventListener("click", () => applySearch(item));
    chip.append(star, go);
    if (!item.saved) {
      const x = document.createElement("button");
      x.type = "button";
      x.className = "x";
      x.textContent = "×";
      x.title = "从搜索历史删掉";
      x.addEventListener("click", () => postSearches("forget", item.query, item.filters || {}));
      chip.append(x);
    }
    box.append(chip);
  }
  const wrap = document.getElementById("search-hist");
  wrap.hidden = items.length === 0;
  document.getElementById("hist-clear").hidden = history.length === 0;
  disarmClear();
  layoutSearchHist();
  updateSaveButton();
}

function layoutSearchHist() {
  const wrap = document.getElementById("search-hist");
  const box = document.getElementById("search-chips");
  const more = document.getElementById("hist-more");
  wrap.classList.toggle("open", histOpen);
  // 收起时一行放得下就不显示展开按钮
  const overflow = box.scrollHeight > box.clientHeight + 2;
  more.hidden = !histOpen && !overflow;
  more.textContent = histOpen ? "▴" : "▾";
  more.title = histOpen ? "收起搜索历史" : "展开搜索历史";
}

function disarmClear() {
  clearTimeout(clearArmed);
  clearArmed = 0;
  const btn = document.getElementById("hist-clear");
  btn.classList.remove("armed");
  btn.textContent = "清空";
}

// 清空要点两下：第一下变成「确认清空」，3 秒内再点才清
function clearSearchHistory() {
  const btn = document.getElementById("hist-clear");
  if (!clearArmed) {
    btn.classList.add("armed");
    btn.textContent = "确认清空";
    clearArmed = setTimeout(disarmClear, 3000);
    return;
  }
  disarmClear();
  postSearches("clear", "", {});
}

function applySearch(item) {
  const filters = item.filters || {};
  state.minDur = filters.min_sec ?? null;
  state.maxDur = filters.max_sec ?? null;
  document.getElementById("min-sec").value = state.minDur == null ? "" : String(state.minDur);
  document.getElementById("max-sec").value = state.maxDur == null ? "" : String(state.maxDur);
  const known = new Set(state.libraries.map((lib) => lib.name));
  state.hidden = new Set((filters.hidden || []).filter((name) => known.has(name)));
  renderLibraries();
  const input = document.getElementById("q");
  input.value = item.query;
  state.query = item.query;
  runSearch();
}

// 停下来 1.5 秒才记进历史，打字过程中的半截词不记
function scheduleSearchLog(query) {
  clearTimeout(searchLogTimer);
  const filters = currentFilters();
  searchLogTimer = setTimeout(() => {
    if (state.query.trim() === query) postSearches("log", query, filters);
  }, 1500);
}

async function runSearch() {
  updateSaveButton();
  const q = state.query.trim();
  const seq = ++searchSeq;
  if (!q) {
    setSearching(false);
    state.searchActive = false;
    state.hitIds = new Set();
    state.hitClusters = new Map();
    document.getElementById("search-meta").textContent = "";
    endTransition();
    leaveResults(true);
    return;
  }
  const params = new URLSearchParams();
  params.set("q", q);
  if (state.minDur != null) params.set("min_sec", String(state.minDur));
  if (state.maxDur != null) params.set("max_sec", String(state.maxDur));
  visibleDbParams(params);
  setSearching(true);
  let data;
  try {
    const res = await fetch(`/api/search?${params}`);
    data = await res.json();
  } catch (err) {
    if (seq !== searchSeq) return;
    setSearching(false);
    document.getElementById("search-meta").textContent = "搜索失败，服务没有响应";
    return;
  }
  if (seq !== searchSeq) return;
  setSearching(false);
  applyHits(data, "");
  if (!data.error && data.total > 0) scheduleSearchLog(q);
}

function applyHits(data, label) {
  endTransition();
  state.similarLabel = "";
  document.getElementById("similar-meta").textContent = "";
  if (data.error && (!data.ids || label)) {
    state.searchActive = false;
    state.hitIds = new Set();
    state.hitClusters = new Map();
    document.getElementById("search-meta").textContent = label ? `${label}：${data.error}` : data.error;
    leaveResults(false);
    return;
  }
  state.searchActive = true;
  state.hitIds = new Set(data.ids || []);
  state.hitClusters = new Map((data.clusters || []).map((item) => [item.id, item.hits]));
  const view = data.view && data.view.points && data.view.points.length ? data.view : null;
  let shown = data.returned < data.total
    ? `匹配 ${fmtNum(data.total)} 个，图上标出相关度最高的 ${fmtNum(data.returned)} 个`
    : `匹配 ${fmtNum(data.total)} 个文件，${fmtNum((data.clusters || []).length)} 个星团`;
  if (view) {
    shown = `匹配 ${fmtNum(data.total)} 个，结果视图显示最相关的 ${fmtNum(view.n)} 个，分 ${view.groups.length} 组`;
  }
  if (label) {
    shown = view
      ? `${label} · 最像的 ${fmtNum(view.n)} 个，分 ${view.groups.length} 组`
      : `${label} · ${fmtNum(data.returned)} 个文件，${fmtNum((data.clusters || []).length)} 个星团`;
  }
  // 搜索和找相似的结果说明统一放在底部播放条上面那一行，侧栏只留出错提示
  if (label) state.similarLabel = label;
  document.getElementById("similar-meta").textContent = !label && data.semantic_message
    ? `${shown} · ${data.semantic_message}`
    : shown;
  document.getElementById("search-meta").textContent = "";
  if (view) {
    enterResults(view);
    updateResultsToggle();
    return;
  }
  leaveResults(false);
  fitMatchedClusters();
}

// 搜索中：搜索按钮里转圈，结果回来才收起
function setSearching(on) {
  const btn = document.getElementById("search-go");
  if (btn) btn.classList.toggle("busy", on);
}

// 只在按回车或点「搜索」时搜索，打字过程中不搜
function submitSearch() {
  state.query = document.getElementById("q").value;
  runSearch();
}

// 输入框清空（包括点输入框里的 ×）时退出搜索结果
function onSearchInput() {
  const value = document.getElementById("q").value;
  if (!value.trim() && state.query.trim()) {
    state.query = "";
    runSearch();
  }
}

// 找相似时声音占多少（0–100）：0 只看名字，100 只看声音，中间按比例加总。记在 localStorage 里
const simPrefs = (() => {
  try {
    const saved = JSON.parse(localStorage.getItem("nebula.simBy") || "{}");
    const weight = Number(saved.weight);
    return { weight: Number.isFinite(weight) ? Math.min(100, Math.max(0, weight)) : 50 };
  } catch (_err) {
    return { weight: 50 };
  }
})();

function simUses() {
  return { name: simPrefs.weight < 100, audio: simPrefs.weight > 0 };
}

function syncSimControls() {
  const w = simPrefs.weight;
  document.getElementById("sim-weight").value = String(w);
  document.getElementById("sim-weight-text").textContent =
    w === 0 ? "只看名字" : w === 100 ? "只看声音" : `名字 ${100 - w}% · 声音 ${w}%`;
}

function saveSimPrefs() {
  try {
    localStorage.setItem("nebula.simBy", JSON.stringify(simPrefs));
  } catch (_err) {
    // 存不下来只是下次要重新选
  }
  syncSimControls();
}

function simLabel(file) {
  const uses = simUses();
  if (uses.name && uses.audio) return `和「${file.name}」相似（名字+声音）`;
  if (uses.audio) return `和「${file.name}」听起来像`;
  return `和「${file.name}」相似`;
}

async function findSimilar() {
  if (!state.selected || !state.selected.file) return;
  const file = state.selected.file;
  const seq = ++searchSeq;
  const params = new URLSearchParams();
  if (state.minDur != null) params.set("min_sec", String(state.minDur));
  if (state.maxDur != null) params.set("max_sec", String(state.maxDur));
  const uses = simUses();
  const by = [uses.name ? "name" : "", uses.audio ? "audio" : ""].filter(Boolean);
  params.set("by", by.join(","));
  params.set("audio_weight", String(simPrefs.weight / 100));
  visibleDbParams(params);
  setStatus(uses.audio ? "正在按声音找相似…（第一次可能要几秒加载模型）" : "正在找相似…");
  const res = await fetch(`/api/similar/${file.id}?${params}`);
  const data = await res.json();
  if (seq !== searchSeq) return;
  const input = document.getElementById("q");
  input.value = "";
  state.query = "";
  updateSaveButton();
  setStatus("");
  applyHits(data, simLabel(file));
  if (data.semantic_message && !data.error) setStatus(data.semantic_message);
}

function readDuration() {
  const min = document.getElementById("min-sec").value;
  const max = document.getElementById("max-sec").value;
  state.minDur = min === "" ? null : Number(min);
  state.maxDur = max === "" ? null : Number(max);
  if (state.query.trim()) runSearch();
  else requestDraw();
}

function watchSemantic() {
  fetch("/api/status")
    .then((res) => res.json())
    .then((data) => {
      const line = document.getElementById("semantic-line");
      const info = data.semantic || {};
      if (info.ready) line.textContent = "可直接输入中文，按意思检索";
      else line.textContent = info.error || info.message || "正在建立语义索引…";
      renderDeps(data.deps);
      if (!configLoaded && data.config) {
        fillConfig(data.config);
        configLoaded = true;
      }
      if (!info.ready && info.phase !== "error") setTimeout(watchSemantic, 2000);
    })
    .catch(() => setTimeout(watchSemantic, 3000));
}

let configLoaded = false;

function fillConfig(cfg) {
  document.getElementById("cfg-reaper").value = cfg.reaper_root || "";
  document.getElementById("cfg-db").value = cfg.sfx_db || "";
  document.getElementById("cfg-python").value = cfg.python || "";
  document.getElementById("cfg-port").value = cfg.port || "";
  document.getElementById("cfg-model").value = cfg.semantic_model || "";
  document.getElementById("cfg-hf").value = cfg.hf_endpoint || "";
}

let depsWarned = false;

function renderDeps(report) {
  const list = document.getElementById("deps");
  if (!list || !report) return;
  // 缺必需项（REAPER 目录、Media Explorer 数据库）时自动展开设置，并在状态栏提示一次
  const bad = (report.items || []).filter((item) => !item.ok && item.required);
  if (bad.length && !depsWarned) {
    depsWarned = true;
    const setup = document.querySelector("details.setup");
    if (setup) setup.open = true;
    setStatus(`${bad.map((item) => item.name).join("、")}有问题，见侧栏底部「路径、依赖与重建」`);
  }
  list.replaceChildren();
  for (const item of report.items || []) {
    const li = document.createElement("li");
    li.className = item.ok ? "" : "bad";
    li.textContent = item.ok ? `${item.name} 已就绪` : `${item.name}：${item.hint}`;
    list.append(li);
  }
}

function configBody() {
  return {
    reaper_root: document.getElementById("cfg-reaper").value,
    sfx_db: document.getElementById("cfg-db").value,
    python: document.getElementById("cfg-python").value,
    port: document.getElementById("cfg-port").value,
    semantic_model: document.getElementById("cfg-model").value,
    hf_endpoint: document.getElementById("cfg-hf").value,
  };
}

// REAPER 的 ReaWebAPI 窗口不弹 window.confirm（直接当取消），所以改成点两次：
// 第一次按钮变成提示，4 秒内再点一次才执行。
const armedRebuild = new Map();

function confirmByDoubleClick(button, confirmText) {
  if (armedRebuild.has(button)) {
    const armed = armedRebuild.get(button);
    clearTimeout(armed.timer);
    button.textContent = armed.label;
    armedRebuild.delete(button);
    return true;
  }
  const label = button.textContent;
  button.textContent = "再点一次确认";
  setStatus(confirmText);
  const timer = setTimeout(() => {
    button.textContent = label;
    armedRebuild.delete(button);
  }, 4000);
  armedRebuild.set(button, { label, timer });
  return false;
}

async function rebuildTarget(target, confirmText, button) {
  if (!confirmByDoubleClick(button, confirmText)) return;
  const res = await fetch("/api/rebuild", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target }),
  });
  const data = await res.json();
  if (!res.ok) {
    setStatus(data.error || "没能开始重建");
    return;
  }
  if (target === "nebula") {
    document.getElementById("overlay").classList.remove("hidden");
    document.getElementById("overlay-msg").textContent = "正在重新排布…";
    state.fileCache.clear();
    boot();
    return;
  }
  setStatus(target === "index" ? "正在重建素材索引…" : "正在重建语义索引…");
  configLoaded = true;
  watchSemantic();
}

function applyOverview(data) {
  state.libraries = data.libraries || [];
  state.clusters = data.clusters || [];
  state.clusterById = new Map(state.clusters.map((cluster) => [cluster.id, cluster]));
  state.results = null;
  state.resultsHidden = false;
  state.globalCam = null;
  state.trans = null;
  updateResultsToggle();
  state.bounds = data.bounds;
  buildTree();
  document.getElementById("summary").textContent =
    `${fmtNum(data.files)} 个文件 · ${fmtNum(state.clusters.length)} 个星团 · ${fmtNum(state.libraries.length)} 个素材库`;
  renderLibraries();
  renderSelection();
  resize();
  fitBounds(state.bounds, false);
  document.getElementById("overlay").classList.add("hidden");
  watchSemantic();
  loadSaved();
}

async function boot() {
  const overlayMsg = document.getElementById("overlay-msg");
  const bar = document.getElementById("overlay-bar");
  try {
    const statusRes = await fetch("/api/status");
    const status = await statusRes.json();
    if (!status.ready) {
      overlayMsg.textContent = status.error || status.message || "正在排布星云…";
      bar.style.width = `${Math.round((status.progress || 0) * 100)}%`;
      if (status.phase === "error") return;
      setTimeout(boot, 450);
      return;
    }
    overlayMsg.textContent = "正在打开星图…";
    const overview = await fetch("/api/overview");
    if (!overview.ok) {
      setTimeout(boot, 450);
      return;
    }
    applyOverview(await overview.json());
  } catch (err) {
    overlayMsg.textContent = "还没连上本地服务，正在重试…";
    setTimeout(boot, 700);
  }
}

document.getElementById("q").addEventListener("input", onSearchInput);
document.getElementById("q").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.isComposing) {
    ev.preventDefault();
    submitSearch();
  }
});
document.getElementById("search-go").addEventListener("click", submitSearch);
document.getElementById("hist-more").addEventListener("click", () => {
  histOpen = !histOpen;
  layoutSearchHist();
});
document.getElementById("hist-clear").addEventListener("click", clearSearchHistory);
window.addEventListener("resize", () => {
  if (!document.getElementById("search-hist").hidden) layoutSearchHist();
});
document.getElementById("save-search").addEventListener("click", () => {
  const q = state.query.trim();
  if (!q) return;
  postSearches(isSavedSearch(q, currentFilters()) ? "unsave" : "save", q, currentFilters());
});
loadSearches();
document.getElementById("min-sec").addEventListener("change", readDuration);
document.getElementById("max-sec").addEventListener("change", readDuration);
document.getElementById("all-on").addEventListener("click", () => {
  state.hidden.clear();
  renderLibraries();
  if (state.query.trim()) runSearch();
  else requestDraw();
});
document.getElementById("all-off").addEventListener("click", () => {
  for (const lib of state.libraries) state.hidden.add(lib.name);
  renderLibraries();
  if (state.query.trim()) runSearch();
  else requestDraw();
});
document.getElementById("play").addEventListener("click", togglePreview);
document.getElementById("stop").addEventListener("click", stopPreview);
document.getElementById("loop").addEventListener("click", () => {
  const button = document.getElementById("loop");
  const on = button.getAttribute("aria-pressed") !== "true";
  button.setAttribute("aria-pressed", on ? "true" : "false");
  player.loop = on;
});
waveCanvas.addEventListener("pointerdown", (ev) => {
  if (!waveState.duration && !player.duration) return;
  const t = waveTimeAt(ev.clientX);
  waveDrag = { x: ev.clientX, t, moved: false };
  waveCanvas.setPointerCapture(ev.pointerId);
});
waveCanvas.addEventListener("pointermove", (ev) => {
  if (!waveDrag) return;
  if (!waveDrag.moved && Math.abs(ev.clientX - waveDrag.x) < 4) return;
  waveDrag.moved = true;
  waveSel.start = waveDrag.t;
  waveSel.end = waveTimeAt(ev.clientX);
  paintWave();
});
waveCanvas.addEventListener("pointerup", (ev) => {
  if (!waveDrag) return;
  const dragged = waveDrag.moved;
  waveDrag = null;
  if (dragged && hasWaveSel()) {
    player.currentTime = waveSelRange()[0];
    paintWave();
    return;
  }
  clearWaveSel();
  seekWave(ev.clientX);
});
waveCanvas.addEventListener("dblclick", () => {
  clearWaveSel();
  paintWave();
});

function keepInSelection() {
  if (!hasWaveSel() || player.paused) return;
  const [a, b] = waveSelRange();
  if (player.currentTime >= b) {
    if (player.loop) player.currentTime = a;
    else {
      player.pause();
      player.currentTime = a;
    }
  }
}
player.addEventListener("play", () => {
  playing = true;
  if (hasWaveSel()) {
    const [a, b] = waveSelRange();
    if (player.currentTime < a || player.currentTime >= b) player.currentTime = a;
  }
  syncTransport();
  requestAnimationFrame(function tick() {
    keepInSelection();
    paintWave();
    if (!player.paused && !player.ended) requestAnimationFrame(tick);
  });
});
player.addEventListener("pause", () => {
  playing = false;
  syncTransport();
});
player.addEventListener("timeupdate", paintWave);
document.getElementById("insert").addEventListener("click", () => insert("cursor"));
document.getElementById("insert-new").addEventListener("click", () => insert("new_track"));
document.getElementById("similar").addEventListener("click", findSimilar);
document.getElementById("sim-weight").addEventListener("input", (event) => {
  simPrefs.weight = Number(event.currentTarget.value);
  saveSimPrefs();
});
syncSimControls();

// 声音向量的后台计算进度
let audioRunning = false;
function fmtEta(sec) {
  if (!Number.isFinite(sec) || sec <= 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.round((sec % 3600) / 60);
  return h ? `约 ${h} 小时 ${m} 分` : `约 ${m} 分`;
}

function renderAudio(info) {
  if (!info) return;
  audioRunning = Boolean(info.running);
  const line = document.getElementById("audio-line");
  const btn = document.getElementById("audio-toggle");
  const done = info.done || 0;
  const total = info.total || 0;
  const pct = total ? Math.floor((done / total) * 1000) / 10 : 0;
  let text = `声音向量：已算 ${fmtNum(done)}/${fmtNum(total)}（${pct}%）`;
  if (info.running) {
    if (info.phase === "model") text += " · 正在加载模型";
    else if (info.eta_s) text += ` · 还要${fmtEta(info.eta_s)}`;
  } else if (info.phase === "error") {
    text += ` · ${info.message}`;
  } else if (total && done >= total) {
    text = `声音向量：已全部算完（${fmtNum(done)} 个）`;
  }
  if (info.failed) text += ` · ${fmtNum(info.failed)} 个读不了`;
  line.textContent = text;
  btn.textContent = info.running ? "暂停计算" : (done ? "继续计算声音向量" : "开始计算声音向量");
  btn.hidden = !info.running && total > 0 && done >= total;
}

function watchAudio() {
  fetch("/api/status")
    .then((res) => res.json())
    .then((data) => {
      renderAudio(data.audio);
      setTimeout(watchAudio, audioRunning ? 5000 : 30000);
    })
    .catch(() => setTimeout(watchAudio, 10000));
}

document.getElementById("audio-toggle").addEventListener("click", async () => {
  const res = await fetch("/api/audio", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: audioRunning ? "stop" : "start" }),
  });
  const data = await res.json();
  if (data.error) setStatus(data.error);
  else if (!audioRunning) setStatus("声音向量开始在后台计算，关掉星云也会接着算；可以随时暂停");
  else setStatus("暂停中，当前这一批算完就停");
  if (data.audio) renderAudio({ ...data.audio, running: !audioRunning && !data.error });
  setTimeout(watchAudio, 3000);
});
watchAudio();
document.getElementById("favorite").addEventListener("click", toggleFavorite);
document.getElementById("tab-fav").addEventListener("click", () => { state.savedTab = "fav"; renderSaved(); });
document.getElementById("tab-hist").addEventListener("click", () => { state.savedTab = "hist"; loadSaved(); });
document.getElementById("reveal").addEventListener("click", async () => {
  if (!state.selected || !state.selected.file) return;
  const res = await fetch("/api/reveal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: state.selected.file.id }),
  });
  const data = await res.json();
  setStatus(res.ok ? "已在资源管理器中定位" : (data.error || "无法打开"));
});
document.getElementById("cfg-save").addEventListener("click", async () => {
  const res = await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(configBody()),
  });
  const data = await res.json();
  setStatus(data.message || data.error || "配置已保存");
});
document.getElementById("rebuild-index").addEventListener("click", (event) => {
  rebuildTarget("index", "重新扫描 Media Explorer，完成后重建星图并重算语义索引。再点一次开始。", event.currentTarget);
});
document.getElementById("rebuild").addEventListener("click", (event) => {
  rebuildTarget("nebula", "按当前素材索引重新排布星图。再点一次开始。", event.currentTarget);
});
document.getElementById("rebuild-semantic").addEventListener("click", (event) => {
  rebuildTarget("semantic", "重新计算语义索引，大约需要半小时。再点一次开始。", event.currentTarget);
});
document.getElementById("fit").addEventListener("click", () => {
  if (state.searchActive) exitSearch();
  else if (state.bounds) fitBounds(state.bounds, true);
});
document.getElementById("results-toggle").addEventListener("click", toggleResults);

player.addEventListener("error", () => {
  if (!player.src) return;
  setStatus("浏览器播不了这个格式，可以插入到 REAPER 再听");
});
player.addEventListener("ended", () => {
  playing = false;
  if (!player.loop) syncTransport();
});

window.addEventListener("keydown", (ev) => {
  if (ev.target instanceof Element && ev.target.matches("input, textarea")) return;
  if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
  if (ev.key === "ArrowDown") {
    ev.preventDefault();
    step(1);
    return;
  }
  if (ev.key === "ArrowUp") {
    ev.preventDefault();
    step(-1);
    return;
  }
  if (ev.key === "ArrowRight" || ev.key === "ArrowLeft") {
    ev.preventDefault();
    nudgeCursor(ev.key === "ArrowRight" ? 1 : -1, ev.shiftKey);
    return;
  }
  if (ev.key === "f" || ev.key === "F") {
    toggleFavorite();
    return;
  }
  if (ev.code === "Space") {
    ev.preventDefault();
    if (!state.selected || !state.selected.file) return;
    if (playing && !player.paused) player.pause();
    else togglePreview();
  } else if (ev.key === "Enter") {
    insert("cursor");
  } else if (ev.key === "Escape") {
    if (!state.selected && state.searchActive) exitSearch();
    clearSelection();
    stopPreview();
  }
});

canvas.addEventListener("pointerdown", (ev) => {
  if (ev.button !== 0) return;
  endTransition();
  drag = { x: ev.clientX, y: ev.clientY, camX: cam.x, camY: cam.y, moved: false };
  cancelAnim();
  canvas.classList.add("dragging");
  canvas.setPointerCapture(ev.pointerId);
});

canvas.addEventListener("pointermove", (ev) => {
  if (drag) {
    const dx = ev.clientX - drag.x;
    const dy = ev.clientY - drag.y;
    if (Math.hypot(dx, dy) > 3) drag.moved = true;
    cam.x = drag.camX - dx / cam.k;
    cam.y = drag.camY - dy / cam.k;
    tip.classList.add("hidden");
    requestDraw();
    return;
  }
  const hit = hitTest(ev.offsetX, ev.offsetY);
  state.hover = hit;
  showTip(hit, ev.clientX, ev.clientY);
  canvas.style.cursor = hit ? "pointer" : "grab";
});

canvas.addEventListener("pointerup", (ev) => {
  canvas.classList.remove("dragging");
  if (!drag) return;
  const moved = drag.moved;
  drag = null;
  if (moved) return;
  const hit = hitTest(ev.offsetX, ev.offsetY);
  if (!hit) clearSelection();
  else if (hit.type === "file") selectFile(hit.file, hit.cluster);
  else selectCluster(hit.cluster);
});

canvas.addEventListener("dblclick", (ev) => {
  const hit = hitTest(ev.offsetX, ev.offsetY);
  if (!hit) {
    if (resultsActive()) fitBounds(resultsBounds(), true);
    else if (state.bounds) fitBounds(state.bounds, true);
    return;
  }
  if (hit.type === "cluster") zoomToCluster(hit.cluster);
  else preview(hit.file.id);
});

canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  endTransition();
  cancelAnim();
  const before = screenToWorld(ev.offsetX, ev.offsetY);
  cam.k = clampK(cam.k * Math.exp(-ev.deltaY * 0.00115));
  const [ox, oy] = origins();
  cam.x = before[0] - (ev.offsetX - ox) / cam.k;
  cam.y = before[1] - (ev.offsetY - oy) / cam.k;
  requestDraw();
}, { passive: false });

window.addEventListener("resize", () => {
  measureTransport();
  resize();
  resizeWave();
});

function measureTransport() {
  const box = document.getElementById("transport");
  if (box) transportH = box.offsetHeight + 28;
}

// 侧栏收起/展开。改 viewLeft 时同步挪镜头，画面上的星不跳。
function setPanel(open) {
  const collapsed = document.body.classList.contains("panel-collapsed");
  if (collapsed === !open) return;
  document.body.classList.toggle("panel-collapsed", !open);
  const btn = document.getElementById("panel-toggle");
  btn.textContent = open ? "‹" : "›";
  btn.title = open ? "收起侧栏" : "展开侧栏";
  btn.setAttribute("aria-label", btn.title);
  const next = open ? PANEL_LEFT : 0;
  cam.x += (next - viewLeft) / 2 / cam.k;
  viewLeft = next;
  // 播放条宽度跟着变，等过渡结束后重量波形画布
  setTimeout(() => { measureTransport(); resizeWave(); }, 280);
  requestDraw();
}

document.getElementById("panel-toggle").addEventListener("click", () => {
  setPanel(document.body.classList.contains("panel-collapsed"));
});
const transportObserver = new ResizeObserver(() => { measureTransport(); resizeWave(); });
transportObserver.observe(document.querySelector(".wave-box"));
transportObserver.observe(document.getElementById("transport"));
measureTransport();
resizeWave();
syncTransport();

resize();
boot();
