/**
 * Research Hub v0.7 · 四合一科研可视化与受鉴权媒体模块（CONTRACT.md 第 11.4 节）
 *
 * 独立 ES Module，绝不 import app.js；所有宿主能力通过 ctx 注入：
 * - renderRunsVizPane(root, mode, ctx)  渲染 curves | stats | dag | gallery 四种实验可视化视图
 * - mountRunDrawerViz(drawerBody, run, ctx)  在 Run 详情抽屉内异步挂载迷你训练曲线与关联图表
 * - hydrateAuthMedia(root, ctx)  使用带 Bearer 鉴权的 fetch→Blob URL 安全加载受保护图片
 * - onVizEvent(evt, ctx)  处理 SSE run_metrics / media 实时增量刷新
 * - resetVizCache()  切换项目 / 退出登录时释放缓存与 Blob URL
 */

const PALETTE = [
  '#6c8cff',
  '#5ed3a0',
  '#f0b860',
  '#f07c7c',
  '#b79eff',
  '#56d4e6',
  '#f29bc5',
  '#a3d977',
  '#ff9f6b',
  '#8fb3ff',
];

const MEDIA_KINDS = [
  { id: 'plot', label: '曲线 / 分析图' },
  { id: 'confusion', label: '混淆矩阵' },
  { id: 'attention', label: '注意力热力图' },
  { id: 'architecture', label: '模型架构图' },
  { id: 'replay', label: '对局 / 决策切片' },
  { id: 'other', label: '其他图表' },
];

const MEDIA_KIND_LABEL = Object.fromEntries(MEDIA_KINDS.map((k) => [k.id, k.label]));
const SAFE_MEDIA_CONTENT_RE = /^\/api\/media\/(\d+)\/content$/;

const VERDICT_COLORS = {
  keep: '#5ed3a0',
  discard: '#6c7488',
  crash: '#f07c7c',
  inconclusive: '#f0b860',
  pending: '#b79eff',
};

const vzState = {
  projectSlug: '',
  // curves
  summary: null,
  summaryLoading: false,
  series: null,
  seriesLoading: false,
  seriesKey: '',
  selectedRunIds: null, // Set<number> | null（null 表示首次自动选取最近含曲线的 Run）
  emaWeight: 0.6,
  yScale: 'linear', // linear | log
  xAxis: 'step', // step | rel_sec
  metricFilter: '',
  showGuide: false,
  // stats
  barMetric: '',
  scatterX: '',
  scatterY: '',
  // dag
  dagMetric: '',
  dagZoom: 1,
  // gallery
  media: null,
  mediaLoading: false,
  mediaKindFilter: '',
  mediaRunFilter: '',
  compareMediaIds: [], // 至多 2 个 media id
  // drawer tracking
  activeDrawerRunId: null,
  activeDrawerBody: null,
  // SSE 防抖
  refreshTimer: null,
};

// 受鉴权媒体 Blob URL 缓存（绝不把 Token 写入 URL / DOM 属性）
const mediaBlobCache = new Map(); // contentUrl -> objectUrl
const mediaInflight = new Map(); // contentUrl -> Promise<string>
const mediaMetaByUrl = new Map(); // contentUrl -> media metadata

// 实时交互子图数据表（用于 60 FPS 十字准星 hover，无需重绘整图）
const curveChartRegistry = new Map();

let lightboxEl = null;
let globalListenersInstalled = false;
let latestCtx = null;

// ---------------------------------------------------------------------------
// 通用数学与格式化助手
// ---------------------------------------------------------------------------

function colorForRunId(runId, orderIndex = 0) {
  if (Number.isInteger(orderIndex) && orderIndex >= 0) {
    return PALETTE[orderIndex % PALETTE.length];
  }
  return PALETTE[Math.abs(Number(runId) || 0) % PALETTE.length];
}

function fmtCompact(val) {
  if (!Number.isFinite(val)) return '—';
  const abs = Math.abs(val);
  if (abs === 0) return '0';
  if (abs >= 1e6) return `${(val / 1e6).toFixed(2).replace(/\.?0+$/, '')}M`;
  if (abs >= 1e4) return `${(val / 1e3).toFixed(1).replace(/\.?0+$/, '')}k`;
  if (abs >= 100) return Number(val.toFixed(1)).toString();
  if (abs >= 1) return Number(val.toFixed(3)).toString();
  if (abs >= 1e-3) return Number(val.toFixed(4)).toString();
  return val.toExponential(2);
}

function fmtDuration(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '0s';
  if (sec < 60) return `${Math.round(sec)}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m${Math.round(sec % 60)}s`;
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return `${h}h${m}m`;
}

function fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function computeNiceTicks(min, max, targetCount = 5) {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return [0, 1];
  if (min === max) {
    const pad = Math.abs(min) * 0.1 || 1;
    min -= pad;
    max += pad;
  }
  const range = max - min;
  const roughStep = range / Math.max(1, targetCount - 1);
  const mag = 10 ** Math.floor(Math.log10(roughStep));
  const norm = roughStep / mag;
  let niceNorm = 1;
  if (norm <= 1.5) niceNorm = 1;
  else if (norm <= 3) niceNorm = 2;
  else if (norm <= 7) niceNorm = 5;
  else niceNorm = 10;
  const step = niceNorm * mag;
  const start = Math.floor(min / step) * step;
  const end = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = start; v <= end + step * 0.5 && ticks.length < 12; v += step) {
    const clean = Math.abs(v) < step * 1e-9 ? 0 : Number(v.toPrecision(10));
    ticks.push(clean);
  }
  return ticks.length >= 2 ? ticks : [min, max];
}

function applyEma(values, weight) {
  if (!values.length || weight <= 0) return values.slice();
  const w = Math.min(0.98, Math.max(0, weight));
  const out = new Array(values.length);
  let acc = 0;
  let denom = 0;
  for (let i = 0; i < values.length; i += 1) {
    acc = acc * w + values[i] * (1 - w);
    denom = denom * w + (1 - w);
    out[i] = denom > 0 ? acc / denom : values[i];
  }
  return out;
}

function binaryNearestByX(xs, targetX) {
  if (!xs.length) return -1;
  let lo = 0;
  let hi = xs.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (xs[mid] < targetX) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(xs[lo - 1] - targetX) <= Math.abs(xs[lo] - targetX)) {
    return lo - 1;
  }
  return lo;
}

function collectNumericMetricKeys(runs, compareKeys = []) {
  const seen = new Set();
  const ordered = [];
  const checkNumeric = (key) =>
    runs.some((r) => {
      const v = r?.metrics?.[key];
      return typeof v === 'number' && Number.isFinite(v);
    });
  for (const k of compareKeys || []) {
    if (!seen.has(k) && checkNumeric(k)) {
      seen.add(k);
      ordered.push(k);
    }
  }
  for (const r of runs) {
    if (!r?.metrics || typeof r.metrics !== 'object') continue;
    for (const [k, v] of Object.entries(r.metrics)) {
      if (!seen.has(k) && typeof v === 'number' && Number.isFinite(v)) {
        seen.add(k);
        ordered.push(k);
      }
    }
  }
  return ordered;
}

// ---------------------------------------------------------------------------
// 受鉴权媒体 Blob 加载器 + 全局高清灯箱（单图 & 双图并排对比）
// ---------------------------------------------------------------------------

function ensureLightboxDom(ctx) {
  if (lightboxEl) return lightboxEl;
  const el = document.createElement('div');
  el.id = 'vz-lightbox-overlay';
  el.className = 'vz-lightbox-overlay hidden';
  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-modal', 'true');
  el.setAttribute('aria-label', '科研图表灯箱预览');
  el.addEventListener('click', (e) => {
    if (e.target === el || e.target.closest('[data-vz-lb="close"]')) {
      closeLightbox();
      return;
    }
    const copyBtn = e.target.closest('[data-vz-lb-copy]');
    if (copyBtn && latestCtx) {
      latestCtx.copyText(copyBtn.dataset.vzLbCopy || '', 'Markdown 图片引用');
    }
  });
  document.body.appendChild(el);
  lightboxEl = el;
  return el;
}

function closeLightbox() {
  if (!lightboxEl) return;
  lightboxEl.classList.add('hidden');
  lightboxEl.innerHTML = '';
}

function openMediaLightbox(items, ctx) {
  latestCtx = ctx;
  const list = Array.isArray(items) ? items.filter(Boolean).slice(0, 2) : [items].filter(Boolean);
  if (!list.length) return;
  const el = ensureLightboxDom(ctx);
  const { escapeHtml } = ctx;
  const isCompare = list.length === 2;
  const titleText = isCompare
    ? `并排对比 · ${list[0].title || '图 A'} vs ${list[1].title || '图 B'}`
    : list[0].title || '科研图表预览';

  const panesHtml = list
    .map((item) => {
      const url = item.content_url || '';
      const md = item.markdown || `![${item.title || 'plot'}](${url})`;
      const metaBits = [];
      if (item.kind) metaBits.push(MEDIA_KIND_LABEL[item.kind] || item.kind);
      if (item.run_id) metaBits.push(`Run #${item.run_id}${item.run_name ? ` · ${item.run_name}` : ''}`);
      if (item.step !== null && item.step !== undefined) metaBits.push(`step ${item.step}`);
      if (item.size_bytes) metaBits.push(fmtBytes(item.size_bytes));
      return `
        <div class="vz-lightbox-pane">
          <div class="vz-chart-head">
            <div>
              <div class="vz-media-title">${escapeHtml(item.title || '图表')}</div>
              <div class="vz-media-meta">${escapeHtml(metaBits.join(' · ') || url)}</div>
            </div>
            <div class="vz-controls">
              <button class="btn btn-ghost btn-sm" type="button" data-vz-lb-copy="${escapeHtml(md)}">复制 MD</button>
              <a class="btn btn-ghost btn-sm" data-vz-dl="${escapeHtml(url)}" download="${escapeHtml(item.filename || 'plot.png')}">下载原图</a>
            </div>
          </div>
          <div class="vz-lightbox-img-box">
            <img data-media-src="${escapeHtml(url)}" alt="${escapeHtml(item.title || 'plot')}" />
          </div>
          ${item.caption ? `<p class="vz-panel-sub">${escapeHtml(item.caption)}</p>` : ''}
        </div>
      `;
    })
    .join('');

  el.innerHTML = `
    <div class="vz-lightbox-bar">
      <div class="vz-panel-title">${escapeHtml(titleText)}</div>
      <button class="btn btn-ghost btn-sm" type="button" data-vz-lb="close">关闭 (Esc)</button>
    </div>
    <div class="vz-lightbox-stage ${isCompare ? 'is-compare' : ''}">${panesHtml}</div>
  `;
  el.classList.remove('hidden');
  hydrateAuthMedia(el, ctx);
}

function installGlobalVizListeners() {
  if (globalListenersInstalled) return;
  globalListenersInstalled = true;
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && lightboxEl && !lightboxEl.classList.contains('hidden')) {
      closeLightbox();
    }
  });
  // 全局委托：支持在文档、发现、群聊、抽屉任意位置点击受鉴权科研图片放大预览
  document.addEventListener('click', (e) => {
    const img = e.target.closest('img.md-media-img[data-media-src], [data-vz-zoom-url]');
    if (!img || !latestCtx) return;
    if (img.closest('#vz-lightbox-overlay')) return;
    const url = img.dataset.vzZoomUrl || img.dataset.mediaSrc || '';
    if (!SAFE_MEDIA_CONTENT_RE.test(url)) return;
    const meta = mediaMetaByUrl.get(url) || {
      title: img.getAttribute('alt') || '科研图表',
      content_url: url,
      markdown: `![${img.getAttribute('alt') || 'plot'}](${url})`,
    };
    openMediaLightbox([meta], latestCtx);
  });
}

async function fetchMediaBlobUrl(url, ctx) {
  if (mediaBlobCache.has(url)) return mediaBlobCache.get(url);
  if (mediaInflight.has(url)) return mediaInflight.get(url);
  const p = (async () => {
    const headers = {};
    const token = ctx?.getToken?.() || '';
    if (token) headers.Authorization = `Bearer ${token}`;
    const res = await fetch(url, { headers });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    mediaBlobCache.set(url, objUrl);
    return objUrl;
  })().finally(() => {
    mediaInflight.delete(url);
  });
  mediaInflight.set(url, p);
  return p;
}

export function hydrateAuthMedia(root, ctx) {
  if (ctx) latestCtx = ctx;
  installGlobalVizListeners();
  if (!root) return;
  const imgs = root.querySelectorAll('img[data-media-src]');
  for (const img of imgs) {
    const url = img.dataset.mediaSrc || '';
    if (!SAFE_MEDIA_CONTENT_RE.test(url)) continue;
    if (img.dataset.mediaLoaded === url && img.src) continue;
    const cached = mediaBlobCache.get(url);
    if (cached) {
      img.src = cached;
      img.dataset.mediaLoaded = url;
      continue;
    }
    fetchMediaBlobUrl(url, ctx || latestCtx)
      .then((blobUrl) => {
        if (img.dataset.mediaSrc === url) {
          img.src = blobUrl;
          img.dataset.mediaLoaded = url;
        }
      })
      .catch(() => {
        if (img.dataset.mediaSrc === url) {
          img.alt = `${img.alt || '图片'}（加载失败）`;
        }
      });
  }
  const dlLinks = root.querySelectorAll('a[data-vz-dl]');
  for (const a of dlLinks) {
    const url = a.dataset.vzDl || '';
    if (!SAFE_MEDIA_CONTENT_RE.test(url)) continue;
    fetchMediaBlobUrl(url, ctx || latestCtx)
      .then((blobUrl) => {
        if (a.dataset.vzDl === url) a.href = blobUrl;
      })
      .catch(() => {});
  }
}

export function resetVizCache() {
  if (vzState.refreshTimer) {
    window.clearTimeout(vzState.refreshTimer);
    vzState.refreshTimer = null;
  }
  for (const objUrl of mediaBlobCache.values()) {
    try {
      URL.revokeObjectURL(objUrl);
    } catch {
      // ignore
    }
  }
  mediaBlobCache.clear();
  mediaInflight.clear();
  mediaMetaByUrl.clear();
  curveChartRegistry.clear();
  vzState.projectSlug = '';
  vzState.summary = null;
  vzState.summaryLoading = false;
  vzState.series = null;
  vzState.seriesLoading = false;
  vzState.seriesKey = '';
  vzState.selectedRunIds = null;
  vzState.media = null;
  vzState.mediaLoading = false;
  vzState.compareMediaIds = [];
  vzState.activeDrawerRunId = null;
  vzState.activeDrawerBody = null;
  closeLightbox();
}

function ensureProjectScope(slug) {
  if (vzState.projectSlug !== slug) {
    vzState.projectSlug = slug;
    vzState.summary = null;
    vzState.summaryLoading = false;
    vzState.series = null;
    vzState.seriesLoading = false;
    vzState.seriesKey = '';
    vzState.selectedRunIds = null;
    vzState.barMetric = '';
    vzState.scatterX = '';
    vzState.scatterY = '';
    vzState.dagMetric = '';
    vzState.dagZoom = 1;
    vzState.media = null;
    vzState.mediaLoading = false;
    vzState.mediaKindFilter = '';
    vzState.mediaRunFilter = '';
    vzState.compareMediaIds = [];
  }
}

// ---------------------------------------------------------------------------
// 模式 ①：训练曲线（Step 级实时折线图矩阵 + EMA 平滑 + Log Y + 十字准星）
// ---------------------------------------------------------------------------

async function fetchCurvesData(ctx, { force = false } = {}) {
  const slug = ctx.projectSlug;
  if (!slug) return;
  if (force || (!vzState.summary && !vzState.summaryLoading)) {
    vzState.summaryLoading = true;
    try {
      const summary = await ctx.api(`/api/projects/${encodeURIComponent(slug)}/metrics/summary`);
      if (vzState.projectSlug !== slug) return;
      vzState.summary = summary;
      if (vzState.selectedRunIds === null) {
        const autoIds = (summary.runs || []).slice(0, 6).map((r) => Number(r.run_id));
        vzState.selectedRunIds = new Set(autoIds);
      }
    } catch {
      if (vzState.projectSlug === slug) vzState.summary = { keys: [], runs: [] };
    } finally {
      vzState.summaryLoading = false;
    }
  }

  const chosen = [...(vzState.selectedRunIds || [])].sort((a, b) => a - b);
  if (!chosen.length) {
    vzState.series = { keys: [], series: {}, run_ids: [] };
    vzState.seriesKey = `${slug}:empty`;
    ctx.rerenderRuns();
    return;
  }

  const reqKey = `${slug}:${chosen.join(',')}`;
  if (!force && vzState.seriesKey === reqKey && vzState.series) {
    return;
  }
  vzState.seriesLoading = true;
  try {
    const qs = `?run_ids=${encodeURIComponent(chosen.join(','))}&max_points=600`;
    const data = await ctx.api(`/api/projects/${encodeURIComponent(slug)}/metrics/series${qs}`);
    if (vzState.projectSlug !== slug) return;
    vzState.series = data;
    vzState.seriesKey = reqKey;
  } catch {
    if (vzState.projectSlug === slug) vzState.series = { keys: [], series: {}, run_ids: [] };
  } finally {
    vzState.seriesLoading = false;
  }
  ctx.rerenderRuns();
}

function buildCurveCardHtml(metricKey, entries, ctx) {
  const { escapeHtml, getMetricDirection } = ctx;
  const dir = getMetricDirection(metricKey);
  const arrow = dir === 'max' ? '↑高优' : '↓低优';
  const isLog = vzState.yScale === 'log';
  const useTime = vzState.xAxis === 'rel_sec';
  const emaW = vzState.emaWeight;

  const W = 560;
  const H = 224;
  const padL = 56;
  const padR = 16;
  const padT = 14;
  const padB = 30;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const runOrder = [...(vzState.selectedRunIds || [])].sort((a, b) => a - b);
  const colorIdxMap = new Map(runOrder.map((id, i) => [id, i]));

  // 预处理各条曲线坐标
  let xMin = Infinity;
  let xMax = -Infinity;
  let yMin = Infinity;
  let yMax = -Infinity;
  let skippedNonPos = 0;

  const prepared = [];
  for (const s of entries) {
    const pts = Array.isArray(s.points) ? s.points : [];
    const xs = [];
    const rawYs = [];
    const steps = [];
    const relSecs = [];
    for (const p of pts) {
      const step = Number(p[0]);
      const val = Number(p[1]);
      const rel = Number(p[2] || 0);
      if (!Number.isFinite(step) || !Number.isFinite(val)) continue;
      if (isLog && val <= 0) {
        skippedNonPos += 1;
        continue;
      }
      const xVal = useTime ? rel / 60 : step;
      xs.push(xVal);
      rawYs.push(val);
      steps.push(step);
      relSecs.push(rel);
    }
    if (!xs.length) continue;
    const smoothYs = applyEma(rawYs, emaW);
    for (let i = 0; i < xs.length; i += 1) {
      if (xs[i] < xMin) xMin = xs[i];
      if (xs[i] > xMax) xMax = xs[i];
      const yPlotRaw = isLog ? Math.log10(rawYs[i]) : rawYs[i];
      const yPlotSmooth = isLog ? Math.log10(Math.max(smoothYs[i], 1e-12)) : smoothYs[i];
      if (yPlotRaw < yMin) yMin = yPlotRaw;
      if (yPlotRaw > yMax) yMax = yPlotRaw;
      if (yPlotSmooth < yMin) yMin = yPlotSmooth;
      if (yPlotSmooth > yMax) yMax = yPlotSmooth;
    }
    prepared.push({
      run_id: s.run_id,
      run_name: s.run_name,
      exp_group: s.exp_group,
      color: colorForRunId(s.run_id, colorIdxMap.get(s.run_id) ?? 0),
      xs,
      rawYs,
      smoothYs,
      steps,
      relSecs,
      lastRaw: rawYs[rawYs.length - 1],
      lastSmooth: smoothYs[smoothYs.length - 1],
      bestVal: dir === 'max' ? Math.max(...rawYs) : Math.min(...rawYs),
    });
  }

  if (!prepared.length) {
    return `
      <div class="vz-chart-card">
        <div class="vz-chart-head">
          <span class="vz-chart-key">${escapeHtml(metricKey)}</span>
          <span class="vz-chart-meta">${isLog ? 'Log 轴下无 > 0 的有效点' : '暂无有效点'}</span>
        </div>
      </div>
    `;
  }

  if (xMin === xMax) {
    xMin = Math.max(0, xMin - 1);
    xMax += 1;
  }
  const yTicksRaw = computeNiceTicks(yMin, yMax, 5);
  const yDomMin = yTicksRaw[0];
  const yDomMax = yTicksRaw[yTicksRaw.length - 1];
  const xTicks = computeNiceTicks(xMin, xMax, 5);
  const xDomMin = Math.min(xMin, xTicks[0]);
  const xDomMax = Math.max(xMax, xTicks[xTicks.length - 1]);

  const sx = (x) => padL + ((x - xDomMin) / (xDomMax - xDomMin || 1)) * plotW;
  const sy = (yRaw) => {
    const v = isLog ? Math.log10(Math.max(yRaw, 1e-12)) : yRaw;
    return padT + (1 - (v - yDomMin) / (yDomMax - yDomMin || 1)) * plotH;
  };
  const syTick = (t) => padT + (1 - (t - yDomMin) / (yDomMax - yDomMin || 1)) * plotH;

  const gridYHtml = yTicksRaw
    .map((t) => {
      const py = syTick(t).toFixed(1);
      const label = isLog ? fmtCompact(10 ** t) : fmtCompact(t);
      return `
        <line x1="${padL}" y1="${py}" x2="${W - padR}" y2="${py}" stroke="rgba(255,255,255,0.055)" stroke-width="1" />
        <text x="${padL - 8}" y="${(Number(py) + 3.5).toFixed(1)}" text-anchor="end" class="vz-axis-text">${escapeHtml(label)}</text>
      `;
    })
    .join('');

  const gridXHtml = xTicks
    .map((t) => {
      const px = sx(t).toFixed(1);
      const label = useTime ? `${fmtCompact(t)}m` : fmtCompact(t);
      return `
        <line x1="${px}" y1="${padT}" x2="${px}" y2="${H - padB}" stroke="rgba(255,255,255,0.04)" stroke-width="1" />
        <text x="${px}" y="${H - 10}" text-anchor="middle" class="vz-axis-text">${escapeHtml(label)}</text>
      `;
    })
    .join('');

  const pathsHtml = prepared
    .map((p) => {
      const buildPath = (arr) =>
        arr
          .map((v, idx) => `${idx === 0 ? 'M' : 'L'}${sx(p.xs[idx]).toFixed(1)},${sy(v).toFixed(1)}`)
          .join(' ');
      const rawLine =
        emaW > 0
          ? `<path d="${buildPath(p.rawYs)}" fill="none" stroke="${p.color}" stroke-width="1.2" stroke-opacity="0.22" />`
          : '';
      const mainPath = buildPath(emaW > 0 ? p.smoothYs : p.rawYs);
      const lastX = sx(p.xs[p.xs.length - 1]).toFixed(1);
      const lastY = sy(emaW > 0 ? p.lastSmooth : p.lastRaw).toFixed(1);
      return `
        ${rawLine}
        <path d="${mainPath}" fill="none" stroke="${p.color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
        <circle cx="${lastX}" cy="${lastY}" r="3" fill="${p.color}" />
      `;
    })
    .join('');

  const hoverDotsHtml = prepared
    .map(
      (p, idx) =>
        `<circle class="vz-hover-dot" data-series-idx="${idx}" cx="0" cy="0" r="4" fill="${p.color}" stroke="#0b0c0f" stroke-width="1.5" style="display:none" />`
    )
    .join('');

  // 全局最优值摘要
  const bestOverall = prepared.reduce((acc, p) => {
    if (acc === null) return p;
    return dir === 'max' ? (p.bestVal > acc.bestVal ? p : acc) : p.bestVal < acc.bestVal ? p : acc;
  }, null);

  const chartId = `curve-${metricKey}`;
  curveChartRegistry.set(chartId, {
    metricKey,
    prepared,
    W,
    H,
    padL,
    padR,
    padT,
    padB,
    plotW,
    plotH,
    xDomMin,
    xDomMax,
    yDomMin,
    yDomMax,
    isLog,
    useTime,
    emaW,
  });

  const legendHtml = prepared
    .map(
      (p) => `
      <span class="vz-legend-item" data-action="open-run-drawer" data-id="${escapeHtml(p.run_id)}" title="点击查看 Run #${escapeHtml(p.run_id)} 详情">
        <span class="vz-color-dot" style="background:${p.color}"></span>
        <span>#${escapeHtml(p.run_id)} ${escapeHtml(p.run_name)}</span>
        <span class="vz-legend-val">${escapeHtml(fmtCompact(p.lastRaw))}</span>
      </span>
    `
    )
    .join('');

  return `
    <div class="vz-chart-card">
      <div class="vz-chart-head">
        <span class="vz-chart-key">${escapeHtml(metricKey)}</span>
        <span class="vz-chart-meta">
          ${bestOverall ? `<span>最优 <strong class="vz-legend-val">${escapeHtml(fmtCompact(bestOverall.bestVal))}</strong> (#${escapeHtml(bestOverall.run_id)})</span>` : ''}
          ${skippedNonPos > 0 ? `<span>· 跳过 ${skippedNonPos} 个 ≤0 点</span>` : ''}
          <button class="vz-dir-btn" type="button" data-action="toggle-metric-dir" data-metric="${escapeHtml(metricKey)}">${arrow}</button>
        </span>
      </div>
      <div class="vz-svg-wrap" data-vz-curve="${escapeHtml(chartId)}">
        <svg class="vz-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
          ${gridYHtml}
          ${gridXHtml}
          ${pathsHtml}
          <line class="vz-crosshair" x1="0" y1="${padT}" x2="0" y2="${H - padB}" stroke="rgba(255,255,255,0.28)" stroke-width="1" stroke-dasharray="3,3" style="display:none" />
          ${hoverDotsHtml}
          <rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" />
        </svg>
        <div class="vz-tooltip hidden"></div>
      </div>
      <div class="vz-chart-legend">${legendHtml}</div>
    </div>
  `;
}

function bindCurveInteractions(root, ctx) {
  const { escapeHtml } = ctx;
  const wraps = root.querySelectorAll('[data-vz-curve]');
  for (const wrap of wraps) {
    const info = curveChartRegistry.get(wrap.dataset.vzCurve);
    if (!info) continue;
    const svg = wrap.querySelector('svg');
    const crosshair = wrap.querySelector('.vz-crosshair');
    const dots = wrap.querySelectorAll('.vz-hover-dot');
    const tooltip = wrap.querySelector('.vz-tooltip');
    if (!svg || !crosshair || !tooltip) continue;

    const sx = (x) => info.padL + ((x - info.xDomMin) / (info.xDomMax - info.xDomMin || 1)) * info.plotW;
    const sy = (yRaw) => {
      const v = info.isLog ? Math.log10(Math.max(yRaw, 1e-12)) : yRaw;
      return info.padT + (1 - (v - info.yDomMin) / (info.yDomMax - info.yDomMin || 1)) * info.plotH;
    };

    wrap.addEventListener('pointermove', (e) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((e.clientX - rect.left) / rect.width) * info.W;
      if (svgX < info.padL || svgX > info.W - info.padR) {
        crosshair.style.display = 'none';
        dots.forEach((d) => { d.style.display = 'none'; });
        tooltip.classList.add('hidden');
        return;
      }
      const targetX = info.xDomMin + ((svgX - info.padL) / info.plotW) * (info.xDomMax - info.xDomMin);
      crosshair.setAttribute('x1', svgX.toFixed(1));
      crosshair.setAttribute('x2', svgX.toFixed(1));
      crosshair.style.display = '';

      let headLabel = info.useTime ? `${fmtCompact(targetX)} min` : `step ${Math.round(targetX)}`;
      const rows = [];
      info.prepared.forEach((p, idx) => {
        const nearest = binaryNearestByX(p.xs, targetX);
        const dot = dots[idx];
        if (nearest < 0) {
          if (dot) dot.style.display = 'none';
          return;
        }
        const cx = sx(p.xs[nearest]);
        const yShown = info.emaW > 0 ? p.smoothYs[nearest] : p.rawYs[nearest];
        const cy = sy(yShown);
        if (dot) {
          dot.setAttribute('cx', cx.toFixed(1));
          dot.setAttribute('cy', cy.toFixed(1));
          dot.style.display = '';
        }
        if (idx === 0) {
          headLabel = `step ${p.steps[nearest]} · ${fmtDuration(p.relSecs[nearest])}`;
        }
        rows.push({
          color: p.color,
          name: `#${p.run_id} ${p.run_name}`,
          shown: yShown,
          raw: p.rawYs[nearest],
          step: p.steps[nearest],
        });
      });

      tooltip.innerHTML = `
        <div class="vz-tt-head">${escapeHtml(headLabel)}</div>
        ${rows
          .map(
            (r) => `
          <div class="vz-tt-row">
            <span class="vz-tt-name"><span class="vz-color-dot" style="background:${r.color}"></span>${escapeHtml(r.name)}</span>
            <span class="vz-tt-num">${escapeHtml(fmtCompact(r.shown))}${
              info.emaW > 0 ? `<span class="vz-tt-raw">(原 ${escapeHtml(fmtCompact(r.raw))})</span>` : ''
            }</span>
          </div>`
          )
          .join('')}
      `;
      tooltip.classList.remove('hidden');

      const localX = e.clientX - rect.left;
      const localY = e.clientY - rect.top;
      const flipLeft = localX > rect.width * 0.58;
      tooltip.style.left = flipLeft ? `${Math.max(8, localX - tooltip.offsetWidth - 14)}px` : `${Math.min(rect.width - tooltip.offsetWidth - 8, localX + 14)}px`;
      tooltip.style.top = `${Math.max(8, Math.min(rect.height - tooltip.offsetHeight - 8, localY - 12))}px`;
    });

    wrap.addEventListener('pointerleave', () => {
      crosshair.style.display = 'none';
      dots.forEach((d) => { d.style.display = 'none'; });
      tooltip.classList.add('hidden');
    });
  }
}

function renderIngestGuideHtml(slug, sampleRunId, escapeHtml) {
  const rid = sampleRunId || '<RUN_ID>';
  return `
    <div class="vz-guide-grid">
      <div class="vz-guide-card">
        <h4>① 导入 GPUHub progress.jsonl（支持 --follow 实时尾随）</h4>
        <pre>${escapeHtml(`rh metrics import ${rid} outputs/exp/progress.jsonl --follow`)}</pre>
      </div>
      <div class="vz-guide-card">
        <h4>② Python 零依赖 3 行代码边训边报</h4>
        <pre>${escapeHtml(`from research_hub.tracker import RunTracker\nwith RunTracker(run_id=${rid}, project_slug="${slug}") as tr:\n    tr.log(step=100, train_loss=1.82, val_acc=0.47)`)}</pre>
      </div>
      <div class="vz-guide-card">
        <h4>③ CLI / MCP 一行上报单步指标</h4>
        <pre>${escapeHtml(`rh metrics log ${rid} --step 100 train/loss=1.82 val/acc=0.47`)}</pre>
      </div>
    </div>
  `;
}

function renderCurvesPane(container, ctx) {
  const { escapeHtml } = ctx;
  curveChartRegistry.clear();

  if (!vzState.summary && !vzState.summaryLoading) {
    fetchCurvesData(ctx);
  }
  const summaryRuns = vzState.summary?.runs || [];
  const allRuns = ctx.visibleRuns || [];
  const sampleRunId = summaryRuns[0]?.run_id || allRuns[0]?.id || 1;

  if (vzState.summaryLoading && !vzState.summary) {
    container.innerHTML = `<div class="empty-state"><p class="empty-title">正在加载训练曲线…</p></div>`;
    return;
  }

  if (!summaryRuns.length) {
    container.innerHTML = `
      <div class="empty-state">
        <p class="empty-title">暂无 Step 级训练曲线</p>
        <p class="empty-desc">上报任意一次训练步数指标后，这里会自动呈现多 Run 实时折线对比、EMA 平滑与十字准星读数。</p>
        ${renderIngestGuideHtml(ctx.projectSlug, sampleRunId, escapeHtml)}
      </div>
    `;
    return;
  }

  const chosen = vzState.selectedRunIds || new Set();
  const chosenSorted = [...chosen].sort((a, b) => a - b);
  const colorIdxMap = new Map(chosenSorted.map((id, i) => [id, i]));
  const reqKey = `${ctx.projectSlug}:${chosenSorted.join(',')}`;
  if (chosenSorted.length && vzState.seriesKey !== reqKey && !vzState.seriesLoading) {
    fetchCurvesData(ctx);
  }

  const chipsHtml = summaryRuns
    .map((r) => {
      const selected = chosen.has(Number(r.run_id));
      const color = selected ? colorForRunId(r.run_id, colorIdxMap.get(Number(r.run_id)) ?? 0) : '#6c7488';
      return `
        <button class="vz-run-chip ${selected ? 'is-selected' : 'is-dim'}" type="button" data-vz-toggle-run="${escapeHtml(r.run_id)}" title="steps ${escapeHtml(r.min_step)} → ${escapeHtml(r.max_step)} · 共 ${escapeHtml(r.point_count)} 点">
          <span class="vz-color-dot" style="background:${color}"></span>
          <span>#${escapeHtml(r.run_id)} ${escapeHtml(r.name)}</span>
          ${r.exp_group ? `<span class="vz-chip-count">${escapeHtml(r.exp_group)}</span>` : ''}
          <span class="vz-chip-count">${escapeHtml(r.point_count)}pt</span>
        </button>
      `;
    })
    .join('');

  const seriesMap = vzState.series?.series || {};
  const filterText = vzState.metricFilter.trim().toLowerCase();
  const visibleKeys = (vzState.series?.keys || []).filter(
    (k) => !filterText || k.toLowerCase().includes(filterText)
  );

  let chartsHtml = '';
  if (!chosenSorted.length) {
    chartsHtml = `<div class="empty-state"><p class="empty-title">请至少勾选 1 个实验 Run</p><p class="empty-desc">点击上方 Run 胶囊即可叠加对比训练曲线。</p></div>`;
  } else if (vzState.seriesLoading && !visibleKeys.length) {
    chartsHtml = `<div class="empty-state"><p class="empty-title">正在采样曲线数据…</p></div>`;
  } else if (!visibleKeys.length) {
    chartsHtml = `<div class="empty-state"><p class="empty-title">没有匹配 “${escapeHtml(vzState.metricFilter)}” 的指标</p></div>`;
  } else {
    chartsHtml = `
      <div class="vz-curve-grid ${visibleKeys.length === 1 ? 'is-single' : ''}">
        ${visibleKeys.map((k) => buildCurveCardHtml(k, seriesMap[k] || [], ctx)).join('')}
      </div>
    `;
  }

  container.innerHTML = `
    <div class="vz-stack">
      <div class="vz-panel">
        <div class="vz-panel-head">
          <div>
            <h3 class="vz-panel-title">训练曲线对比 <span class="vz-chip-count">${chosenSorted.length}/${summaryRuns.length} Runs · ${visibleKeys.length} 指标</span></h3>
            <p class="vz-panel-sub">SSE 实时推送：训练中上报指标自动刷新；悬停任意子图查看精确十字准星读数。</p>
          </div>
          <div class="vz-controls">
            <div class="vz-ctl-group">
              <label for="vz-ema-range">EMA 平滑</label>
              <input id="vz-ema-range" class="vz-range" type="range" min="0" max="0.95" step="0.05" value="${vzState.emaWeight}" data-vz-ema />
              <span class="vz-mono-val">${vzState.emaWeight.toFixed(2)}</span>
            </div>
            <div class="segmented" role="group" aria-label="Y 轴刻度">
              <button class="segmented-btn ${vzState.yScale === 'linear' ? 'active' : ''}" type="button" data-vz-yscale="linear">线性 Y</button>
              <button class="segmented-btn ${vzState.yScale === 'log' ? 'active' : ''}" type="button" data-vz-yscale="log">Log Y</button>
            </div>
            <div class="segmented" role="group" aria-label="X 轴刻度">
              <button class="segmented-btn ${vzState.xAxis === 'step' ? 'active' : ''}" type="button" data-vz-xaxis="step">Step</button>
              <button class="segmented-btn ${vzState.xAxis === 'rel_sec' ? 'active' : ''}" type="button" data-vz-xaxis="rel_sec">耗时</button>
            </div>
            <input class="input search-input" type="search" placeholder="筛选指标（如 loss / val）" value="${escapeHtml(vzState.metricFilter)}" data-vz-metric-filter />
            <button class="btn btn-ghost btn-sm" type="button" data-vz-toggle-guide>${vzState.showGuide ? '收起接入命令' : '上报接入'}</button>
          </div>
        </div>
        <div class="vz-controls">
          <button class="btn btn-ghost btn-sm" type="button" data-vz-pick-runs="all">全选</button>
          <button class="btn btn-ghost btn-sm" type="button" data-vz-pick-runs="keep">仅 Keep</button>
          <button class="btn btn-ghost btn-sm" type="button" data-vz-pick-runs="running">仅 Running</button>
          <button class="btn btn-ghost btn-sm" type="button" data-vz-pick-runs="clear">清空</button>
        </div>
        <div class="vz-run-chips">${chipsHtml}</div>
        ${vzState.showGuide ? renderIngestGuideHtml(ctx.projectSlug, sampleRunId, escapeHtml) : ''}
      </div>
      ${chartsHtml}
    </div>
  `;

  bindCurveInteractions(container, ctx);

  // 局部事件绑定
  container.querySelectorAll('[data-vz-toggle-run]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const rid = Number(btn.dataset.vzToggleRun);
      if (!vzState.selectedRunIds) vzState.selectedRunIds = new Set();
      if (vzState.selectedRunIds.has(rid)) vzState.selectedRunIds.delete(rid);
      else vzState.selectedRunIds.add(rid);
      fetchCurvesData(ctx);
      ctx.rerenderRuns();
    });
  });

  container.querySelectorAll('[data-vz-pick-runs]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.vzPickRuns;
      if (mode === 'all') vzState.selectedRunIds = new Set(summaryRuns.map((r) => Number(r.run_id)));
      else if (mode === 'keep') vzState.selectedRunIds = new Set(summaryRuns.filter((r) => r.verdict === 'keep').map((r) => Number(r.run_id)));
      else if (mode === 'running') vzState.selectedRunIds = new Set(summaryRuns.filter((r) => r.status === 'running').map((r) => Number(r.run_id)));
      else vzState.selectedRunIds = new Set();
      fetchCurvesData(ctx);
      ctx.rerenderRuns();
    });
  });

  const emaEl = container.querySelector('[data-vz-ema]');
  if (emaEl) {
    emaEl.addEventListener('input', () => {
      vzState.emaWeight = Number(emaEl.value);
      ctx.rerenderRuns();
    });
  }

  container.querySelectorAll('[data-vz-yscale]').forEach((btn) => {
    btn.addEventListener('click', () => {
      vzState.yScale = btn.dataset.vzYscale;
      ctx.rerenderRuns();
    });
  });

  container.querySelectorAll('[data-vz-xaxis]').forEach((btn) => {
    btn.addEventListener('click', () => {
      vzState.xAxis = btn.dataset.vzXaxis;
      ctx.rerenderRuns();
    });
  });

  const filterEl = container.querySelector('[data-vz-metric-filter]');
  if (filterEl) {
    filterEl.addEventListener('input', () => {
      vzState.metricFilter = filterEl.value;
      ctx.rerenderRuns();
      const again = document.querySelector('[data-vz-metric-filter]');
      if (again) {
        again.focus();
        again.setSelectionRange(again.value.length, again.value.length);
      }
    });
  }

  const guideBtn = container.querySelector('[data-vz-toggle-guide]');
  if (guideBtn) {
    guideBtn.addEventListener('click', () => {
      vzState.showGuide = !vzState.showGuide;
      ctx.rerenderRuns();
    });
  }
}

// ---------------------------------------------------------------------------
// 模式 ②：多实验统计图表（按组柱状图 ± std + 双指标散点 / Pareto 前沿）
// ---------------------------------------------------------------------------

function computeParetoIds(points, xDir, yDir) {
  // xDir / yDir: 'max' | 'min'
  const dominated = new Set();
  for (let i = 0; i < points.length; i += 1) {
    for (let j = 0; j < points.length; j += 1) {
      if (i === j) continue;
      const a = points[i];
      const b = points[j];
      const bBetterX = xDir === 'max' ? b.x >= a.x : b.x <= a.x;
      const bBetterY = yDir === 'max' ? b.y >= a.y : b.y <= a.y;
      const bStrict =
        (xDir === 'max' ? b.x > a.x : b.x < a.x) ||
        (yDir === 'max' ? b.y > a.y : b.y < a.y);
      if (bBetterX && bBetterY && bStrict) {
        dominated.add(a.run.id);
        break;
      }
    }
  }
  return points
    .filter((p) => !dominated.has(p.run.id))
    .sort((a, b) => a.x - b.x);
}

function buildGroupedBarSvg(runs, metricKey, ctx) {
  const { escapeHtml, getMetricDirection } = ctx;
  const dir = getMetricDirection(metricKey);
  const byGroup = new Map();
  for (const r of runs) {
    const val = r.metrics?.[metricKey];
    if (typeof val !== 'number' || !Number.isFinite(val)) continue;
    const g = r.exp_group || '（未分组）';
    if (!byGroup.has(g)) byGroup.set(g, []);
    byGroup.get(g).push({ run: r, val });
  }
  const groups = [...byGroup.entries()]
    .map(([name, items]) => {
      const vals = items.map((x) => x.val);
      const n = vals.length;
      const mean = vals.reduce((s, v) => s + v, 0) / n;
      const std = n >= 2 ? Math.sqrt(vals.reduce((s, v) => s + (v - mean) ** 2, 0) / (n - 1)) : 0;
      return { name, items, n, mean, std, min: Math.min(...vals), max: Math.max(...vals) };
    })
    .sort((a, b) => (dir === 'max' ? b.mean - a.mean : a.mean - b.mean));

  if (!groups.length) {
    return `<p class="empty-desc">当前筛选下该指标暂无数值数据。</p>`;
  }

  let vMin = Infinity;
  let vMax = -Infinity;
  for (const g of groups) {
    vMin = Math.min(vMin, g.min, g.mean - g.std);
    vMax = Math.max(vMax, g.max, g.mean + g.std);
  }
  if (vMin > 0 && vMin < vMax * 0.35) vMin = 0;
  const ticks = computeNiceTicks(vMin, vMax, 5);
  const domMin = Math.min(ticks[0], vMin);
  const domMax = Math.max(ticks[ticks.length - 1], vMax);

  const W = 540;
  const rowH = 44;
  const padL = 112;
  const padR = 76;
  const padT = 14;
  const padB = 30;
  const H = Math.max(170, padT + padB + groups.length * rowH);
  const plotW = W - padL - padR;
  const sx = (v) => padL + ((v - domMin) / (domMax - domMin || 1)) * plotW;

  const gridHtml = ticks
    .map((t) => {
      const px = sx(t).toFixed(1);
      return `
        <line x1="${px}" y1="${padT}" x2="${px}" y2="${H - padB}" stroke="rgba(255,255,255,0.055)" stroke-width="1" />
        <text x="${px}" y="${H - 10}" text-anchor="middle" class="vz-axis-text">${escapeHtml(fmtCompact(t))}</text>
      `;
    })
    .join('');

  const rowsHtml = groups
    .map((g, gi) => {
      const cy = padT + gi * rowH + rowH / 2;
      const barTop = cy - 11;
      const x0 = sx(domMin);
      const xMean = sx(g.mean);
      const barW = Math.max(4, xMean - x0);
      const color = PALETTE[gi % PALETTE.length];
      const isBest = gi === 0;
      const loX = sx(Math.max(domMin, g.mean - g.std));
      const hiX = sx(Math.min(domMax, g.mean + g.std));

      const dotsHtml = g.items
        .map((it, ii) => {
          const jitter = g.items.length > 1 ? ((ii / (g.items.length - 1)) - 0.5) * 14 : 0;
          const dx = sx(it.val).toFixed(1);
          const dy = (cy + jitter).toFixed(1);
          return `<circle class="vz-point-clickable" data-action="open-run-drawer" data-id="${escapeHtml(it.run.id)}" cx="${dx}" cy="${dy}" r="4.2" fill="${color}" stroke="#0b0c0f" stroke-width="1.4"><title>#${escapeHtml(it.run.id)} ${escapeHtml(it.run.name)}${it.run.seed != null ? ` (seed ${escapeHtml(it.run.seed)})` : ''}: ${escapeHtml(fmtCompact(it.val))}</title></circle>`;
        })
        .join('');

      const stdText = g.n >= 2 ? `±${fmtCompact(g.std)}` : `n=1`;
      return `
        <text x="${padL - 10}" y="${(cy + 4).toFixed(1)}" text-anchor="end" class="vz-axis-label">${isBest ? '★ ' : ''}${escapeHtml(g.name.slice(0, 14))}</text>
        <rect x="${x0.toFixed(1)}" y="${barTop.toFixed(1)}" width="${barW.toFixed(1)}" height="22" rx="6" fill="${color}" fill-opacity="${isBest ? '0.32' : '0.18'}" />
        ${
          g.n >= 2 && g.std > 0
            ? `<line x1="${loX.toFixed(1)}" y1="${cy.toFixed(1)}" x2="${hiX.toFixed(1)}" y2="${cy.toFixed(1)}" stroke="${color}" stroke-width="2" />
               <line x1="${loX.toFixed(1)}" y1="${(cy - 5).toFixed(1)}" x2="${loX.toFixed(1)}" y2="${(cy + 5).toFixed(1)}" stroke="${color}" stroke-width="1.6" />
               <line x1="${hiX.toFixed(1)}" y1="${(cy - 5).toFixed(1)}" x2="${hiX.toFixed(1)}" y2="${(cy + 5).toFixed(1)}" stroke="${color}" stroke-width="1.6" />`
            : ''
        }
        ${dotsHtml}
        <text x="${W - padR + 8}" y="${(cy + 4).toFixed(1)}" class="vz-axis-text">${escapeHtml(fmtCompact(g.mean))} ${escapeHtml(stdText)}</text>
      `;
    })
    .join('');

  return `<svg class="vz-svg" viewBox="0 0 ${W} ${H}">${gridHtml}${rowsHtml}</svg>`;
}

function buildScatterParetoSvg(runs, xKey, yKey, ctx) {
  const { escapeHtml, getMetricDirection } = ctx;
  const xDir = getMetricDirection(xKey);
  const yDir = getMetricDirection(yKey);

  const pts = [];
  const groupNames = [];
  const groupIndex = new Map();
  for (const r of runs) {
    const xv = r.metrics?.[xKey];
    const yv = r.metrics?.[yKey];
    if (typeof xv !== 'number' || !Number.isFinite(xv) || typeof yv !== 'number' || !Number.isFinite(yv)) continue;
    const g = r.exp_group || '（未分组）';
    if (!groupIndex.has(g)) {
      groupIndex.set(g, groupNames.length);
      groupNames.push(g);
    }
    pts.push({ run: r, x: xv, y: yv, group: g, color: PALETTE[groupIndex.get(g) % PALETTE.length] });
  }

  if (!pts.length) {
    return `<p class="empty-desc">所选 X/Y 指标没有共同有数值的实验 Run。</p>`;
  }

  const xs = pts.map((p) => p.x);
  const ys = pts.map((p) => p.y);
  const xTicks = computeNiceTicks(Math.min(...xs), Math.max(...xs), 5);
  const yTicks = computeNiceTicks(Math.min(...ys), Math.max(...ys), 5);
  const xMin = xTicks[0];
  const xMax = xTicks[xTicks.length - 1];
  const yMin = yTicks[0];
  const yMax = yTicks[yTicks.length - 1];

  const W = 540;
  const H = 290;
  const padL = 62;
  const padR = 20;
  const padT = 18;
  const padB = 42;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const sx = (v) => padL + ((v - xMin) / (xMax - xMin || 1)) * plotW;
  const sy = (v) => padT + (1 - (v - yMin) / (yMax - yMin || 1)) * plotH;

  const pareto = computeParetoIds(pts, xDir, yDir);
  const paretoSet = new Set(pareto.map((p) => p.run.id));
  const paretoPath =
    pareto.length >= 2
      ? `<path d="${pareto.map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(p.x).toFixed(1)},${sy(p.y).toFixed(1)}`).join(' ')}" fill="none" stroke="#5ed3a0" stroke-width="1.6" stroke-dasharray="5,4" stroke-opacity="0.75" />`
      : '';

  const gridHtml = `
    ${yTicks
      .map((t) => {
        const py = sy(t).toFixed(1);
        return `<line x1="${padL}" y1="${py}" x2="${W - padR}" y2="${py}" stroke="rgba(255,255,255,0.055)" />
                <text x="${padL - 8}" y="${(Number(py) + 3.5).toFixed(1)}" text-anchor="end" class="vz-axis-text">${escapeHtml(fmtCompact(t))}</text>`;
      })
      .join('')}
    ${xTicks
      .map((t) => {
        const px = sx(t).toFixed(1);
        return `<line x1="${px}" y1="${padT}" x2="${px}" y2="${H - padB}" stroke="rgba(255,255,255,0.04)" />
                <text x="${px}" y="${H - padB + 15}" text-anchor="middle" class="vz-axis-text">${escapeHtml(fmtCompact(t))}</text>`;
      })
      .join('')}
    <text x="${padL + plotW / 2}" y="${H - 6}" text-anchor="middle" class="vz-axis-label">${escapeHtml(xKey)} (${xDir === 'max' ? '↑高优' : '↓低优'})</text>
    <text x="14" y="${padT + plotH / 2}" text-anchor="middle" transform="rotate(-90 14 ${padT + plotH / 2})" class="vz-axis-label">${escapeHtml(yKey)} (${yDir === 'max' ? '↑高优' : '↓低优'})</text>
  `;

  const dotsHtml = pts
    .map((p) => {
      const cx = sx(p.x).toFixed(1);
      const cy = sy(p.y).toFixed(1);
      const isPareto = paretoSet.has(p.run.id);
      const opacity = p.run.verdict === 'discard' ? '0.45' : '0.95';
      const ring = isPareto
        ? `<circle cx="${cx}" cy="${cy}" r="8.5" fill="none" stroke="#5ed3a0" stroke-width="1.4" stroke-opacity="0.75" />`
        : '';
      return `
        <g class="vz-point-clickable" data-action="open-run-drawer" data-id="${escapeHtml(p.run.id)}">
          ${ring}
          <circle cx="${cx}" cy="${cy}" r="5.2" fill="${p.color}" fill-opacity="${opacity}" stroke="#0b0c0f" stroke-width="1.4" />
          <title>#${escapeHtml(p.run.id)} ${escapeHtml(p.run.name)} [${escapeHtml(p.group)} · ${escapeHtml(p.run.verdict)}]&#10;${escapeHtml(xKey)}: ${escapeHtml(fmtCompact(p.x))}&#10;${escapeHtml(yKey)}: ${escapeHtml(fmtCompact(p.y))}${isPareto ? '\n★ Pareto 最优前沿' : ''}</title>
        </g>
      `;
    })
    .join('');

  const legendHtml = groupNames
    .map(
      (g, i) => `
      <span class="vz-legend-item">
        <span class="vz-color-dot" style="background:${PALETTE[i % PALETTE.length]}"></span>
        <span>${escapeHtml(g)}</span>
      </span>`
    )
    .join('');

  return `
    <svg class="vz-svg" viewBox="0 0 ${W} ${H}">${gridHtml}${paretoPath}${dotsHtml}</svg>
    <div class="vz-chart-legend">
      ${legendHtml}
      <span class="vz-legend-item" style="color:var(--green)">○ 虚线 / 绿环 = Pareto 最优前沿（${pareto.length} 个 Run）</span>
    </div>
  `;
}

function renderStatsPane(container, ctx) {
  const { escapeHtml, getMetricDirection } = ctx;
  const runs = ctx.visibleRuns || [];
  const metricKeys = collectNumericMetricKeys(runs, ctx.compareMetricKeys);

  if (!runs.length || !metricKeys.length) {
    container.innerHTML = `
      <div class="empty-state">
        <p class="empty-title">暂无可用于统计绘图的数值指标</p>
        <p class="empty-desc">记录包含数值 metrics（如 val_loss / val_policy_acc）的实验 Run 后，这里会自动绘制按组柱状图 ± 误差棒与 Pareto 前沿散点图。</p>
      </div>
    `;
    return;
  }

  if (!vzState.barMetric || !metricKeys.includes(vzState.barMetric)) {
    vzState.barMetric = metricKeys[0];
  }
  if (!vzState.scatterX || !metricKeys.includes(vzState.scatterX)) {
    vzState.scatterX = metricKeys.find((k) => getMetricDirection(k) === 'min') || metricKeys[0];
  }
  if (!vzState.scatterY || !metricKeys.includes(vzState.scatterY)) {
    vzState.scatterY =
      metricKeys.find((k) => k !== vzState.scatterX && getMetricDirection(k) === 'max') ||
      metricKeys.find((k) => k !== vzState.scatterX) ||
      metricKeys[0];
  }

  const optionsHtml = (selected) =>
    metricKeys
      .map((k) => `<option value="${escapeHtml(k)}" ${k === selected ? 'selected' : ''}>${escapeHtml(k)}</option>`)
      .join('');

  container.innerHTML = `
    <div class="vz-stats-grid">
      <div class="vz-panel">
        <div class="vz-panel-head">
          <div>
            <h3 class="vz-panel-title">分组均值 ± 标准差（Mean ± Std）</h3>
            <p class="vz-panel-sub">柱长=组均值，须线=±1 std，圆点=单次 seed 实测值（点击圆点开详情）。</p>
          </div>
          <div class="vz-controls">
            <select class="select-input select-inline" data-vz-bar-metric aria-label="选择分组统计指标">
              ${optionsHtml(vzState.barMetric)}
            </select>
            <button class="vz-dir-btn" type="button" data-action="toggle-metric-dir" data-metric="${escapeHtml(vzState.barMetric)}">
              ${getMetricDirection(vzState.barMetric) === 'max' ? '↑高优' : '↓低优'}
            </button>
          </div>
        </div>
        ${buildGroupedBarSvg(runs, vzState.barMetric, ctx)}
      </div>

      <div class="vz-panel">
        <div class="vz-panel-head">
          <div>
            <h3 class="vz-panel-title">双指标散点与 Pareto 最优前沿</h3>
            <p class="vz-panel-sub">自动识别两轴权衡下的非支配最优实验（点击圆点开详情）。</p>
          </div>
          <div class="vz-controls">
            <select class="select-input select-inline" data-vz-scatter-x aria-label="X 轴指标">${optionsHtml(vzState.scatterX)}</select>
            <button class="btn btn-ghost btn-sm" type="button" data-vz-swap-xy title="对调 X / Y 轴">⇄</button>
            <select class="select-input select-inline" data-vz-scatter-y aria-label="Y 轴指标">${optionsHtml(vzState.scatterY)}</select>
          </div>
        </div>
        ${buildScatterParetoSvg(runs, vzState.scatterX, vzState.scatterY, ctx)}
      </div>
    </div>
  `;

  container.querySelector('[data-vz-bar-metric]')?.addEventListener('change', (e) => {
    vzState.barMetric = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelector('[data-vz-scatter-x]')?.addEventListener('change', (e) => {
    vzState.scatterX = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelector('[data-vz-scatter-y]')?.addEventListener('change', (e) => {
    vzState.scatterY = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelector('[data-vz-swap-xy]')?.addEventListener('click', () => {
    const tmp = vzState.scatterX;
    vzState.scatterX = vzState.scatterY;
    vzState.scatterY = tmp;
    ctx.rerenderRuns();
  });
}

// ---------------------------------------------------------------------------
// 模式 ③：实验谱系演进树（DAG 矢量拓扑图）
// ---------------------------------------------------------------------------

function layoutRunDag(runs) {
  const byId = new Map(runs.map((r) => [r.id, r]));
  const children = new Map(runs.map((r) => [r.id, []]));
  const roots = [];
  for (const r of runs) {
    if (r.parent_run_id != null && byId.has(r.parent_run_id) && r.parent_run_id !== r.id) {
      children.get(r.parent_run_id).push(r);
    } else {
      roots.push(r);
    }
  }
  const byIdAsc = (a, b) => a.id - b.id;
  roots.sort(byIdAsc);
  for (const list of children.values()) list.sort(byIdAsc);

  const visited = new Set();
  const positions = new Map(); // id -> { run, depth, row }
  const edges = [];
  let nextRow = 0;

  const place = (run, depth) => {
    if (visited.has(run.id)) return positions.get(run.id)?.row ?? nextRow;
    visited.add(run.id);
    const kids = (children.get(run.id) || []).filter((k) => !visited.has(k.id));
    if (!kids.length) {
      const row = nextRow;
      nextRow += 1;
      positions.set(run.id, { run, depth, row });
      return row;
    }
    const childRows = [];
    for (const k of kids) {
      edges.push([run.id, k.id]);
      childRows.push(place(k, depth + 1));
    }
    const row = (childRows[0] + childRows[childRows.length - 1]) / 2;
    positions.set(run.id, { run, depth, row });
    return row;
  };

  for (const root of roots) place(root, 0);
  // 兜底防环残留节点
  for (const r of runs) {
    if (!visited.has(r.id)) place(r, 0);
  }
  return { nodes: [...positions.values()], positions, edges, byId, rowCount: Math.max(1, nextRow) };
}

function renderDagPane(container, ctx) {
  const { escapeHtml, getMetricDirection } = ctx;
  const runs = ctx.visibleRuns || [];
  if (!runs.length) {
    container.innerHTML = `<div class="empty-state"><p class="empty-title">暂无实验 Run 可构建演进树</p></div>`;
    return;
  }

  const metricKeys = collectNumericMetricKeys(runs, ctx.compareMetricKeys);
  if (!vzState.dagMetric || (metricKeys.length && !metricKeys.includes(vzState.dagMetric))) {
    vzState.dagMetric = metricKeys[0] || '';
  }

  const { nodes, positions, edges, byId, rowCount } = layoutRunDag(runs);
  const maxDepth = Math.max(0, ...nodes.map((n) => n.depth));
  const nodeW = 248;
  const nodeH = 92;
  const gapX = 64;
  const gapY = 22;
  const pad = 24;
  const svgW = pad * 2 + (maxDepth + 1) * nodeW + maxDepth * gapX;
  const svgH = pad * 2 + rowCount * (nodeH + gapY) - gapY;

  const coord = (n) => ({
    x: pad + n.depth * (nodeW + gapX),
    y: pad + n.row * (nodeH + gapY),
  });

  const metricKey = vzState.dagMetric;
  const dir = metricKey ? getMetricDirection(metricKey) : 'max';

  const edgesHtml = edges
    .map(([fromId, toId]) => {
      const a = positions.get(fromId);
      const b = positions.get(toId);
      if (!a || !b) return '';
      const p1 = coord(a);
      const p2 = coord(b);
      const x1 = p1.x + nodeW;
      const y1 = p1.y + nodeH / 2;
      const x2 = p2.x;
      const y2 = p2.y + nodeH / 2;
      const midX = (x1 + x2) / 2;
      const strokeColor = b.run.verdict === 'keep' ? '#5ed3a0' : 'rgba(255,255,255,0.22)';
      return `<path d="M${x1},${y1} C${midX},${y1} ${midX},${y2} ${x2},${y2}" fill="none" stroke="${strokeColor}" stroke-width="${b.run.verdict === 'keep' ? '2' : '1.4'}" marker-end="url(#vz-arrow)" />`;
    })
    .join('');

  const nodesHtml = nodes
    .map((n) => {
      const { x, y } = coord(n);
      const r = n.run;
      const accentColor =
        r.status === 'running' ? '#72b4ff' : VERDICT_COLORS[r.verdict] || VERDICT_COLORS.pending;
      const val = metricKey ? r.metrics?.[metricKey] : undefined;
      const hasVal = typeof val === 'number' && Number.isFinite(val);
      const parent = r.parent_run_id != null ? byId.get(r.parent_run_id) : null;
      const parentVal = parent && metricKey ? parent.metrics?.[metricKey] : undefined;
      let deltaHtml = '';
      if (hasVal && typeof parentVal === 'number' && Number.isFinite(parentVal)) {
        const diff = val - parentVal;
        const improved = dir === 'max' ? diff > 0 : diff < 0;
        const deltaColor = diff === 0 ? '#9aa3b6' : improved ? '#5ed3a0' : '#f07c7c';
        const sign = diff > 0 ? '+' : '';
        deltaHtml = `<tspan fill="${deltaColor}"> (${sign}${escapeHtml(fmtCompact(diff))})</tspan>`;
      }

      const titleStr = `#${r.id} ${r.name}`.slice(0, 27);
      const subStr = [r.exp_group || '未分组', r.seed != null ? `seed ${r.seed}` : '', r.status].filter(Boolean).join(' · ').slice(0, 32);
      const deltaText = (r.delta_summary || r.verdict_reason || '根基线 / 无改动说明').slice(0, 30);

      return `
        <g class="vz-dag-node" data-action="open-run-drawer" data-id="${escapeHtml(r.id)}" transform="translate(${x.toFixed(1)}, ${y.toFixed(1)})">
          <rect class="vz-dag-card" x="0" y="0" width="${nodeW}" height="${nodeH}" rx="12" />
          <rect x="0" y="10" width="4" height="${nodeH - 20}" rx="2" fill="${accentColor}" />
          <text x="14" y="24" class="vz-dag-title">${escapeHtml(titleStr)}</text>
          <text x="14" y="42" class="vz-dag-sub">${escapeHtml(subStr)}</text>
          <text x="14" y="60" class="vz-dag-delta">${escapeHtml(deltaText)}</text>
          <text x="14" y="79" class="vz-dag-metric">${
            hasVal ? `${escapeHtml(metricKey.slice(0, 14))}: ${escapeHtml(fmtCompact(val))}${deltaHtml}` : escapeHtml(r.verdict || 'pending')
          }</text>
        </g>
      `;
    })
    .join('');

  container.innerHTML = `
    <div class="vz-stack">
      <div class="vz-panel">
        <div class="vz-panel-head" style="margin-bottom:0">
          <div>
            <h3 class="vz-panel-title">实验分支图 <span class="vz-chip-count">${nodes.length} 节点 · ${edges.length} 衍生边</span></h3>
            <p class="vz-panel-sub">左→右展示 parent_run_id 演进分支；绿条 Keep · 蓝条 Running · 红条 Crash · 灰条 Discard。点击节点查看详情。</p>
          </div>
          <div class="vz-controls">
            ${
              metricKeys.length
                ? `<select class="select-input select-inline" data-vz-dag-metric aria-label="节点主对比指标">
                    ${metricKeys.map((k) => `<option value="${escapeHtml(k)}" ${k === metricKey ? 'selected' : ''}>${escapeHtml(k)}</option>`).join('')}
                   </select>`
                : ''
            }
            <div class="segmented">
              <button class="segmented-btn" type="button" data-vz-dag-zoom="-">−</button>
              <button class="segmented-btn" type="button" data-vz-dag-zoom="reset">${Math.round(vzState.dagZoom * 100)}%</button>
              <button class="segmented-btn" type="button" data-vz-dag-zoom="+">+</button>
            </div>
          </div>
        </div>
      </div>

      <div class="vz-dag-viewport">
        <div class="vz-dag-stage" style="transform:scale(${vzState.dagZoom}); width:${(svgW * vzState.dagZoom).toFixed(0)}px; height:${(svgH * vzState.dagZoom).toFixed(0)}px;">
          <svg width="${svgW}" height="${svgH}" viewBox="0 0 ${svgW} ${svgH}">
            <defs>
              <marker id="vz-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M0,1 L9,5 L0,9 z" fill="rgba(255,255,255,0.34)" />
              </marker>
            </defs>
            ${edgesHtml}
            ${nodesHtml}
          </svg>
        </div>
      </div>
    </div>
  `;

  container.querySelector('[data-vz-dag-metric]')?.addEventListener('change', (e) => {
    vzState.dagMetric = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelectorAll('[data-vz-dag-zoom]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const act = btn.dataset.vzDagZoom;
      if (act === '+') vzState.dagZoom = Math.min(1.6, Number((vzState.dagZoom + 0.15).toFixed(2)));
      else if (act === '-') vzState.dagZoom = Math.max(0.55, Number((vzState.dagZoom - 0.15).toFixed(2)));
      else vzState.dagZoom = 1;
      ctx.rerenderRuns();
    });
  });
}

// ---------------------------------------------------------------------------
// 模式 ④：实验图表 + 上传弹窗 + 双图并排对比
// ---------------------------------------------------------------------------

async function fetchMediaList(ctx, { force = false } = {}) {
  const slug = ctx.projectSlug;
  if (!slug) return;
  if (!force && (vzState.media !== null || vzState.mediaLoading)) return;
  vzState.mediaLoading = true;
  try {
    const items = await ctx.api(`/api/projects/${encodeURIComponent(slug)}/media?limit=200`);
    if (vzState.projectSlug !== slug) return;
    vzState.media = Array.isArray(items) ? items : [];
    for (const m of vzState.media) {
      if (m.content_url) mediaMetaByUrl.set(m.content_url, m);
    }
  } catch {
    if (vzState.projectSlug === slug) vzState.media = [];
  } finally {
    vzState.mediaLoading = false;
  }
  ctx.rerenderRuns();
}

export function openMediaUploadModal(ctx, { presetRunId = null, onUploaded = null } = {}) {
  latestCtx = ctx;
  const { escapeHtml } = ctx;
  const allRuns = ctx.allRuns || [];
  let pendingDataBase64 = '';
  let pendingFilename = '';
  let pendingMime = '';

  const formHtml = `
    <form id="vz-upload-form" class="form-stack">
      <div id="vz-dropzone" class="vz-dropzone" tabindex="0">
        <input id="vz-file-input" type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml" class="hidden" />
        <p style="margin:0;color:var(--text-primary);font-weight:500;">点击或拖拽图片到此处上传</p>
        <p class="field-hint" style="margin:4px 0 0;">支持 PNG / JPEG / WebP / 安全 SVG，单图上限 10 MiB</p>
        <img id="vz-upload-preview" class="vz-upload-preview hidden" alt="预览" />
      </div>

      <div class="form-row-2">
        <div class="field">
          <label class="field-label">图表标题 *</label>
          <input class="input" name="title" type="text" required placeholder="例如 Exp D 混淆矩阵 step 5000" />
        </div>
        <div class="field">
          <label class="field-label">图表分类</label>
          <select class="select-input" name="kind">
            ${MEDIA_KINDS.map((k) => `<option value="${k.id}">${escapeHtml(k.label)}</option>`).join('')}
          </select>
        </div>
      </div>

      <div class="form-row-2">
        <div class="field">
          <label class="field-label">关联实验 Run（可选）</label>
          <select class="select-input" name="run_id">
            <option value="">项目级图表（不绑具体 Run）</option>
            ${allRuns
              .map(
                (r) =>
                  `<option value="${escapeHtml(r.id)}" ${String(presetRunId ?? '') === String(r.id) ? 'selected' : ''}>#${escapeHtml(r.id)} ${escapeHtml(r.name)}${r.exp_group ? ` (${escapeHtml(r.exp_group)})` : ''}</option>`
              )
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">对应训练步数 Step（可选）</label>
          <input class="input mono" name="step" type="number" min="0" placeholder="例如 5000" />
        </div>
      </div>

      <div class="field">
        <label class="field-label">图注与关键解读（可选）</label>
        <textarea class="textarea" name="caption" rows="2" placeholder="记录这张图观察到的关键结论或异常点…"></textarea>
      </div>

      <div class="field">
        <label class="field-label">标签（逗号分隔，可选）</label>
        <input class="input" name="tags" type="text" placeholder="例如 riichi, confusion, ablation" />
      </div>

      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-vz-cancel-upload>取消</button>
        <div class="spacer"></div>
        <button id="vz-upload-submit" class="btn btn-primary" type="submit">上传图表</button>
      </div>
    </form>
  `;

  ctx.openModal('上传图表', '上传后自动生成安全 Markdown 引用，可直接贴入文档与群聊。', formHtml);

  const modalBody = document.getElementById('modal-body');
  if (!modalBody) return;
  const form = modalBody.querySelector('#vz-upload-form');
  const dropzone = modalBody.querySelector('#vz-dropzone');
  const fileInput = modalBody.querySelector('#vz-file-input');
  const preview = modalBody.querySelector('#vz-upload-preview');
  const titleInput = form?.querySelector('input[name="title"]');

  const loadFile = (file) => {
    if (!file) return;
    if (file.size > 10 * 1024 * 1024) {
      ctx.showToast('图片超过 10 MiB 上限，请先压缩再上传', 'warn');
      return;
    }
    pendingFilename = file.name || 'plot.png';
    pendingMime = file.type || '';
    if (titleInput && !titleInput.value.trim()) {
      titleInput.value = pendingFilename.replace(/\.[^.]+$/, '');
    }
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || '');
      pendingDataBase64 = dataUrl;
      if (preview) {
        preview.src = dataUrl;
        preview.classList.remove('hidden');
      }
    };
    reader.readAsDataURL(file);
  };

  dropzone?.addEventListener('click', () => fileInput?.click());
  dropzone?.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropzone.classList.add('is-dragover');
  });
  dropzone?.addEventListener('dragleave', () => dropzone.classList.remove('is-dragover'));
  dropzone?.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone.classList.remove('is-dragover');
    loadFile(e.dataTransfer?.files?.[0]);
  });
  fileInput?.addEventListener('change', () => loadFile(fileInput.files?.[0]));
  modalBody.querySelector('[data-vz-cancel-upload]')?.addEventListener('click', () => ctx.closeModal());

  form?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!pendingDataBase64) {
      ctx.showToast('请先选择要上传的图片文件', 'warn');
      return;
    }
    const fd = new FormData(form);
    const runIdStr = String(fd.get('run_id') || '').trim();
    const stepStr = String(fd.get('step') || '').trim();
    const tags = String(fd.get('tags') || '')
      .split(/[,，]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const payload = {
      title: String(fd.get('title') || '').trim(),
      filename: pendingFilename,
      content_type: pendingMime,
      data_base64: pendingDataBase64,
      kind: String(fd.get('kind') || 'plot'),
      caption: String(fd.get('caption') || '').trim(),
      tags,
    };
    if (runIdStr) payload.run_id = Number(runIdStr);
    if (stepStr !== '') payload.step = Number(stepStr);

    const submitBtn = modalBody.querySelector('#vz-upload-submit');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const created = await ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/media`, {
        method: 'POST',
        body: payload,
      });
      if (created?.content_url) mediaMetaByUrl.set(created.content_url, created);
      ctx.closeModal();
      ctx.showToast(`已上传图表「${created.title}」`, 'success');
      vzState.media = null;
      await fetchMediaList(ctx, { force: true });
      if (typeof onUploaded === 'function') onUploaded(created);
    } catch (err) {
      ctx.showToast(err.message || '上传失败', 'error');
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

function renderGalleryPane(container, ctx) {
  const { escapeHtml } = ctx;
  if (vzState.media === null && !vzState.mediaLoading) {
    fetchMediaList(ctx);
  }
  if (vzState.mediaLoading && vzState.media === null) {
    container.innerHTML = `<div class="empty-state"><p class="empty-title">正在加载图表…</p></div>`;
    return;
  }

  const allItems = vzState.media || [];
  const visible = allItems.filter((m) => {
    if (vzState.mediaKindFilter && m.kind !== vzState.mediaKindFilter) return false;
    if (vzState.mediaRunFilter && String(m.run_id ?? '') !== String(vzState.mediaRunFilter)) return false;
    return true;
  });

  const allRuns = ctx.allRuns || [];
  const pickedCount = vzState.compareMediaIds.length;
  const principal = ctx.principal || {};
  const canDelete = (m) => ctx.isAdmin || (principal.username && m.created_by === principal.username);

  const cardsHtml = visible.length
    ? `<div class="vz-gallery-grid">
        ${visible
          .map((m) => {
            const picked = vzState.compareMediaIds.includes(m.id);
            const runChip = m.run_id
              ? `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(m.run_id)}">#${escapeHtml(m.run_id)} ${escapeHtml(m.run_name || '')}</button>`
              : `<span class="code-chip">项目级</span>`;
            return `
              <article class="vz-media-card ${picked ? 'is-picked' : ''}">
                <div class="vz-media-thumb-wrap" data-vz-zoom-url="${escapeHtml(m.content_url)}">
                  <img class="vz-media-thumb" data-media-src="${escapeHtml(m.content_url)}" alt="${escapeHtml(m.title)}" />
                </div>
                <div class="vz-media-body">
                  <div class="vz-media-title">${escapeHtml(m.title)}</div>
                  <div class="vz-media-meta">
                    <span class="pill">${escapeHtml(MEDIA_KIND_LABEL[m.kind] || m.kind)}</span>
                    ${runChip}
                    ${m.step != null ? `<span class="vz-chip-count">step ${escapeHtml(m.step)}</span>` : ''}
                    <span class="vz-chip-count">${escapeHtml(fmtBytes(m.size_bytes))}</span>
                  </div>
                  ${m.caption ? `<p class="vz-media-caption">${escapeHtml(m.caption)}</p>` : ''}
                  <div class="vz-media-actions">
                    <button class="vz-compare-pick" type="button" data-vz-pick-media="${escapeHtml(m.id)}">
                      <span>${picked ? '☑' : '☐'}</span>
                      <span>${picked ? '已选对比' : '对比'}</span>
                    </button>
                    <button class="btn btn-ghost btn-sm" type="button" data-vz-copy-md="${escapeHtml(m.markdown)}">复制 MD</button>
                    <div class="spacer"></div>
                    ${
                      canDelete(m)
                        ? `<button class="btn btn-ghost-danger btn-sm" type="button" data-vz-del-media="${escapeHtml(m.id)}">删除</button>`
                        : ''
                    }
                  </div>
                </div>
              </article>
            `;
          })
          .join('')}
      </div>`
    : `<div class="empty-state">
        <p class="empty-title">暂无图表</p>
        <p class="empty-desc">支持上传混淆矩阵、注意力热力图、架构图、决策切片等 PNG/SVG 图表，并一键复制到文档和 Agent 群聊内嵌展示。</p>
        <button class="btn btn-primary" type="button" data-vz-open-upload>+ 上传第一张图表</button>
      </div>`;

  container.innerHTML = `
    <div class="vz-stack">
      <div class="vz-panel">
        <div class="vz-panel-head" style="margin-bottom:0">
          <div>
            <h3 class="vz-panel-title">实验图表 <span class="vz-chip-count">${visible.length} 张</span></h3>
            <p class="vz-panel-sub">勾选任意 2 张图可一键进入左右并排对比灯箱；支持 CLI <code>rh media upload</code> 与 MCP <code>media_upload</code> 上传。</p>
          </div>
          <div class="vz-controls">
            <select class="select-input select-inline" data-vz-media-kind aria-label="按图表类型筛选">
              <option value="">全部分类</option>
              ${MEDIA_KINDS.map((k) => `<option value="${k.id}" ${vzState.mediaKindFilter === k.id ? 'selected' : ''}>${escapeHtml(k.label)}</option>`).join('')}
            </select>
            <select class="select-input select-inline" data-vz-media-run aria-label="按实验 Run 筛选">
              <option value="">全部实验 Run</option>
              ${allRuns
                .map((r) => `<option value="${escapeHtml(r.id)}" ${String(vzState.mediaRunFilter) === String(r.id) ? 'selected' : ''}>#${escapeHtml(r.id)} ${escapeHtml(r.name)}</option>`)
                .join('')}
            </select>
            ${
              pickedCount === 2
                ? `<button class="btn btn-primary btn-sm" type="button" data-vz-open-compare>并排对比 (2/2)</button>`
                : pickedCount === 1
                  ? `<span class="vz-chip-count">再选 1 张即可并排对比</span>`
                  : ''
            }
            <button class="btn btn-primary btn-sm" type="button" data-vz-open-upload>+ 上传图表</button>
          </div>
        </div>
      </div>
      ${cardsHtml}
    </div>
  `;

  hydrateAuthMedia(container, ctx);

  container.querySelector('[data-vz-media-kind]')?.addEventListener('change', (e) => {
    vzState.mediaKindFilter = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelector('[data-vz-media-run]')?.addEventListener('change', (e) => {
    vzState.mediaRunFilter = e.target.value;
    ctx.rerenderRuns();
  });
  container.querySelectorAll('[data-vz-open-upload]').forEach((btn) => {
    btn.addEventListener('click', () => openMediaUploadModal(ctx));
  });
  container.querySelectorAll('[data-vz-pick-media]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = Number(btn.dataset.vzPickMedia);
      const idx = vzState.compareMediaIds.indexOf(id);
      if (idx >= 0) {
        vzState.compareMediaIds.splice(idx, 1);
      } else {
        if (vzState.compareMediaIds.length >= 2) vzState.compareMediaIds.shift();
        vzState.compareMediaIds.push(id);
      }
      ctx.rerenderRuns();
    });
  });
  container.querySelector('[data-vz-open-compare]')?.addEventListener('click', () => {
    const picked = vzState.compareMediaIds
      .map((id) => allItems.find((m) => m.id === id))
      .filter(Boolean);
    if (picked.length === 2) openMediaLightbox(picked, ctx);
  });
  container.querySelectorAll('[data-vz-copy-md]').forEach((btn) => {
    btn.addEventListener('click', () => ctx.copyText(btn.dataset.vzCopyMd || '', 'Markdown 图片引用'));
  });
  container.querySelectorAll('[data-vz-del-media]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const id = Number(btn.dataset.vzDelMedia);
      if (!window.confirm(`确定删除图表 #${id}？`)) return;
      try {
        await ctx.api(`/api/media/${encodeURIComponent(id)}`, { method: 'DELETE' });
        vzState.compareMediaIds = vzState.compareMediaIds.filter((x) => x !== id);
        vzState.media = (vzState.media || []).filter((m) => m.id !== id);
        ctx.showToast(`已删除图表 #${id}`, 'success');
        ctx.rerenderRuns();
      } catch (err) {
        ctx.showToast(err.message || '删除失败', 'error');
      }
    });
  });
}

// ---------------------------------------------------------------------------
// Run 详情抽屉内嵌：迷你训练曲线 Sparklines + 关联科研图表
// ---------------------------------------------------------------------------

function buildSparklineSvg(points, color) {
  if (!points || points.length < 2) {
    return `<svg class="vz-svg" viewBox="0 0 220 44"><text x="4" y="26" class="vz-axis-text">单点记录</text></svg>`;
  }
  const xs = points.map((p) => Number(p[0]));
  const ys = points.map((p) => Number(p[1]));
  const xMin = Math.min(...xs);
  const xMax = Math.max(...xs);
  const yMin = Math.min(...ys);
  const yMax = Math.max(...ys);
  const W = 220;
  const H = 44;
  const pad = 4;
  const sx = (x) => pad + ((x - xMin) / (xMax - xMin || 1)) * (W - pad * 2);
  const sy = (y) => pad + (1 - (y - yMin) / (yMax - yMin || 1)) * (H - pad * 2);
  const d = points
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${sx(Number(p[0])).toFixed(1)},${sy(Number(p[1])).toFixed(1)}`)
    .join(' ');
  const lastX = sx(xs[xs.length - 1]).toFixed(1);
  const lastY = sy(ys[ys.length - 1]).toFixed(1);
  return `<svg class="vz-svg" viewBox="0 0 ${W} ${H}">
    <path d="${d}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
    <circle cx="${lastX}" cy="${lastY}" r="2.8" fill="${color}" />
  </svg>`;
}

export async function mountRunDrawerViz(drawerBody, run, ctx) {
  latestCtx = ctx;
  installGlobalVizListeners();
  if (!drawerBody || !run) return;
  const slot = drawerBody.querySelector('[data-vz-drawer-slot]');
  if (!slot) return;

  vzState.activeDrawerRunId = run.id;
  vzState.activeDrawerBody = drawerBody;

  const { escapeHtml } = ctx;
  try {
    const [seriesData, mediaItems] = await Promise.all([
      ctx.api(`/api/runs/${encodeURIComponent(run.id)}/metrics?max_points=120`).catch(() => ({ keys: [], series: {} })),
      ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/media?run_id=${encodeURIComponent(run.id)}&limit=40`).catch(() => []),
    ]);

    // 抽屉已被切换/关闭则放弃渲染
    if (!drawerBody.isConnected || vzState.activeDrawerRunId !== run.id) return;

    const keys = seriesData?.keys || [];
    const sparkHtml = keys.length
      ? `<div class="vz-spark-grid">
          ${keys
            .slice(0, 8)
            .map((k, idx) => {
              const entry = (seriesData.series?.[k] || [])[0];
              const pts = entry?.points || [];
              const lastVal = pts.length ? pts[pts.length - 1][1] : null;
              const lastStep = pts.length ? pts[pts.length - 1][0] : 0;
              return `
                <div class="vz-spark-card">
                  <div class="vz-spark-head">
                    <span class="vz-spark-key" title="${escapeHtml(k)}">${escapeHtml(k)}</span>
                    <span class="vz-spark-val">${escapeHtml(fmtCompact(Number(lastVal)))}</span>
                  </div>
                  ${buildSparklineSvg(pts, PALETTE[idx % PALETTE.length])}
                  <div class="vz-chip-count">step ${escapeHtml(lastStep)} · ${escapeHtml(entry?.total_points || pts.length)} pt</div>
                </div>
              `;
            })
            .join('')}
        </div>`
      : `<p class="empty-desc">暂无 Step 级训练曲线（可用 <code>rh metrics log ${escapeHtml(run.id)} --step 100 loss=...</code> 上报）。</p>`;

    const mediaList = Array.isArray(mediaItems) ? mediaItems : [];
    for (const m of mediaList) {
      if (m.content_url) mediaMetaByUrl.set(m.content_url, m);
    }
    const mediaHtml = mediaList.length
      ? `<div class="vz-drawer-media-grid">
          ${mediaList
            .map(
              (m) => `
              <div class="vz-drawer-media-tile" data-vz-zoom-url="${escapeHtml(m.content_url)}" title="点击放大查看">
                <img data-media-src="${escapeHtml(m.content_url)}" alt="${escapeHtml(m.title)}" />
                <div class="vz-drawer-media-label">${escapeHtml(m.title)}</div>
              </div>`
            )
            .join('')}
        </div>`
      : `<p class="empty-desc">该 Run 尚未关联图表。</p>`;

    slot.innerHTML = `
      <div class="detail-section">
        <div class="vz-panel-head" style="margin-bottom:8px">
          <h3 class="detail-section-title" style="margin:0">训练曲线速览 (${keys.length})</h3>
          ${
            keys.length
              ? `<button class="btn btn-ghost btn-sm" type="button" data-vz-jump-curves="${escapeHtml(run.id)}">在曲线视图中对比</button>`
              : ''
          }
        </div>
        ${sparkHtml}
      </div>

      <div class="detail-section">
        <div class="vz-panel-head" style="margin-bottom:8px">
          <h3 class="detail-section-title" style="margin:0">关联图表 (${mediaList.length})</h3>
          <button class="btn btn-ghost btn-sm" type="button" data-vz-drawer-upload>+ 上传图表到此 Run</button>
        </div>
        ${mediaHtml}
      </div>
    `;

    hydrateAuthMedia(slot, ctx);
    slot.querySelector('[data-vz-drawer-upload]')?.addEventListener('click', () => {
      openMediaUploadModal(ctx, {
        presetRunId: run.id,
        onUploaded: () => mountRunDrawerViz(drawerBody, run, ctx),
      });
    });
    slot.querySelector('[data-vz-jump-curves]')?.addEventListener('click', () => {
      vzState.selectedRunIds = new Set([Number(run.id)]);
      vzState.seriesKey = '';
      ctx.closeDrawer();
      ctx.switchRunViewMode('curves');
    });
  } catch {
    if (slot.isConnected) {
      slot.innerHTML = `<p class="empty-desc">训练曲线与图表加载失败。</p>`;
    }
  }
}

// ---------------------------------------------------------------------------
// 统一入口与 SSE 增量事件处理
// ---------------------------------------------------------------------------

export function renderRunsVizPane(container, mode, ctx) {
  latestCtx = ctx;
  installGlobalVizListeners();
  ensureProjectScope(ctx.projectSlug);

  if (mode === 'curves') {
    renderCurvesPane(container, ctx);
  } else if (mode === 'stats') {
    renderStatsPane(container, ctx);
  } else if (mode === 'dag') {
    renderDagPane(container, ctx);
  } else if (mode === 'gallery') {
    renderGalleryPane(container, ctx);
  }
}

export function onVizEvent(evt, ctx) {
  latestCtx = ctx;
  if (!evt || !ctx.projectSlug) return;
  if (evt.project_slug && evt.project_slug !== ctx.projectSlug) return;
  const scope = String(evt.scope || '');
  if (scope !== 'run_metrics' && scope !== 'media') return;

  if (vzState.refreshTimer) window.clearTimeout(vzState.refreshTimer);
  vzState.refreshTimer = window.setTimeout(() => {
    vzState.refreshTimer = null;
    if (scope === 'run_metrics') {
      vzState.summary = null;
      vzState.seriesKey = '';
      if (ctx.isRunsVizActive('curves')) {
        fetchCurvesData(ctx, { force: true });
      }
      if (vzState.activeDrawerBody?.isConnected && vzState.activeDrawerRunId != null) {
        const run = (ctx.allRuns || []).find((r) => r.id === vzState.activeDrawerRunId);
        if (run) mountRunDrawerViz(vzState.activeDrawerBody, run, ctx);
      }
    } else if (scope === 'media') {
      vzState.media = null;
      if (ctx.isRunsVizActive('gallery')) {
        fetchMediaList(ctx, { force: true });
      }
      if (vzState.activeDrawerBody?.isConnected && vzState.activeDrawerRunId != null) {
        const run = (ctx.allRuns || []).find((r) => r.id === vzState.activeDrawerRunId);
        if (run) mountRunDrawerViz(vzState.activeDrawerBody, run, ctx);
      }
    }
  }, 300);
}
