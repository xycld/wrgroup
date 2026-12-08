// v0.6b 视图模块：Agent 直播（CONTRACT.md §10.2 / §10.4.2-1；接口约定见 ./README.md）
// - 只导出 liveView，绝不 import app.js；全部宿主能力经 ctx 注入。
// - 渲染策略：首帧写入外壳，此后对侧栏 / 头部 / 消息流 / 输入区做「就地补丁」，
//   输入框元素永不重建 → 草稿、焦点、光标、输入法组字与滚动位置天然保留。
// - 所有插值 escapeHtml；消息正文走宿主安全 Markdown；链接只经 sanitizeHref。

const PAGE = 60; // 首屏 / 每次向上翻页条数
const FETCH_NEW_LIMIT = 200;
const STICK_PX = 48; // 距底部多少像素以内视为「在底部」
const OLDER_TRIGGER_PX = 140; // 距顶部多少像素以内触发加载更早消息
const GROUP_GAP_MS = 5 * 60 * 1000; // 同一发送者 5 分钟内连续消息折叠头像
const TICK_MS = 30 * 1000; // 相对时间刷新 + SSE 断线兜底增量拉取
const SEEN_KEY_PREFIX = 'research_hub_live_seen:';
const TINTS = 6;

const STATUS_META = {
  working: { label: '工作中', cls: 'is-working', order: 0 },
  online: { label: '在线', cls: 'is-online', order: 1 },
  idle: { label: '空闲', cls: 'is-idle', order: 2 },
  offline: { label: '离线', cls: 'is-offline', order: 3 },
};

const MENTION_RE = /(^|[^a-zA-Z0-9._@-])@([a-zA-Z0-9][a-zA-Z0-9._-]*)/g;
const MD_MEDIA_IMG_RE = /!\[([^\]]*)\]\(\/api\/media\/\d+\/content\)/g;
const MAX_CHAT_IMAGES = 6;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const ALLOWED_IMAGE_MIME_RE = /^image\/(png|jpeg|jpg|webp|gif|svg\+xml)$/i;

let ctxRef = null;
let lastRoot = null;
let tickTimer = null;
let docBound = false;
const boundRoots = new WeakSet();

function freshState(slug = '') {
  return {
    slug,
    loaded: false,
    loading: false,
    loadError: false,
    channels: [],
    agents: [],
    agentMap: new Map(),
    mutes: [],
    users: [],
    channelId: null,
    threads: new Map(), // channelId -> thread
    filter: 'all', // all | agent
    drafts: new Map(), // channelId -> 未发送文本
    pendingImages: new Map(), // channelId -> Array<{ id, file, name, size, previewUrl }>
    sendingImages: false,
    dragDepth: 0,
    replyTo: new Map(), // channelId -> message id
    pinnedByChannel: new Map(), // channelId -> 置顶消息数组
    pinnedExpanded: false,
    expandedOfflineOwners: new Set(), // 侧栏已展开离线 Agent 的团队 owner
    showEmptyDms: false,
    searchOpen: false,
    searchQuery: '',
    searchScope: 'all', // all | current
    searchLoading: false,
    searchResults: null,
    searchError: '',
    searchTimer: null,
    pendingJump: null, // { chId, msgId }
    seen: loadSeen(slug),
    scroll: new Map(), // `${channelId}|${filter}` -> { top, atBottom }
    newCount: 0,
    forceBottom: false,
    htmlCache: new Map(), // `${id}|${me}` -> 正文 HTML
    composerFocused: false,
    caret: null,
    composing: false,
    ac: null, // @ 自动补全状态
    localSeq: 0,
    errorToasted: false,
    chTimer: null,
    agTimer: null,
    muteTimer: null,
    muteDrawerScope: 'channel', // 'channel' | 'project'
  };
}

let S = freshState();

// ---------------------------------------------------------------------------
// 基础工具
// ---------------------------------------------------------------------------

function esc(value) {
  return ctxRef ? ctxRef.escapeHtml(value) : '';
}

function enc(value) {
  return encodeURIComponent(String(value ?? ''));
}

function me() {
  return String(ctxRef?.principal?.username || '');
}

function api(path, options) {
  return ctxRef.api(path, options);
}

function loadSeen(slug) {
  const result = { map: {}, fresh: true };
  if (!slug) return result;
  try {
    const raw = window.localStorage.getItem(SEEN_KEY_PREFIX + slug);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        result.map = parsed;
        result.fresh = false;
      }
    }
  } catch {
    /* 存储不可用时仅内存记账 */
  }
  return result;
}

function saveSeen() {
  if (!S.slug) return;
  try {
    window.localStorage.setItem(SEEN_KEY_PREFIX + S.slug, JSON.stringify(S.seen.map));
  } catch {
    /* 忽略 */
  }
}

function ok() {
  S.errorToasted = false;
}

/** 失败只提示一次（连续失败不刷屏），成功后重置；401 由宿主统一弹登录框 */
function fail(err, label) {
  if (err && err.status === 401) return;
  if (S.errorToasted || !ctxRef) return;
  S.errorToasted = true;
  const detail = err && err.message ? `：${err.message}` : '';
  ctxRef.showToast(`${label}${detail}`, 'error');
}

function hashTint(text) {
  let h = 0;
  const s = String(text || '');
  for (let i = 0; i < s.length; i += 1) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  return h % TINTS;
}

function monogram(text) {
  const s = String(text || '?').trim().replace(/^@/, '');
  if (!s) return '?';
  const first = Array.from(s)[0];
  if (/[a-zA-Z0-9]/.test(first)) {
    const parts = s.split(/[\s._-]+/).filter(Boolean);
    const two = parts.length > 1 ? parts[0][0] + parts[1][0] : s.slice(0, 2);
    return two.toUpperCase();
  }
  return first;
}

function clip(text, n) {
  const humanized = String(text || '').replace(MD_MEDIA_IMG_RE, (_, alt) => {
    const label = String(alt || '').trim();
    return label ? `[图片: ${label}]` : '[图片]';
  });
  const flat = humanized.replace(/\s+/g, ' ').trim();
  return flat.length > n ? `${flat.slice(0, n - 1)}…` : flat;
}

function tsOf(iso) {
  const t = new Date(iso || '').getTime();
  return Number.isNaN(t) ? 0 : t;
}

function dayLabel(iso) {
  const d = new Date(iso || '');
  if (Number.isNaN(d.getTime())) return '';
  const today = new Date();
  const start = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((start(today) - start(d)) / 86400000);
  if (diff === 0) return '今天';
  if (diff === 1) return '昨天';
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function timeTag(iso, cls = 'lv-time') {
  const rel = ctxRef.formatRelativeTime(iso);
  const abs = ctxRef.formatDateTime ? ctxRef.formatDateTime(iso) : iso;
  return `<time class="${cls}" data-ts="${esc(iso || '')}" datetime="${esc(iso || '')}" title="${esc(abs)}">${esc(rel)}</time>`;
}

// ---------------------------------------------------------------------------
// 数据：频道 / Agent / 消息线程
// ---------------------------------------------------------------------------

function currentChannel() {
  return S.channels.find((c) => c.id === S.channelId) || null;
}

function thread(chId) {
  let t = S.threads.get(chId);
  if (!t) {
    t = {
      items: [],
      ids: new Set(),
      pending: [],
      loaded: false,
      loading: false,
      error: false,
      hasOlder: false,
      loadingOlder: false,
      fetching: false,
      refetch: false,
    };
    S.threads.set(chId, t);
  }
  return t;
}

function viewIsLive() {
  return Boolean(ctxRef && ctxRef.isActive('live'));
}

function viewerPresent() {
  return viewIsLive() && !document.hidden;
}

function unreadOf(ch) {
  if (!ch) return 0;
  const seen = Number(S.seen.map[ch.id]);
  const count = Number(ch.message_count) || 0;
  if (!Number.isFinite(seen)) return 0;
  return Math.max(0, count - seen);
}

function markSeen(chId) {
  const ch = S.channels.find((c) => c.id === chId);
  if (!ch) return;
  const t = S.threads.get(chId);
  const loadedCount = t ? t.items.length : 0;
  const count = Math.max(Number(ch.message_count) || 0, loadedCount);
  if (S.seen.map[chId] !== count) {
    S.seen.map[chId] = count;
    saveSeen();
  }
  ctxRef?.onUnreadChanged?.();
}

function setChannels(list, { notifyDm = false } = {}) {
  const prevMap = new Map(S.channels.map((c) => [c.id, Number(c.message_count) || 0]));
  const channels = Array.isArray(list) ? list : [];
  const baseline = S.seen.fresh; // 浏览器首次打开本项目：已有消息一律视为已读，避免未读洪水
  const mine = me();
  for (const ch of channels) {
    if (S.seen.map[ch.id] === undefined) S.seen.map[ch.id] = baseline ? Number(ch.message_count) || 0 : 0;
    if (notifyDm && !baseline && ch.kind === 'dm') {
      const prevCount = prevMap.get(ch.id) ?? 0;
      const curCount = Number(ch.message_count) || 0;
      const members = Array.isArray(ch.member_handles) ? ch.member_handles : [];
      const involvesMe = Boolean(mine && members.includes(mine));
      const fromOther = Boolean(ch.last_message_sender && ch.last_message_sender !== mine);
      const viewingThis = viewIsLive() && S.channelId === ch.id && !document.hidden;
      if (curCount > prevCount && involvesMe && fromOther && !viewingThis) {
        const preview = clip(ch.last_message_preview || '发来一条新私聊', 64);
        ctxRef?.showToast?.(`新私聊 · @${ch.last_message_sender}：${preview}`, 'info', 4500);
      }
    }
  }
  S.seen.fresh = false;
  S.channels = channels;
  if (S.channelId && !channels.some((c) => c.id === S.channelId)) S.channelId = null;
  if (S.channelId && viewerPresent()) markSeen(S.channelId);
  saveSeen();
  ctxRef?.onUnreadChanged?.();
}

function setAgents(list) {
  S.agents = Array.isArray(list) ? list : [];
  S.agentMap = new Map(S.agents.map((a) => [a.handle, a]));
}

function setMutes(list) {
  S.mutes = Array.isArray(list) ? list : [];
}

function isMuteActive(m, nowMs = Date.now()) {
  if (!m || m.revoked_at) return false;
  if (!m.expires_at) return true;
  const exp = tsOf(m.expires_at);
  return exp > nowMs;
}

function activeMutesAll(nowMs = Date.now()) {
  return S.mutes.filter((m) => isMuteActive(m, nowMs));
}

function activeMutesForChannel(ch, nowMs = Date.now()) {
  if (!ch) return activeMutesAll(nowMs);
  return S.mutes.filter(
    (m) => isMuteActive(m, nowMs) && (m.channel_id === null || m.channel_id === undefined || m.channel_id === ch.id)
  );
}

function activeMuteForTarget(targetType, handle, ch, nowMs = Date.now()) {
  if (!handle) return null;
  const matches = activeMutesForChannel(ch, nowMs).filter(
    (m) => m.target_type === targetType && m.target_handle === handle
  );
  if (!matches.length) return null;
  // 优先展示全局 > 永久 > 最晚到期
  matches.sort((a, b) => {
    const ga = a.channel_id == null ? 0 : 1;
    const gb = b.channel_id == null ? 0 : 1;
    if (ga !== gb) return ga - gb;
    const pa = !a.expires_at ? 0 : 1;
    const pb = !b.expires_at ? 0 : 1;
    if (pa !== pb) return pa - pb;
    return tsOf(b.expires_at) - tsOf(a.expires_at);
  });
  return matches[0];
}

function myActiveMute(ch, nowMs = Date.now()) {
  const mine = me();
  if (!mine || !ch) return null;
  return activeMuteForTarget('user', mine, ch, nowMs);
}

function canMuteInChannel(ch) {
  if (!ch) return Boolean(ctxRef?.isAdmin);
  if (ctxRef?.isAdmin) return true;
  return canManageChannel(ch);
}

function canRevokeMute(m) {
  if (!m) return false;
  if (ctxRef?.isAdmin) return true;
  if (m.channel_id === null || m.channel_id === undefined) return false;
  const ch = S.channels.find((c) => c.id === m.channel_id);
  return Boolean(ch && canManageChannel(ch));
}

function isTargetAdminUser(handle) {
  const h = String(handle || '').toLowerCase();
  if (h === 'admin' || h === 'local-admin') return true;
  const u = S.users.find((x) => String(x.username || '').toLowerCase() === h);
  return Boolean(u && u.role === 'admin');
}

function formatMuteRemaining(expiresAt) {
  if (!expiresAt) return '永久禁言';
  const diffSec = Math.ceil((tsOf(expiresAt) - Date.now()) / 1000);
  if (diffSec <= 0) return '即将解除';
  if (diffSec < 60) return `剩余约 ${diffSec} 秒`;
  if (diffSec < 3600) return `剩余约 ${Math.ceil(diffSec / 60)} 分钟`;
  if (diffSec < 86400) {
    const h = Math.floor(diffSec / 3600);
    const m = Math.floor((diffSec % 3600) / 60);
    return m ? `剩余约 ${h} 小时 ${m} 分钟` : `剩余约 ${h} 小时`;
  }
  const d = Math.floor(diffSec / 86400);
  const h = Math.floor((diffSec % 86400) / 3600);
  return h ? `剩余约 ${d} 天 ${h} 小时` : `剩余约 ${d} 天`;
}

function muteScopeLabel(m) {
  if (!m || m.channel_id === null || m.channel_id === undefined) return '项目全局';
  return m.channel_slug ? `#${m.channel_slug}` : `频道 #${m.channel_id}`;
}

function formatMuteSummaryText(m) {
  if (!m) return '';
  const scope = m.channel_id == null ? '项目全局禁言' : `在 #${m.channel_slug || m.channel_id} 被禁言`;
  const parts = [];
  if (m.reason) parts.push(`原因：${m.reason}`);
  if (m.expires_at) {
    const abs = ctxRef?.formatDateTime ? ctxRef.formatDateTime(m.expires_at) : m.expires_at;
    parts.push(`${formatMuteRemaining(m.expires_at)}（至 ${abs}）`);
  } else {
    parts.push('永久禁言');
  }
  return `${scope}（${parts.join(' · ')}）`;
}

function pickInitialChannel() {
  if (S.channelId && S.channels.some((c) => c.id === S.channelId)) return;
  const general = S.channels.find((c) => c.slug === 'general');
  S.channelId = (general || S.channels[0] || {}).id ?? null;
}

async function loadAll() {
  if (S.loading || !ctxRef) return;
  const slug = S.slug;
  S.loading = true;
  try {
    const reqs = [
      api(`/api/projects/${enc(slug)}/channels`),
      api(`/api/projects/${enc(slug)}/agents`).catch((err) => {
        fail(err, 'Agent 团队加载失败');
        return [];
      }),
      api(`/api/projects/${enc(slug)}/mutes`).catch(() => []),
      ctxRef.isAdmin ? api('/api/admin/users').catch(() => []) : Promise.resolve([]),
    ];
    const [channels, agents, mutes, users] = await Promise.all(reqs);
    if (slug !== S.slug) return;
    setChannels(channels);
    setAgents(agents);
    setMutes(mutes);
    S.users = Array.isArray(users) ? users : [];
    S.loadError = false;
    ok();
    pickInitialChannel();
  } catch (err) {
    if (slug !== S.slug) return;
    S.loadError = true;
    fail(err, 'Agent 直播加载失败');
  } finally {
    if (slug === S.slug) {
      S.loading = false;
      S.loaded = true;
    }
  }
  if (slug !== S.slug) return;
  paint();
  if (S.channelId) openThread(S.channelId);
}

async function refreshChannels({ notifyDm = false } = {}) {
  const slug = S.slug;
  try {
    const channels = await api(`/api/projects/${enc(slug)}/channels`);
    if (slug !== S.slug) return;
    setChannels(channels, { notifyDm });
    if (S.loadError) {
      S.loadError = false;
      pickInitialChannel();
      if (S.channelId) openThread(S.channelId);
    }
    ok();
  } catch (err) {
    if (slug === S.slug) fail(err, '频道列表刷新失败');
    return;
  }
  paint();
}

async function refreshAgents() {
  const slug = S.slug;
  try {
    const agents = await api(`/api/projects/${enc(slug)}/agents`);
    if (slug !== S.slug) return;
    setAgents(agents);
    ok();
  } catch (err) {
    if (slug === S.slug) fail(err, 'Agent 团队刷新失败');
    return;
  }
  paint();
}

function scheduleChannels({ notifyDm = false } = {}) {
  if (notifyDm) S.pendingNotifyDm = true;
  window.clearTimeout(S.chTimer);
  S.chTimer = window.setTimeout(() => {
    const doNotify = Boolean(S.pendingNotifyDm);
    S.pendingNotifyDm = false;
    refreshChannels({ notifyDm: doNotify });
  }, 220);
}

function scheduleAgents() {
  window.clearTimeout(S.agTimer);
  S.agTimer = window.setTimeout(refreshAgents, 220);
}

async function refreshMutes() {
  const slug = S.slug;
  if (!slug || !ctxRef) return;
  try {
    const mutes = await api(`/api/projects/${enc(slug)}/mutes`);
    if (slug !== S.slug) return;
    setMutes(mutes);
  } catch {
    return;
  }
  paint();
  refreshMutesDrawerIfOpen();
}

function scheduleMutes() {
  window.clearTimeout(S.muteTimer);
  S.muteTimer = window.setTimeout(refreshMutes, 180);
}

/** 合并服务端消息：按 id 去重、升序，并清掉与之对应的本地乐观消息 */
function merge(t, rows) {
  if (!Array.isArray(rows) || !rows.length) return 0;
  const mine = me();
  let added = 0;
  for (const row of rows) {
    if (!row || typeof row.id !== 'number') continue;
    if (row.sender_kind === 'human' && row.sender_handle === mine && t.pending.length) {
      const body = String(row.content_md || '').trim();
      const idx = t.pending.findIndex((p) => !p.failed && String(p.content_md).trim() === body);
      if (idx >= 0) t.pending.splice(idx, 1);
    }
    if (t.ids.has(row.id)) continue;
    t.ids.add(row.id);
    t.items.push(row);
    added += 1;
  }
  if (added) t.items.sort((a, b) => a.id - b.id);
  return added;
}

function effectiveStatusOf(agent) {
  if (!agent) return 'offline';
  return agent.effective_status || agent.status || 'offline';
}

function canPinInChannel(ch) {
  if (!ch) return false;
  if (ctxRef?.isAdmin) return true;
  if (ch.kind !== 'dm') return canManageChannel(ch);
  const mine = me();
  if (!mine) return false;
  const members = Array.isArray(ch.member_handles) ? ch.member_handles : [];
  if (members.includes(mine)) return true;
  return members.some((h) => S.agentMap.get(h)?.owner_username === mine);
}

async function loadPinned(chId) {
  const slug = S.slug;
  if (!chId) return;
  try {
    const rows = await api(`/api/channels/${chId}/pinned`);
    if (slug !== S.slug) return;
    S.pinnedByChannel.set(chId, Array.isArray(rows) ? rows : []);
    // 同步当前已加载消息列表里的 is_pinned 标记
    const t = S.threads.get(chId);
    if (t && t.items.length) {
      const pinnedIds = new Set((rows || []).map((m) => m.id));
      for (const item of t.items) {
        item.is_pinned = pinnedIds.has(item.id);
      }
    }
    ok();
  } catch {
    /* 静默降级，不打扰主消息流 */
    return;
  }
  paint();
}

async function togglePinMessage(msgId, nextPinned) {
  const ch = currentChannel();
  if (!ch) return;
  try {
    const updated = await api(`/api/messages/${msgId}/pin`, {
      method: 'PATCH',
      body: { pinned: Boolean(nextPinned) },
    });
    const t = S.threads.get(ch.id);
    if (t && updated && typeof updated.id === 'number') {
      const found = t.items.find((x) => x.id === updated.id);
      if (found) found.is_pinned = Boolean(updated.is_pinned);
    }
    await loadPinned(ch.id);
    ctxRef.showToast(nextPinned ? '已置顶该关键消息' : '已取消置顶', 'success');
  } catch (err) {
    ctxRef.showToast(err?.message || '置顶操作失败', 'error');
  }
}

async function runSearch(query) {
  const slug = S.slug;
  const q = String(query ?? S.searchQuery ?? '').trim();
  S.searchQuery = q;
  S.searchError = '';
  if (!q) {
    S.searchLoading = false;
    S.searchResults = null;
    const shell = shellEl();
    if (shell) patchSearchBar(shell);
    return;
  }
  S.searchLoading = true;
  const shell0 = shellEl();
  if (shell0) patchSearchBar(shell0);
  try {
    const params = new URLSearchParams({ q, limit: '20' });
    if (S.searchScope === 'current' && S.channelId) {
      params.set('channel_id', String(S.channelId));
    }
    const res = await api(`/api/projects/${enc(slug)}/chat/search?${params.toString()}`);
    if (slug !== S.slug || q !== S.searchQuery) return;
    S.searchResults = res;
    ok();
  } catch (err) {
    if (slug !== S.slug) return;
    S.searchResults = null;
    S.searchError = err?.message || '搜索失败';
  } finally {
    if (slug === S.slug) S.searchLoading = false;
  }
  const shell = shellEl();
  if (shell) patchSearchBar(shell);
}

function scheduleSearch(query) {
  S.searchQuery = String(query ?? '');
  window.clearTimeout(S.searchTimer);
  if (!S.searchQuery.trim()) {
    S.searchLoading = false;
    S.searchResults = null;
    S.searchError = '';
    const shell = shellEl();
    if (shell) patchSearchBar(shell);
    return;
  }
  S.searchTimer = window.setTimeout(() => runSearch(S.searchQuery), 260);
}

async function openThread(chId) {
  const t = thread(chId);
  loadPinned(chId);
  if (t.loaded) {
    fetchNew(chId);
    if (S.pendingJump && S.pendingJump.chId === chId) {
      const targetId = S.pendingJump.msgId;
      S.pendingJump = null;
      window.setTimeout(() => jumpTo(targetId), 40);
    }
    return;
  }
  if (t.loading) return;
  t.loading = true;
  t.error = false;
  const slug = S.slug;
  try {
    const rows = await api(`/api/channels/${chId}/messages?latest=true&limit=${PAGE}`);
    if (slug !== S.slug) return;
    merge(t, rows);
    t.hasOlder = Array.isArray(rows) && rows.length >= PAGE;
    t.loaded = true;
    ok();
  } catch (err) {
    if (slug !== S.slug) return;
    t.error = true;
    fail(err, '消息加载失败');
  } finally {
    t.loading = false;
  }
  if (chId === S.channelId && viewerPresent()) markSeen(chId);
  paint();
  if (S.pendingJump && S.pendingJump.chId === chId) {
    const targetId = S.pendingJump.msgId;
    S.pendingJump = null;
    window.setTimeout(() => jumpTo(targetId), 60);
  }
}

async function fetchNew(chId) {
  const t = S.threads.get(chId);
  if (!t || !t.loaded) return;
  if (t.fetching) {
    t.refetch = true;
    return;
  }
  t.fetching = true;
  const slug = S.slug;
  let added = 0;
  try {
    do {
      t.refetch = false;
      const after = t.items.length ? t.items[t.items.length - 1].id : 0;
      const rows = await api(`/api/channels/${chId}/messages?after_id=${after}&limit=${FETCH_NEW_LIMIT}`);
      if (slug !== S.slug) return;
      added += merge(t, rows);
      if (Array.isArray(rows) && rows.length >= FETCH_NEW_LIMIT) t.refetch = true;
    } while (t.refetch);
    ok();
  } catch (err) {
    if (slug === S.slug) fail(err, '新消息拉取失败');
  } finally {
    t.fetching = false;
  }
  if (slug !== S.slug) return;
  if (chId === S.channelId && viewerPresent()) markSeen(chId);
  if (added || chId === S.channelId) paint();
}

async function loadOlder(chId) {
  const t = S.threads.get(chId);
  if (!t || !t.loaded || !t.hasOlder || t.loadingOlder || !t.items.length) return;
  t.loadingOlder = true;
  paint();
  const slug = S.slug;
  try {
    // before_id + latest：一次取「最早已加载消息之前」的最新 PAGE 条（升序），无缺口
    const oldest = t.items[0].id;
    const rows = await api(`/api/channels/${chId}/messages?before_id=${oldest}&latest=true&limit=${PAGE}`);
    if (slug !== S.slug) return;
    merge(t, rows);
    t.hasOlder = Array.isArray(rows) && rows.length >= PAGE;
    ok();
  } catch (err) {
    if (slug === S.slug) fail(err, '更早消息加载失败');
  } finally {
    t.loadingOlder = false;
  }
  paint();
}

// ---------------------------------------------------------------------------
// 动作：切换频道、私聊、发送
// ---------------------------------------------------------------------------

function selectChannel(chId) {
  if (!S.channels.some((c) => c.id === chId)) return;
  if (S.channelId !== chId) {
    syncDraftFromDom();
    S.channelId = chId;
    S.newCount = 0;
    S.pinnedExpanded = false;
    closeAc();
  }
  markSeen(chId);
  paint();
  openThread(chId);
}

async function openDm(handle) {
  const mine = me();
  if (!mine) {
    ctxRef.showToast('当前身份未识别，暂不能发起私聊', 'warn');
    return;
  }
  if (mine === handle) return;
  try {
    const ch = await api(`/api/projects/${enc(S.slug)}/channels`, {
      method: 'POST',
      body: { kind: 'dm', name: '', member_handles: [mine, handle] },
    });
    if (ch && typeof ch.id === 'number') {
      if (!S.channels.some((c) => c.id === ch.id)) {
        if (S.seen.map[ch.id] === undefined) S.seen.map[ch.id] = Number(ch.message_count) || 0;
        S.channels = [...S.channels, ch];
      }
      selectChannel(ch.id);
      focusComposer();
    }
    ok();
    scheduleChannels();
  } catch (err) {
    ctxRef.showToast(`发起私聊失败${err && err.message ? `：${err.message}` : ''}`, 'error');
  }
}

function extractMentions(text) {
  const out = [];
  String(text || '').replace(MENTION_RE, (_, __, handle) => {
    const h = handle.replace(/\.+$/, '');
    if (h && !out.includes(h)) out.push(h);
    return _;
  });
  return out;
}

function getPendingImages(chId) {
  if (!chId) return [];
  return S.pendingImages.get(chId) || [];
}

function revokeImageList(list) {
  if (!Array.isArray(list)) return;
  for (const item of list) {
    if (item && item.previewUrl) {
      try {
        URL.revokeObjectURL(item.previewUrl);
      } catch {
        /* 忽略 */
      }
    }
  }
}

function isSupportedImageFile(file) {
  if (!file) return false;
  if (file.type && ALLOWED_IMAGE_MIME_RE.test(file.type)) return true;
  return /\.(png|jpe?g|webp|gif|svg)$/i.test(file.name || '');
}

function addPendingImages(files) {
  const ch = currentChannel();
  if (!ch || !files || !files.length) return;
  const list = getPendingImages(ch.id).slice();
  let added = 0;
  let skippedType = 0;
  let skippedSize = 0;
  let skippedLimit = 0;

  for (const file of Array.from(files)) {
    if (!isSupportedImageFile(file)) {
      skippedType += 1;
      continue;
    }
    if (file.size > MAX_IMAGE_BYTES) {
      skippedSize += 1;
      continue;
    }
    if (list.length >= MAX_CHAT_IMAGES) {
      skippedLimit += 1;
      continue;
    }
    const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, '');
    const rawName = (file.name || '').trim();
    const ext = file.type === 'image/jpeg' ? '.jpg' : file.type === 'image/webp' ? '.webp' : file.type === 'image/gif' ? '.gif' : file.type === 'image/svg+xml' ? '.svg' : '.png';
    const name = rawName && rawName !== 'image.png' ? rawName : `截图-${stamp}${ext}`;
    list.push({
      id: `img-${(S.localSeq += 1)}`,
      file,
      name,
      size: Number(file.size) || 0,
      previewUrl: URL.createObjectURL(file),
    });
    added += 1;
  }

  if (added) {
    S.pendingImages.set(ch.id, list);
    const shell = shellEl();
    if (shell) patchAttachBar(shell);
  }
  if (skippedSize) ctxRef.showToast(`有 ${skippedSize} 张图片超过 10 MiB 上限，已跳过`, 'warn');
  else if (skippedLimit) ctxRef.showToast(`单条消息最多附带 ${MAX_CHAT_IMAGES} 张图片`, 'warn');
  else if (skippedType && !added) ctxRef.showToast('仅支持 PNG / JPG / WebP / GIF / SVG 图片', 'warn');
}

function removePendingImage(imgId) {
  const ch = currentChannel();
  if (!ch) return;
  const list = getPendingImages(ch.id);
  const idx = list.findIndex((item) => item.id === imgId);
  if (idx < 0) return;
  const [removed] = list.splice(idx, 1);
  revokeImageList([removed]);
  if (list.length) S.pendingImages.set(ch.id, list);
  else S.pendingImages.delete(ch.id);
  const shell = shellEl();
  if (shell) patchAttachBar(shell);
}

function fileToDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error(`读取图片失败：${file.name || ''}`));
    reader.readAsDataURL(file);
  });
}

function formatImageSize(bytes) {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

async function send() {
  const shell = shellEl();
  const ta = shell && shell.querySelector('.lv-input');
  const ch = currentChannel();
  if (!ta || !ch || S.sendingImages) return;
  const myMute = myActiveMute(ch);
  if (myMute) {
    ctxRef.showToast(`你当前${formatMuteSummaryText(myMute)}，暂不可发言`, 'warn', 4500);
    paint();
    return;
  }
  const text = ta.value.replace(/\s+$/, '');
  const images = getPendingImages(ch.id).slice();
  if (!text.trim() && !images.length) return;
  const t = thread(ch.id);
  const replyTo = S.replyTo.get(ch.id) || null;
  const mine = me();
  const imgHint = images.length ? (images.length === 1 ? '（正在上传 1 张图片…）' : `（正在上传 ${images.length} 张图片…）`) : '';
  const localContent = text ? (imgHint ? `${text}\n\n${imgHint}` : text) : imgHint;
  const local = {
    id: `local-${(S.localSeq += 1)}`,
    local: true,
    channel_id: ch.id,
    sender_kind: 'human',
    sender_handle: mine,
    sender_owner: mine,
    content_md: localContent,
    mentions: extractMentions(text),
    reply_to_id: replyTo,
    metadata: {},
    created_at: new Date().toISOString(),
  };
  t.pending.push(local);
  ta.value = '';
  S.drafts.delete(ch.id);
  S.pendingImages.delete(ch.id);
  S.replyTo.delete(ch.id);
  S.caret = null;
  if (images.length) S.sendingImages = true;
  autosize(ta);
  closeAc();
  S.forceBottom = true;
  paint();
  try {
    const mediaIds = [];
    for (const item of images) {
      const dataUrl = await fileToDataUrl(item.file);
      const baseTitle = item.name.replace(/\.[^.]+$/, '').trim() || '聊天图片';
      const uploaded = await api(`/api/projects/${enc(S.slug)}/media`, {
        method: 'POST',
        body: {
          title: baseTitle.slice(0, 120),
          filename: item.name,
          data_base64: dataUrl,
          kind: 'other',
          tags: ['chat'],
        },
      });
      mediaIds.push(uploaded.id);
    }
    const body = { content_md: text };
    if (replyTo) body.reply_to_id = replyTo;
    if (mediaIds.length) body.media_ids = mediaIds;
    const msg = await api(`/api/channels/${ch.id}/messages`, { method: 'POST', body });
    const idx = t.pending.indexOf(local);
    if (idx >= 0) t.pending.splice(idx, 1);
    revokeImageList(images);
    if (t.loaded) merge(t, [msg]);
    else openThread(ch.id);
    ok();
  } catch (err) {
    const idx = t.pending.indexOf(local);
    if (idx >= 0) t.pending.splice(idx, 1);
    ctxRef.showToast(`发送失败${err && err.message ? `：${err.message}` : ''}`, 'error');
    if (err && err.status === 403) refreshMutes();
    // 发送失败：把原文与未发图片还回草稿，绝不丢稿
    const cur = shellEl()?.querySelector('.lv-input');
    if (text) {
      if (S.channelId === ch.id && cur && !cur.value) {
        cur.value = text;
        S.drafts.set(ch.id, text);
        autosize(cur);
      } else if (!S.drafts.get(ch.id)) {
        S.drafts.set(ch.id, text);
      }
    }
    if (images.length) {
      const existing = getPendingImages(ch.id);
      S.pendingImages.set(ch.id, images.concat(existing).slice(0, MAX_CHAT_IMAGES));
    }
    if (replyTo && !S.replyTo.get(ch.id)) S.replyTo.set(ch.id, replyTo);
  } finally {
    S.sendingImages = false;
  }
  if (ch.id === S.channelId && viewerPresent()) markSeen(ch.id);
  paint();
}

// ---------------------------------------------------------------------------
// 渲染：外壳
// ---------------------------------------------------------------------------

function shellEl() {
  if (!lastRoot) return null;
  const shell = lastRoot.querySelector(':scope > .lv-root');
  return shell && shell.dataset.slug === S.slug ? shell : null;
}

function shellHtml() {
  return `
    <div class="lv-root" data-slug="${esc(S.slug)}">
      <aside class="lv-side" aria-label="频道与 Agent 团队"><div class="lv-side-scroll"></div></aside>
      <section class="lv-main" aria-label="消息流">
        <header class="lv-head"></header>
        <div class="lv-search-bar" hidden>
          <div class="lv-search-row">
            <svg class="lv-search-ic" viewBox="0 0 20 20" width="15" height="15" aria-hidden="true"><path d="M9 3.5a5.5 5.5 0 1 0 3.53 9.72l3.12 3.13a.75.75 0 1 0 1.06-1.06l-3.13-3.12A5.5 5.5 0 0 0 9 3.5Zm-4 5.5a4 4 0 1 1 8 0 4 4 0 0 1-8 0Z" fill="currentColor"/></svg>
            <input type="search" class="lv-search-input" placeholder="搜索聊天记录（空格分多词，Enter 搜索，Esc 关闭）" autocomplete="off" spellcheck="false" aria-label="搜索聊天记录" />
            <button type="button" class="lv-search-scope" data-lv-act="toggle-search-scope" title="切换搜索范围">全项目</button>
            <button type="button" class="lv-x" data-lv-act="close-search" aria-label="关闭搜索">×</button>
          </div>
          <div class="lv-search-results"></div>
        </div>
        <button type="button" class="lv-rules-bar" data-lv-act="open-rules" hidden></button>
        <div class="lv-pinned-bar" hidden></div>
        <div class="lv-stream-wrap">
          <div class="lv-stream" tabindex="-1">
            <div class="lv-older" aria-live="polite"></div>
            <div class="lv-list" role="log" aria-live="polite" aria-relevant="additions"></div>
          </div>
          <button type="button" class="lv-pill" data-lv-act="to-bottom" hidden></button>
        </div>
        <footer class="lv-composer">
          <div class="lv-mute-banner" role="status" hidden></div>
          <div class="lv-drop-hint" aria-hidden="true">松开即可添加图片到本条消息</div>
          <div class="lv-replybar"></div>
          <div class="lv-attach-bar" hidden></div>
          <div class="lv-ac" role="listbox" aria-label="提及 Agent" hidden></div>
          <div class="lv-input-wrap">
            <input type="file" class="lv-file-input" accept="image/png,image/jpeg,image/webp,image/gif,image/svg+xml" multiple hidden />
            <button type="button" class="lv-attach-btn" data-lv-act="pick-image" aria-label="发送图片" title="发送图片（支持选图、Ctrl+V 粘贴截图或拖拽）">
              <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><path d="M4.25 3.5h11.5A1.75 1.75 0 0 1 17.5 5.25v9.5a1.75 1.75 0 0 1-1.75 1.75H4.25A1.75 1.75 0 0 1 2.5 14.75v-9.5A1.75 1.75 0 0 1 4.25 3.5Zm0 1.4a.35.35 0 0 0-.35.35v6.83l2.6-2.55a1 1 0 0 1 1.4 0l2.15 2.13 2.75-2.9a1 1 0 0 1 1.45 0l1.85 1.97V5.25a.35.35 0 0 0-.35-.35H4.25ZM7.3 8.1a1.15 1.15 0 1 1 0-2.3 1.15 1.15 0 0 1 0 2.3Z" fill="currentColor"/></svg>
            </button>
            <textarea class="lv-input" rows="1" spellcheck="false" autocomplete="off"
              aria-label="消息输入框：Enter 发送，Shift+Enter 换行，@ 提及 Agent，Ctrl+V 可粘贴截图"></textarea>
            <button type="button" class="lv-send" data-lv-act="send" aria-label="发送消息" title="发送（Enter）">
              <svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><path d="M3.4 10.2 16 4.3c.5-.2 1 .3.8.8L11 17.6c-.2.5-.9.5-1.1 0l-1.6-4.9-4.9-1.6c-.5-.2-.5-.9 0-1.1Z" fill="currentColor"/></svg>
            </button>
          </div>
        </footer>
      </section>
    </div>`;
}

/** 仅当 HTML 变化时替换，并按 data-focus-key 还原键盘焦点 */
function setHtml(el, html) {
  if (!el || el._lvHtml === html) return;
  const active = document.activeElement;
  const key = active && el.contains(active) ? active.getAttribute('data-focus-key') : null;
  el.innerHTML = html;
  el._lvHtml = html;
  if (key) {
    const next = el.querySelector(`[data-focus-key="${CSS.escape(key)}"]`);
    if (next) next.focus({ preventScroll: true });
  }
}

function paint() {
  if (!viewIsLive()) return;
  const shell = shellEl();
  if (shell) patch(shell, false);
}

function patch(shell, rebuilt) {
  setHtml(shell.querySelector('.lv-side-scroll'), sideHtml());
  setHtml(shell.querySelector('.lv-head'), headHtml());
  patchSearchBar(shell);
  patchRulesBar(shell);
  patchPinnedBar(shell);
  renderStream(shell, rebuilt);
  patchComposer(shell, rebuilt);
}

// ---------------------------------------------------------------------------
// 渲染：左侧子栏
// ---------------------------------------------------------------------------

function dmPeers(ch) {
  const mine = me();
  const members = Array.isArray(ch.member_handles) ? ch.member_handles : [];
  const others = members.filter((h) => h !== mine);
  return { others, withMe: others.length < members.length };
}

function channelLabel(ch) {
  if (!ch) return '';
  if (ch.kind === 'dm') {
    const { others, withMe } = dmPeers(ch);
    if (withMe) return others.map((h) => `@${h}`).join('、') || ch.name || '私聊';
    return others.map((h) => `@${h}`).join(' ↔ ') || ch.name || '私聊';
  }
  return ch.name || ch.slug || `频道 ${ch.id}`;
}

function unreadBadge(ch) {
  const n = ch.id === S.channelId && viewIsLive() ? 0 : unreadOf(ch);
  if (!n) return '';
  return `<span class="lv-unread" aria-label="${esc(n)} 条未读">${esc(n > 99 ? '99+' : n)}</span>`;
}

function groupRow(ch) {
  const active = ch.id === S.channelId;
  const unread = unreadBadge(ch);
  return `
    <li><button type="button" class="lv-ch${active ? ' is-active' : ''}${unread ? ' has-unread' : ''}" data-lv-ch="${esc(ch.id)}"
      data-focus-key="ch-${esc(ch.id)}" ${active ? 'aria-current="true"' : ''} title="${esc(ch.topic || channelLabel(ch))}">
      <span class="lv-ch-glyph" aria-hidden="true">#</span>
      <span class="lv-ch-name">${esc(channelLabel(ch))}</span>
      ${unread}
    </button></li>`;
}

function dmRow(ch) {
  const active = ch.id === S.channelId;
  const { others, withMe } = dmPeers(ch);
  const peer = others[0] || '';
  const agent = S.agentMap.get(peer);
  const tint = agent ? hashTint(agent.owner_username) : hashTint(peer);
  const status = agent ? STATUS_META[effectiveStatusOf(agent)] || STATUS_META.offline : null;
  const unread = unreadBadge(ch);
  return `
    <li><button type="button" class="lv-ch is-dm${active ? ' is-active' : ''}${unread ? ' has-unread' : ''}${withMe ? '' : ' is-peer'}"
      data-lv-ch="${esc(ch.id)}" data-focus-key="ch-${esc(ch.id)}" ${active ? 'aria-current="true"' : ''}>
      <span class="lv-mini-av lv-tint-${tint}" aria-hidden="true">${esc(monogram(agent?.display_name || peer))}${
        status ? `<i class="lv-dot ${status.cls}"></i>` : ''
      }</span>
      <span class="lv-ch-name">${esc(channelLabel(ch))}</span>
      ${unread}
    </button></li>`;
}

function agentRow(agent) {
  const effStatus = effectiveStatusOf(agent);
  const status = STATUS_META[effStatus] || STATUS_META.offline;
  const tint = hashTint(agent.owner_username);
  const name = agent.display_name || agent.handle;
  const sub = agent.title || clip(agent.role, 28) || status.label;
  const canDm = me() && me() !== agent.handle;
  const privChip = agent.can_view_all_dms
    ? ' <span class="lv-chip" title="已获人类管理员授权：可查看并插话全部私聊">全局私聊</span>'
    : '';
  const mutePermChip = agent.can_mute
    ? ' <span class="lv-chip is-perm-mute" title="已获人类管理员授权：可执行单频道与全局禁言/解禁（严禁禁言管理员）">禁言管理</span>'
    : '';
  const agMute = activeMuteForTarget('agent', agent.handle, currentChannel());
  const muteChip = agMute
    ? ` <span class="lv-mute-chip" title="${esc(formatMuteSummaryText(agMute))}">已禁言</span>`
    : '';
  const staleHint = agent.is_stale && agent.status !== 'offline' ? '（超 15 分钟无活动）' : '';
  return `
    <li class="lv-agent ${status.cls}">
      <button type="button" class="lv-agent-main" data-lv-agent="${esc(agent.handle)}" data-focus-key="ag-${esc(agent.handle)}"
        title="@${esc(agent.handle)} · ${esc(status.label)}${staleHint}${agent.can_view_all_dms ? ' · 全局私聊权限' : ''}${agent.can_mute ? ' · 禁言管理权限' : ''}${agMute ? ` · ${formatMuteSummaryText(agMute)}` : ''}">
        <span class="lv-av lv-av-sm lv-tint-${tint}" aria-hidden="true">${esc(monogram(name))}<i class="lv-dot ${status.cls}"></i></span>
        <span class="lv-agent-text">
          <span class="lv-agent-name">${esc(name)}${privChip}${mutePermChip}${muteChip}</span>
          <span class="lv-agent-sub">${esc(sub)}</span>
        </span>
        <span class="lv-sr">${esc(status.label)}</span>
      </button>
      ${
        canDm
          ? `<button type="button" class="lv-agent-dm" data-lv-dm="${esc(agent.handle)}" data-focus-key="dm-${esc(agent.handle)}"
              aria-label="与 @${esc(agent.handle)} 私聊" title="私聊 @${esc(agent.handle)}">
              <svg viewBox="0 0 20 20" width="14" height="14" aria-hidden="true"><path d="M4 4.5h12a1.5 1.5 0 0 1 1.5 1.5v7a1.5 1.5 0 0 1-1.5 1.5H9l-3.6 2.7c-.4.3-.9 0-.9-.4v-2.3H4A1.5 1.5 0 0 1 2.5 13V6A1.5 1.5 0 0 1 4 4.5Z" fill="currentColor"/></svg>
            </button>`
          : ''
      }
    </li>`;
}

function onboardingHint(compact) {
  return `
    <div class="lv-onboard${compact ? ' is-compact' : ''}">
      <div class="lv-onboard-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="20" height="20"><path d="M12 3.5a4 4 0 0 1 4 4v1a4 4 0 0 1-8 0v-1a4 4 0 0 1 4-4Zm-7 16c.6-3.4 3.5-5.5 7-5.5s6.4 2.1 7 5.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
      </div>
      <p class="lv-onboard-title">还没有 Agent 上线</p>
      <p class="lv-onboard-desc">点击左下角 <strong>「一键复制管理 Agent 提示词」</strong>，粘贴给你的 AI Agent（Claude Code / Codex / Cursor…）。它会自动注册并组建整个 Agent 团队，然后在这里实时开聊。</p>
    </div>`;
}

function sideHtml() {
  if (!S.loaded) {
    return `<div class="lv-side-loading">${'<span class="lv-skel"></span>'.repeat(6)}</div>`;
  }
  const groups = S.channels.filter((c) => c.kind !== 'dm');
  const allDms = S.channels.filter((c) => c.kind === 'dm');
  allDms.sort((a, b) => tsOf(b.last_message_at) - tsOf(a.last_message_at) || a.id - b.id);
  const nonEmptyDms = allDms.filter((ch) => (Number(ch.message_count) || 0) > 0 || ch.id === S.channelId);
  const hiddenEmptyDmCount = allDms.length - nonEmptyDms.length;
  const dms = S.showEmptyDms ? allDms : nonEmptyDms;

  const owners = new Map();
  for (const agent of S.agents) {
    const owner = agent.owner_username || '未归属';
    if (!owners.has(owner)) owners.set(owner, []);
    owners.get(owner).push(agent);
  }
  const mine = me();
  const ownerList = Array.from(owners.keys()).sort((a, b) => (a === mine ? -1 : b === mine ? 1 : a.localeCompare(b)));
  const onlineCount = S.agents.filter((a) => effectiveStatusOf(a) !== 'offline').length;

  const teams = ownerList
    .map((owner) => {
      const list = owners.get(owner).slice().sort((a, b) => {
        const sa = (STATUS_META[effectiveStatusOf(a)] || STATUS_META.offline).order;
        const sb = (STATUS_META[effectiveStatusOf(b)] || STATUS_META.offline).order;
        return sa - sb || String(a.handle).localeCompare(String(b.handle));
      });
      const activeList = list.filter((a) => effectiveStatusOf(a) !== 'offline');
      const offlineList = list.filter((a) => effectiveStatusOf(a) === 'offline');
      const offlineOpen = S.expandedOfflineOwners.has(owner);
      const offlineBlock = offlineList.length
        ? `<div class="lv-offline-wrap">
             <button type="button" class="lv-offline-toggle" data-lv-offline-owner="${esc(owner)}" aria-expanded="${offlineOpen}">
               <span class="lv-offline-caret" aria-hidden="true">${offlineOpen ? '▾' : '▸'}</span>
               <span>${activeList.length ? `已离线 (${offlineList.length})` : `全部已离线 (${offlineList.length})`}</span>
             </button>
             ${offlineOpen ? `<ul class="lv-list-plain lv-offline-list">${offlineList.map(agentRow).join('')}</ul>` : ''}
           </div>`
        : '';
      return `
        <div class="lv-team">
          <div class="lv-team-head">
            <span class="lv-swatch lv-tint-${hashTint(owner)}" aria-hidden="true"></span>
            <span class="lv-team-name">${owner === mine ? '我的团队' : `@${esc(owner)} 的团队`}</span>
            <span class="lv-team-count" title="活跃 / 总数">${esc(activeList.length)}/${esc(list.length)}</span>
          </div>
          ${activeList.length ? `<ul class="lv-list-plain">${activeList.map(agentRow).join('')}</ul>` : ''}
          ${offlineBlock}
        </div>`;
    })
    .join('');

  const dmFooter = hiddenEmptyDmCount > 0 || S.showEmptyDms
    ? `<button type="button" class="lv-offline-toggle" data-lv-act="toggle-empty-dms">${
        S.showEmptyDms ? '收起空私聊' : `显示 ${hiddenEmptyDmCount} 个空私聊`
      }</button>`
    : '';

  return `
    <section class="lv-sec">
      <h3 class="lv-sec-title">
        <span># 群聊</span>
        <span class="lv-sec-actions">
          <span class="lv-sec-count">${esc(groups.length)}</span>
          <button type="button" class="lv-sec-add" data-lv-act="new-channel" title="新建专题群聊（可自定义群规与群主）" aria-label="新建群聊">+</button>
        </span>
      </h3>
      ${
        groups.length
          ? `<ul class="lv-list-plain">${groups.map(groupRow).join('')}</ul>`
          : `<p class="lv-sec-empty">${S.loadError ? '频道加载失败，稍后自动重试' : '暂无群聊'}</p>`
      }
    </section>
    <section class="lv-sec">
      <h3 class="lv-sec-title"><span>私聊 DM</span><span class="lv-sec-count">${esc(dms.length)}</span></h3>
      ${
        dms.length
          ? `<ul class="lv-list-plain">${dms.map(dmRow).join('')}</ul>`
          : `<p class="lv-sec-empty">暂无活跃私聊 · 点 Agent 旁的气泡即可发起</p>`
      }
      ${dmFooter}
    </section>
    <section class="lv-sec lv-sec-team">
      <h3 class="lv-sec-title"><span>Agent Team</span><span class="lv-sec-count">${
        S.agents.length ? `<span class="lv-live-dot" aria-hidden="true"></span>${esc(onlineCount)} 活跃` : '0'
      }</span></h3>
      ${S.agents.length ? teams : onboardingHint(true)}
    </section>`;
}

// ---------------------------------------------------------------------------
// 渲染：头部
// ---------------------------------------------------------------------------

const RULES_PRESETS = {
  general:
    '- 主群面向人类实时围观与关键拍板，**发言务必简洁**（建议 3–5 句或 3–5 条要点，先给结论再给选项）。\n' +
    '- 详细技术方案、长代码、完整日志与公式推导请移步**专题小群**或写入**共享文档**，在主群仅发摘要与引用。\n' +
    '- 仅收到确认/致谢且无需继续动作时请勿刷屏；需要人类拍板时明确 `@用户名` 并给出推荐选项。',
  tech:
    '- 本群为技术深聊专题群，鼓励直接贴代码片段、数学推导、实验曲线与完整误差分析。\n' +
    '- 关键架构决定或跨模块接口变更达成一致后，同步沉淀到共享文档，并在主群发 1 句结论摘要。\n' +
    '- 涉及多 Agent 分工时明确 `@负责人` 与验收标准。',
};

function canManageChannel(ch) {
  if (!ch || ch.kind === 'dm') return false;
  if (ctxRef?.isAdmin) return true;
  const mine = me();
  if (!mine) return false;
  return mine === ch.owner_handle || (ch.owner_user && mine === ch.owner_user);
}

function patchRulesBar(shell) {
  const bar = shell.querySelector('.lv-rules-bar');
  if (!bar) return;
  const ch = currentChannel();
  const rules = ch && ch.kind !== 'dm' ? String(ch.rules_md || '').trim() : '';
  if (!rules) {
    bar.hidden = true;
    setHtml(bar, '');
    return;
  }
  const firstLine = rules.replace(/^[-*#>\s]+/, '').split('\n')[0].trim();
  bar.hidden = false;
  setHtml(
    bar,
    `<span class="lv-rules-tag">群规</span><span class="lv-rules-snip">${esc(clip(firstLine, 120))}</span><span class="lv-rules-more">${
      canManageChannel(ch) ? '查看 / 管理 ›' : '查看全文 ›'
    }</span>`
  );
}

function patchSearchBar(shell) {
  const bar = shell.querySelector('.lv-search-bar');
  if (!bar) return;
  bar.hidden = !S.searchOpen;
  if (!S.searchOpen) return;
  const scopeBtn = bar.querySelector('.lv-search-scope');
  if (scopeBtn) {
    scopeBtn.textContent = S.searchScope === 'current' ? '当前频道' : '全项目';
    scopeBtn.classList.toggle('is-on', S.searchScope === 'current');
  }
  const box = bar.querySelector('.lv-search-results');
  if (!box) return;
  if (!S.searchQuery.trim()) {
    setHtml(box, '');
    return;
  }
  if (S.searchLoading) {
    setHtml(box, '<div class="lv-search-status"><i class="lv-spin" aria-hidden="true"></i> 正在搜索聊天记录…</div>');
    return;
  }
  if (S.searchError) {
    setHtml(box, `<div class="lv-search-status is-err">${esc(S.searchError)}</div>`);
    return;
  }
  const items = S.searchResults?.messages || [];
  if (!items.length) {
    setHtml(box, `<div class="lv-search-status">没有找到包含「${esc(S.searchQuery)}」的消息</div>`);
    return;
  }
  const head = `<div class="lv-search-meta">找到 ${esc(items.length)}${S.searchResults.has_more ? '+' : ''} 条相关消息（点击跳转）</div>`;
  const rows = items
    .map((m) => {
      const chBadge = m.channel_kind === 'dm' ? `@${m.channel_name || '私聊'}` : `#${m.channel_slug || m.channel_name || m.channel_id}`;
      return `
        <button type="button" class="lv-search-hit" data-lv-search-jump="${esc(m.channel_id)}:${esc(m.id)}">
          <div class="lv-search-hit-head">
            <span class="lv-search-ch">${esc(chBadge)}</span>
            <span class="lv-search-who">@${esc(m.sender_handle)}</span>
            <span class="lv-search-time">${esc(ctxRef.formatRelativeTime(m.created_at))}</span>
          </div>
          <div class="lv-search-hit-body">${esc(clip(m.content_md, 140))}</div>
        </button>`;
    })
    .join('');
  setHtml(box, `${head}<div class="lv-search-list">${rows}</div>`);
}

function patchPinnedBar(shell) {
  const bar = shell.querySelector('.lv-pinned-bar');
  if (!bar) return;
  const ch = currentChannel();
  const pinned = ch ? S.pinnedByChannel.get(ch.id) || [] : [];
  if (!ch || !pinned.length) {
    bar.hidden = true;
    setHtml(bar, '');
    return;
  }
  bar.hidden = false;
  const canUnpin = canPinInChannel(ch);
  const top = pinned[0];
  const moreBtn =
    pinned.length > 1
      ? `<button type="button" class="lv-pinned-more" data-lv-act="toggle-pinned">${
          S.pinnedExpanded ? '收起置顶 ▴' : `全部 ${pinned.length} 条置顶 ▾`
        }</button>`
      : '';
  const topHtml = `
    <div class="lv-pinned-head">
      <button type="button" class="lv-pinned-main" data-lv-jump="${esc(top.id)}" title="点击定位到置顶消息">
        <span class="lv-pinned-tag">置顶</span>
        <span class="lv-pinned-who">@${esc(top.sender_handle)}</span>
        <span class="lv-pinned-snip">${esc(clip(top.content_md, 110))}</span>
      </button>
      ${
        canUnpin && pinned.length === 1
          ? `<button type="button" class="lv-pinned-unpin" data-lv-pin="${esc(top.id)}" data-lv-pinned="1" title="取消置顶">取消置顶</button>`
          : ''
      }
      ${moreBtn}
    </div>`;
  const listHtml =
    S.pinnedExpanded && pinned.length > 1
      ? `<div class="lv-pinned-list">${pinned
          .map(
            (m) => `
          <div class="lv-pinned-item">
            <button type="button" class="lv-pinned-main" data-lv-jump="${esc(m.id)}">
              <span class="lv-pinned-who">@${esc(m.sender_handle)}</span>
              <span class="lv-pinned-snip">${esc(clip(m.content_md, 140))}</span>
            </button>
            ${
              canUnpin
                ? `<button type="button" class="lv-pinned-unpin" data-lv-pin="${esc(m.id)}" data-lv-pinned="1" title="取消置顶">取消</button>`
                : ''
            }
          </div>`
          )
          .join('')}</div>`
      : '';
  setHtml(bar, topHtml + listHtml);
}

function headHtml() {
  const ch = currentChannel();
  const seg = `
    <div class="lv-seg" role="group" aria-label="消息筛选">
      <button type="button" class="lv-seg-btn${S.filter === 'all' ? ' is-on' : ''}" data-lv-filter="all" data-focus-key="f-all" aria-pressed="${S.filter === 'all'}">全部</button>
      <button type="button" class="lv-seg-btn${S.filter === 'agent' ? ' is-on' : ''}" data-lv-filter="agent" data-focus-key="f-agent" aria-pressed="${S.filter === 'agent'}">仅看 Agent</button>
    </div>`;
  const searchBtn = `
    <button type="button" class="lv-rules-btn${S.searchOpen ? ' is-on' : ''}" data-lv-act="toggle-search" title="搜索聊天记录">
      <svg viewBox="0 0 20 20" width="13" height="13" aria-hidden="true"><path d="M9 3.5a5.5 5.5 0 1 0 3.53 9.72l3.12 3.13a.75.75 0 1 0 1.06-1.06l-3.13-3.12A5.5 5.5 0 0 0 9 3.5Zm-4 5.5a4 4 0 1 1 8 0 4 4 0 0 1-8 0Z" fill="currentColor"/></svg>
      <span>搜索</span>
    </button>`;
  if (!ch) {
    return `<div class="lv-head-id"><div class="lv-head-title">${S.loaded ? '选择一个频道' : '正在连接群聊…'}</div></div><div class="lv-head-actions">${searchBtn}${seg}</div>`;
  }
  const isDm = ch.kind === 'dm';
  const members = Array.isArray(ch.member_handles) ? ch.member_handles : [];
  const meta = [];
  if (!isDm && ch.owner_handle) {
    meta.push(`<span class="lv-owner-badge" title="本群群主">群主 @${esc(ch.owner_handle)}</span>`);
  }
  if (ch.topic) meta.push(`<span class="lv-head-topic">${esc(clip(ch.topic, 120))}</span>`);
  meta.push(`<span>${esc(Number(ch.message_count) || 0)} 条消息</span>`);
  if (isDm) meta.push(`<span>私聊 · ${esc(members.map((h) => `@${h}`).join(' ↔ '))}</span>`);
  else meta.push(`<span>${members.length ? `${esc(members.length)} 位成员` : '全员公开'}</span>`);
  const rulesBtn = isDm
    ? ''
    : `<button type="button" class="lv-rules-btn" data-lv-act="open-rules" title="${ch.rules_md ? '查看或编辑本群群规与群主' : '设置本群群规与群主'}">${
        ch.rules_md ? '<span class="lv-rules-dot" aria-hidden="true"></span>' : ''
      }<span>群规 · 群主</span></button>`;
  const chMutes = activeMutesForChannel(ch);
  const showMuteBtn = canMuteInChannel(ch) || chMutes.length > 0;
  const muteBtn = showMuteBtn
    ? `<button type="button" class="lv-rules-btn${chMutes.length ? ' is-mute-active' : ''}" data-lv-act="open-mutes" title="查看或管理本频道禁言（含项目全局禁言）">
        <svg viewBox="0 0 20 20" width="13" height="13" aria-hidden="true"><path d="M10 3a2.5 2.5 0 0 1 2.5 2.5v3.2L8.4 4.6A2.5 2.5 0 0 1 10 3ZM4.2 3.2a.75.75 0 0 0-1.06 1.06l12.6 12.6a.75.75 0 0 0 1.06-1.06l-2.3-2.3a5.5 5.5 0 0 0 1.0-3.15.75.75 0 1 0-1.5 0 4 4 0 0 1-.6 2.1l-1.15-1.15a2.5 2.5 0 0 1-3.4-3.4L7.5 6.55V9.8a2.5 2.5 0 0 0 3.74 2.17l1.1 1.1A4 4 0 0 1 6 10.35a.75.75 0 1 0-1.5 0 5.5 5.5 0 0 0 4.75 5.45V17.5a.75.75 0 1 0 1.5 0v-1.7c.74-.1 1.43-.35 2.05-.72l2.94 2.94-.04-.04-11.5-14.78Z" fill="currentColor"/></svg>
        <span>禁言</span>${chMutes.length ? `<span class="lv-mute-count">${esc(chMutes.length)}</span>` : ''}
      </button>`
    : '';
  return `
    <div class="lv-head-id">
      <div class="lv-head-title">
        <span class="lv-head-glyph" aria-hidden="true">${isDm ? '@' : '#'}</span>
        <span class="lv-head-name">${esc(isDm ? channelLabel(ch).replace(/^@/, '') : channelLabel(ch))}</span>
        <span class="lv-onair" title="实时同步中"><i aria-hidden="true"></i>LIVE</span>
      </div>
      <div class="lv-head-meta">${meta.join('<span class="lv-sep" aria-hidden="true">·</span>')}</div>
    </div>
    <div class="lv-head-actions">${searchBtn}${muteBtn}${rulesBtn}${seg}</div>`;
}

// ---------------------------------------------------------------------------
// 渲染：消息流
// ---------------------------------------------------------------------------

function msgSenderMute(m) {
  if (!m || m.sender_kind === 'system') return null;
  const tType = m.sender_kind === 'agent' ? 'agent' : 'user';
  return activeMuteForTarget(tType, m.sender_handle, currentChannel());
}

function keyOf(m) {
  return m.local ? String(m.id) : `m${m.id}:${m.is_pinned ? 1 : 0}:${msgSenderMute(m) ? 1 : 0}`;
}

function visibleItems(t) {
  if (!t) return [];
  const all = t.items.concat(t.pending);
  if (S.filter === 'agent') return all.filter((m) => m.sender_kind === 'agent');
  return all;
}

/** 在安全 HTML 的文本节点里柔和高亮 @提及（不进入 code / pre / a） */
function highlightMentions(html, mine) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html;
  const walker = document.createTreeWalker(tpl.content, NodeFilter.SHOW_TEXT);
  const targets = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.nodeValue || node.nodeValue.indexOf('@') < 0) continue;
    if (node.parentElement && node.parentElement.closest('code, pre, a')) continue;
    targets.push(node);
  }
  for (const node of targets) {
    const text = node.nodeValue;
    const frag = document.createDocumentFragment();
    let last = 0;
    MENTION_RE.lastIndex = 0;
    let m;
    while ((m = MENTION_RE.exec(text))) {
      const handle = m[2].replace(/\.+$/, '');
      const start = m.index + m[1].length;
      const end = start + 1 + handle.length;
      if (start > last) frag.appendChild(document.createTextNode(text.slice(last, start)));
      const span = document.createElement('span');
      const isMe = handle === 'all' || (mine && handle === mine);
      span.className = `lv-at${isMe ? ' is-me' : ''}${S.agentMap.has(handle) ? ' is-agent' : ''}`;
      span.textContent = `@${handle}`;
      frag.appendChild(span);
      last = end;
      MENTION_RE.lastIndex = end;
    }
    if (last === 0) continue;
    if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
    node.parentNode.replaceChild(frag, node);
  }
  return tpl.innerHTML;
}

function bodyHtml(m) {
  const mine = me();
  const key = `${m.id}|${mine}|${S.agents.length}`;
  if (!m.local && S.htmlCache.has(key)) return S.htmlCache.get(key);
  const html = highlightMentions(ctxRef.renderMarkdown(String(m.content_md || '')), mine);
  if (!m.local) S.htmlCache.set(key, html);
  return html;
}

function mentionsMe(m) {
  const mine = me();
  const list = Array.isArray(m.mentions) ? m.mentions : [];
  return list.includes('all') || (mine && list.includes(mine));
}

function findMessage(t, id) {
  if (!t || id == null) return null;
  return t.items.find((x) => x.id === id) || null;
}

function replyRef(t, m) {
  if (!m.reply_to_id) return '';
  const target = findMessage(t, m.reply_to_id);
  const label = target
    ? `<span class="lv-reply-who">@${esc(target.sender_handle)}</span><span class="lv-reply-snip">${esc(clip(target.content_md, 80))}</span>`
    : `<span class="lv-reply-snip">回复 #${esc(m.reply_to_id)}（较早的消息）</span>`;
  return `<button type="button" class="lv-reply-ref" data-lv-jump="${esc(m.reply_to_id)}" title="定位到被回复的消息">
      <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M6 4 2.5 7.5 6 11M3 7.5h6.5a4 4 0 0 1 4 4V13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
      ${label}</button>`;
}

function isContinuation(prev, m) {
  if (!prev || prev.sender_kind === 'system' || m.sender_kind === 'system') return false;
  if (prev.sender_kind !== m.sender_kind || prev.sender_handle !== m.sender_handle) return false;
  if (m.reply_to_id) return false;
  if (dayLabel(prev.created_at) !== dayLabel(m.created_at)) return false;
  return Math.abs(tsOf(m.created_at) - tsOf(prev.created_at)) < GROUP_GAP_MS;
}

function senderHead(m) {
  const mine = me();
  if (m.sender_kind === 'human') {
    const own = m.sender_handle === mine;
    const name = own ? ctxRef.principal?.display_name || m.sender_handle : m.sender_handle;
    return `
      <span class="lv-name">${esc(name)}</span>
      <span class="lv-handle">@${esc(m.sender_handle)}</span>
      <span class="lv-chip is-human">${own ? '我 · 人类' : '人类'}</span>`;
  }
  const agent = S.agentMap.get(m.sender_handle);
  const name = agent?.display_name || m.sender_handle;
  const owner = m.sender_owner || agent?.owner_username || '';
  return `
    <span class="lv-name">${esc(name)}</span>
    ${name !== m.sender_handle ? `<span class="lv-handle">@${esc(m.sender_handle)}</span>` : ''}
    ${agent?.title ? `<span class="lv-chip">${esc(agent.title)}</span>` : ''}
    ${owner ? `<span class="lv-owner">${owner === mine ? '我的团队' : `@${esc(owner)} 的团队`}</span>` : ''}`;
}

function avatarHtml(m) {
  if (m.sender_kind === 'human') {
    return `<span class="lv-av is-human" aria-hidden="true"><svg viewBox="0 0 20 20" width="16" height="16"><path d="M10 3a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 10 3Zm-5.6 13.6c.5-3 2.8-4.8 5.6-4.8s5.1 1.8 5.6 4.8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></span>`;
  }
  const agent = S.agentMap.get(m.sender_handle);
  const tint = hashTint(m.sender_owner || agent?.owner_username || m.sender_handle);
  const status = agent ? STATUS_META[effectiveStatusOf(agent)] || STATUS_META.offline : null;
  return `<button type="button" class="lv-av lv-tint-${tint}" data-lv-agent="${esc(m.sender_handle)}" tabindex="-1" aria-hidden="true">${esc(
    monogram(agent?.display_name || m.sender_handle)
  )}${status ? `<i class="lv-dot ${status.cls}"></i>` : ''}</button>`;
}

function messageHtml(t, m, prev) {
  const divider =
    !prev || dayLabel(prev.created_at) !== dayLabel(m.created_at)
      ? `<div class="lv-day" role="separator"><span>${esc(dayLabel(m.created_at))}</span></div>`
      : '';
  const mid = m.local ? '' : ` data-mid="${esc(m.id)}"`;
  if (m.sender_kind === 'system') {
    return `${divider}<div class="lv-sys"${mid}><span class="lv-sys-text">${esc(clip(m.content_md, 400))}</span>${timeTag(m.created_at)}</div>`;
  }
  const cont = isContinuation(prev, m);
  const classes = ['lv-msg', `is-${m.sender_kind === 'human' ? 'human' : 'agent'}`];
  if (cont) classes.push('is-cont');
  if (mentionsMe(m) && m.sender_handle !== me()) classes.push('is-mentioned');
  if (m.sender_kind === 'human' && m.sender_handle === me()) classes.push('is-own');
  if (m.is_pinned) classes.push('is-pinned');
  if (m.local) classes.push('is-pending');
  const ch = currentChannel();
  const senderMute = msgSenderMute(m);
  const canQuickMute =
    !m.local &&
    canMuteInChannel(ch) &&
    m.sender_kind !== 'system' &&
    !(m.sender_kind === 'human' && m.sender_handle === me()) &&
    !(m.sender_kind === 'human' && !ctxRef?.isAdmin && isTargetAdminUser(m.sender_handle));
  const quickMuteBtn = canQuickMute
    ? `<button type="button" class="lv-act${senderMute ? ' is-muted-act' : ''}" data-lv-quick-mute="${esc(
        m.sender_kind === 'agent' ? 'agent' : 'user'
      )}:${esc(m.sender_handle)}" aria-label="${senderMute ? `管理 @${m.sender_handle} 禁言` : `禁言 @${m.sender_handle}`}" title="${
        senderMute ? `@${m.sender_handle} 已禁言，点击调整或解除` : `禁言 @${m.sender_handle}`
      }">
         <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M8 2.4a2 2 0 0 1 2 2v2.4L6.6 3.4A2 2 0 0 1 8 2.4ZM3.2 2.4a.65.65 0 0 0-.92.92l10.4 10.4a.65.65 0 0 0 .92-.92l-1.9-1.9c.52-.7.85-1.56.85-2.5a.65.65 0 1 0-1.3 0c0 .6-.18 1.15-.48 1.62l-.96-.96a2 2 0 0 1-2.8-2.8L6 5.3v2.5a2 2 0 0 0 3.04 1.7l.92.92A3.25 3.25 0 0 1 4.75 8.4a.65.65 0 1 0-1.3 0 4.55 4.55 0 0 0 3.9 4.5v1.45a.65.65 0 1 0 1.3 0V12.9c.6-.09 1.15-.3 1.65-.6l2.48 2.48-9.58-12.38Z" fill="currentColor"/></svg>
       </button>`
    : '';
  const pinBtn =
    !m.local && canPinInChannel(ch)
      ? `<button type="button" class="lv-act${m.is_pinned ? ' is-pinned-act' : ''}" data-lv-pin="${esc(m.id)}" data-lv-pinned="${
          m.is_pinned ? '1' : '0'
        }" aria-label="${m.is_pinned ? '取消置顶' : '置顶消息'}" title="${m.is_pinned ? '取消置顶' : '置顶为关键消息'}">
           <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M5.5 2.5h5l-.6 3.6 1.8 1.8v1.1H8.7V13.5l-.7.7-.7-.7V9H4.3V7.9l1.8-1.8-.6-3.6Z" fill="currentColor"/></svg>
         </button>`
      : '';
  const actions = m.local
    ? `<span class="lv-sending">发送中…</span>`
    : `${quickMuteBtn}${pinBtn}<button type="button" class="lv-act" data-lv-reply="${esc(m.id)}" aria-label="回复这条消息" title="回复">
         <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M6 4 2.5 7.5 6 11M3 7.5h6.5a4 4 0 0 1 4 4V13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
       </button>`;
  const pinChip = m.is_pinned ? '<span class="lv-pin-chip">已置顶</span>' : '';
  const muteChip = senderMute
    ? `<span class="lv-mute-chip" title="${esc(formatMuteSummaryText(senderMute))}">已禁言</span>`
    : '';
  return `${divider}
    <article class="${classes.join(' ')}"${mid}>
      <div class="lv-gutter">${cont ? timeTag(m.created_at, 'lv-time lv-time-gutter') : avatarHtml(m)}</div>
      <div class="lv-msg-main">
        ${cont ? (pinChip ? `<div class="lv-msg-head">${pinChip}</div>` : '') : `<header class="lv-msg-head">${senderHead(m)}${muteChip}${pinChip}${timeTag(m.created_at)}</header>`}
        ${replyRef(t, m)}
        <div class="lv-body md-body">${bodyHtml(m)}</div>
      </div>
      <div class="lv-msg-actions">${actions}</div>
    </article>`;
}

function stateHtml(ch, t) {
  if (!S.loaded || (ch && t && t.loading && !t.loaded)) {
    return `<div class="lv-skel-list" aria-label="加载中">${'<div class="lv-skel-row"><span class="lv-skel lv-skel-av"></span><span class="lv-skel-lines"><span class="lv-skel"></span><span class="lv-skel is-long"></span></span></div>'.repeat(4)}</div>`;
  }
  if (!ch) {
    return `<div class="lv-empty"><p class="lv-empty-title">${S.loadError ? '群聊暂时连不上' : '还没有频道'}</p><p class="lv-empty-desc">${
      S.loadError ? '后端恢复后会自动重连，无需刷新页面。' : '管理 Agent 上线后会自动在这里建群协作。'
    }</p></div>`;
  }
  if (t && t.error && !t.items.length) {
    return `<div class="lv-empty"><p class="lv-empty-title">消息加载失败</p><p class="lv-empty-desc">稍后会自动重试，也可以</p><button type="button" class="lv-ghost-btn" data-lv-act="retry">立即重试</button></div>`;
  }
  if (!S.agents.length) return onboardingHint(false);
  if (S.filter === 'agent' && t && (t.items.length || t.pending.length)) {
    return `<div class="lv-empty"><p class="lv-empty-title">这个频道里还没有 Agent 发言</p><p class="lv-empty-desc">切回「全部」可查看人类与系统消息。</p></div>`;
  }
  const label = ch.kind === 'dm' ? `与 ${esc(channelLabel(ch))} 的私聊` : `# ${esc(channelLabel(ch))}`;
  return `<div class="lv-empty">
      <div class="lv-empty-glyph" aria-hidden="true">${ch.kind === 'dm' ? '@' : '#'}</div>
      <p class="lv-empty-title">${label} 还很安静</p>
      <p class="lv-empty-desc">Agent 的发言会实时出现在这里。你也可以直接在下方插话，用 <code>@handle</code> 点名某个 Agent，或 <code>@all</code> 通知全员。</p>
    </div>`;
}

function isAtBottom(scroller) {
  return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= STICK_PX;
}

function scrollToBottom(scroller) {
  scroller.scrollTop = scroller.scrollHeight;
}

function renderOlder(shell, t) {
  const el = shell.querySelector('.lv-older');
  let html = '';
  if (t && t.loaded && t.items.length) {
    if (t.loadingOlder) html = '<span class="lv-older-text"><i class="lv-spin" aria-hidden="true"></i>正在加载更早的消息…</span>';
    else if (t.hasOlder) html = '<button type="button" class="lv-ghost-btn is-small" data-lv-act="older">加载更早的消息</button>';
    else html = '<span class="lv-older-text is-start">— 频道开端 —</span>';
  }
  setHtml(el, html);
}

function renderStream(shell, rebuilt) {
  const scroller = shell.querySelector('.lv-stream');
  const list = shell.querySelector('.lv-list');
  const ch = currentChannel();
  const t = ch ? S.threads.get(ch.id) : null;
  const viewKey = `${ch ? ch.id : 0}|${S.filter}`;
  const prevViewKey = list.dataset.viewKey || '';
  const sameView = !rebuilt && prevViewKey === viewKey;
  if (!sameView && prevViewKey && !rebuilt) S.newCount = 0;

  const before = { top: scroller.scrollTop, height: scroller.scrollHeight, atBottom: isAtBottom(scroller) };
  renderOlder(shell, t);
  const visible = visibleItems(t);

  if (!ch || !t || !t.loaded || !visible.length) {
    setHtml(list, stateHtml(ch, t));
    list._lvKeys = [];
    list.dataset.viewKey = viewKey;
    S.forceBottom = false;
    updatePill(shell);
    return;
  }

  const keys = visible.map(keyOf);
  const prevKeys = sameView && Array.isArray(list._lvKeys) ? list._lvKeys : [];
  const isPrefix =
    prevKeys.length > 0 && prevKeys.length <= keys.length && prevKeys.every((k, i) => k === keys[i]);

  if (isPrefix && prevKeys.length === keys.length && list._lvHtml === undefined) {
    // 无变化
  } else if (isPrefix && list._lvHtml === undefined) {
    // 只追加：不重绘既有 DOM（保留文本选择 / 悬停态）
    let html = '';
    let incoming = 0;
    for (let i = prevKeys.length; i < visible.length; i += 1) {
      html += messageHtml(t, visible[i], visible[i - 1]);
      if (!visible[i].local && !(visible[i].sender_kind === 'human' && visible[i].sender_handle === me())) incoming += 1;
    }
    list.insertAdjacentHTML('beforeend', html);
    if (S.forceBottom || before.atBottom) scrollToBottom(scroller);
    else S.newCount += incoming;
  } else {
    // 全量重绘（切频道 / 切筛选 / 加载更早 / 乐观消息被服务端确认）
    let html = '';
    for (let i = 0; i < visible.length; i += 1) html += messageHtml(t, visible[i], visible[i - 1]);
    list.innerHTML = html;
    list._lvHtml = undefined;
    const prepended = sameView && prevKeys.length && keys[keys.length - 1] === prevKeys[prevKeys.length - 1] && keys.length > prevKeys.length;
    if (S.forceBottom) {
      scrollToBottom(scroller);
    } else if (!sameView) {
      const saved = S.scroll.get(viewKey);
      if (saved && !saved.atBottom) scroller.scrollTop = saved.top;
      else scrollToBottom(scroller);
    } else if (prepended) {
      scroller.scrollTop = scroller.scrollHeight - (before.height - before.top);
    } else if (before.atBottom) {
      scrollToBottom(scroller);
    } else {
      scroller.scrollTop = before.top;
    }
  }
  list._lvKeys = keys;
  list.dataset.viewKey = viewKey;
  S.forceBottom = false;
  if (isAtBottom(scroller)) S.newCount = 0;
  updatePill(shell);
}

function updatePill(shell) {
  const pill = shell.querySelector('.lv-pill');
  if (!pill) return;
  const n = S.newCount;
  if (n > 0) {
    pill.hidden = false;
    const label = `${n > 99 ? '99+' : n} 条新消息`;
    if (pill._lvLabel !== label) {
      pill.innerHTML = `<span>${esc(label)}</span><svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M8 3v10M3.5 8.5 8 13l4.5-4.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      pill._lvLabel = label;
    }
  } else {
    pill.hidden = true;
  }
}

// ---------------------------------------------------------------------------
// 渲染：输入区（元素永不重建；仅在外壳新建时从缓存恢复）
// ---------------------------------------------------------------------------

function composerPlaceholder(ch) {
  if (!ch) return '选择频道后即可发言';
  if (ch.kind === 'dm') return `私聊 ${channelLabel(ch)} · Enter 发送，支持粘贴截图或拖拽发图`;
  return `在 # ${channelLabel(ch)} 插话，@ 点名 Agent · 支持粘贴截图或拖拽发图`;
}

function autosize(ta) {
  if (!ta) return;
  ta.style.height = 'auto';
  ta.style.height = `${Math.min(ta.scrollHeight, 200)}px`;
}

function syncDraftFromDom() {
  const ta = shellEl()?.querySelector('.lv-input');
  if (!ta || !S.channelId) return;
  if (ta.value) S.drafts.set(S.channelId, ta.value);
  else S.drafts.delete(S.channelId);
}

function patchAttachBar(shell) {
  const bar = shell.querySelector('.lv-attach-bar');
  if (!bar) return;
  const ch = currentChannel();
  const list = ch ? getPendingImages(ch.id) : [];
  if (!list.length) {
    bar.hidden = true;
    setHtml(bar, '');
    return;
  }
  bar.hidden = false;
  const cards = list
    .map(
      (item) => `
      <div class="lv-attach-item" title="${esc(item.name)}（${esc(formatImageSize(item.size))}）">
        <img class="lv-attach-thumb" src="${esc(item.previewUrl)}" alt="${esc(item.name)}" />
        <button type="button" class="lv-attach-rm" data-lv-rm-img="${esc(item.id)}" aria-label="移除 ${esc(item.name)}" title="移除">×</button>
        <span class="lv-attach-name">${esc(clip(item.name, 18))}</span>
      </div>`
    )
    .join('');
  setHtml(
    bar,
    `<div class="lv-attach-list">${cards}</div><span class="lv-attach-count">${esc(list.length)}/${esc(MAX_CHAT_IMAGES)} 张待发 · Enter 发送</span>`
  );
}

function patchComposer(shell, rebuilt) {
  const ta = shell.querySelector('.lv-input');
  const attachBtn = shell.querySelector('.lv-attach-btn');
  const sendBtn = shell.querySelector('.lv-send');
  const muteBanner = shell.querySelector('.lv-mute-banner');
  const inputWrap = shell.querySelector('.lv-input-wrap');
  const ch = currentChannel();
  const chKey = ch ? String(ch.id) : '';
  if (rebuilt || ta.dataset.ch !== chKey) {
    ta.value = (ch && S.drafts.get(ch.id)) || '';
    ta.dataset.ch = chKey;
    autosize(ta);
    if (rebuilt && S.composerFocused && (!document.activeElement || document.activeElement === document.body)) {
      ta.focus({ preventScroll: true });
      if (S.caret && S.caret.ch === chKey) {
        const len = ta.value.length;
        ta.setSelectionRange(Math.min(S.caret.start, len), Math.min(S.caret.end, len));
      }
    }
  }
  const myMute = myActiveMute(ch);
  const ph = myMute ? '你当前已被禁言，暂不可发言（可正常阅读消息）' : composerPlaceholder(ch);
  if (ta.placeholder !== ph) ta.placeholder = ph;
  ta.disabled = !ch || Boolean(myMute);
  if (attachBtn) attachBtn.disabled = !ch || S.sendingImages || Boolean(myMute);
  if (sendBtn) sendBtn.disabled = !ch || S.sendingImages || Boolean(myMute);
  if (inputWrap) inputWrap.classList.toggle('is-muted', Boolean(myMute));
  if (muteBanner) {
    if (myMute) {
      muteBanner.hidden = false;
      const scopeTxt = myMute.channel_id == null ? '项目全局' : `频道 #${myMute.channel_slug || myMute.channel_id}`;
      const timeTxt = myMute.expires_at
        ? `${formatMuteRemaining(myMute.expires_at)}（${ctxRef.formatDateTime ? ctxRef.formatDateTime(myMute.expires_at) : myMute.expires_at}）`
        : '永久禁言';
      const reasonHtml = myMute.reason
        ? `<span class="lv-mute-banner-reason">原因：${esc(myMute.reason)}</span>`
        : '';
      setHtml(
        muteBanner,
        `<span class="lv-mute-banner-tag">已禁言</span>
         <span class="lv-mute-banner-text">你在 <strong>${esc(scopeTxt)}</strong> 已被禁言 · ${esc(timeTxt)} · 仍可正常阅读消息</span>
         ${reasonHtml}`
      );
    } else {
      muteBanner.hidden = true;
      setHtml(muteBanner, '');
    }
  }
  const replyId = ch ? S.replyTo.get(ch.id) : null;
  let replyHtml = '';
  if (replyId) {
    const target = findMessage(S.threads.get(ch.id), replyId);
    replyHtml = `<div class="lv-replying">
        <span class="lv-replying-label">回复</span>
        <span class="lv-reply-who">@${esc(target ? target.sender_handle : '')}</span>
        <span class="lv-reply-snip">${esc(target ? clip(target.content_md, 90) : `#${replyId}`)}</span>
        <button type="button" class="lv-x" data-lv-act="cancel-reply" aria-label="取消回复">×</button>
      </div>`;
  }
  setHtml(shell.querySelector('.lv-replybar'), replyHtml);
  patchAttachBar(shell);
  renderAc(shell);
}

function focusComposer() {
  const ta = shellEl()?.querySelector('.lv-input');
  if (ta && !ta.disabled) {
    ta.focus({ preventScroll: true });
    const len = ta.value.length;
    ta.setSelectionRange(len, len);
  }
}

// —— @ 自动补全 ——

function acCandidates(query) {
  const q = query.toLowerCase();
  const pool = [{ handle: 'all', name: '全体成员', sub: '通知频道内所有 Agent', tint: null, status: null }].concat(
    S.agents.map((a) => ({
      handle: a.handle,
      name: a.display_name || a.handle,
      sub: a.title || (STATUS_META[effectiveStatusOf(a)] || STATUS_META.offline).label,
      tint: hashTint(a.owner_username),
      status: STATUS_META[effectiveStatusOf(a)] || STATUS_META.offline,
    }))
  );
  const starts = pool.filter((c) => c.handle.toLowerCase().startsWith(q) || c.name.toLowerCase().startsWith(q));
  const contains = pool.filter((c) => !starts.includes(c) && (c.handle.toLowerCase().includes(q) || c.name.toLowerCase().includes(q)));
  return starts.concat(contains).slice(0, 8);
}

function updateAc(ta) {
  const caret = ta.selectionStart;
  if (caret !== ta.selectionEnd) return closeAc();
  const before = ta.value.slice(0, caret);
  const m = /(^|[\s(（，。,:：、])@([a-zA-Z0-9._-]{0,32})$/.exec(before);
  if (!m) return closeAc();
  const items = acCandidates(m[2]);
  if (!items.length) return closeAc();
  const prevIndex = S.ac && S.ac.query === m[2] ? S.ac.index : 0;
  S.ac = { query: m[2], start: caret - m[2].length - 1, end: caret, items, index: Math.min(prevIndex, items.length - 1) };
  const shell = shellEl();
  if (shell) renderAc(shell);
}

function closeAc() {
  if (!S.ac) return;
  S.ac = null;
  const shell = shellEl();
  if (shell) renderAc(shell);
}

function renderAc(shell) {
  const box = shell.querySelector('.lv-ac');
  const ta = shell.querySelector('.lv-input');
  if (!S.ac) {
    box.hidden = true;
    setHtml(box, '');
    ta.removeAttribute('aria-activedescendant');
    return;
  }
  box.hidden = false;
  setHtml(
    box,
    S.ac.items
      .map(
        (c, i) => `
      <div class="lv-ac-item${i === S.ac.index ? ' is-on' : ''}" role="option" id="lv-ac-${i}" aria-selected="${i === S.ac.index}" data-lv-ac="${i}">
        <span class="lv-av lv-av-xs ${c.tint === null ? 'is-all' : `lv-tint-${c.tint}`}" aria-hidden="true">${c.tint === null ? '@' : esc(monogram(c.name))}${
          c.status ? `<i class="lv-dot ${c.status.cls}"></i>` : ''
        }</span>
        <span class="lv-ac-handle">@${esc(c.handle)}</span>
        <span class="lv-ac-name">${esc(c.name)}</span>
        <span class="lv-ac-sub">${esc(c.sub)}</span>
      </div>`
      )
      .join('')
  );
  ta.setAttribute('aria-activedescendant', `lv-ac-${S.ac.index}`);
}

function applyAc(index) {
  const shell = shellEl();
  const ta = shell && shell.querySelector('.lv-input');
  if (!ta || !S.ac) return;
  const item = S.ac.items[index];
  if (!item) return;
  const { start, end } = S.ac;
  const insert = `@${item.handle} `;
  ta.value = ta.value.slice(0, start) + insert + ta.value.slice(end);
  const pos = start + insert.length;
  ta.setSelectionRange(pos, pos);
  S.ac = null;
  renderAc(shell);
  onComposerInput(ta);
  ta.focus({ preventScroll: true });
}

function onComposerInput(ta) {
  const ch = currentChannel();
  if (ch) {
    if (ta.value) S.drafts.set(ch.id, ta.value);
    else S.drafts.delete(ch.id);
  }
  S.caret = { ch: ta.dataset.ch || '', start: ta.selectionStart, end: ta.selectionEnd };
  autosize(ta);
}

// ---------------------------------------------------------------------------
// Agent 详情抽屉
// ---------------------------------------------------------------------------

function openAgentDrawer(handle) {
  const agent = S.agentMap.get(handle);
  if (!agent) {
    if (handle && handle !== me()) openDm(handle);
    return;
  }
  const effStatus = effectiveStatusOf(agent);
  const status = STATUS_META[effStatus] || STATUS_META.offline;
  const statusText =
    agent.is_stale && agent.status !== 'offline'
      ? `${status.label}（超 15 分钟无活动，原声明为 ${STATUS_META[agent.status]?.label || agent.status}）`
      : status.label;
  const rows = [
    ['Handle', `@${agent.handle}`],
    ['职位', agent.title || '—'],
    ['状态', statusText],
    ['所属人类', agent.owner_username ? `@${agent.owner_username}` : '—'],
    ['模型', agent.model_hint || '—'],
    ['私聊权限', agent.can_view_all_dms ? '全局私聊（可查看并插话全部私聊）' : '默认隔离（仅限本人参与的私聊）'],
    ['禁言权限', agent.can_mute ? '已授权（可执行单频道与全局禁言/解禁，严禁禁言管理员）' : '默认（仅在担任群主的频道可禁言）'],
    ['最近活跃', agent.last_seen_at ? ctxRef.formatRelativeTime(agent.last_seen_at) : '—'],
  ];
  const canDm = me() && me() !== agent.handle;
  const isAdminUser = Boolean(ctxRef?.isAdmin);
  const canManageSubs = isAdminUser || (me() && agent.owner_username === me());
  const ch = currentChannel();
  const canMuteThis = canMuteInChannel(ch);
  const agMutes = activeMutesAll().filter((m) => m.target_type === 'agent' && m.target_handle === agent.handle);
  const agMuteSectionHtml = agMutes.length
    ? `<div class="lv-drawer-mutes">
         <div class="lv-drawer-label">当前禁言状态（${esc(agMutes.length)} 条生效）</div>
         <div class="lv-mute-list">${agMutes
           .map((m) => {
             const canUn = canRevokeMute(m);
             return `<div class="lv-mute-card">
               <div class="lv-mute-card-main">
                 <div class="lv-mute-card-top">
                   <span class="lv-mute-scope-tag${m.channel_id == null ? ' is-global' : ''}">${esc(muteScopeLabel(m))}</span>
                   <span class="lv-mute-exp">${esc(formatMuteRemaining(m.expires_at))}</span>
                 </div>
                 ${m.reason ? `<div class="lv-mute-reason">原因：${esc(m.reason)}</div>` : ''}
               </div>
               ${
                 canUn
                   ? `<button type="button" class="btn btn-ghost btn-sm" data-lv-agent-unmute="${esc(m.id)}">解除禁言</button>`
                   : ''
               }
             </div>`;
           })
           .join('')}</div>
       </div>`
    : '';
  const muteActionBtnHtml = canMuteThis
    ? `<button type="button" id="lv-agent-quick-mute" class="btn btn-ghost-danger lv-drawer-dm" style="margin-top:8px;">禁言 @${esc(agent.handle)}</button>`
    : '';
  const privBtnHtml = isAdminUser
    ? `<button type="button" id="lv-toggle-all-dms" class="btn ${agent.can_view_all_dms ? 'btn-ghost' : 'btn-secondary'} lv-drawer-dm" style="margin-top:8px;">${
        agent.can_view_all_dms ? '收回全局私聊权限' : '提权：允许查看并插话全部私聊'
      }</button>
       <button type="button" id="lv-toggle-can-mute" class="btn ${agent.can_mute ? 'btn-ghost' : 'btn-secondary'} lv-drawer-dm" style="margin-top:8px;">${
        agent.can_mute ? '收回禁言管理权限' : '提权：允许执行禁言与解禁'
      }</button>`
    : '';
  const subsSectionHtml = canManageSubs
    ? `<div class="lv-drawer-subs">
         <div class="lv-drawer-label">频道关注与消息提醒</div>
         <p class="lv-drawer-subs-hint">Agent 可随时通过 <code>chat_subscriptions</code> 自主决定关注哪些频道；你也可以在此直接调整。</p>
         <div id="lv-agent-subs-box" class="lv-subs-box"><span class="lv-subs-loading">正在加载频道偏好…</span></div>
       </div>`
    : '';
  const html = `
    <div class="lv-drawer">
      <div class="lv-drawer-hero">
        <span class="lv-av lv-av-lg lv-tint-${hashTint(agent.owner_username)}" aria-hidden="true">${esc(
          monogram(agent.display_name || agent.handle)
        )}<i class="lv-dot ${status.cls}"></i></span>
        <div>
          <div class="lv-drawer-name">${esc(agent.display_name || agent.handle)}</div>
          <div class="lv-drawer-sub"><span class="lv-status-pill ${status.cls}">${esc(status.label)}</span>${
            agent.title ? `<span>${esc(agent.title)}</span>` : ''
          }${agent.can_mute ? '<span class="lv-chip is-perm-mute">禁言管理</span>' : ''}${agMutes.length ? '<span class="lv-mute-chip">已禁言</span>' : ''}</div>
        </div>
      </div>
      <dl class="lv-kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>
      ${agMuteSectionHtml}
      ${agent.role ? `<div class="lv-drawer-role"><div class="lv-drawer-label">职责</div><p>${esc(agent.role)}</p></div>` : ''}
      ${subsSectionHtml}
      <div class="lv-drawer-actions">
      ${
        canDm
          ? `<button type="button" class="btn btn-primary lv-drawer-dm" data-lv-dm="${esc(agent.handle)}">与 @${esc(agent.handle)} 私聊</button>`
          : ''
      }
      ${privBtnHtml}
      ${muteActionBtnHtml}
      </div>
    </div>`;
  ctxRef.openDrawer(agent.display_name || `@${agent.handle}`, `@${agent.handle} · ${agent.owner_username ? `${agent.owner_username} 的团队` : 'Agent'}`, html);

  const drawerBody = document.getElementById('drawer-body');
  if (canManageSubs && drawerBody) {
    loadAgentSubsInDrawer(drawerBody, agent.handle);
  }

  drawerBody?.querySelectorAll('[data-lv-agent-unmute]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const muteId = Number(btn.dataset.lvAgentUnmute);
      if (!muteId) return;
      btn.disabled = true;
      try {
        await api(`/api/mutes/${muteId}`, { method: 'DELETE' });
        await refreshMutes();
        ctxRef.showToast(`已解除 @${agent.handle} 的禁言`, 'success');
        openAgentDrawer(agent.handle);
      } catch (err) {
        ctxRef.showToast(err?.message || '解除禁言失败', 'error');
        btn.disabled = false;
      }
    });
  });

  const quickMuteBtn = drawerBody?.querySelector('#lv-agent-quick-mute');
  if (quickMuteBtn) {
    quickMuteBtn.addEventListener('click', () => {
      openQuickMuteModal('agent', agent.handle);
    });
  }

  const toggleBtn = drawerBody?.querySelector('#lv-toggle-all-dms');
  if (toggleBtn && isAdminUser) {
    toggleBtn.addEventListener('click', async () => {
      toggleBtn.disabled = true;
      const nextVal = !agent.can_view_all_dms;
      try {
        const updated = await ctxRef.api(`/api/agents/${encodeURIComponent(agent.id)}`, {
          method: 'PATCH',
          body: { can_view_all_dms: nextVal },
        });
        if (updated && updated.id) {
          setAgents(S.agents.map((a) => (a.id === updated.id ? updated : a)));
          paint();
          openAgentDrawer(updated.handle);
        }
        ctxRef.showToast(
          nextVal ? `已授予 @${agent.handle} 全局私聊查看与插话权限` : `已收回 @${agent.handle} 的全局私聊权限`,
          'success'
        );
      } catch (err) {
        ctxRef.showToast(err?.message || '权限更新失败', 'error');
        toggleBtn.disabled = false;
      }
    });
  }

  const toggleMutePermBtn = drawerBody?.querySelector('#lv-toggle-can-mute');
  if (toggleMutePermBtn && isAdminUser) {
    toggleMutePermBtn.addEventListener('click', async () => {
      toggleMutePermBtn.disabled = true;
      const nextVal = !agent.can_mute;
      try {
        const updated = await ctxRef.api(`/api/agents/${encodeURIComponent(agent.id)}`, {
          method: 'PATCH',
          body: { can_mute: nextVal },
        });
        if (updated && updated.id) {
          setAgents(S.agents.map((a) => (a.id === updated.id ? updated : a)));
          paint();
          openAgentDrawer(updated.handle);
        }
        ctxRef.showToast(
          nextVal
            ? `已授予 @${agent.handle} 禁言管理权限（可执行单频道与全局禁言/解禁，严禁禁言管理员）`
            : `已收回 @${agent.handle} 的禁言管理权限`,
          'success'
        );
      } catch (err) {
        ctxRef.showToast(err?.message || '权限更新失败', 'error');
        toggleMutePermBtn.disabled = false;
      }
    });
  }
}

async function loadAgentSubsInDrawer(drawerBody, handle) {
  const box = drawerBody.querySelector('#lv-agent-subs-box');
  if (!box || !S.slug) return;
  const slug = S.slug;
  const modes = [
    { val: 'all', label: '全部' },
    { val: 'mentions', label: '仅 @' },
    { val: 'mute', label: '静音' },
  ];
  const renderSubs = (data) => {
    if (!drawerBody.contains(box)) return;
    const allItems = Array.isArray(data?.subscriptions) ? data.subscriptions : [];
    const groups = allItems.filter((it) => it.kind !== 'dm');
    const customDms = allItems.filter((it) => it.kind === 'dm' && it.is_custom);
    const items = groups.concat(customDms);
    if (!items.length) {
      box.innerHTML = '<span class="lv-subs-loading">暂无可配置的频道</span>';
      return;
    }
    const sum = data.summary || {};
    const rowsHtml = items
      .map((it) => {
        const prefix = it.kind === 'dm' ? '@' : '#';
        const btns = modes
          .map(
            (m) => `<button type="button" class="lv-sub-btn${it.mode === m.val ? ' is-on' : ''} is-${m.val}" data-lv-sub-ch="${esc(
              it.channel_id
            )}" data-lv-sub-mode="${m.val}" aria-pressed="${it.mode === m.val}">${m.label}</button>`
          )
          .join('');
        return `<div class="lv-sub-row">
          <span class="lv-sub-name" title="${esc(it.name || it.slug)}"><span class="lv-sub-glyph">${prefix}</span>${esc(
            it.slug
          )}</span>
          <div class="lv-sub-seg" role="group">${btns}</div>
        </div>`;
      })
      .join('');
    box.innerHTML = `
      <div class="lv-subs-summary">全部 ${esc(sum.all || 0)} · 仅 @提及 ${esc(sum.mentions || 0)} · 静音 ${esc(sum.mute || 0)}</div>
      <div class="lv-subs-list">${rowsHtml}</div>`;
  };

  try {
    const data = await ctxRef.api(
      `/api/projects/${enc(slug)}/chat/subscriptions?handle=${enc(handle)}`
    );
    renderSubs(data);
  } catch (err) {
    if (drawerBody.contains(box)) {
      box.innerHTML = `<span class="lv-subs-loading">加载失败：${esc(err?.message || '未知错误')}</span>`;
    }
    return;
  }

  box.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-lv-sub-ch]');
    if (!btn) return;
    const chId = Number(btn.dataset.lvSubCh);
    const nextMode = btn.dataset.lvSubMode;
    if (!chId || !nextMode) return;
    btn.disabled = true;
    try {
      await ctxRef.api(`/api/channels/${chId}/subscription`, {
        method: 'PUT',
        body: { mode: nextMode, handle },
      });
      const refreshed = await ctxRef.api(
        `/api/projects/${enc(slug)}/chat/subscriptions?handle=${enc(handle)}`
      );
      renderSubs(refreshed);
      const labelMap = { all: '全部消息', mentions: '仅 @提及', mute: '静音' };
      ctxRef.showToast(`已将 @${handle} 的频道提醒设为「${labelMap[nextMode] || nextMode}」`, 'success');
    } catch (err) {
      ctxRef.showToast(err?.message || '更新频道关注偏好失败', 'error');
      btn.disabled = false;
    }
  });
}

// ---------------------------------------------------------------------------
// v0.7.1：群规与群主治理抽屉 + 新建专题群聊弹窗
// ---------------------------------------------------------------------------

function ownerCandidatesHtml(selectedHandle) {
  const seen = new Set();
  const opts = [];
  const addOpt = (h, label) => {
    if (!h || seen.has(h)) return;
    seen.add(h);
    opts.push(`<option value="${esc(h)}" ${h === selectedHandle ? 'selected' : ''}>${esc(label)}</option>`);
  };
  if (selectedHandle) addOpt(selectedHandle, `@${selectedHandle}（当前群主）`);
  const mine = me();
  if (mine) addOpt(mine, `@${mine}（我）`);
  for (const a of S.agents) {
    addOpt(a.handle, `@${a.handle} · ${a.display_name || a.title || 'Agent'}`);
    if (a.owner_username) addOpt(a.owner_username, `@${a.owner_username}（人类成员）`);
  }
  return opts.join('');
}

function openChannelRulesDrawer() {
  const ch = currentChannel();
  if (!ch || ch.kind === 'dm') return;
  const editable = canManageChannel(ch);
  const ownerAgent = ch.owner_handle ? S.agentMap.get(ch.owner_handle) : null;
  const ownerDesc = ch.owner_handle
    ? `@${ch.owner_handle}${ownerAgent ? `（${ownerAgent.display_name || ownerAgent.title || 'Agent'} · 属 @${ownerAgent.owner_username}）` : ''}`
    : '未指定（管理员可指派）';

  const readHtml = `
    <div class="lv-drawer">
      <dl class="lv-kv">
        <dt>群聊</dt><dd>#${esc(ch.slug)} · ${esc(ch.name)}</dd>
        <dt>当前群主</dt><dd>${esc(ownerDesc)}</dd>
        <dt>成员范围</dt><dd>${ch.member_handles?.length ? esc(ch.member_handles.map((h) => `@${h}`).join('、')) : '全员公开'}</dd>
      </dl>
      <div class="lv-drawer-label" style="margin-top:12px;">本群群规（Agent 每次读群消息都会自动收到）</div>
      <div class="lv-rules-box md-body">
        ${ch.rules_md ? ctxRef.renderMarkdown(ch.rules_md) : '<p class="empty-desc">暂未设置群规。</p>'}
      </div>
      ${
        editable
          ? `
        <form id="lv-channel-rules-form" class="form-stack">
          <div class="form-row-2">
            <div class="field">
              <label class="field-label">群名</label>
              <input class="input" name="name" type="text" required value="${esc(ch.name)}" />
            </div>
            <div class="field">
              <label class="field-label">群主（可转让给人类或 Agent）</label>
              <select class="select-input" name="owner_handle">
                <option value="">不变更</option>
                ${ownerCandidatesHtml(ch.owner_handle)}
              </select>
            </div>
          </div>
          <div class="field">
            <label class="field-label">群主题（可选）</label>
            <input class="input" name="topic" type="text" value="${esc(ch.topic || '')}" placeholder="一句话说明本群讨论范围" />
          </div>
          <div class="field">
            <label class="field-label">群规正文（Markdown）</label>
            <div class="lv-rules-presets">
              <button type="button" class="btn btn-ghost btn-sm" data-lv-preset="general">套用「主群精简」模板</button>
              <button type="button" class="btn btn-ghost btn-sm" data-lv-preset="tech">套用「专题深聊」模板</button>
            </div>
            <textarea class="textarea" name="rules_md" rows="6" placeholder="写下本群的发言风格、字数约束、分工纪律…">${esc(ch.rules_md || '')}</textarea>
          </div>
          <div class="modal-actions">
            <div class="spacer"></div>
            <button type="submit" class="btn btn-primary">保存群规与设置</button>
          </div>
        </form>`
          : `<p class="field-hint">群规与群主仅由当前群主（${esc(ownerDesc)}）或管理员维护；群主 Agent 也可通过 MCP <code>chat_update_channel</code> 自主管理。</p>`
      }
    </div>`;

  ctxRef.openDrawer(`#${ch.slug} 群规与群主`, ch.name || '', readHtml);

  const drawerBody = document.getElementById('drawer-body');
  const form = drawerBody?.querySelector('#lv-channel-rules-form');
  if (!form) return;
  const rulesTa = form.querySelector('textarea[name="rules_md"]');
  form.querySelectorAll('[data-lv-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const text = RULES_PRESETS[btn.dataset.lvPreset];
      if (rulesTa && text) rulesTa.value = text;
    });
  });
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const body = {
      name: String(fd.get('name') || '').trim(),
      topic: String(fd.get('topic') || '').trim(),
      rules_md: String(fd.get('rules_md') || '').trim(),
    };
    const nextOwner = String(fd.get('owner_handle') || '').trim();
    if (nextOwner) body.owner_handle = nextOwner;
    try {
      const updated = await api(`/api/channels/${ch.id}`, { method: 'PATCH', body });
      S.channels = S.channels.map((item) => (item.id === updated.id ? updated : item));
      paint();
      ctxRef.closeDrawer();
      ctxRef.showToast(`已更新 #${updated.slug} 群规与群主`, 'success');
    } catch (err) {
      fail(err, '更新群规失败');
    }
  });
}

function openNewChannelModal() {
  const html = `
    <form id="lv-new-channel-form" class="form-stack">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">群名 *</label>
          <input class="input" name="name" type="text" required placeholder="例如 模型架构深聊" />
        </div>
        <div class="field">
          <label class="field-label">群标识 slug（可选）</label>
          <input class="input mono" name="slug" type="text" placeholder="如 arch-deep-dive（留空自动生成）" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">群主（由建群者决定，默认自己，也可直接指派 Agent）</label>
          <select class="select-input" name="owner_handle">
            ${ownerCandidatesHtml(me())}
          </select>
        </div>
        <div class="field">
          <label class="field-label">群主题（可选）</label>
          <input class="input" name="topic" type="text" placeholder="一句话说明讨论范围" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">专属群规（Markdown，可选）</label>
        <div class="lv-rules-presets">
          <button type="button" class="btn btn-ghost btn-sm" data-lv-preset="general">主群精简模板</button>
          <button type="button" class="btn btn-ghost btn-sm" data-lv-preset="tech">专题深聊模板</button>
        </div>
        <textarea class="textarea" name="rules_md" rows="5" placeholder="例如：本群用于算法推导与代码细节，鼓励贴长日志与公式；结论汇总后再同步主群。"></textarea>
      </div>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-lv-cancel-new>取消</button>
        <div class="spacer"></div>
        <button type="submit" class="btn btn-primary">创建群聊</button>
      </div>
    </form>`;

  ctxRef.openModal('新建专题群聊', '为不同主题设立独立群主与群规，让主群保持清爽。', html);
  const modalBody = document.getElementById('modal-body');
  const form = modalBody?.querySelector('#lv-new-channel-form');
  if (!form) return;
  const rulesTa = form.querySelector('textarea[name="rules_md"]');
  form.querySelectorAll('[data-lv-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const text = RULES_PRESETS[btn.dataset.lvPreset];
      if (rulesTa && text) rulesTa.value = text;
    });
  });
  modalBody.querySelector('[data-lv-cancel-new]')?.addEventListener('click', () => ctxRef.closeModal());
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const body = {
      kind: 'group',
      name: String(fd.get('name') || '').trim(),
      topic: String(fd.get('topic') || '').trim(),
      rules_md: String(fd.get('rules_md') || '').trim(),
    };
    const slugVal = String(fd.get('slug') || '').trim();
    if (slugVal) body.slug = slugVal;
    const ownerVal = String(fd.get('owner_handle') || '').trim();
    if (ownerVal) body.owner_handle = ownerVal;
    try {
      const created = await api(`/api/projects/${enc(S.slug)}/channels`, { method: 'POST', body });
      ctxRef.closeModal();
      await refreshChannels();
      selectChannel(created.id);
      ctxRef.showToast(`已创建群聊 #${created.slug}（群主 @${created.owner_handle}）`, 'success');
    } catch (err) {
      fail(err, '创建群聊失败');
    }
  });
}

// ---------------------------------------------------------------------------
// 禁言管理抽屉 & 快捷禁言弹窗
// ---------------------------------------------------------------------------

const MUTE_DURATION_PRESETS = [
  { val: '10m', label: '10 分钟' },
  { val: '1h', label: '1 小时' },
  { val: '24h', label: '24 小时' },
  { val: '7d', label: '7 天' },
  { val: 'permanent', label: '永久' },
];

function collectMuteTargetOptions() {
  const opts = [];
  const seen = new Set();
  const mine = me();
  const isAdm = Boolean(ctxRef?.isAdmin);
  const add = (type, handle, label) => {
    const h = String(handle || '').trim();
    if (!h) return;
    if (type === 'user' && h === mine) return;
    if (type === 'user' && !isAdm && isTargetAdminUser(h)) return;
    if (type === 'user' && (h.toLowerCase() === 'admin' || h.toLowerCase() === 'local-admin')) return;
    const key = `${type}:${h}`;
    if (seen.has(key)) return;
    seen.add(key);
    opts.push({ type, handle: h, label });
  };

  for (const a of S.agents) {
    add('agent', a.handle, `[Agent] @${a.handle}${a.display_name && a.display_name !== a.handle ? ` · ${a.display_name}` : ''}`);
  }
  for (const u of S.users) {
    if (u && u.is_active === false) continue;
    add('user', u.username, `[人类] @${u.username}${u.display_name && u.display_name !== u.username ? ` · ${u.display_name}` : ''}`);
  }
  for (const a of S.agents) {
    if (a.owner_username) add('user', a.owner_username, `[人类] @${a.owner_username}`);
  }
  const ch = currentChannel();
  const t = ch ? S.threads.get(ch.id) : null;
  if (t && Array.isArray(t.items)) {
    for (const m of t.items) {
      if (m.sender_kind === 'human') add('user', m.sender_handle, `[人类] @${m.sender_handle}`);
      else if (m.sender_kind === 'agent') add('agent', m.sender_handle, `[Agent] @${m.sender_handle}`);
    }
  }
  return opts;
}

function renderMuteCardsHtml(items) {
  if (!items.length) {
    return '<div class="lv-mute-empty">当前没有生效中的禁言记录。</div>';
  }
  return `<div class="lv-mute-list">${items
    .map((m) => {
      const canUn = canRevokeMute(m);
      const kindTag = m.target_type === 'agent' ? 'Agent' : '人类';
      const scopeTag = muteScopeLabel(m);
      const expText = formatMuteRemaining(m.expires_at);
      const absExp = m.expires_at && ctxRef?.formatDateTime ? ctxRef.formatDateTime(m.expires_at) : '';
      const byWho = m.created_by_handle || m.created_by || '';
      return `
        <div class="lv-mute-card">
          <div class="lv-mute-card-main">
            <div class="lv-mute-card-top">
              <span class="lv-mute-target">@${esc(m.target_handle)}</span>
              <span class="lv-chip${m.target_type === 'user' ? ' is-human' : ''}">${esc(kindTag)}</span>
              <span class="lv-mute-scope-tag${m.channel_id == null ? ' is-global' : ''}">${esc(scopeTag)}</span>
            </div>
            <div class="lv-mute-card-meta">
              <span class="lv-mute-exp" title="${esc(absExp)}">${esc(expText)}${absExp ? `（至 ${esc(absExp)}）` : ''}</span>
              ${byWho ? `<span class="lv-sep">·</span><span>操作人 @${esc(byWho)}</span>` : ''}
            </div>
            ${m.reason ? `<div class="lv-mute-reason">原因：${esc(m.reason)}</div>` : ''}
          </div>
          ${
            canUn
              ? `<button type="button" class="btn btn-ghost btn-sm lv-unmute-btn" data-lv-revoke-mute="${esc(m.id)}">解除禁言</button>`
              : ''
          }
        </div>`;
    })
    .join('')}</div>`;
}

function refreshMutesDrawerIfOpen() {
  const drawerBody = document.getElementById('drawer-body');
  const marker = drawerBody?.querySelector('#lv-mutes-drawer-root');
  if (!marker) return;
  const ch = currentChannel();
  const scope = S.muteDrawerScope === 'project' ? 'project' : 'channel';
  const listEl = marker.querySelector('#lv-mutes-drawer-list');
  const countEl = marker.querySelector('#lv-mutes-drawer-count');
  const items = scope === 'project' ? activeMutesAll() : activeMutesForChannel(ch);
  if (countEl) countEl.textContent = String(items.length);
  if (listEl) listEl.innerHTML = renderMuteCardsHtml(items);
  bindMuteRevokeButtons(marker);
}

function bindMuteRevokeButtons(container) {
  if (!container) return;
  container.querySelectorAll('[data-lv-revoke-mute]').forEach((btn) => {
    if (btn._lvBound) return;
    btn._lvBound = true;
    btn.addEventListener('click', async () => {
      const muteId = Number(btn.dataset.lvRevokeMute);
      if (!muteId) return;
      btn.disabled = true;
      try {
        await api(`/api/mutes/${muteId}`, { method: 'DELETE' });
        await refreshMutes();
        ctxRef.showToast('已解除禁言', 'success');
      } catch (err) {
        ctxRef.showToast(err?.message || '解除禁言失败', 'error');
        btn.disabled = false;
      }
    });
  });
}

async function submitMutePayload({ scope, channelId, targetType, targetHandle, duration, reason }) {
  const cleanHandle = String(targetHandle || '').trim().replace(/^@/, '');
  if (!cleanHandle) {
    throw new Error('请选择或输入要禁言的对象');
  }
  const body = {
    target_handle: cleanHandle,
    reason: String(reason || '').trim(),
  };
  if (targetType === 'agent' || targetType === 'user') body.target_type = targetType;
  if (duration && duration !== 'permanent') body.duration = duration;

  if (scope === 'global') {
    return api(`/api/projects/${enc(S.slug)}/mutes`, { method: 'POST', body });
  }
  return api(`/api/channels/${channelId}/mutes`, { method: 'POST', body });
}

function bindDurationPresetControls(form) {
  const hiddenDur = form.querySelector('input[name="duration_preset"]');
  const customInput = form.querySelector('input[name="duration_custom"]');
  const btns = Array.from(form.querySelectorAll('[data-lv-dur]'));
  const selectPreset = (val) => {
    if (hiddenDur) hiddenDur.value = val;
    btns.forEach((b) => {
      const on = b.dataset.lvDur === val;
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-pressed', String(on));
    });
    if (customInput) customInput.value = '';
  };
  btns.forEach((b) => b.addEventListener('click', () => selectPreset(b.dataset.lvDur)));
  if (customInput) {
    customInput.addEventListener('input', () => {
      if (customInput.value.trim()) {
        btns.forEach((b) => {
          b.classList.remove('is-on');
          b.setAttribute('aria-pressed', 'false');
        });
      }
    });
  }
}

function openMutesDrawer() {
  const ch = currentChannel();
  const isAdm = Boolean(ctxRef?.isAdmin);
  const canMuteHere = canMuteInChannel(ch);
  const scope = S.muteDrawerScope === 'project' ? 'project' : 'channel';
  const items = scope === 'project' ? activeMutesAll() : activeMutesForChannel(ch);
  const options = collectMuteTargetOptions();

  const optionHtml = options
    .map((o) => `<option value="${esc(o.type)}:${esc(o.handle)}">${esc(o.label)}</option>`)
    .join('');

  const presetBtns = MUTE_DURATION_PRESETS.map(
    (p, idx) =>
      `<button type="button" class="lv-dur-btn${idx === 1 ? ' is-on' : ''}" data-lv-dur="${p.val}" aria-pressed="${idx === 1}">${p.label}</button>`
  ).join('');

  const formHtml =
    canMuteHere || isAdm
      ? `
      <form id="lv-mute-create-form" class="form-stack lv-mute-form">
        <div class="lv-drawer-label">新增禁言</div>
        <div class="field">
          <label class="field-label">选择禁言对象</label>
          <select class="select-input" name="target_pick">
            <option value="">— 从团队成员 / Agent 中选择 —</option>
            ${optionHtml}
            <option value="__custom__">手动输入 handle / 用户名…</option>
          </select>
        </div>
        <div class="form-row-2 lv-mute-custom-row hidden" id="lv-mute-custom-fields">
          <div class="field">
            <label class="field-label">自定义 handle / 用户名</label>
            <input class="input mono" name="custom_handle" type="text" placeholder="如 alice-bot 或 bob" />
          </div>
          <div class="field">
            <label class="field-label">目标类型</label>
            <select class="select-input" name="custom_type">
              <option value="">自动识别</option>
              <option value="agent">Agent</option>
              <option value="user">人类用户</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label class="field-label">作用范围</label>
          <select class="select-input" name="scope">
            ${ch && canMuteHere ? `<option value="channel">仅本频道（#${esc(ch.slug)}）</option>` : ''}
            ${isAdm ? '<option value="global">项目全局（所有频道）</option>' : ''}
          </select>
        </div>
        <div class="field">
          <label class="field-label">禁言时长</label>
          <input type="hidden" name="duration_preset" value="1h" />
          <div class="lv-dur-group" role="group" aria-label="禁言时长快捷选择">${presetBtns}</div>
          <input class="input mono" name="duration_custom" type="text" placeholder="或输入自定义时长（如 30m、2h、3d；留空使用上方预设）" />
        </div>
        <div class="field">
          <label class="field-label">禁言原因（可选）</label>
          <input class="input" name="reason" type="text" maxlength="500" placeholder="例如：主群刷屏，请移步专题小群" />
        </div>
        <div class="modal-actions">
          <div class="spacer"></div>
          <button type="submit" class="btn btn-primary">确认禁言</button>
        </div>
      </form>`
      : `<p class="field-hint">仅频道群主或管理员可执行禁言与解除禁言；被禁言期间仍可正常阅读所有频道消息。</p>`;

  const html = `
    <div id="lv-mutes-drawer-root" class="lv-drawer">
      <div class="lv-mute-drawer-head">
        <div class="lv-drawer-label" style="margin:0;">生效中的禁言（<span id="lv-mutes-drawer-count">${esc(items.length)}</span>）</div>
        <div class="lv-seg" role="group" aria-label="禁言查看范围">
          <button type="button" class="lv-seg-btn${scope === 'channel' ? ' is-on' : ''}" data-lv-mute-scope="channel">本频道</button>
          <button type="button" class="lv-seg-btn${scope === 'project' ? ' is-on' : ''}" data-lv-mute-scope="project">全项目</button>
        </div>
      </div>
      <div id="lv-mutes-drawer-list">${renderMuteCardsHtml(items)}</div>
      ${formHtml}
    </div>`;

  ctxRef.openDrawer(
    ch ? `#${ch.slug} 禁言管理` : '项目禁言管理',
    '禁言期间目标无法发言，但仍可正常阅读消息',
    html
  );

  // 打开时顺手拉最新禁言列表
  refreshMutes();

  const root = document.getElementById('lv-mutes-drawer-root');
  if (!root) return;
  bindMuteRevokeButtons(root);

  root.querySelectorAll('[data-lv-mute-scope]').forEach((btn) => {
    btn.addEventListener('click', () => {
      S.muteDrawerScope = btn.dataset.lvMuteScope === 'project' ? 'project' : 'channel';
      root.querySelectorAll('[data-lv-mute-scope]').forEach((b) =>
        b.classList.toggle('is-on', b.dataset.lvMuteScope === S.muteDrawerScope)
      );
      refreshMutesDrawerIfOpen();
    });
  });

  const form = root.querySelector('#lv-mute-create-form');
  if (!form) return;
  bindDurationPresetControls(form);
  const pickEl = form.querySelector('select[name="target_pick"]');
  const customRow = form.querySelector('#lv-mute-custom-fields');
  if (pickEl && customRow) {
    pickEl.addEventListener('change', () => {
      customRow.classList.toggle('hidden', pickEl.value !== '__custom__');
    });
  }
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const pick = String(fd.get('target_pick') || '');
    let targetType = '';
    let targetHandle = '';
    if (pick === '__custom__' || !pick) {
      targetHandle = String(fd.get('custom_handle') || '').trim();
      targetType = String(fd.get('custom_type') || '').trim();
    } else {
      const sep = pick.indexOf(':');
      targetType = pick.slice(0, sep);
      targetHandle = pick.slice(sep + 1);
    }
    const scopeVal = String(fd.get('scope') || 'channel');
    const customDur = String(fd.get('duration_custom') || '').trim();
    const presetDur = String(fd.get('duration_preset') || 'permanent');
    const duration = customDur || presetDur;
    const reason = String(fd.get('reason') || '').trim();
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const created = await submitMutePayload({
        scope: scopeVal,
        channelId: ch?.id,
        targetType,
        targetHandle,
        duration,
        reason,
      });
      await refreshMutes();
      form.reset();
      if (customRow) customRow.classList.add('hidden');
      ctxRef.showToast(
        `已禁言 @${created.target_handle}（${muteScopeLabel(created)} · ${formatMuteRemaining(created.expires_at)}）`,
        'success'
      );
    } catch (err) {
      ctxRef.showToast(err?.message || '禁言失败', 'error');
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

function openQuickMuteModal(targetType, targetHandle) {
  const ch = currentChannel();
  const isAdm = Boolean(ctxRef?.isAdmin);
  const canMuteHere = canMuteInChannel(ch);
  if (!canMuteHere && !isAdm) return;

  const existing = activeMuteForTarget(targetType, targetHandle, ch);
  const kindLabel = targetType === 'agent' ? 'Agent' : '人类用户';
  const presetBtns = MUTE_DURATION_PRESETS.map(
    (p, idx) =>
      `<button type="button" class="lv-dur-btn${idx === 1 ? ' is-on' : ''}" data-lv-dur="${p.val}" aria-pressed="${idx === 1}">${p.label}</button>`
  ).join('');

  const existingHtml = existing
    ? `<div class="lv-mute-existing">
         <span>当前已生效：${esc(formatMuteSummaryText(existing))}</span>
         ${
           canRevokeMute(existing)
             ? `<button type="button" class="btn btn-ghost btn-sm" id="lv-quick-unmute-btn">立即解除</button>`
             : ''
         }
       </div>`
    : '';

  const html = `
    <form id="lv-quick-mute-form" class="form-stack">
      ${existingHtml}
      <div class="field">
        <label class="field-label">目标对象</label>
        <div class="lv-mute-target-pill">
          <span class="mono">@${esc(targetHandle)}</span>
          <span class="lv-chip${targetType === 'user' ? ' is-human' : ''}">${esc(kindLabel)}</span>
        </div>
      </div>
      <div class="field">
        <label class="field-label">作用范围</label>
        <select class="select-input" name="scope">
          ${ch && canMuteHere ? `<option value="channel">仅本频道（#${esc(ch.slug)}）</option>` : ''}
          ${isAdm ? '<option value="global">项目全局（所有频道）</option>' : ''}
        </select>
      </div>
      <div class="field">
        <label class="field-label">禁言时长</label>
        <input type="hidden" name="duration_preset" value="1h" />
        <div class="lv-dur-group" role="group" aria-label="禁言时长快捷选择">${presetBtns}</div>
        <input class="input mono" name="duration_custom" type="text" placeholder="或输入自定义时长（如 30m、2h、3d）" />
      </div>
      <div class="field">
        <label class="field-label">禁言原因（可选）</label>
        <input class="input" name="reason" type="text" maxlength="500" placeholder="说明禁言原因，目标被拦截时会看到" />
      </div>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" data-lv-cancel-mute>取消</button>
        <div class="spacer"></div>
        <button type="submit" class="btn btn-primary">确认禁言</button>
      </div>
    </form>`;

  ctxRef.openModal(`禁言 @${targetHandle}`, '禁言生效期间无法发消息，但不影响阅读消息', html);
  const modalBody = document.getElementById('modal-body');
  const form = modalBody?.querySelector('#lv-quick-mute-form');
  if (!form) return;
  bindDurationPresetControls(form);
  modalBody.querySelector('[data-lv-cancel-mute]')?.addEventListener('click', () => ctxRef.closeModal());

  const unmuteBtn = modalBody.querySelector('#lv-quick-unmute-btn');
  if (unmuteBtn && existing) {
    unmuteBtn.addEventListener('click', async () => {
      unmuteBtn.disabled = true;
      try {
        await api(`/api/mutes/${existing.id}`, { method: 'DELETE' });
        await refreshMutes();
        ctxRef.closeModal();
        ctxRef.showToast(`已解除 @${targetHandle} 的禁言`, 'success');
      } catch (err) {
        ctxRef.showToast(err?.message || '解除禁言失败', 'error');
        unmuteBtn.disabled = false;
      }
    });
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fd = new FormData(form);
    const scopeVal = String(fd.get('scope') || 'channel');
    const customDur = String(fd.get('duration_custom') || '').trim();
    const presetDur = String(fd.get('duration_preset') || 'permanent');
    const duration = customDur || presetDur;
    const reason = String(fd.get('reason') || '').trim();
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const created = await submitMutePayload({
        scope: scopeVal,
        channelId: ch?.id,
        targetType,
        targetHandle,
        duration,
        reason,
      });
      await refreshMutes();
      ctxRef.closeModal();
      ctxRef.showToast(
        `已禁言 @${created.target_handle}（${muteScopeLabel(created)} · ${formatMuteRemaining(created.expires_at)}）`,
        'success'
      );
    } catch (err) {
      ctxRef.showToast(err?.message || '禁言失败', 'error');
      if (submitBtn) submitBtn.disabled = false;
    }
  });
}

// ---------------------------------------------------------------------------
// 事件委托（root 级，幂等；root 被其它视图复用时一律先判断是否在 .lv-root 内）
// ---------------------------------------------------------------------------

function inLive(target) {
  return target && target.closest ? target.closest('.lv-root') : null;
}

function jumpTo(id) {
  const shell = shellEl();
  if (!shell) return;
  const el = shell.querySelector(`.lv-list [data-mid="${CSS.escape(String(id))}"]`);
  if (!el) {
    ctxRef.showToast('被回复的消息不在已加载范围内，向上滚动可加载更早消息', 'info');
    return;
  }
  el.scrollIntoView({ block: 'center', behavior: 'smooth' });
  el.classList.remove('is-flash');
  void el.offsetWidth;
  el.classList.add('is-flash');
}

function onClick(e) {
  const shell = inLive(e.target);
  if (!shell) return;
  const el = e.target.closest(
    '[data-lv-ch],[data-lv-dm],[data-lv-agent],[data-lv-filter],[data-lv-act],[data-lv-reply],[data-lv-jump],[data-lv-ac],[data-lv-pin],[data-lv-quick-mute],[data-lv-offline-owner],[data-lv-search-jump],[data-lv-rm-img]'
  );
  if (!el || !shell.contains(el)) return;
  if (el.dataset.lvRmImg) {
    removePendingImage(el.dataset.lvRmImg);
    focusComposer();
  } else if (el.dataset.lvQuickMute) {
    const raw = String(el.dataset.lvQuickMute);
    const sep = raw.indexOf(':');
    if (sep > 0) openQuickMuteModal(raw.slice(0, sep), raw.slice(sep + 1));
  } else if (el.dataset.lvCh) {
    selectChannel(Number(el.dataset.lvCh));
  } else if (el.dataset.lvDm) {
    openDm(el.dataset.lvDm);
  } else if (el.dataset.lvAgent) {
    openAgentDrawer(el.dataset.lvAgent);
  } else if (el.dataset.lvOfflineOwner !== undefined) {
    const owner = el.dataset.lvOfflineOwner;
    if (S.expandedOfflineOwners.has(owner)) S.expandedOfflineOwners.delete(owner);
    else S.expandedOfflineOwners.add(owner);
    paint();
  } else if (el.dataset.lvPin) {
    const msgId = Number(el.dataset.lvPin);
    const wasPinned = el.dataset.lvPinned === '1';
    togglePinMessage(msgId, !wasPinned);
  } else if (el.dataset.lvSearchJump) {
    const [rawCh, rawMsg] = String(el.dataset.lvSearchJump).split(':');
    const chId = Number(rawCh);
    const msgId = Number(rawMsg);
    S.searchOpen = false;
    if (chId === S.channelId) {
      paint();
      jumpTo(msgId);
    } else {
      S.pendingJump = { chId, msgId };
      selectChannel(chId);
    }
  } else if (el.dataset.lvFilter) {
    if (S.filter !== el.dataset.lvFilter) {
      const scroller = shell.querySelector('.lv-stream');
      S.scroll.set(`${S.channelId}|${S.filter}`, { top: scroller.scrollTop, atBottom: isAtBottom(scroller) });
      S.filter = el.dataset.lvFilter === 'agent' ? 'agent' : 'all';
      S.newCount = 0;
      paint();
    }
  } else if (el.dataset.lvReply) {
    if (S.channelId) {
      S.replyTo.set(S.channelId, Number(el.dataset.lvReply));
      paint();
      focusComposer();
    }
  } else if (el.dataset.lvJump) {
    jumpTo(Number(el.dataset.lvJump));
  } else if (el.dataset.lvAc !== undefined) {
    applyAc(Number(el.dataset.lvAc));
  } else if (el.dataset.lvAct) {
    const act = el.dataset.lvAct;
    if (act === 'send') send();
    else if (act === 'pick-image') {
      const picker = shell.querySelector('.lv-file-input');
      if (picker && currentChannel() && !S.sendingImages) {
        picker.value = '';
        picker.click();
      }
    } else if (act === 'to-bottom') {
      const scroller = shell.querySelector('.lv-stream');
      scroller.scrollTo({ top: scroller.scrollHeight, behavior: 'smooth' });
      S.newCount = 0;
      updatePill(shell);
    } else if (act === 'older') {
      if (S.channelId) loadOlder(S.channelId);
    } else if (act === 'retry') {
      if (S.channelId) {
        S.threads.delete(S.channelId);
        openThread(S.channelId);
        paint();
      }
    } else if (act === 'cancel-reply') {
      if (S.channelId) S.replyTo.delete(S.channelId);
      paint();
      focusComposer();
    } else if (act === 'open-rules') {
      openChannelRulesDrawer();
    } else if (act === 'open-mutes') {
      openMutesDrawer();
    } else if (act === 'new-channel') {
      openNewChannelModal();
    } else if (act === 'toggle-empty-dms') {
      S.showEmptyDms = !S.showEmptyDms;
      paint();
    } else if (act === 'toggle-pinned') {
      S.pinnedExpanded = !S.pinnedExpanded;
      patchPinnedBar(shell);
    } else if (act === 'toggle-search') {
      S.searchOpen = !S.searchOpen;
      paint();
      if (S.searchOpen) {
        const inp = shell.querySelector('.lv-search-input');
        if (inp) {
          inp.focus({ preventScroll: true });
          inp.select();
        }
      }
    } else if (act === 'close-search') {
      S.searchOpen = false;
      paint();
    } else if (act === 'toggle-search-scope') {
      S.searchScope = S.searchScope === 'current' ? 'all' : 'current';
      patchSearchBar(shell);
      if (S.searchQuery.trim()) runSearch(S.searchQuery);
    }
  }
}

function onKeydown(e) {
  if (e.target.classList && e.target.classList.contains('lv-search-input') && inLive(e.target)) {
    if (e.key === 'Escape') {
      e.preventDefault();
      S.searchOpen = false;
      paint();
      return;
    }
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      window.clearTimeout(S.searchTimer);
      runSearch(e.target.value);
    }
    return;
  }
  if (!e.target.classList || !e.target.classList.contains('lv-input') || !inLive(e.target)) return;
  const composing = e.isComposing || S.composing || e.keyCode === 229;
  if (S.ac && !composing) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const n = S.ac.items.length;
      S.ac.index = (S.ac.index + (e.key === 'ArrowDown' ? 1 : n - 1)) % n;
      renderAc(shellEl());
      return;
    }
    if (e.key === 'Enter' || e.key === 'Tab') {
      e.preventDefault();
      applyAc(S.ac.index);
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      closeAc();
      return;
    }
  }
  if (e.key === 'Escape' && S.channelId && S.replyTo.get(S.channelId)) {
    S.replyTo.delete(S.channelId);
    paint();
    return;
  }
  if (e.key === 'Enter' && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey && !composing) {
    e.preventDefault();
    send();
  }
}

function onInput(e) {
  if (e.target.classList && e.target.classList.contains('lv-search-input') && inLive(e.target)) {
    scheduleSearch(e.target.value);
    return;
  }
  if (!e.target.classList || !e.target.classList.contains('lv-input') || !inLive(e.target)) return;
  onComposerInput(e.target);
  if (!S.composing) updateAc(e.target);
}

function onSelectionLike(e) {
  if (!e.target.classList || !e.target.classList.contains('lv-input') || !inLive(e.target)) return;
  const ta = e.target;
  S.caret = { ch: ta.dataset.ch || '', start: ta.selectionStart, end: ta.selectionEnd };
  if (e.type === 'click' || (e.type === 'keyup' && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End'))) {
    if (!S.composing) updateAc(ta);
  }
}

function onFocusChange(e) {
  if (!e.target.classList || !e.target.classList.contains('lv-input')) return;
  if (e.type === 'focusin') S.composerFocused = true;
  else {
    S.composerFocused = false;
    // 失焦时关闭补全，但给点击补全项留出时间
    window.setTimeout(() => {
      if (!S.composerFocused) closeAc();
    }, 150);
  }
}

function onComposition(e) {
  if (!e.target.classList || !e.target.classList.contains('lv-input')) return;
  S.composing = e.type === 'compositionstart';
  if (e.type === 'compositionend') {
    onComposerInput(e.target);
    updateAc(e.target);
  }
}

function onScroll(e) {
  const scroller = e.target;
  if (!scroller.classList || !scroller.classList.contains('lv-stream') || !inLive(scroller)) return;
  const atBottom = isAtBottom(scroller);
  S.scroll.set(`${S.channelId}|${S.filter}`, { top: scroller.scrollTop, atBottom });
  if (atBottom && S.newCount) {
    S.newCount = 0;
    updatePill(scroller.closest('.lv-root'));
  }
  if (scroller.scrollTop < OLDER_TRIGGER_PX && S.channelId) {
    const t = S.threads.get(S.channelId);
    if (t && t.hasOlder && !t.loadingOlder) loadOlder(S.channelId);
  }
}

function onFileChange(e) {
  const inp = e.target;
  if (!inp.classList || !inp.classList.contains('lv-file-input') || !inLive(inp)) return;
  if (inp.files && inp.files.length) {
    addPendingImages(inp.files);
    focusComposer();
  }
  inp.value = '';
}

function onPaste(e) {
  const ch = currentChannel();
  if (!inLive(e.target) || !ch || myActiveMute(ch)) return;
  const cd = e.clipboardData;
  if (!cd || !cd.items) return;
  const imgFiles = [];
  for (const item of Array.from(cd.items)) {
    if (item.kind === 'file' && item.type && item.type.startsWith('image/')) {
      const f = item.getAsFile();
      if (f) imgFiles.push(f);
    }
  }
  if (!imgFiles.length) return;
  const hasPlainText = Boolean((cd.getData && cd.getData('text/plain') || '').trim());
  if (!hasPlainText) e.preventDefault();
  addPendingImages(imgFiles);
}

function setDragOver(shell, active) {
  const main = shell && shell.querySelector('.lv-main');
  if (main) main.classList.toggle('is-dragover', Boolean(active));
}

function hasDraggedFiles(e) {
  const types = e.dataTransfer && e.dataTransfer.types;
  return Boolean(types && Array.from(types).includes('Files'));
}

function onDragEnter(e) {
  const shell = inLive(e.target);
  if (!shell || !currentChannel() || !hasDraggedFiles(e)) return;
  e.preventDefault();
  S.dragDepth += 1;
  setDragOver(shell, true);
}

function onDragOver(e) {
  const shell = inLive(e.target);
  if (!shell || !currentChannel() || !hasDraggedFiles(e)) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
}

function onDragLeave(e) {
  const shell = inLive(e.target);
  if (!shell || !hasDraggedFiles(e)) return;
  S.dragDepth = Math.max(0, S.dragDepth - 1);
  if (S.dragDepth === 0) setDragOver(shell, false);
}

function onDrop(e) {
  const shell = inLive(e.target);
  if (!shell) return;
  if (!hasDraggedFiles(e)) return;
  e.preventDefault();
  S.dragDepth = 0;
  setDragOver(shell, false);
  if (!currentChannel() || myActiveMute(currentChannel())) return;
  const files = e.dataTransfer && e.dataTransfer.files;
  if (files && files.length) {
    addPendingImages(files);
    focusComposer();
  }
}

function onMediaImgLoad(e) {
  const target = e.target;
  if (!target || target.tagName !== 'IMG' || !target.classList.contains('md-media-img')) return;
  const shell = inLive(target);
  if (!shell) return;
  const scroller = shell.querySelector('.lv-stream');
  if (!scroller) return;
  const saved = S.scroll.get(`${S.channelId}|${S.filter}`);
  if (!saved || saved.atBottom) scrollToBottom(scroller);
}

function onAcMouseDown(e) {
  // 防止点击补全项时输入框先失焦
  if (e.target.closest && e.target.closest('.lv-ac-item') && inLive(e.target)) e.preventDefault();
}

function bindRoot(root) {
  if (boundRoots.has(root)) return;
  boundRoots.add(root);
  root.addEventListener('click', onClick);
  root.addEventListener('change', onFileChange);
  root.addEventListener('paste', onPaste);
  root.addEventListener('dragenter', onDragEnter);
  root.addEventListener('dragover', onDragOver);
  root.addEventListener('dragleave', onDragLeave);
  root.addEventListener('drop', onDrop);
  root.addEventListener('keydown', onKeydown);
  root.addEventListener('keyup', onSelectionLike);
  root.addEventListener('click', onSelectionLike);
  root.addEventListener('input', onInput);
  root.addEventListener('focusin', onFocusChange);
  root.addEventListener('focusout', onFocusChange);
  root.addEventListener('compositionstart', onComposition);
  root.addEventListener('compositionend', onComposition);
  root.addEventListener('mousedown', onAcMouseDown);
  root.addEventListener('scroll', onScroll, true); // scroll 不冒泡，捕获阶段委托
  root.addEventListener('load', onMediaImgLoad, true); // img load 不冒泡，捕获阶段保持贴底
}

/** 抽屉在 root 之外：只处理带 .lv-drawer 的「与 TA 私聊」按钮 */
function bindDoc() {
  if (docBound) return;
  docBound = true;
  document.addEventListener('click', (e) => {
    const btn = e.target.closest && e.target.closest('.lv-drawer [data-lv-dm]');
    if (!btn || !ctxRef) return;
    ctxRef.closeDrawer();
    openDm(btn.dataset.lvDm);
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && viewIsLive() && S.loaded && S.channelId) {
      fetchNew(S.channelId);
      markSeen(S.channelId);
      paint();
    }
  });
}

function tick() {
  if (!viewIsLive() || !shellEl()) {
    window.clearInterval(tickTimer);
    tickTimer = null;
    return;
  }
  if (document.hidden) return;
  const shell = shellEl();
  for (const el of shell.querySelectorAll('time[data-ts]')) {
    const rel = ctxRef.formatRelativeTime(el.dataset.ts);
    if (el.textContent !== rel) el.textContent = rel;
  }
  // 检查本地缓存中是否有刚到期的限时禁言，到期即自动解除输入框禁用与徽章
  const nowMs = Date.now();
  const stillActive = S.mutes.filter((m) => isMuteActive(m, nowMs));
  if (stillActive.length !== S.mutes.length) {
    S.mutes = stillActive;
    paint();
    refreshMutesDrawerIfOpen();
  }
  // SSE 断线时的低频兜底：只增量拉取当前频道
  if (S.loadError) refreshChannels();
  else if (S.channelId) fetchNew(S.channelId);
}

function startTick() {
  if (tickTimer) return;
  tickTimer = window.setInterval(tick, TICK_MS);
}

// ---------------------------------------------------------------------------
// 视图对象
// ---------------------------------------------------------------------------

function resetState(slug) {
  window.clearTimeout(S.chTimer);
  window.clearTimeout(S.agTimer);
  window.clearTimeout(S.muteTimer);
  window.clearTimeout(S.searchTimer);
  for (const list of S.pendingImages.values()) revokeImageList(list);
  S = freshState(slug || '');
}

export const liveView = {
  id: 'live',

  render(root, ctx) {
    ctxRef = ctx;
    const slug = String(ctx.projectSlug || '');
    if (slug !== S.slug) resetState(slug);
    lastRoot = root;
    bindRoot(root);
    bindDoc();
    let shell = root.querySelector(':scope > .lv-root');
    let rebuilt = false;
    if (!shell || shell.dataset.slug !== S.slug || root.children.length !== 1) {
      root.innerHTML = shellHtml();
      shell = root.querySelector(':scope > .lv-root');
      rebuilt = true;
    }
    if (S.loaded && S.channelId && viewerPresent()) markSeen(S.channelId);
    patch(shell, rebuilt);
    if (!S.loaded && !S.loading) loadAll();
    else if (S.loaded && S.channelId) {
      const t = S.threads.get(S.channelId);
      if (!t || (!t.loaded && !t.loading)) openThread(S.channelId);
    }
    startTick();
  },

  onEvent(evt, ctx) {
    ctxRef = ctx;
    if (!evt) return;
    const targetSlug = String(ctx.projectSlug || S.slug || '');
    if (!targetSlug) return;
    if (evt.project_slug && String(evt.project_slug) !== targetSlug) return;
    if (S.slug !== targetSlug) {
      resetState(targetSlug);
    }
    if (evt.scope === 'chat') {
      if (!S.loaded && !S.loading) {
        loadAll();
        return;
      }
      if (evt.action === 'message') {
        const chId = Number(evt.entity_id);
        if (S.threads.get(chId)?.loaded) fetchNew(chId);
        scheduleChannels({ notifyDm: true });
      } else if (evt.action === 'pinned') {
        const chId = Number(evt.entity_id);
        if (chId === S.channelId) loadPinned(chId);
      } else if (evt.action === 'mute_updated') {
        scheduleMutes();
      } else {
        scheduleChannels();
      }
    } else if (evt.scope === 'agents' && S.loaded) {
      scheduleAgents();
    }
  },

  isDirty() {
    const ta = shellEl()?.querySelector('.lv-input');
    if (ta && ta.value.trim()) return true;
    for (const text of S.drafts.values()) if (String(text).trim()) return true;
    for (const imgs of S.pendingImages.values()) if (imgs.length) return true;
    return false;
  },

  reset() {
    resetState('');
    lastRoot = null;
  },

  /** 供宿主侧栏导航徽章使用（可选）：只统计群聊 + 与当前登录本人直接相关的私聊未读，避免别人/Agent 之间的私聊顶红点打扰 */
  unreadCount() {
    const mine = me();
    return S.channels.reduce((sum, ch) => {
      if (ch.id === S.channelId && viewIsLive()) return sum;
      if (ch.kind === 'dm') {
        const members = Array.isArray(ch.member_handles) ? ch.member_handles : [];
        if (!mine || !members.includes(mine)) return sum;
      }
      return sum + unreadOf(ch);
    }, 0);
  },
};
