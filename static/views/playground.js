// v0.8 视图模块：Playground 应用广场与沉浸式运行工作台（CONTRACT.md 第 12 节；接口约定见 ./README.md）
// 独立 ES Module，绝不 import app.js；全部能力经 ctx 注入。

const MODES = [
  { id: 'all', label: '全部' },
  { id: 'proxy', label: '本地服务' },
  { id: 'static', label: '静态应用' },
  { id: 'external', label: '外部链接' },
];

const MODE_LABELS = {
  proxy: '本地服务',
  static: '静态应用',
  external: '外部链接',
};

const EVENT_DEBOUNCE_MS = 350;

let activeFilter = 'all';
let lastCtx = null;
const boundRoots = new WeakSet();
let eventTimer = null;

const store = {
  slug: '',
  items: [],
  status: 'idle', // idle | loading | ready | error
  probing: false,
  error: '',
  seq: 0,
  // 沉浸式工作台状态：保存正在运行的应用与已签发的 enterUrl，避免被后台刷新打断对局
  activeAppId: null,
  activeEnterUrl: '',
  frameLoading: false,
  frameKey: 0,
};

function resetStore(slug = '') {
  store.slug = slug;
  store.items = [];
  store.status = 'idle';
  store.probing = false;
  store.error = '';
  store.seq += 1;
  store.activeAppId = null;
  store.activeEnterUrl = '';
  store.frameLoading = false;
  store.frameKey += 1;
}

function toArray(v) {
  return Array.isArray(v) ? v : [];
}

function findApp(id) {
  return store.items.find((it) => String(it.id) === String(id)) || null;
}

function canManage(ctx, app) {
  if (!app) return false;
  if (ctx.isAdmin) return true;
  const user = String(ctx.principal?.username || '');
  if (!user) return false;
  return user === app.owner_user || user === app.owner_handle || user === app.created_by;
}

function formatEndpoint(app) {
  if (app.mode === 'proxy') {
    const p = app.upstream_path || '';
    return `127.0.0.1:${app.upstream_port}${p}  →  ${app.play_url}`;
  }
  if (app.mode === 'static') {
    return `${app.play_url}  (${app.entry_file || 'index.html'})`;
  }
  return app.external_url || '';
}

function renderStatusPill(ctx, app) {
  const h = app.health;
  if (app.mode === 'external') {
    return `<span class="pg-status is-external"><span class="pg-dot" aria-hidden="true"></span>外部链接</span>`;
  }
  if (!h) {
    return `<span class="pg-status is-offline"><span class="pg-dot" aria-hidden="true"></span>${store.probing ? '探测中…' : '待探测'}</span>`;
  }
  if (h.online === true) {
    const ms = typeof h.latency_ms === 'number' && app.mode === 'proxy' ? ` · ${h.latency_ms}ms` : '';
    return `<span class="pg-status is-online" title="${ctx.escapeHtml(h.detail || '')}"><span class="pg-dot" aria-hidden="true"></span>在线${ctx.escapeHtml(ms)}</span>`;
  }
  if (h.status === 'degraded') {
    return `<span class="pg-status is-degraded" title="${ctx.escapeHtml(h.detail || '')}"><span class="pg-dot" aria-hidden="true"></span>异常</span>`;
  }
  return `<span class="pg-status is-offline" title="${ctx.escapeHtml(h.detail || '')}"><span class="pg-dot" aria-hidden="true"></span>未运行</span>`;
}

// ---------------------------------------------------------------------------
// 数据加载与探活
// ---------------------------------------------------------------------------

function fetchPlaygrounds(ctx, { probe = true, silent = false } = {}) {
  const slug = ctx.projectSlug;
  if (!slug) return;
  const seq = ++store.seq;
  if (!silent || store.status !== 'ready') {
    store.status = 'loading';
    store.error = '';
  }
  store.probing = probe;
  const qs = probe ? '?probe=true' : '';
  ctx
    .api(`/api/projects/${encodeURIComponent(slug)}/playgrounds${qs}`)
    .then((list) => {
      if (seq !== store.seq || store.slug !== slug) return;
      store.items = toArray(list).filter((it) => it && typeof it === 'object');
      store.status = 'ready';
      store.probing = false;
      store.error = '';
      if (store.activeAppId && !findApp(store.activeAppId)) {
        store.activeAppId = null;
        store.activeEnterUrl = '';
      }
      if (ctx.isActive('playground') && !store.activeAppId) {
        ctx.rerender();
      }
    })
    .catch((err) => {
      if (seq !== store.seq || store.slug !== slug) return;
      store.probing = false;
      if (store.status !== 'ready') {
        store.status = 'error';
        store.error = err?.message || '加载 Playground 列表失败';
        if (ctx.isActive('playground')) ctx.rerender();
      }
    });
}

async function openAppInStage(ctx, app) {
  if (!app) return;
  if (app.mode === 'external') {
    const safeUrl = ctx.sanitizeHref(app.external_url);
    if (!safeUrl) {
      ctx.showToast('无效的外部链接地址', 'error');
      return;
    }
    window.open(safeUrl, '_blank', 'noopener,noreferrer');
    return;
  }

  store.activeAppId = app.id;
  store.activeEnterUrl = '';
  store.frameLoading = true;
  store.frameKey += 1;
  ctx.rerender();

  try {
    const res = await ctx.api(`/api/playgrounds/${encodeURIComponent(app.id)}/enter`, {
      method: 'POST',
    });
    if (store.activeAppId !== app.id) return;
    store.activeEnterUrl = res?.enter_url || app.play_url;
    store.frameLoading = false;
    ctx.rerender();
  } catch (err) {
    if (store.activeAppId !== app.id) return;
    store.activeAppId = null;
    store.frameLoading = false;
    ctx.showToast(err?.message || '打开应用失败', 'error');
    ctx.rerender();
  }
}

async function openAppInNewTab(ctx, app) {
  if (!app) return;
  if (app.mode === 'external') {
    const safeUrl = ctx.sanitizeHref(app.external_url);
    if (!safeUrl) {
      ctx.showToast('无效的外部链接地址', 'error');
      return;
    }
    window.open(safeUrl, '_blank', 'noopener,noreferrer');
    return;
  }
  // 同步占位开新窗避免异步请求后被浏览器拦截弹窗
  const win = window.open('about:blank', '_blank');
  try {
    const res = await ctx.api(`/api/playgrounds/${encodeURIComponent(app.id)}/enter`, {
      method: 'POST',
    });
    const url = res?.enter_url || app.play_url;
    if (win && !win.closed) {
      win.location.href = url;
    } else {
      window.open(url, '_blank');
    }
  } catch (err) {
    if (win && !win.closed) win.close();
    ctx.showToast(err?.message || '获取访问凭证失败', 'error');
  }
}

async function deleteApp(ctx, app) {
  if (!app) return;
  const ok = window.confirm(`确定删除 Playground 应用「${app.title}」(${app.slug}) 吗？`);
  if (!ok) return;
  try {
    await ctx.api(`/api/playgrounds/${encodeURIComponent(app.id)}`, { method: 'DELETE' });
    if (store.activeAppId === app.id) {
      store.activeAppId = null;
      store.activeEnterUrl = '';
    }
    ctx.showToast(`已删除「${app.title}」`, 'success');
    fetchPlaygrounds(ctx, { probe: true, silent: true });
  } catch (err) {
    ctx.showToast(err?.message || '删除失败', 'error');
  }
}

// ---------------------------------------------------------------------------
// 添加 / 编辑弹窗
// ---------------------------------------------------------------------------

function openPlaygroundModal(ctx, existing = null) {
  const isEdit = Boolean(existing);
  const canProxy = Boolean(ctx.isAdmin);
  const defaultMode = isEdit ? existing.mode : canProxy ? 'proxy' : 'static';
  const runs = toArray(ctx.state?.allRuns?.length ? ctx.state.allRuns : ctx.state?.runs);

  const runOptions = [
    '<option value="">不关联</option>',
    ...runs.slice(0, 50).map((r) => {
      const sel = existing && String(existing.source_run_id) === String(r.id) ? 'selected' : '';
      return `<option value="${ctx.escapeHtml(r.id)}" ${sel}>Run #${ctx.escapeHtml(r.id)} · ${ctx.escapeHtml(r.name)}</option>`;
    }),
  ].join('');

  const html = `
    <form id="pg-editor-form" class="form-stack">
      <div class="field">
        <label class="field-label">接入模式</label>
        <input type="hidden" name="mode" value="${ctx.escapeHtml(defaultMode)}" />
        <div class="pg-mode-switch" role="radiogroup" aria-label="接入模式">
          <button type="button" class="pg-mode-opt ${defaultMode === 'proxy' ? 'active' : ''}" data-pg-mode="proxy" ${!canProxy && defaultMode !== 'proxy' ? 'disabled title="仅管理员或本机用户可配置本地反向代理"' : ''}>本地服务反代</button>
          <button type="button" class="pg-mode-opt ${defaultMode === 'static' ? 'active' : ''}" data-pg-mode="static">静态网页应用</button>
          <button type="button" class="pg-mode-opt ${defaultMode === 'external' ? 'active' : ''}" data-pg-mode="external">外部链接</button>
        </div>
      </div>

      <div class="form-row-2">
        <div class="field">
          <label class="field-label">应用标识 (slug)</label>
          <input class="input mono" name="slug" type="text" required
            pattern="[a-z0-9][a-z0-9_-]{0,63}"
            placeholder="例如 demo-arena"
            value="${ctx.escapeHtml(existing?.slug || '')}"
            ${isEdit ? 'readonly' : ''} />
        </div>
        <div class="field">
          <label class="field-label">应用标题</label>
          <input class="input" name="title" type="text" required
            placeholder="例如 在线人机麻将对战"
            value="${ctx.escapeHtml(existing?.title || '')}" />
        </div>
      </div>

      <div class="pg-mode-panel" data-pg-panel="proxy" ${defaultMode !== 'proxy' ? 'hidden' : ''}>
        <div class="form-row-2">
          <div class="field">
            <label class="field-label">本机监听端口 (1024–65535)</label>
            <input class="input mono" name="upstream_port" type="number" min="1024" max="65535"
              placeholder="例如 9001"
              value="${ctx.escapeHtml(existing?.upstream_port ?? '')}" />
          </div>
          <div class="field">
            <label class="field-label">健康探活路径</label>
            <input class="input mono" name="health_path" type="text"
              placeholder="/"
              value="${ctx.escapeHtml(existing?.health_path || '/')}" />
          </div>
        </div>
        <div class="field">
          <label class="field-label">上游路径前缀（可选）</label>
          <input class="input mono" name="upstream_path" type="text"
            placeholder="默认留空，若服务挂在子路径则填如 /app"
            value="${ctx.escapeHtml(existing?.upstream_path || '')}" />
        </div>
        <p class="pg-form-note">服务端将通过 8770 端口反向代理本机 <code>127.0.0.1:&lt;port&gt;</code>（支持 HTTP 流式与 WebSocket 全双工），无需开放新防火墙端口。</p>
      </div>

      <div class="pg-mode-panel" data-pg-panel="static" ${defaultMode !== 'static' ? 'hidden' : ''}>
        <div class="field">
          <label class="field-label">导入单页 HTML 文件（可选）</label>
          <div class="pg-file-drop">
            <span id="pg-file-name">${isEdit ? '留空则保留当前静态文件包；也可选择新文件覆盖' : '选择本地 .html 文件，或在下方直接粘贴 HTML'}</span>
            <label class="pg-btn-sm" style="cursor:pointer;">
              选择文件
              <input id="pg-html-file" type="file" accept=".html,.htm,text/html" hidden />
            </label>
          </div>
        </div>
        <div class="field">
          <label class="field-label">入口 HTML 内容</label>
          <textarea class="textarea mono" name="html_content" style="min-height:120px;" placeholder="<!doctype html>..."></textarea>
        </div>
      </div>

      <div class="pg-mode-panel" data-pg-panel="external" ${defaultMode !== 'external' ? 'hidden' : ''}>
        <div class="field">
          <label class="field-label">外部链接 (http:// 或 https://)</label>
          <input class="input mono" name="external_url" type="url"
            placeholder="例如 http://192.168.1.10:7860"
            value="${ctx.escapeHtml(existing?.external_url || '')}" />
        </div>
      </div>

      <div class="field">
        <label class="field-label">应用简介与玩法说明</label>
        <textarea class="textarea" name="description" style="min-height:70px;" placeholder="说明模型版本、怎么开局或注意事项…">${ctx.escapeHtml(existing?.description || '')}</textarea>
      </div>

      <div class="form-row-2">
        <div class="field">
          <label class="field-label">关联实验 Run（可选）</label>
          <select class="select" name="source_run_id">${runOptions}</select>
        </div>
        <div class="field">
          <label class="field-label">标签（逗号分隔）</label>
          <input class="input" name="tags" type="text"
            placeholder="如 demo, eval, llm"
            value="${ctx.escapeHtml(toArray(existing?.tags).join(', '))}" />
        </div>
      </div>

      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">${isEdit ? '保存修改' : '添加到 Playground'}</button>
      </div>
    </form>
  `;

  ctx.openModal(
    isEdit ? `编辑「${existing.title}」` : '添加 Playground 应用',
    isEdit ? `修改应用配置 · /play/${existing.project_slug}/${existing.slug}/` : '挂载本地互动服务、静态网页或外部演示地址',
    html
  );

  const modalBody = document.getElementById('modal-body');
  const form = modalBody?.querySelector('#pg-editor-form');
  if (!form) return;

  const modeInput = form.querySelector('input[name="mode"]');
  const modeBtns = form.querySelectorAll('[data-pg-mode]');
  const panels = form.querySelectorAll('[data-pg-panel]');

  function syncMode(nextMode) {
    modeInput.value = nextMode;
    modeBtns.forEach((b) => b.classList.toggle('active', b.dataset.pgMode === nextMode));
    panels.forEach((p) => {
      p.hidden = p.dataset.pgPanel !== nextMode;
    });
  }

  modeBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      if (btn.disabled) return;
      syncMode(btn.dataset.pgMode);
    });
  });

  const fileInput = form.querySelector('#pg-html-file');
  const fileLabel = form.querySelector('#pg-file-name');
  const htmlTextarea = form.querySelector('textarea[name="html_content"]');
  if (fileInput && htmlTextarea) {
    fileInput.addEventListener('change', () => {
      const file = fileInput.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        htmlTextarea.value = String(reader.result || '');
        if (fileLabel) fileLabel.textContent = `已加载：${file.name}（${Math.ceil(file.size / 1024)} KB）`;
      };
      reader.readAsText(file, 'utf-8');
    });
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const mode = String(fd.get('mode') || defaultMode);
    const title = String(fd.get('title') || '').trim();
    const slug = String(fd.get('slug') || '').trim().toLowerCase();
    const description = String(fd.get('description') || '').trim();
    const tags = String(fd.get('tags') || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    const rawRunId = String(fd.get('source_run_id') || '').trim();
    const source_run_id = rawRunId ? Number.parseInt(rawRunId, 10) : null;

    const body = { title, description, mode, tags, source_run_id };
    if (!isEdit) body.slug = slug;

    if (mode === 'proxy') {
      const portNum = Number.parseInt(String(fd.get('upstream_port') || ''), 10);
      if (!Number.isFinite(portNum) || portNum < 1024 || portNum > 65535) {
        ctx.showToast('请输入 1024–65535 之间的本机端口', 'error');
        return;
      }
      body.upstream_port = portNum;
      body.upstream_path = String(fd.get('upstream_path') || '').trim();
      body.health_path = String(fd.get('health_path') || '/').trim() || '/';
    } else if (mode === 'static') {
      const htmlContent = String(fd.get('html_content') || '');
      if (htmlContent.trim()) {
        body.html_content = htmlContent;
      } else if (!isEdit || existing.mode !== 'static') {
        ctx.showToast('请粘贴 HTML 内容或选择本地 .html 文件', 'error');
        return;
      }
    } else if (mode === 'external') {
      const extUrl = String(fd.get('external_url') || '').trim();
      if (!/^https?:\/\//i.test(extUrl)) {
        ctx.showToast('请输入以 http:// 或 https:// 开头的外部链接', 'error');
        return;
      }
      body.external_url = extUrl;
    }

    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      if (isEdit) {
        await ctx.api(`/api/playgrounds/${encodeURIComponent(existing.id)}`, {
          method: 'PATCH',
          body,
        });
        ctx.showToast(`已更新「${title}」`, 'success');
      } else {
        await ctx.api(`/api/projects/${encodeURIComponent(ctx.projectSlug)}/playgrounds`, {
          method: 'POST',
          body,
        });
        ctx.showToast(`已添加「${title}」`, 'success');
      }
      ctx.closeModal();
      fetchPlaygrounds(ctx, { probe: true, silent: true });
    } catch (err) {
      ctx.showToast(err?.message || '保存失败', 'error');
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

// ---------------------------------------------------------------------------
// 渲染逻辑
// ---------------------------------------------------------------------------

function renderStage(ctx, app) {
  const modeLabel = MODE_LABELS[app.mode] || app.mode;
  const manageable = canManage(ctx, app);
  const runChip = app.source_run_id
    ? `<span class="pg-chip is-run">Run #${ctx.escapeHtml(app.source_run_id)}${app.source_run_name ? ` · ${ctx.escapeHtml(app.source_run_name)}` : ''}</span>`
    : '';
  const assetChip = app.source_asset_id
    ? `<span class="pg-chip is-asset">${ctx.escapeHtml(app.source_asset_name || `资产 #${app.source_asset_id}`)}</span>`
    : '';

  const isStatic = app.mode === 'static';
  const sandboxAttr = isStatic
    ? ' sandbox="allow-scripts allow-forms allow-downloads allow-modals allow-popups"'
    : '';
  const allowAttr = isStatic ? 'fullscreen' : 'fullscreen; clipboard-write';
  const frameHtml = store.activeEnterUrl
    ? `<iframe class="pg-frame" data-pg-frame="${ctx.escapeHtml(store.frameKey)}" src="${ctx.escapeHtml(store.activeEnterUrl)}" title="${ctx.escapeHtml(app.title)}"${sandboxAttr} allow="${allowAttr}" allowfullscreen></iframe>`
    : `<div class="pg-frame-loading"><span>正在建立安全应用会话…</span></div>`;

  return `
    <div class="pg-stage" data-pg-stage-id="${ctx.escapeHtml(app.id)}">
      <div class="pg-stage-bar">
        <div class="pg-stage-left">
          <button type="button" class="pg-btn-sm" data-pg-action="back">← 返回广场</button>
          <span class="pg-stage-title">${ctx.escapeHtml(app.title)}</span>
          <span class="pg-mode-badge is-${ctx.escapeHtml(app.mode)}">${ctx.escapeHtml(modeLabel)}</span>
          ${renderStatusPill(ctx, app)}
          ${runChip}
          ${assetChip}
        </div>
        <div class="pg-stage-right">
          <button type="button" class="pg-btn-sm" data-pg-action="reload-stage">重新加载</button>
          <button type="button" class="pg-btn-sm is-primary" data-pg-action="newtab" data-id="${ctx.escapeHtml(app.id)}">新标签全屏</button>
          ${manageable ? `<button type="button" class="pg-btn-sm" data-pg-action="edit" data-id="${ctx.escapeHtml(app.id)}">编辑</button>` : ''}
        </div>
      </div>
      <div class="pg-frame-shell">
        ${frameHtml}
      </div>
    </div>
  `;
}

function renderCard(ctx, app) {
  const modeLabel = MODE_LABELS[app.mode] || app.mode;
  const manageable = canManage(ctx, app);
  const runChip = app.source_run_id
    ? `<span class="pg-chip is-run">Run #${ctx.escapeHtml(app.source_run_id)}${app.source_run_name ? ` · ${ctx.escapeHtml(app.source_run_name)}` : ''}</span>`
    : '';
  const assetChip = app.source_asset_id
    ? `<span class="pg-chip is-asset">${ctx.escapeHtml(app.source_asset_name || `资产 #${app.source_asset_id}`)}</span>`
    : '';
  const tagChips = toArray(app.tags)
    .slice(0, 4)
    .map((t) => `<span class="pg-chip">#${ctx.escapeHtml(t)}</span>`)
    .join('');

  return `
    <article class="pg-card" data-pg-card="${ctx.escapeHtml(app.id)}">
      <div class="pg-card-head">
        <span class="pg-mode-badge is-${ctx.escapeHtml(app.mode)}">${ctx.escapeHtml(modeLabel)}</span>
        ${renderStatusPill(ctx, app)}
      </div>
      <div class="pg-card-title-row">
        <h3 class="pg-card-title">${ctx.escapeHtml(app.title)}</h3>
        <div class="pg-card-endpoint" title="${ctx.escapeHtml(formatEndpoint(app))}">${ctx.escapeHtml(formatEndpoint(app))}</div>
      </div>
      <p class="pg-card-desc">${ctx.escapeHtml(app.description || '暂无简介')}</p>
      ${runChip || assetChip || tagChips ? `<div class="pg-chips">${runChip}${assetChip}${tagChips}</div>` : ''}
      <div class="pg-card-foot">
        <span class="pg-owner">@${ctx.escapeHtml(app.owner_handle || app.created_by || 'agent')}</span>
        <div class="pg-card-actions">
          <button type="button" class="pg-btn-sm is-primary" data-pg-action="open" data-id="${ctx.escapeHtml(app.id)}">
            ${app.mode === 'external' ? '前往打开 ↗' : '打开运行'}
          </button>
          ${app.mode !== 'external' ? `<button type="button" class="pg-btn-sm" data-pg-action="newtab" data-id="${ctx.escapeHtml(app.id)}" title="在新标签页全屏打开">全屏 ↗</button>` : ''}
          ${manageable ? `<button type="button" class="pg-btn-sm" data-pg-action="edit" data-id="${ctx.escapeHtml(app.id)}">编辑</button>` : ''}
          ${manageable ? `<button type="button" class="pg-btn-sm is-danger" data-pg-action="delete" data-id="${ctx.escapeHtml(app.id)}">删除</button>` : ''}
        </div>
      </div>
    </article>
  `;
}

function renderGallery(ctx) {
  const counts = { all: store.items.length, proxy: 0, static: 0, external: 0 };
  for (const it of store.items) {
    if (counts[it.mode] !== undefined) counts[it.mode] += 1;
  }

  const filterHtml = MODES.map(
    (m) => `
      <button type="button" class="pg-filter-btn ${activeFilter === m.id ? 'active' : ''}" data-pg-filter="${m.id}">
        <span>${m.label}</span>
        <span class="pg-filter-count">${counts[m.id] ?? 0}</span>
      </button>
    `
  ).join('');

  const visible = activeFilter === 'all' ? store.items : store.items.filter((it) => it.mode === activeFilter);

  let bodyHtml = '';
  if (store.status === 'loading' && store.items.length === 0) {
    bodyHtml = `<div class="empty-state"><p class="empty-title">正在加载 Playground 应用…</p></div>`;
  } else if (store.status === 'error') {
    bodyHtml = `
      <div class="empty-state">
        <p class="empty-title">加载失败</p>
        <p class="empty-desc">${ctx.escapeHtml(store.error)}</p>
        <button type="button" class="btn btn-primary" data-pg-action="refresh">重试</button>
      </div>
    `;
  } else if (visible.length === 0) {
    bodyHtml = `
      <div class="pg-empty">
        <div class="pg-empty-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="6" width="20" height="12" rx="4"></rect>
            <path d="M6 12h4M8 10v4"></path>
            <circle cx="15.5" cy="11" r="1" fill="currentColor"></circle>
            <circle cx="18" cy="13" r="1" fill="currentColor"></circle>
          </svg>
        </div>
        <h2 class="pg-empty-title">${store.items.length === 0 ? '还没有挂载任何互动应用' : '当前分类下暂无应用'}</h2>
        <p class="pg-empty-desc">
          Agent 可以直接把训练好的模型做成在线人机对弈平台（比如和最新模型在线打麻将）、交互式牌谱复盘或推理 Demo，
          挂载到这里后全队直接走 8770 端口打开体验，无需额外开防火墙端口。
        </p>
        <button type="button" class="btn btn-primary" data-pg-action="create">+ 添加第一个应用</button>
        <div class="pg-empty-tips">
          <div class="pg-tip-card">
            <strong>本地服务反代 (proxy)</strong>
            <span>Agent 在本机启动 FastAPI / Gradio / WebSocket 对战服，调用 <code>playground_register</code> 绑定端口即可全队直连。</span>
          </div>
          <div class="pg-tip-card">
            <strong>静态网页托管 (static)</strong>
            <span>单文件 HTML 或静态前端包直接上传，无需常驻进程，适合牌谱回放与数据交互可视化。</span>
          </div>
          <div class="pg-tip-card">
            <strong>外部链接卡片 (external)</strong>
            <span>登记队友机器或算力平台上的在线地址，集中展示并与对应实验 Run 关联。</span>
          </div>
        </div>
      </div>
    `;
  } else {
    bodyHtml = `<div class="pg-grid">${visible.map((app) => renderCard(ctx, app)).join('')}</div>`;
  }

  return `
    <div class="pg-wrap">
      <div class="pg-toolbar">
        <div class="pg-filters" role="tablist" aria-label="应用模式筛选">${filterHtml}</div>
        <div class="pg-toolbar-right">
          <span class="pg-hint-inline">支持 HTTP 流式与 WebSocket 实时对弈</span>
          <button type="button" class="pg-btn-sm" data-pg-action="refresh" ${store.probing ? 'disabled' : ''}>
            ${store.probing ? '探测中…' : '刷新状态'}
          </button>
        </div>
      </div>
      ${bodyHtml}
    </div>
  `;
}

function bindEvents(root) {
  if (boundRoots.has(root)) return;
  boundRoots.add(root);
  root.addEventListener('click', (e) => {
    const ctx = lastCtx;
    if (!ctx || !ctx.isActive('playground')) return;

    const filterBtn = e.target.closest('[data-pg-filter]');
    if (filterBtn) {
      activeFilter = filterBtn.dataset.pgFilter || 'all';
      ctx.rerender();
      return;
    }

    const actionEl = e.target.closest('[data-pg-action]');
    if (!actionEl) return;
    const action = actionEl.dataset.pgAction;
    const id = actionEl.dataset.id;

    if (action === 'refresh') {
      fetchPlaygrounds(ctx, { probe: true, silent: true });
    } else if (action === 'create') {
      openPlaygroundModal(ctx, null);
    } else if (action === 'open') {
      openAppInStage(ctx, findApp(id));
    } else if (action === 'newtab') {
      openAppInNewTab(ctx, findApp(id));
    } else if (action === 'edit') {
      openPlaygroundModal(ctx, findApp(id));
    } else if (action === 'delete') {
      deleteApp(ctx, findApp(id));
    } else if (action === 'back') {
      store.activeAppId = null;
      store.activeEnterUrl = '';
      ctx.rerender();
    } else if (action === 'reload-stage') {
      const app = findApp(store.activeAppId);
      if (app) openAppInStage(ctx, app);
    }
  });
}

export const playgroundView = {
  id: 'playground',

  render(root, ctx) {
    lastCtx = ctx;
    bindEvents(root);

    if (!ctx.projectSlug) {
      root.innerHTML = `<div class="empty-state"><p class="empty-title">请先选择或新建研究项目</p></div>`;
      return;
    }

    if (store.slug !== ctx.projectSlug) {
      resetStore(ctx.projectSlug);
      fetchPlaygrounds(ctx, { probe: true, silent: false });
    } else if (store.status === 'idle') {
      fetchPlaygrounds(ctx, { probe: true, silent: false });
    }

    const activeApp = store.activeAppId ? findApp(store.activeAppId) : null;
    if (activeApp) {
      // 如果同一应用工作台已在 DOM 中且 enterUrl 没变化，跳过重绘以保护正在进行的对局/连接
      const existingStage = root.querySelector('.pg-stage');
      const existingFrame = root.querySelector('iframe.pg-frame');
      if (
        existingStage &&
        existingStage.dataset.pgStageId === String(activeApp.id) &&
        existingFrame &&
        existingFrame.dataset.pgFrame === String(store.frameKey)
      ) {
        return;
      }
      root.innerHTML = renderStage(ctx, activeApp);
      return;
    }

    root.innerHTML = renderGallery(ctx);
  },

  onPrimaryAction(ctx) {
    lastCtx = ctx;
    if (!ctx.projectSlug) return;
    openPlaygroundModal(ctx, null);
  },

  onEvent(evt, ctx) {
    lastCtx = ctx;
    if (evt?.scope !== 'playgrounds') return;
    if (evt.project_slug && ctx.projectSlug && evt.project_slug !== ctx.projectSlug) return;
    clearTimeout(eventTimer);
    eventTimer = setTimeout(() => {
      if (store.slug === ctx.projectSlug && ctx.projectSlug) {
        fetchPlaygrounds(ctx, { probe: true, silent: true });
      }
    }, EVENT_DEBOUNCE_MS);
  },

  isDirty() {
    // 正在工作台运行应用（例如打麻将对局）时阻止宿主静默重渲染，避免重置 iframe 状态
    return Boolean(store.activeAppId);
  },

  reset() {
    clearTimeout(eventTimer);
    resetStore('');
  },
};
