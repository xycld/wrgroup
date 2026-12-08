// v0.6b 视图模块：数据与模型（CONTRACT.md §10.3 / §10.4.2-4；接口约定见 ./README.md）
// 页内分段：数据集 / 模型权重 / 代码仓库。每行只给「名称 + 一个轻状态 + 一个关键值」，其余进右侧抽屉。
// 资产由 Agent 通过 API/MCP 登记；SSE scope=assets 到达时防抖重拉并原位刷新。

const KINDS = [
  { id: 'dataset', label: '数据集', unit: '个数据集' },
  { id: 'weight', label: '模型权重', unit: '份权重' },
  { id: 'repo', label: '代码仓库', unit: '个仓库' },
];

const KIND_MAP = Object.fromEntries(KINDS.map((k) => [k.id, k]));

const STATUS = {
  planned: { label: '计划中', tone: 'mute' },
  downloading: { label: '下载中', tone: 'blue' },
  staged: { label: '已暂存', tone: 'blue' },
  ready: { label: '就绪', tone: 'green' },
  candidate: { label: '候选', tone: 'amber' },
  best: { label: '最佳', tone: 'accent' },
  released: { label: '已发布', tone: 'purple' },
  archived: { label: '已归档', tone: 'faint' },
};

const RUN_STATUS = { planned: '计划中', queued: '排队中', running: '运行中', succeeded: '已完成', failed: '失败' };
const VERDICT = {
  pending: { label: '待定', tone: 'mute' },
  keep: { label: '保留', tone: 'green' },
  discard: { label: '舍弃', tone: 'purple' },
  crash: { label: '崩溃', tone: 'red' },
  inconclusive: { label: '无定论', tone: 'amber' },
};

const ICONS = {
  dataset:
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5.5" rx="7.5" ry="2.8"/><path d="M4.5 5.5v6.5c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8V5.5"/><path d="M4.5 12v6.5c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8V12"/></svg>',
  weight:
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2.8 20 7.4v9.2l-8 4.6-8-4.6V7.4z"/><path d="M4.3 7.6 12 12l7.7-4.4M12 12v9"/></svg>',
  repo:
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="5.5" r="2.2"/><circle cx="6" cy="18.5" r="2.2"/><circle cx="18" cy="8" r="2.2"/><path d="M6 7.7v8.6M18 10.2c0 3.6-4.2 3.4-10.4 6.6"/></svg>',
};

const COPY_ICON =
  '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8.5" y="8.5" width="11" height="11" rx="2.5"/><path d="M15.5 8.5V6a2.5 2.5 0 0 0-2.5-2.5H6A2.5 2.5 0 0 0 3.5 6v7A2.5 2.5 0 0 0 6 15.5h2.5"/></svg>';

// 宿主导航候选：「研究与实验」的实验记录分段（渲染器 id runs）优先，主导航 id 兜底
const RUNS_VIEWS = ['runs', 'research'];
const EVENT_DEBOUNCE_MS = 320;
const NEW_HIGHLIGHT_MS = 2600;

// ---------------------------------------------------------------------------
// 模块状态（按项目缓存；segment 为界面偏好，跨重渲染 / 项目保留）
// ---------------------------------------------------------------------------

let segment = 'dataset';
let lastCtx = null;
const boundRoots = new WeakSet();

const store = {
  slug: '',
  items: [],
  status: 'idle', // idle | loading | ready | error
  error: '',
  stale: false,
  seq: 0,
  knownIds: null, // Set<number>：首次加载后建立，用于识别实时新增
  newIds: new Map(), // id -> 到期时间戳
  animateNext: true,
};

let eventTimer = null;

function resetStore(slug = '') {
  store.slug = slug;
  store.items = [];
  store.status = 'idle';
  store.error = '';
  store.stale = false;
  store.seq += 1;
  store.knownIds = null;
  store.newIds = new Map();
  store.animateNext = true;
}

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function toArray(value) {
  return Array.isArray(value) ? value : [];
}

function timeKey(iso) {
  const t = Date.parse(iso || '');
  return Number.isFinite(t) ? t : 0;
}

function truncate(text, max) {
  const str = String(text || '');
  return str.length > max ? `${str.slice(0, max - 1)}…` : str;
}

function shortHash(value) {
  const str = String(value || '').trim();
  return /^[0-9a-f]{12,}$/i.test(str) ? str.slice(0, 10) : truncate(str, 14);
}

function isHash(value) {
  return /^[0-9a-f]{7,64}$/i.test(String(value || '').trim());
}

function shellQuote(value) {
  const str = String(value);
  return /^[\w@%+=:,./~-]+$/.test(str) ? str : `'${str.replace(/'/g, `'\\''`)}'`;
}

function isHostedRepo(asset) {
  return Boolean(asset && asset.kind === 'repo' && asset.metadata && asset.metadata.hosted && asset.metadata.repo_slug);
}

function fullRepoUrl(asset) {
  const uri = String(asset?.storage_uri || '').trim();
  if (!uri) return '';
  if (uri.startsWith('/git/')) {
    return `${window.location.origin}${uri}`;
  }
  return uri;
}

function cloneCommand(asset) {
  const uri = fullRepoUrl(asset);
  if (!uri) return '';
  const ref = String(asset?.version || '').trim();
  const branch = ref && !isHash(ref) && !isHostedRepo(asset) ? `-b ${shellQuote(ref)} ` : '';
  return `git clone ${branch}${shellQuote(uri)}`;
}

function formatMetric(val) {
  if (val === null || val === undefined || val === '') return '—';
  if (typeof val === 'number') {
    if (!Number.isFinite(val)) return String(val);
    if (Number.isInteger(val)) return String(val);
    return Math.abs(val) < 0.001 && val !== 0 ? val.toExponential(2) : Number(val.toFixed(4)).toString();
  }
  return String(val);
}

function statusMeta(status) {
  return STATUS[status] || { label: String(status || '未知'), tone: 'mute' };
}

function light(ctx, meta) {
  return `<span class="as-light is-${ctx.escapeHtml(meta.tone)}">${ctx.escapeHtml(meta.label)}</span>`;
}

/** 每类资产只挑一个最有用的关键值 */
function keyValue(asset) {
  const commit = String(asset.sha256_or_commit || '').trim();
  if (asset.kind === 'repo') {
    if (commit) return { text: shortHash(commit), mono: true, title: commit };
    return { text: asset.version || '—', mono: true, title: asset.version ? `分支 / 版本：${asset.version}` : '' };
  }
  if (asset.kind === 'weight') {
    if (asset.version) return { text: asset.version, mono: true, title: `版本：${asset.version}` };
    return { text: asset.size_human || '—', mono: false, title: '' };
  }
  if (asset.size_human) return { text: asset.size_human, mono: false, title: '大小' };
  return { text: asset.version || '—', mono: true, title: asset.version ? `版本：${asset.version}` : '' };
}

function sortAssets(list) {
  return [...list].sort((a, b) => {
    const archived = Number(a.status === 'archived') - Number(b.status === 'archived');
    if (archived !== 0) return archived;
    return timeKey(b.updated_at) - timeKey(a.updated_at) || (b.id ?? 0) - (a.id ?? 0);
  });
}

function findAsset(id) {
  return store.items.find((a) => String(a.id) === String(id)) || null;
}

function findRun(ctx, runId) {
  for (const pool of [ctx.state?.allRuns, ctx.state?.runs, ctx.state?.brief?.recent_runs]) {
    const hit = toArray(pool).find((r) => String(r.id) === String(runId));
    if (hit) return hit;
  }
  return null;
}

// ---------------------------------------------------------------------------
// 数据加载
// ---------------------------------------------------------------------------

function fetchAssets(ctx, { silent = false } = {}) {
  const slug = ctx.projectSlug;
  if (!slug) return;
  const seq = ++store.seq;
  if (!silent || store.status !== 'ready') {
    store.status = 'loading';
    store.error = '';
  }
  store.stale = false;
  ctx
    .api(`/api/projects/${encodeURIComponent(slug)}/assets`)
    .then((list) => {
      if (seq !== store.seq || store.slug !== slug) return;
      const items = toArray(list).filter((a) => a && typeof a === 'object');
      const now = Date.now();
      if (store.knownIds) {
        for (const a of items) {
          if (!store.knownIds.has(a.id)) store.newIds.set(a.id, now + NEW_HIGHLIGHT_MS);
        }
      }
      if (store.newIds.size > 0) {
        // 高亮到期后静默清掉「新增」标记（分段小圆点）
        window.setTimeout(() => {
          if (store.slug === slug && lastCtx?.isActive('assets')) lastCtx.rerender();
        }, NEW_HIGHLIGHT_MS + 80);
      }
      store.knownIds = new Set(items.map((a) => a.id));
      store.items = items;
      store.status = 'ready';
      store.error = '';
    })
    .catch((err) => {
      if (seq !== store.seq || store.slug !== slug) return;
      if (store.status !== 'ready') {
        store.status = 'error';
        store.error = err?.message || '加载资产失败';
      }
    })
    .finally(() => {
      if (seq !== store.seq) return;
      const ctxNow = lastCtx || ctx;
      if (ctxNow.isActive('assets')) ctxNow.rerender();
    });
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

function renderSegments(ctx) {
  const esc = ctx.escapeHtml;
  const now = Date.now();
  return KINDS.map((k) => {
    const items = store.items.filter((a) => a.kind === k.id);
    const fresh = items.some((a) => (store.newIds.get(a.id) || 0) > now);
    const active = k.id === segment;
    return `<button class="as-seg-btn${active ? ' is-active' : ''}${fresh && !active ? ' has-new' : ''}" type="button" role="tab" aria-selected="${active}" data-as-act="segment" data-as-kind="${esc(k.id)}">
      <span>${esc(k.label)}</span><span class="as-seg-count">${store.status === 'ready' ? esc(items.length) : ''}</span>
    </button>`;
  }).join('');
}

function renderRow(ctx, asset, index, animate) {
  const esc = ctx.escapeHtml;
  const meta = statusMeta(asset.status);
  const kv = keyValue(asset);
  const isNew = (store.newIds.get(asset.id) || 0) > Date.now();
  const uri = String(asset.storage_uri || '').trim();

  let action = '';
  if (asset.kind === 'repo' && uri) {
    action = `<button class="as-act" type="button" data-as-act="copy-clone" data-as-id="${esc(asset.id)}" title="${esc(cloneCommand(asset))}">${COPY_ICON}<span>复制 clone</span></button>`;
  } else if (asset.kind === 'weight' && asset.source_run_id != null) {
    const runLabel = asset.source_run_name || `Run #${asset.source_run_id}`;
    action = `<button class="as-act as-act-run" type="button" data-as-act="run" data-as-id="${esc(asset.source_run_id)}" data-as-asset="${esc(asset.id)}" title="${esc(`来源实验：${runLabel}`)}"><span class="as-act-arrow" aria-hidden="true">↳</span><span class="as-act-text">${esc(runLabel)}</span></button>`;
  } else if (uri) {
    action = `<button class="as-act" type="button" data-as-act="copy-path" data-as-id="${esc(asset.id)}" title="${esc(uri)}">${COPY_ICON}<span>复制路径</span></button>`;
  }

  return `
    <li class="as-row${isNew ? ' is-new' : ''}${animate ? ' is-enter' : ''}${asset.status === 'archived' ? ' is-archived' : ''}" style="--i:${index}">
      <button class="as-row-main" type="button" data-as-act="open" data-as-id="${esc(asset.id)}" title="${esc(asset.description || asset.name)}">
        <span class="as-glyph is-${esc(asset.kind)}">${ICONS[asset.kind] || ICONS.dataset}</span>
        <span class="as-name">${esc(asset.name)}${isHostedRepo(asset) ? '<span class="as-hosted-tag">托管</span>' : ''}</span>
        ${light(ctx, meta)}
        <span class="as-key${kv.mono ? ' is-mono' : ''}"${kv.title ? ` title="${esc(kv.title)}"` : ''}>${esc(kv.text)}</span>
      </button>
      <div class="as-row-side">${action}</div>
    </li>`;
}

function renderEmpty(ctx, kind) {
  const esc = ctx.escapeHtml;
  const hints = {
    dataset: '数据集由 Agent 下载、校验并登记后出现在这里，附带存储路径与切分信息。',
    weight: '训练产出的权重登记后出现在这里，可一键跳转到产出它的实验 Run。',
    repo: '可以在这里创建 Research Hub 内置托管 Git 仓库（支持全队直接 git push/pull 并在线看代码），也可以登记外部仓库链接。',
  };
  const primaryEmptyBtn =
    kind === 'repo'
      ? `<div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap;">
           <button class="as-primary-btn" type="button" data-as-act="new-hosted-repo">+ 新建托管仓库</button>
           <button class="as-ghost-btn" type="button" data-as-act="register">+ 登记外部仓库</button>
         </div>`
      : `<button class="as-ghost-btn" type="button" data-as-act="register">+ 登记${esc(KIND_MAP[kind].label)}</button>`;
  return `
    <div class="as-empty">
      <span class="as-empty-glyph is-${esc(kind)}" aria-hidden="true">${ICONS[kind]}</span>
      <p class="as-empty-title">还没有${esc(KIND_MAP[kind].label)}</p>
      <p class="as-empty-desc">${esc(hints[kind])}<br />管理 Agent 也可通过 <code>repo_create</code> / <code>asset_register</code> 自动创建或登记。</p>
      ${primaryEmptyBtn}
    </div>`;
}

function renderPanel(ctx) {
  const esc = ctx.escapeHtml;
  if (store.status === 'loading' || store.status === 'idle') {
    return `<ul class="as-list as-skel" aria-busy="true">${'<li><i></i><i></i><i></i></li>'.repeat(3)}</ul>`;
  }
  if (store.status === 'error') {
    return `
      <div class="as-empty">
        <p class="as-empty-title">资产加载失败</p>
        <p class="as-empty-desc">${esc(store.error)}</p>
        <button class="as-ghost-btn" type="button" data-as-act="retry">重试</button>
      </div>`;
  }
  const items = sortAssets(store.items.filter((a) => a.kind === segment));
  if (items.length === 0) return renderEmpty(ctx, segment);
  const animate = store.animateNext && !ctx.isSilent?.();
  store.animateNext = false;
  return `<ul class="as-list" role="list">${items.map((a, i) => renderRow(ctx, a, i, animate)).join('')}</ul>`;
}

function renderSummary(ctx) {
  if (store.status !== 'ready') return '';
  const items = store.items.filter((a) => a.kind === segment);
  if (items.length === 0) return '';
  const latest = items.reduce((m, a) => Math.max(m, timeKey(a.updated_at)), 0);
  const ready = items.filter((a) => ['ready', 'best', 'released'].includes(a.status)).length;
  const bits = [`${items.length} ${KIND_MAP[segment].unit}`, `${ready} 可用`];
  if (latest) bits.push(`${ctx.formatRelativeTime(new Date(latest).toISOString())}更新`);
  return ctx.escapeHtml(bits.join(' · '));
}

function renderAssets(ctx) {
  const actionsHtml =
    segment === 'repo'
      ? `<div class="as-toolbar-actions">
           <button class="as-ghost-btn" type="button" data-as-act="register">+ 登记外部仓库</button>
           <button class="as-primary-btn" type="button" data-as-act="new-hosted-repo">+ 新建托管仓库</button>
         </div>`
      : `<button class="as-ghost-btn as-register" type="button" data-as-act="register">+ 登记资产</button>`;
  return `
    <section class="as" aria-label="数据与模型">
      <div class="as-toolbar">
        <div class="as-seg" role="tablist" aria-label="资产类型">${renderSegments(ctx)}</div>
        <span class="as-summary">${renderSummary(ctx)}</span>
        ${actionsHtml}
      </div>
      <div class="as-panel" role="tabpanel" aria-label="${ctx.escapeHtml(KIND_MAP[segment].label)}">${renderPanel(ctx)}</div>
    </section>`;
}

// ---------------------------------------------------------------------------
// 抽屉：资产详情 / 来源 Run
// ---------------------------------------------------------------------------

function field(ctx, label, valueHtml, copyAct = '', assetId = '') {
  const esc = ctx.escapeHtml;
  return `
    <div class="as-field">
      <dt>${esc(label)}</dt>
      <dd>${valueHtml}${
        copyAct
          ? `<button class="as-copy-mini" type="button" data-as-act="${esc(copyAct)}" data-as-id="${esc(assetId)}" aria-label="${esc(`复制${label}`)}" title="${esc(`复制${label}`)}">${COPY_ICON}</button>`
          : ''
      }</dd>
    </div>`;
}

function openAssetDrawer(ctx, assetId) {
  const esc = ctx.escapeHtml;
  const asset = findAsset(assetId);
  if (!asset) {
    ctx.showToast('该资产已不存在', 'warn');
    return;
  }
  const meta = statusMeta(asset.status);
  const kind = KIND_MAP[asset.kind]?.label || asset.kind;
  const uri = fullRepoUrl(asset);
  const href = /^https?:\/\//i.test(uri) ? ctx.sanitizeHref(uri) : '';
  const commit = String(asset.sha256_or_commit || '').trim();
  const metadata = asset.metadata && typeof asset.metadata === 'object' ? asset.metadata : {};
  const metaKeys = Object.keys(metadata);
  const clone = asset.kind === 'repo' ? cloneCommand(asset) : '';
  const hosted = isHostedRepo(asset);
  const repoSlug = hosted ? String(metadata.repo_slug) : '';
  const canDeleteHosted =
    hosted && (ctx.isAdmin || String(ctx.principal?.username || '') === String(asset.created_by || ''));

  const uriHtml = uri
    ? href && href !== '#'
      ? `<a class="as-mono as-link" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(uri)}</a>`
      : `<span class="as-mono">${esc(uri)}</span>`
    : '<span class="as-dash">—</span>';

  const runHtml =
    asset.source_run_id != null
      ? `<button class="as-inline-link" type="button" data-as-act="run" data-as-id="${esc(asset.source_run_id)}" data-as-asset="${esc(asset.id)}">${esc(
          asset.source_run_name || `Run #${asset.source_run_id}`
        )} <span class="as-dash">#${esc(asset.source_run_id)}</span> →</button>`
      : '';

  const html = `
    <div class="as-drawer" data-as-drawer>
      <div class="as-drawer-head">
        ${light(ctx, meta)}
        <span class="as-drawer-kv">${esc(hosted ? '内置托管 Git 仓库' : kind)}</span>
        ${asset.version ? `<span class="as-drawer-kv as-mono">${esc(asset.version)}</span>` : ''}
      </div>
      ${asset.description ? `<div class="md-body as-drawer-md">${ctx.renderMarkdown(asset.description)}</div>` : ''}
      ${
        clone
          ? `<div class="as-cmd">
              <code>${esc(clone)}</code>
              <button class="as-act" type="button" data-as-act="copy-clone" data-as-id="${esc(asset.id)}">${COPY_ICON}<span>复制</span></button>
            </div>`
          : ''
      }
      ${hosted ? `<div id="as-repo-browser" data-repo-slug="${esc(repoSlug)}"><p class="as-calm">正在加载托管仓库代码与提交历史…</p></div>` : ''}
      <dl class="as-fields">
        ${field(ctx, asset.kind === 'repo' ? '远端地址' : '存储位置', uriHtml, uri ? 'copy-path' : '', asset.id)}
        ${commit ? field(ctx, asset.kind === 'repo' || !/^[0-9a-f]{64}$/i.test(commit) ? 'Commit' : 'SHA-256', `<span class="as-mono as-break">${esc(commit)}</span>`, 'copy-hash', asset.id) : ''}
        ${asset.size_human ? field(ctx, '大小', esc(asset.size_human)) : ''}
        ${runHtml ? field(ctx, '来源实验', runHtml) : ''}
        ${field(ctx, '创建 / 登记者', esc(asset.created_by || '—'))}
        ${field(ctx, '创建 / 更新', `${esc(ctx.formatDateTime(asset.created_at))} <span class="as-dash">/</span> ${esc(ctx.formatRelativeTime(asset.updated_at))}`)}
      </dl>
      ${
        !hosted
          ? `<div class="as-meta-head">
               <h4 class="as-drawer-h">元数据${metaKeys.length ? ` · ${esc(metaKeys.length)} 项` : ''}</h4>
               ${metaKeys.length ? `<button class="as-act" type="button" data-as-act="copy-meta" data-as-id="${esc(asset.id)}">${COPY_ICON}<span>复制 JSON</span></button>` : ''}
             </div>
             ${
               metaKeys.length
                 ? `<pre class="as-json">${esc(JSON.stringify(metadata, null, 2))}</pre>`
                 : '<p class="as-calm">没有附加元数据。</p>'
             }`
          : canDeleteHosted
          ? `<div style="margin-top:16px;display:flex;justify-content:flex-end;">
               <button class="as-danger-btn" type="button" data-as-act="delete-hosted-repo" data-as-repo="${esc(repoSlug)}" data-as-name="${esc(asset.name)}">删除托管仓库</button>
             </div>`
          : ''
      }
      <p class="as-drawer-foot">资产 #${esc(asset.id)}</p>
    </div>`;
  ctx.openDrawer(asset.name, `${hosted ? '托管 Git 仓库' : kind}${asset.version ? ` · ${asset.version}` : ''}`, html);
  bindDrawer();
  if (hosted && repoSlug) {
    mountHostedRepoBrowser(ctx, asset, repoSlug);
  }
}

// ---------------------------------------------------------------------------
// v0.9 内置托管 Git 仓库抽屉浏览器（文件 / 提交历史 / 推拉命令）与新建弹窗
// ---------------------------------------------------------------------------

function formatBytes(n) {
  if (n == null || !Number.isFinite(n)) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function renderDiffHtml(ctx, diffText) {
  const esc = ctx.escapeHtml;
  const lines = String(diffText || '').split('\n');
  return `<div class="as-diff">${lines
    .map((line) => {
      let cls = '';
      if (line.startsWith('+') && !line.startsWith('+++')) cls = ' is-add';
      else if (line.startsWith('-') && !line.startsWith('---')) cls = ' is-del';
      else if (line.startsWith('@@')) cls = ' is-hunk';
      return `<span class="as-diff-line${cls}">${esc(line)}</span>`;
    })
    .join('')}</div>`;
}

function mountHostedRepoBrowser(ctx, asset, repoSlug) {
  const container = document.getElementById('as-repo-browser');
  if (!container) return;
  const esc = ctx.escapeHtml;
  const projEnc = encodeURIComponent(ctx.projectSlug);
  const repoEnc = encodeURIComponent(repoSlug);
  const baseApi = `/api/projects/${projEnc}/repos/${repoEnc}`;
  const gitUrl = fullRepoUrl(asset);
  const defBranch = asset.version || 'main';

  const br = {
    tab: 'files', // files | commits | commands
    branches: [],
    ref: defBranch,
    path: '',
    entries: [],
    blob: null,
    commits: [],
    commitDetail: null,
    loading: true,
    error: '',
  };

  function renderCommandsTab() {
    const pushCmd = `git remote add hub ${gitUrl}\ngit push -u hub ${br.ref || defBranch}`;
    const cloneCmd = `git clone ${gitUrl}`;
    const isLocal = /^(localhost|127\.0\.0\.1|\[::1\])$/i.test(window.location.hostname);
    const authNote = isLocal
      ? '你当前在本机直连（127.0.0.1），可直接免密执行 git clone / pull / push。'
      : '局域网/远端推送时 Git 会提示输入凭据：用户名填你的账号名，密码填你的个人 Token（也可执行 git config --global credential.helper store 持久化免重复输入）。';
    return `
      <div class="as-repo-cmds">
        <div class="as-repo-cmd-card">
          <div class="as-repo-cmd-head">
            <span>把已有本地仓库推送上来</span>
            <button type="button" class="as-act" data-repo-copy="${esc(pushCmd)}">${COPY_ICON}<span>复制</span></button>
          </div>
          <pre class="as-repo-cmd-pre">${esc(pushCmd)}</pre>
        </div>
        <div class="as-repo-cmd-card">
          <div class="as-repo-cmd-head">
            <span>克隆仓库到本地</span>
            <button type="button" class="as-act" data-repo-copy="${esc(cloneCmd)}">${COPY_ICON}<span>复制</span></button>
          </div>
          <pre class="as-repo-cmd-pre">${esc(cloneCmd)}</pre>
        </div>
        <p class="as-calm">${esc(authNote)}</p>
      </div>`;
  }

  function renderFilesTab() {
    if (br.branches.length === 0) {
      return `<p class="as-calm">该托管仓库还是空的，先把代码推上来即可在线浏览文件与提交历史：</p>${renderCommandsTab()}`;
    }
    const branchSelect = `<select class="as-repo-select" data-repo-branch aria-label="切换分支">${br.branches
      .map((b) => `<option value="${esc(b.name)}"${b.name === br.ref ? ' selected' : ''}>${esc(b.name)}${b.is_default ? ' (默认)' : ''}</option>`)
      .join('')}</select>`;

    const parts = br.path ? br.path.split('/') : [];
    const crumbs = [
      `<button type="button" class="as-repo-crumb" data-repo-dir="">根目录</button>`,
      ...parts.map((part, idx) => {
        const sub = parts.slice(0, idx + 1).join('/');
        return `<span>/</span><button type="button" class="as-repo-crumb" data-repo-dir="${esc(sub)}">${esc(part)}</button>`;
      }),
    ].join('');

    if (br.blob) {
      const parentDir = br.blob.path.includes('/') ? br.blob.path.slice(0, br.blob.path.lastIndexOf('/')) : '';
      const body = br.blob.is_binary
        ? `<p class="as-calm">二进制文件（${esc(formatBytes(br.blob.size))}），请通过 git clone 在本地查看。</p>`
        : `<pre class="as-repo-code">${esc(br.blob.content)}</pre>${
            br.blob.truncated ? `<p class="as-calm">文件较大（${esc(formatBytes(br.blob.size))}），仅展示前 512 KB。</p>` : ''
          }`;
      return `
        <div class="as-repo-bar">
          ${branchSelect}
          <button type="button" class="as-ghost-btn" data-repo-dir="${esc(parentDir)}">← 返回目录</button>
        </div>
        <div class="as-repo-crumbs" style="margin-bottom:8px;">${crumbs} <span class="as-dash">· ${esc(formatBytes(br.blob.size))}</span></div>
        ${body}`;
    }

    const listHtml = br.entries.length
      ? `<ul class="as-repo-list">${br.entries
          .map((e) => {
            const isDir = e.type === 'tree';
            const attr = isDir ? `data-repo-dir="${esc(e.path)}"` : `data-repo-file="${esc(e.path)}"`;
            const icon = isDir ? '📁' : '📄';
            return `<li><button type="button" class="as-repo-entry" ${attr}>
              <span class="as-repo-entry-name"><span>${icon}</span><span>${esc(e.name)}</span></span>
              <span class="as-repo-entry-meta">${esc(isDir ? '目录' : formatBytes(e.size))}</span>
            </button></li>`;
          })
          .join('')}</ul>`
      : '<p class="as-calm">当前目录为空。</p>';

    return `
      <div class="as-repo-bar">
        ${branchSelect}
        <div class="as-repo-crumbs">${crumbs}</div>
      </div>
      ${listHtml}`;
  }

  function renderCommitsTab() {
    if (br.branches.length === 0) {
      return '<p class="as-calm">仓库尚无提交记录。</p>';
    }
    if (br.commitDetail) {
      const d = br.commitDetail;
      return `
        <div class="as-repo-bar">
          <button type="button" class="as-ghost-btn" data-repo-back-commits>← 返回提交列表</button>
          <span class="as-commit-hash">${esc(d.short_hash)}</span>
        </div>
        <div class="as-nest" style="margin-bottom:8px;">
          <div style="font-weight:600;margin-bottom:4px;">${esc(d.subject)}</div>
          <div class="as-commit-sub">${esc(d.author_name)} · ${esc(ctx.formatRelativeTime(d.authored_at))}</div>
          ${d.body ? `<pre class="as-repo-cmd-pre" style="margin-top:6px;">${esc(d.body)}</pre>` : ''}
        </div>
        ${d.stats ? `<pre class="as-repo-code" style="max-height:140px;">${esc(d.stats)}</pre>` : ''}
        ${d.diff ? renderDiffHtml(ctx, d.diff) : '<p class="as-calm">本次提交无文本差异。</p>'}
        ${d.diff_truncated ? '<p class="as-calm">Diff 超过 256 KB，已截断展示。</p>' : ''}`;
    }
    const branchSelect = `<select class="as-repo-select" data-repo-branch aria-label="切换分支">${br.branches
      .map((b) => `<option value="${esc(b.name)}"${b.name === br.ref ? ' selected' : ''}>${esc(b.name)}</option>`)
      .join('')}</select>`;
    const items = br.commits.length
      ? `<ul class="as-repo-list">${br.commits
          .map(
            (c) => `<li><button type="button" class="as-commit-item" data-repo-commit="${esc(c.hash)}">
              <div class="as-commit-top">
                <span class="as-commit-subj">${esc(c.subject)}</span>
                <span class="as-commit-hash">${esc(c.short_hash)}</span>
              </div>
              <div class="as-commit-sub">${esc(c.author_name)} · ${esc(ctx.formatRelativeTime(c.authored_at))}</div>
            </button></li>`
          )
          .join('')}</ul>`
      : '<p class="as-calm">该分支暂无提交。</p>';
    return `<div class="as-repo-bar">${branchSelect}<span class="as-calm">最近 ${esc(br.commits.length)} 次提交</span></div>${items}`;
  }

  function paintBrowser() {
    if (!container.isConnected) return;
    const tabs = [
      ['files', '文件'],
      ['commits', '提交历史'],
      ['commands', '推拉命令'],
    ]
      .map(
        ([id, label]) =>
          `<button type="button" class="as-repo-tab${br.tab === id ? ' is-active' : ''}" data-repo-tab="${id}">${label}</button>`
      )
      .join('');

    let body = '';
    if (br.loading) {
      body = '<p class="as-calm">加载中…</p>';
    } else if (br.error) {
      body = `<p class="as-calm">${esc(br.error)}</p>`;
    } else if (br.tab === 'files') {
      body = renderFilesTab();
    } else if (br.tab === 'commits') {
      body = renderCommitsTab();
    } else {
      body = renderCommandsTab();
    }

    container.innerHTML = `<div class="as-repo-tabs">${tabs}</div>${body}`;
  }

  async function loadTree(path = '') {
    br.loading = true;
    br.error = '';
    br.blob = null;
    br.path = path;
    paintBrowser();
    try {
      const qs = new URLSearchParams();
      if (br.ref) qs.set('ref', br.ref);
      if (path) qs.set('path', path);
      const data = await ctx.api(`${baseApi}/tree?${qs.toString()}`);
      br.entries = toArray(data?.entries);
    } catch (err) {
      br.error = err?.message || '读取目录失败';
    } finally {
      br.loading = false;
      paintBrowser();
    }
  }

  async function loadBlob(path) {
    br.loading = true;
    br.error = '';
    br.path = path;
    paintBrowser();
    try {
      const qs = new URLSearchParams({ path });
      if (br.ref) qs.set('ref', br.ref);
      br.blob = await ctx.api(`${baseApi}/blob?${qs.toString()}`);
    } catch (err) {
      br.error = err?.message || '读取文件失败';
    } finally {
      br.loading = false;
      paintBrowser();
    }
  }

  async function loadCommits() {
    br.loading = true;
    br.error = '';
    br.commitDetail = null;
    paintBrowser();
    try {
      const qs = new URLSearchParams({ limit: '30' });
      if (br.ref) qs.set('ref', br.ref);
      const data = await ctx.api(`${baseApi}/commits?${qs.toString()}`);
      br.commits = toArray(data?.commits);
    } catch (err) {
      br.error = err?.message || '加载提交历史失败';
    } finally {
      br.loading = false;
      paintBrowser();
    }
  }

  async function loadCommitDetail(hash) {
    br.loading = true;
    br.error = '';
    paintBrowser();
    try {
      br.commitDetail = await ctx.api(`${baseApi}/commits/${encodeURIComponent(hash)}`);
    } catch (err) {
      br.error = err?.message || '加载提交详情失败';
    } finally {
      br.loading = false;
      paintBrowser();
    }
  }

  async function initBrowser() {
    br.loading = true;
    paintBrowser();
    try {
      const branches = await ctx.api(`${baseApi}/branches`);
      br.branches = toArray(branches);
      if (br.branches.length > 0) {
        const def = br.branches.find((b) => b.is_default) || br.branches[0];
        br.ref = def.name;
        await loadTree('');
      } else {
        br.tab = 'commands';
        br.loading = false;
        paintBrowser();
      }
    } catch (err) {
      br.loading = false;
      br.error = err?.message || '读取仓库信息失败';
      paintBrowser();
    }
  }

  container.addEventListener('click', (ev) => {
    const tabBtn = ev.target.closest('[data-repo-tab]');
    if (tabBtn) {
      const next = tabBtn.dataset.repoTab;
      if (next === br.tab) return;
      br.tab = next;
      if (next === 'files' && br.branches.length > 0) loadTree(br.blob ? '' : br.path);
      else if (next === 'commits' && br.branches.length > 0) loadCommits();
      else paintBrowser();
      return;
    }
    const dirBtn = ev.target.closest('[data-repo-dir]');
    if (dirBtn) {
      loadTree(dirBtn.dataset.repoDir || '');
      return;
    }
    const fileBtn = ev.target.closest('[data-repo-file]');
    if (fileBtn) {
      loadBlob(fileBtn.dataset.repoFile);
      return;
    }
    const commitBtn = ev.target.closest('[data-repo-commit]');
    if (commitBtn) {
      loadCommitDetail(commitBtn.dataset.repoCommit);
      return;
    }
    if (ev.target.closest('[data-repo-back-commits]')) {
      br.commitDetail = null;
      paintBrowser();
      return;
    }
    const copyBtn = ev.target.closest('[data-repo-copy]');
    if (copyBtn) {
      copyWithFeedback(ctx, copyBtn, copyBtn.dataset.repoCopy, ' Git 命令');
    }
  });

  container.addEventListener('change', (ev) => {
    const sel = ev.target.closest('[data-repo-branch]');
    if (!sel) return;
    br.ref = sel.value;
    br.path = '';
    br.blob = null;
    br.commitDetail = null;
    if (br.tab === 'commits') loadCommits();
    else loadTree('');
  });

  initBrowser();
}

function openCreateHostedRepoModal(ctx) {
  const esc = ctx.escapeHtml;
  ctx.openModal(
    '新建内置托管 Git 仓库',
    '全队人类与 Agent 统一走 8770 端口直接 git clone / pull / push',
    `
    <form class="as-form" data-as-repo-form novalidate>
      <div class="as-form-row">
        <label class="as-form-field"><span>仓库标识 (slug) *</span><input class="as-input as-mono" name="slug" type="text" required maxlength="64" placeholder="例如 model-core" /></label>
        <label class="as-form-field"><span>默认分支</span><input class="as-input as-mono" name="default_branch" type="text" value="main" maxlength="64" /></label>
      </div>
      <label class="as-form-field"><span>显示名称（可选）</span><input class="as-input" name="title" type="text" maxlength="120" placeholder="留空则默认与 slug 相同" /></label>
      <label class="as-form-field"><span>仓库简介（可选）</span><textarea class="as-input" name="description" rows="2" placeholder="说明代码用途、分支协作规范等"></textarea></label>
      <p class="as-form-error" data-as-repo-error hidden></p>
      <div class="as-form-actions">
        <button class="as-ghost-btn" type="button" data-as-repo-cancel>取消</button>
        <button class="as-primary-btn" type="submit">创建仓库</button>
      </div>
    </form>`
  );
  const form = document.querySelector('[data-as-repo-form]');
  if (!form) return;
  form.querySelector('[name="slug"]')?.focus();
  form.querySelector('[data-as-repo-cancel]')?.addEventListener('click', () => ctx.closeModal());
  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const errEl = form.querySelector('[data-as-repo-error]');
    const showErr = (m) => {
      if (!errEl) return;
      errEl.textContent = m;
      errEl.hidden = !m;
    };
    const fd = new FormData(form);
    const slug = String(fd.get('slug') || '').trim().toLowerCase();
    if (!slug) {
      showErr('请填写仓库标识 slug（如 model-core）');
      return;
    }
    const submitBtn = form.querySelector('[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    showErr('');
    try {
      const created = await ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/repos`, {
        method: 'POST',
        body: {
          slug,
          title: String(fd.get('title') || '').trim(),
          description: String(fd.get('description') || '').trim(),
          default_branch: String(fd.get('default_branch') || 'main').trim() || 'main',
        },
      });
      segment = 'repo';
      ctx.closeModal();
      ctx.showToast(`已创建托管仓库「${created.title}」`, 'success');
      fetchAssets(ctx, { silent: true });
    } catch (err) {
      showErr(err?.message || '创建托管仓库失败');
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

async function deleteHostedRepo(ctx, repoSlug, name) {
  if (!repoSlug) return;
  const ok = window.confirm(`确定彻底删除托管仓库「${name || repoSlug}」(${repoSlug}) 及其所有提交历史吗？此操作不可恢复。`);
  if (!ok) return;
  try {
    await ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/repos/${encodeURIComponent(repoSlug)}`, {
      method: 'DELETE',
    });
    ctx.closeDrawer();
    ctx.showToast(`已删除托管仓库「${name || repoSlug}」`, 'success');
    fetchAssets(ctx, { silent: true });
  } catch (err) {
    ctx.showToast(err?.message || '删除失败', 'error');
  }
}

function openRunDrawer(ctx, runId, fromAssetId) {
  const esc = ctx.escapeHtml;
  const run = findRun(ctx, runId);
  const asset = fromAssetId ? findAsset(fromAssetId) : null;
  const back = asset
    ? `<button class="as-inline-link as-back" type="button" data-as-act="open" data-as-id="${esc(asset.id)}">← 返回 ${esc(asset.name)}</button>`
    : '';
  const goto = `<button class="as-ghost-btn" type="button" data-as-act="goto-runs">在实验记录中打开 →</button>`;
  if (!run) {
    const name = asset?.source_run_name || `Run #${runId}`;
    ctx.openDrawer(
      name,
      `实验 Run #${runId}`,
      `<div class="as-drawer" data-as-drawer>${back}<p class="as-calm">当前页面尚未加载该 Run 的详情，可在实验记录中查看完整谱系与指标。</p><div class="as-drawer-actions">${goto}</div></div>`
    );
    bindDrawer();
    return;
  }
  const v = VERDICT[run.verdict] || VERDICT.pending;
  const metrics = Object.entries(run.metrics || {});
  const html = `
    <div class="as-drawer" data-as-drawer>
      ${back}
      <div class="as-drawer-head">
        ${light(ctx, v)}
        <span class="as-drawer-kv">${esc(RUN_STATUS[run.status] || run.status || '—')}</span>
        ${run.exp_group ? `<span class="as-drawer-kv">${esc(run.exp_group)}</span>` : ''}
        ${run.seed != null ? `<span class="as-drawer-kv">seed ${esc(run.seed)}</span>` : ''}
      </div>
      ${run.delta_summary ? `<h4 class="as-drawer-h">相对父 Run 的改动</h4><div class="as-nest">${esc(run.delta_summary)}</div>` : ''}
      ${run.verdict_reason ? `<h4 class="as-drawer-h">结论说明</h4><div class="as-nest">${esc(run.verdict_reason)}</div>` : ''}
      <h4 class="as-drawer-h">指标</h4>
      ${
        metrics.length
          ? `<dl class="as-metrics">${metrics.map(([k, val]) => `<div><dt>${esc(k)}</dt><dd>${esc(formatMetric(val))}</dd></div>`).join('')}</dl>`
          : '<p class="as-calm">尚未上报指标。</p>'
      }
      <p class="as-drawer-foot">${esc(run.created_by || '—')} · ${esc(ctx.formatDateTime(run.created_at))}${
        run.git_commit ? ` · <span class="as-mono">${esc(String(run.git_commit).slice(0, 12))}</span>` : ''
      }</p>
      <div class="as-drawer-actions">${goto}</div>
    </div>`;
  ctx.openDrawer(run.name || `Run #${run.id}`, `实验 Run #${run.id}${asset ? ` · 产出 ${asset.name}` : ''}`, html);
  bindDrawer();
}

// ---------------------------------------------------------------------------
// 登记资产（轻量弹窗，POST /api/projects/{slug}/assets）
// ---------------------------------------------------------------------------

function openRegisterModal(ctx) {
  const esc = ctx.escapeHtml;
  const runs = toArray(ctx.state?.allRuns);
  const kindOptions = KINDS.map((k) => `<option value="${esc(k.id)}"${k.id === segment ? ' selected' : ''}>${esc(k.label)}</option>`).join('');
  const statusOptions = Object.entries(STATUS)
    .map(([id, m]) => `<option value="${esc(id)}"${id === 'ready' ? ' selected' : ''}>${esc(m.label)} · ${esc(id)}</option>`)
    .join('');
  const runOptions = runs
    .map((r) => `<option value="${esc(r.id)}">#${esc(r.id)} · ${esc(truncate(r.name, 40))}</option>`)
    .join('');
  ctx.openModal(
    '登记资产',
    '通常由 Agent 通过 asset_register 自动登记；此处供人类补录',
    `
    <form class="as-form" data-as-form novalidate>
      <div class="as-form-row">
        <label class="as-form-field"><span>类型</span><select class="as-input" name="kind">${kindOptions}</select></label>
        <label class="as-form-field"><span>状态</span><select class="as-input" name="status">${statusOptions}</select></label>
      </div>
      <label class="as-form-field"><span>名称 *</span><input class="as-input" name="name" type="text" required maxlength="256" autocomplete="off" placeholder="例如 tenhou-houou-mjai-2009" /></label>
      <div class="as-form-row">
        <label class="as-form-field"><span>版本 / 分支</span><input class="as-input as-mono" name="version" type="text" autocomplete="off" placeholder="v1 · main · step-2000" /></label>
        <label class="as-form-field"><span>大小</span><input class="as-input" name="size_human" type="text" autocomplete="off" placeholder="12.4 GB" /></label>
      </div>
      <label class="as-form-field"><span>存储位置 / 仓库地址</span><input class="as-input as-mono" name="storage_uri" type="text" autocomplete="off" placeholder="/workspace/data/... 或 https://..." /></label>
      <div class="as-form-row">
        <label class="as-form-field"><span>SHA-256 / Commit</span><input class="as-input as-mono" name="sha256_or_commit" type="text" autocomplete="off" /></label>
        <label class="as-form-field"><span>来源实验 Run</span><select class="as-input" name="source_run_id"><option value="">不关联</option>${runOptions}</select></label>
      </div>
      <label class="as-form-field"><span>说明</span><textarea class="as-input" name="description" rows="2" placeholder="一句话说明用途与来源（支持 Markdown）"></textarea></label>
      <label class="as-form-field"><span>元数据 JSON</span><textarea class="as-input as-mono" name="metadata" rows="3" placeholder='{"split": "80/10/10"}'></textarea></label>
      <p class="as-form-error" data-as-form-error hidden></p>
      <div class="as-form-actions">
        <button class="as-ghost-btn" type="button" data-as-cancel>取消</button>
        <button class="as-primary-btn" type="submit">登记</button>
      </div>
    </form>`
  );
  const form = document.querySelector('[data-as-form]');
  if (!form) return;
  form.querySelector('[name="name"]')?.focus();
  form.querySelector('[data-as-cancel]')?.addEventListener('click', () => ctx.closeModal());
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    submitRegister(form);
  });
}

async function submitRegister(form) {
  const ctx = lastCtx;
  if (!ctx || form.dataset.busy) return;
  const errorEl = form.querySelector('[data-as-form-error]');
  const showError = (msg) => {
    if (!errorEl) return;
    errorEl.textContent = msg;
    errorEl.hidden = !msg;
  };
  const fd = new FormData(form);
  const name = String(fd.get('name') || '').trim();
  if (!name) {
    showError('请填写资产名称');
    form.querySelector('[name="name"]')?.focus();
    return;
  }
  let metadata = {};
  const rawMeta = String(fd.get('metadata') || '').trim();
  if (rawMeta) {
    try {
      metadata = JSON.parse(rawMeta);
    } catch {
      showError('元数据不是合法 JSON');
      return;
    }
    if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) {
      showError('元数据须为 JSON 对象，如 {"key": "value"}');
      return;
    }
  }
  const kind = KIND_MAP[String(fd.get('kind'))] ? String(fd.get('kind')) : segment;
  const runId = Number.parseInt(String(fd.get('source_run_id') || ''), 10);
  const body = {
    kind,
    name,
    status: STATUS[String(fd.get('status'))] ? String(fd.get('status')) : 'ready',
    version: String(fd.get('version') || '').trim(),
    size_human: String(fd.get('size_human') || '').trim(),
    storage_uri: String(fd.get('storage_uri') || '').trim(),
    sha256_or_commit: String(fd.get('sha256_or_commit') || '').trim(),
    description: String(fd.get('description') || '').trim(),
    metadata,
    source_run_id: Number.isFinite(runId) ? runId : null,
  };
  form.dataset.busy = '1';
  const submitBtn = form.querySelector('[type="submit"]');
  if (submitBtn) submitBtn.disabled = true;
  showError('');
  try {
    const created = await ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/assets`, { method: 'POST', body });
    if (created && typeof created === 'object' && created.id != null) {
      store.items = [...store.items.filter((a) => a.id !== created.id), created];
      store.knownIds?.add(created.id);
      store.newIds.set(created.id, Date.now() + NEW_HIGHLIGHT_MS);
    }
    segment = kind;
    ctx.closeModal();
    ctx.showToast(`已登记${KIND_MAP[kind].label}「${name}」`, 'success');
    if (ctx.isActive('assets')) ctx.rerender();
  } catch (err) {
    showError(err?.message || '登记失败');
  } finally {
    delete form.dataset.busy;
    if (submitBtn) submitBtn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// 交互
// ---------------------------------------------------------------------------

async function copyWithFeedback(ctx, el, text, label) {
  const ok = await ctx.copyText(text, label);
  if (!ok || !el?.isConnected) return;
  el.classList.add('is-copied');
  window.setTimeout(() => el.classList.remove('is-copied'), 1400);
}

function gotoRuns(ctx) {
  for (const view of RUNS_VIEWS) {
    ctx.navigate(view, { segment: 'runs' });
    if (ctx.isActive(view)) {
      ctx.closeDrawer();
      return;
    }
  }
  ctx.showToast('实验视图暂不可用', 'warn');
}

function handleAction(el) {
  const ctx = lastCtx;
  if (!ctx) return;
  const act = el.dataset.asAct;
  const asset = el.dataset.asId ? findAsset(el.dataset.asId) : null;
  switch (act) {
    case 'segment': {
      const kind = el.dataset.asKind;
      if (!KIND_MAP[kind] || kind === segment) return;
      segment = kind;
      store.animateNext = true;
      const hadFocus = el === document.activeElement;
      ctx.rerender();
      if (hadFocus) document.querySelector(`.as-seg-btn[data-as-kind="${kind}"]`)?.focus();
      break;
    }
    case 'open':
      openAssetDrawer(ctx, el.dataset.asId);
      break;
    case 'run':
      openRunDrawer(ctx, el.dataset.asId, el.dataset.asAsset);
      break;
    case 'goto-runs':
      gotoRuns(ctx);
      break;
    case 'copy-path':
      if (asset?.storage_uri) copyWithFeedback(ctx, el, fullRepoUrl(asset), '路径');
      break;
    case 'copy-clone':
      if (asset) copyWithFeedback(ctx, el, cloneCommand(asset), ' git clone 命令');
      break;
    case 'copy-hash':
      if (asset?.sha256_or_commit) copyWithFeedback(ctx, el, asset.sha256_or_commit, asset.kind === 'repo' ? ' Commit' : '校验值');
      break;
    case 'copy-meta':
      if (asset) copyWithFeedback(ctx, el, JSON.stringify(asset.metadata || {}, null, 2), '元数据 JSON');
      break;
    case 'register':
      openRegisterModal(ctx);
      break;
    case 'new-hosted-repo':
      openCreateHostedRepoModal(ctx);
      break;
    case 'delete-hosted-repo':
      deleteHostedRepo(ctx, el.dataset.asRepo, el.dataset.asName);
      break;
    case 'retry':
      fetchAssets(ctx);
      ctx.rerender();
      break;
    default:
  }
}

function onRootClick(event) {
  const el = event.target.closest?.('[data-as-act]');
  if (!el || !event.currentTarget.contains(el)) return;
  handleAction(el);
}

function onRootKeydown(event) {
  // 分段开关：左右方向键切换（role="tablist" 无障碍约定）
  const tab = event.target.closest?.('.as-seg-btn');
  if (!tab || (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight')) return;
  const idx = KINDS.findIndex((k) => k.id === segment);
  const next = KINDS[(idx + (event.key === 'ArrowRight' ? 1 : KINDS.length - 1)) % KINDS.length];
  event.preventDefault();
  const btn = event.currentTarget.querySelector(`.as-seg-btn[data-as-kind="${next.id}"]`);
  if (btn) handleAction(btn);
}

function bindDrawer() {
  const node = document.querySelector('[data-as-drawer]');
  if (!node || node.dataset.asBound) return;
  node.dataset.asBound = '1';
  node.addEventListener('click', (event) => {
    const el = event.target.closest('[data-as-act]');
    if (el && node.contains(el)) handleAction(el);
  });
}

export const assetsView = {
  id: 'assets',
  render(root, ctx) {
    lastCtx = ctx;
    if (store.slug !== ctx.projectSlug) resetStore(ctx.projectSlug);
    if (!boundRoots.has(root)) {
      boundRoots.add(root);
      root.addEventListener('click', onRootClick);
      root.addEventListener('keydown', onRootKeydown);
    }
    if (store.status === 'idle' || (store.stale && store.status !== 'loading')) {
      fetchAssets(ctx, { silent: store.status === 'ready' });
    }
    // 过期的「新增」高亮在渲染时清理
    const now = Date.now();
    for (const [id, until] of store.newIds) if (until <= now) store.newIds.delete(id);
    root.innerHTML = renderAssets(ctx);
  },
  onEvent(evt, ctx) {
    const scope = String(evt?.scope || '');
    if (scope !== 'assets' && scope !== 'repos') return;
    if (evt.project_slug && evt.project_slug !== ctx.projectSlug) return;
    if (store.slug !== ctx.projectSlug) return; // 尚未进入过该项目的数据与模型：首次渲染时自然加载
    lastCtx = ctx;
    if (!ctx.isActive('assets')) {
      store.stale = true;
      return;
    }
    window.clearTimeout(eventTimer);
    eventTimer = window.setTimeout(() => {
      eventTimer = null;
      if (lastCtx && store.slug === lastCtx.projectSlug) fetchAssets(lastCtx, { silent: true });
    }, EVENT_DEBOUNCE_MS);
  },
  isDirty() {
    return false;
  },
  reset() {
    window.clearTimeout(eventTimer);
    eventTimer = null;
    resetStore('');
  },
};
