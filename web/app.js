const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const viewLeft = 372;
const transportH = 120;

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
  mode: "folder",
  sonic: null,
  fileCache: new Map(),
  inflight: new Set(),
  selected: null,
  detail: null,
  hover: null,
};

const sprites = new Map();
let dust = document.createElement("canvas");
let raf = 0;
let drag = null;
let anim = null;
let searchSeq = 0;
let ensuresThisFrame = 0;
let playing = false;

function cssSize() {
  return [canvas.clientWidth, canvas.clientHeight];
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
  }
  requestAnimationFrame(step);
}

function fitBounds(bounds, animate) {
  const w = Math.max(24, bounds.maxX - bounds.minX);
  const h = Math.max(24, bounds.maxY - bounds.minY);
  const [cssW, cssH] = cssSize();
  const k = Math.min((cssW - viewLeft - 80) / w, (cssH - transportH - 36) / h);
  state.fitK = k;
  const next = {
    x: (bounds.minX + bounds.maxX) / 2,
    y: (bounds.minY + bounds.maxY) / 2,
    k,
  };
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

function hsla(h, a) {
  return `hsla(${h}, 78%, 68%, ${a})`;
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

function makeDust() {
  const [w, h] = cssSize();
  dust = document.createElement("canvas");
  dust.width = Math.max(1, w);
  dust.height = Math.max(1, h);
  const g = dust.getContext("2d");
  let seed = 11;
  const rnd = () => {
    seed = (seed * 16807) % 2147483647;
    return (seed - 1) / 2147483646;
  };
  for (let i = 0; i < 240; i += 1) {
    const x = rnd() * w;
    const y = rnd() * h;
    g.fillStyle = `rgba(255,255,255,${0.12 + rnd() * 0.45})`;
    const s = rnd() < 0.92 ? 1 : 1.7;
    g.fillRect(x, y, s, s);
  }
}

function resize() {
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(canvas.clientWidth * dpr);
  canvas.height = Math.round(canvas.clientHeight * dpr);
  makeDust();
  requestDraw();
}

function draw() {
  const dpr = window.devicePixelRatio || 1;
  const [w, h] = cssSize();
  ensuresThisFrame = 0;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  ctx.drawImage(dust, 0, 0);
  if (state.mode === "sonic" && state.sonic) {
    drawSonic();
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
  for (const cluster of state.clusters) {
    if (!clusterShown(cluster)) continue;
    const [sx, sy] = worldToScreen(cluster.x, cluster.y);
    const sr = cluster.r * cam.k;
    if (sx + sr < viewLeft - 30 || sx - sr > w + 30 || sy + sr < -30 || sy - sr > h + 30) continue;
    const hue = (cluster.hue + (cluster.id % 5) * 7) % 360;
    if (sr < 1.6) {
      ctx.fillStyle = hsla(hue, 0.9);
      ctx.fillRect(sx, sy, 1.6, 1.6);
    } else if (sr < 16) {
      ctx.beginPath();
      ctx.fillStyle = hsla(hue, 0.38);
      ctx.arc(sx, sy, Math.max(1.6, sr * 0.62), 0, Math.PI * 2);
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

  drawLabels(labels);
  drawLibraryNames();
}

function hueFor(db) {
  const lib = state.libraries.find((item) => item.name === db);
  return lib ? lib.hue : 210;
}

function drawSonic() {
  const [w, h] = cssSize();
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = "source-over";
  const selectedId = state.selected && state.selected.file ? state.selected.file.id : null;
  for (const point of state.sonic.points) {
    if (state.hidden.has(point.db)) continue;
    if (!durationOk(point.duration)) continue;
    const [sx, sy] = worldToScreen(point.x, point.y);
    if (sx < viewLeft - 20 || sx > w + 20 || sy < -20 || sy > h + 20) continue;
    const hue = hueFor(point.db);
    const rad = Math.max(2.2, Math.min(6.5, 1.6 + Math.sqrt(point.duration || 0.3) * 1.2));
    ctx.beginPath();
    ctx.fillStyle = hsla(hue, 0.95);
    ctx.arc(sx, sy, rad, 0, Math.PI * 2);
    ctx.fill();
    if (point.id === selectedId) {
      ctx.beginPath();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.5;
      ctx.arc(sx, sy, rad + 4, 0, Math.PI * 2);
      ctx.stroke();
    }
  }
}

function drawStars(cluster, hue) {
  const files = state.fileCache.get(cluster.id);
  if (!files) {
    ensureFiles(cluster.id);
    return;
  }
  const n = cluster.n || files.length;
  const selectedId = state.selected && state.selected.file ? state.selected.file.id : null;
  for (const file of files) {
    if (!durationOk(file.duration)) continue;
    const hot = state.searchActive && state.hitIds.has(file.id);
    const [wx, wy] = starWorld(cluster, file.ord, n);
    const [sx, sy] = worldToScreen(wx, wy);
    const dur = file.duration || 0.25;
    let rad = Math.max(1.5, Math.min(5.2, 1.25 + Math.sqrt(dur) * 1.15));
    if (hot) rad += 1.1;
    ctx.beginPath();
    ctx.fillStyle = hot ? "rgba(255, 236, 196, 0.98)" : hsla(hue, state.searchActive ? 0.28 : 0.92);
    ctx.arc(sx, sy, rad, 0, Math.PI * 2);
    ctx.fill();
    if (file.id === selectedId) {
      ctx.beginPath();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.4;
      ctx.arc(sx, sy, rad + 4, 0, Math.PI * 2);
      ctx.stroke();
    }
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
  if (state.mode === "sonic" && state.sonic) return hitTestSonic(sx, sy);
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

function hitTestSonic(sx, sy) {
  let best = null;
  let bestD = 12;
  for (const point of state.sonic.points) {
    if (state.hidden.has(point.db) || !durationOk(point.duration)) continue;
    const [fx, fy] = worldToScreen(point.x, point.y);
    const d = Math.hypot(fx - sx, fy - sy);
    if (d <= 12 && d < bestD) {
      bestD = d;
      const lib = state.libraries.find((item) => item.name === point.db);
      best = {
        type: "file",
        file: point,
        cluster: {
          id: point.cluster_id,
          name: lib ? lib.label : point.db,
          label: lib ? lib.label : point.db,
          db: point.db,
          n: state.sonic.points.length,
          min_d: 0,
          max_d: 0,
        },
        sx: fx,
        sy: fy,
      };
    }
  }
  return best;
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
    const hot = state.searchActive && state.hitIds.has(hit.file.id) ? "匹配" : hit.cluster.name;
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
  const path = document.getElementById("detail-path");
  const fileButtons = ["insert", "insert-new", "reveal", "similar"];
  const selected = state.selected;
  if (!selected) {
    kicker.textContent = "未选中";
    name.textContent = "点一颗星，或点一个星团";
    meta.textContent = "";
    path.textContent = "";
    for (const id of fileButtons) document.getElementById(id).disabled = true;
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
    path.textContent = detail ? detail.path : selected.cluster.label;
    for (const id of fileButtons) document.getElementById(id).disabled = false;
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
  syncTransport();
}

function selectFile(file, cluster) {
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
  loadWaveform(file.id, false);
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
  const name = hasFile ? state.selected.file.name : "未选择素材";
  document.getElementById("wave-name").textContent = name;
  document.getElementById("wave-name").title = name;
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

async function insert(mode) {
  if (!state.selected || !state.selected.file) return;
  const file = state.selected.file;
  setStatus("正在插入 REAPER…");
  const res = await fetch("/api/insert", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(insertBody(file.id, mode)),
  });
  const data = await res.json();
  if (!res.ok) {
    setStatus(data.error || "插入失败");
    return;
  }
  const part = data.offset > 0 || hasWaveSel() ? `选区 ${fmtDur(data.length)}` : "整个文件";
  setStatus(`已插入${part}到「${data.track}」，从光标处开始`);
}

function renderLibraries() {
  const box = document.getElementById("libs");
  box.replaceChildren();
  for (const lib of state.libraries) {
    const row = document.createElement("label");
    row.className = "lib";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = !state.hidden.has(lib.name);
    input.addEventListener("change", () => {
      if (input.checked) state.hidden.delete(lib.name);
      else state.hidden.add(lib.name);
      if (state.query.trim()) runSearch();
      else requestDraw();
    });
    const swatch = document.createElement("i");
    swatch.className = "swatch";
    swatch.style.background = `hsl(${lib.hue} 75% 62%)`;
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = lib.label;
    const count = document.createElement("span");
    count.className = "count";
    count.textContent = fmtNum(lib.n);
    row.append(input, swatch, name, count);
    box.append(row);
  }
}

function visibleDbParams(params) {
  if (state.hidden.size === 0) return;
  for (const lib of state.libraries) {
    if (!state.hidden.has(lib.name)) params.append("db", lib.name);
  }
}

async function runSearch() {
  const q = state.query.trim();
  const seq = ++searchSeq;
  if (!q) {
    state.searchActive = false;
    state.hitIds = new Set();
    state.hitClusters = new Map();
    document.getElementById("search-meta").textContent = "";
    if (state.mode === "sonic") startSonic();
    else requestDraw();
    return;
  }
  const params = new URLSearchParams();
  params.set("q", q);
  if (state.minDur != null) params.set("min_sec", String(state.minDur));
  if (state.maxDur != null) params.set("max_sec", String(state.maxDur));
  visibleDbParams(params);
  const res = await fetch(`/api/search?${params}`);
  const data = await res.json();
  if (seq !== searchSeq) return;
  applyHits(data, "");
}

function applyHits(data, label) {
  if (data.error && (!data.ids || label)) {
    state.searchActive = false;
    state.hitIds = new Set();
    state.hitClusters = new Map();
    document.getElementById("search-meta").textContent = label ? `${label}：${data.error}` : data.error;
    requestDraw();
    return;
  }
  state.searchActive = true;
  state.hitIds = new Set(data.ids || []);
  state.hitClusters = new Map((data.clusters || []).map((item) => [item.id, item.hits]));
  let shown = data.returned < data.total
    ? `匹配 ${fmtNum(data.total)} 个，图上标出相关度最高的 ${fmtNum(data.returned)} 个`
    : `匹配 ${fmtNum(data.total)} 个文件，${fmtNum((data.clusters || []).length)} 个星团`;
  if (label) shown = `${label} · ${fmtNum(data.returned)} 个文件，${fmtNum((data.clusters || []).length)} 个星团`;
  document.getElementById("search-meta").textContent = data.semantic_message && !label
    ? `${shown} · ${data.semantic_message}`
    : shown;
  if (state.mode === "sonic") {
    startSonic();
    return;
  }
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
  } else {
    requestDraw();
  }
}

let searchTimer = 0;
function scheduleSearch() {
  state.query = document.getElementById("q").value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearch, 260);
}

async function findSimilar() {
  if (!state.selected || !state.selected.file) return;
  const file = state.selected.file;
  const seq = ++searchSeq;
  const params = new URLSearchParams();
  if (state.minDur != null) params.set("min_sec", String(state.minDur));
  if (state.maxDur != null) params.set("max_sec", String(state.maxDur));
  visibleDbParams(params);
  setStatus("正在找相似…");
  const res = await fetch(`/api/similar/${file.id}?${params}`);
  const data = await res.json();
  if (seq !== searchSeq) return;
  const input = document.getElementById("q");
  input.value = "";
  state.query = "";
  setStatus("");
  applyHits(data, `和「${file.name}」相似`);
}

function readDuration() {
  const min = document.getElementById("min-sec").value;
  const max = document.getElementById("max-sec").value;
  state.minDur = min === "" ? null : Number(min);
  state.maxDur = max === "" ? null : Number(max);
  if (state.mode === "sonic") startSonic();
  else if (state.query.trim()) runSearch();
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

function renderDeps(report) {
  const list = document.getElementById("deps");
  if (!list || !report) return;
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

async function rebuildTarget(target, confirmText) {
  if (!window.confirm(confirmText)) return;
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
  state.bounds = data.bounds;
  state.mode = "folder";
  state.sonic = null;
  sonicSeq += 1;
  document.getElementById("summary").textContent =
    `${fmtNum(data.files)} 个文件 · ${fmtNum(state.clusters.length)} 个星团 · ${fmtNum(state.libraries.length)} 个素材库`;
  document.getElementById("sonic-note").textContent = "";
  setModeButtons();
  renderLibraries();
  renderSelection();
  resize();
  fitBounds(state.bounds, false);
  document.getElementById("overlay").classList.add("hidden");
  watchSemantic();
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

function setModeButtons() {
  document.getElementById("mode-folder").classList.toggle("on", state.mode !== "sonic");
  document.getElementById("mode-sonic").classList.toggle("on", state.mode === "sonic");
}

function showFolder() {
  sonicSeq += 1;
  state.mode = "folder";
  state.sonic = null;
  document.getElementById("sonic-note").textContent = "";
  setStatus("");
  setModeButtons();
  if (state.searchActive) {
    const matched = state.clusters.filter((cluster) => state.hitClusters.get(cluster.id) > 0 && !state.hidden.has(cluster.db));
    if (matched.length === 1) zoomToCluster(matched[0]);
    else if (matched.length > 1) {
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
      return;
    }
  }
  if (state.bounds) fitBounds(state.bounds, true);
  else requestDraw();
}

let sonicSeq = 0;

function startSonic() {
  const seq = ++sonicSeq;
  state.mode = "sonic";
  setModeButtons();
  const body = { min_sec: state.minDur, max_sec: state.maxDur };
  if (state.searchActive && state.hitIds.size) {
    body.ids = [...state.hitIds].slice(0, 500);
    body.limited = state.hitIds.size > 500;
  } else if (state.selected && state.selected.cluster && state.selected.cluster.id) {
    body.cluster_id = state.selected.cluster.id;
  } else {
    state.mode = "folder";
    setModeButtons();
    setStatus("先进入一个星团，或先搜索，再按听感排列");
    return;
  }
  document.getElementById("sonic-note").textContent = "正在分析音色…";
  setStatus("正在分析音色…");
  fetch("/api/sonic", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
    .then((res) => res.json())
    .then((started) => {
      if (seq !== sonicSeq) return;
      if (!started.ok) {
        document.getElementById("sonic-note").textContent = started.error || "没能开始听感分析";
        setStatus(started.error || "没能开始听感分析");
        return;
      }
      pollSonic(seq, started.job);
    })
    .catch(() => {
      if (seq !== sonicSeq) return;
      setStatus("听感分析没有连上");
    });
}

function pollSonic(seq, job) {
  fetch(`/api/sonic?job=${job}`)
    .then((res) => res.json())
    .then((data) => {
      if (seq !== sonicSeq || state.mode !== "sonic") return;
      if (data.job !== job) return;
      if (data.running) {
        const text = data.message || "正在分析音色…";
        document.getElementById("sonic-note").textContent = text;
        setStatus(text);
        setTimeout(() => pollSonic(seq, job), 400);
        return;
      }
      if (data.error) {
        document.getElementById("sonic-note").textContent = data.error;
        setStatus(data.error);
        return;
      }
      applySonic(data.result || {});
    })
    .catch(() => {
      if (seq === sonicSeq) setTimeout(() => pollSonic(seq, job), 700);
    });
}

function applySonic(result) {
  const points = result.points || [];
  if (!points.length) {
    document.getElementById("sonic-note").textContent = result.note || "这些文件读不出音色";
    setStatus(result.note || "这些文件读不出音色");
    state.sonic = null;
    requestDraw();
    return;
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const point of points) {
    minX = Math.min(minX, point.x);
    maxX = Math.max(maxX, point.x);
    minY = Math.min(minY, point.y);
    maxY = Math.max(maxY, point.y);
  }
  const padX = Math.max(0.35, (maxX - minX) * 0.08);
  const padY = Math.max(0.35, (maxY - minY) * 0.08);
  state.sonic = {
    points,
    bounds: { minX: minX - padX, minY: minY - padY, maxX: maxX + padX, maxY: maxY + padY },
  };
  document.getElementById("sonic-note").textContent = result.note || "";
  setStatus(result.note || "");
  fitBounds(state.sonic.bounds, true);
}

document.getElementById("mode-folder").addEventListener("click", showFolder);
document.getElementById("mode-sonic").addEventListener("click", startSonic);

document.getElementById("q").addEventListener("input", scheduleSearch);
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
document.getElementById("rebuild-index").addEventListener("click", () => {
  rebuildTarget("index", "重新扫描 Media Explorer？完成后会重建星图，并重新计算语义索引。");
});
document.getElementById("rebuild").addEventListener("click", () => {
  rebuildTarget("nebula", "按当前素材索引重新排布星图？");
});
document.getElementById("rebuild-semantic").addEventListener("click", () => {
  rebuildTarget("semantic", "重新计算语义索引？大约需要半小时。");
});
document.getElementById("fit").addEventListener("click", () => {
  if (state.mode === "sonic" && state.sonic) fitBounds(state.sonic.bounds, true);
  else if (state.bounds) fitBounds(state.bounds, true);
});

player.addEventListener("error", () => {
  if (!player.src) return;
  setStatus("浏览器播不了这个格式，可以插入到 REAPER 再听");
});
player.addEventListener("ended", () => {
  playing = false;
  if (!player.loop) syncTransport();
});

window.addEventListener("keydown", (ev) => {
  if (ev.target.matches("input")) return;
  if (ev.code === "Space") {
    ev.preventDefault();
    if (!state.selected || !state.selected.file) return;
    if (playing && !player.paused) player.pause();
    else togglePreview();
  } else if (ev.key === "Enter") {
    insert("cursor");
  } else if (ev.key === "Escape") {
    clearSelection();
    stopPreview();
  }
});

canvas.addEventListener("pointerdown", (ev) => {
  if (ev.button !== 0) return;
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
    if (state.mode === "sonic" && state.sonic) fitBounds(state.sonic.bounds, true);
    else if (state.bounds) fitBounds(state.bounds, true);
    return;
  }
  if (hit.type === "cluster") zoomToCluster(hit.cluster);
  else preview(hit.file.id);
});

canvas.addEventListener("wheel", (ev) => {
  ev.preventDefault();
  cancelAnim();
  const before = screenToWorld(ev.offsetX, ev.offsetY);
  cam.k = clampK(cam.k * Math.exp(-ev.deltaY * 0.00115));
  const [ox, oy] = origins();
  cam.x = before[0] - (ev.offsetX - ox) / cam.k;
  cam.y = before[1] - (ev.offsetY - oy) / cam.k;
  requestDraw();
}, { passive: false });

window.addEventListener("resize", () => {
  resize();
  resizeWave();
});
resizeWave();
syncTransport();

resize();
boot();
