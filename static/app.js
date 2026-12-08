/**
 * Research Hub · 前端主逻辑（纯 ES Module，零第三方依赖）
 * v0.4：本机免密联动、无边框暗色视觉、里程碑 / 可裁决实验树 / 预注册假设 / 发现分类
 * v0.5：安全 fetch 流式 SSE 实时同步，数据静默热更新 + 新版本代码热切换（§9.2）
 */

// v0.6b（CONTRACT.md 10.4）：独立视图模块。视图模块只导出视图对象、不从 app.js 导入任何东西，
// 全部能力经 buildViewCtx() 注入，杜绝 ES Module 循环依赖。接口约定见 static/views/README.md。
import { assetsView } from './views/assets.js';
import { liveView } from './views/live.js';
import { overviewView } from './views/overview.js';
import { playgroundView } from './views/playground.js';
import {
  hydrateAuthMedia,
  mountRunDrawerViz,
  onVizEvent,
  renderRunsVizPane,
  resetVizCache,
} from './views/viz.js';

const VIEW_MODULES = {
  live: liveView,
  overview: overviewView,
  assets: assetsView,
  playground: playgroundView,
};
// 由视图模块自行处理（增量刷新）的实时事件 scope：不触发整项目工作区重载
const VIEW_MODULE_SCOPES = new Set(['chat', 'agents', 'assets', 'playgrounds', 'repos']);
const RUN_VIZ_MODES = new Set(['curves', 'stats', 'dag', 'gallery']);

// ============================================================================
// 1. 常量、状态与标签映射
// ============================================================================

const STORAGE_TOKEN_KEY = 'research_hub_token';
const STORAGE_PROJECT_KEY = 'research_hub_project';

const VIEW_META = {
  live: {
    title: '群聊',
    subtitle: '实时查看 Agent 团队群聊与私聊，随时插话确认',
    cta: '',
  },
  overview: {
    title: '总览',
    subtitle: '当前里程碑、项目计划要点、最近实验与待确认事项',
    cta: '',
  },
  assets: {
    title: '数据与模型',
    subtitle: '数据集、模型权重与代码仓库',
    cta: '',
  },
  playground: {
    title: 'Playground',
    subtitle: '团队互动服务与模型 Demo 应用广场（支持本地反代、静态托管与外部链接）',
    cta: '+ 添加应用',
  },
  gates: {
    title: '里程碑',
    subtitle: '阶段进度与验收清单：逐项勾选验收、附证据，确认通过或调整方向',
    cta: '+ 新建里程碑',
  },
  rqs: {
    title: '问题与假设',
    subtitle: '管理研究问题（RQ）、假设与实验证据',
    cta: '+ 新建研究问题',
  },
  runs: {
    title: '实验记录',
    subtitle: '对比多组实验指标、训练曲线、分支图与图表',
    cta: '+ 记录实验',
  },
  tasks: {
    title: '任务',
    subtitle: '4 列极简看板，呈现依赖阻塞与负责文件',
    cta: '+ 新建任务',
  },
  docs: {
    title: '文档与实验笔记',
    subtitle: '共享 Markdown 文档、批注与实验笔记',
    cta: '+ 新建文档',
  },
  feedback: {
    title: '报 Bug / 反馈',
    subtitle: '上报平台问题或体验建议，实时查看修复进度',
    cta: '+ 提交反馈',
  },
  users: {
    title: '成员管理',
    subtitle: '管理成员及 AI Agent 个人凭证与权限',
    cta: '+ 新增成员',
  },
};

const RQ_STATUS_MAP = {
  open: { label: '开放', cls: 'pill' },
  active: { label: '进行中', cls: 'pill pill-blue' },
  answered: { label: '已解答', cls: 'pill pill-green' },
  parked: { label: '搁置', cls: 'pill pill-amber' },
};

const HYP_STATUS_MAP = {
  open: { label: '待验证', cls: 'pill' },
  testing: { label: '验证中', cls: 'pill pill-blue' },
  supported: { label: '成立', cls: 'pill pill-green' },
  refuted: { label: '不成立', cls: 'pill pill-red' },
  inconclusive: { label: '尚无定论', cls: 'pill pill-amber' },
};

const RUN_STATUS_MAP = {
  planned: { label: '计划中', cls: 'pill' },
  queued: { label: '排队中', cls: 'pill pill-amber' },
  running: { label: '运行中', cls: 'pill pill-blue' },
  succeeded: { label: '已完成', cls: 'pill pill-green' },
  failed: { label: '失败', cls: 'pill pill-red' },
};

const TASK_STATUS_MAP = {
  todo: { label: '待办', cls: 'pill' },
  doing: { label: '进行中', cls: 'pill pill-blue' },
  review: { label: '待评审', cls: 'pill pill-amber' },
  done: { label: '已完成', cls: 'pill pill-green' },
  blocked: { label: '已阻塞', cls: 'pill pill-red' },
};

const PRIORITY_MAP = {
  p0: { label: 'P0', cls: 'pill pill-red' },
  p1: { label: 'P1', cls: 'pill pill-amber' },
  p2: { label: 'P2', cls: 'pill' },
};

const FEEDBACK_STATUS_MAP = {
  open: { label: '待处理', cls: 'pill pill-red' },
  fixing: { label: '修复中', cls: 'pill pill-blue' },
  fixed: { label: '已修复', cls: 'pill pill-green' },
  wontfix: { label: '暂不修复', cls: 'pill' },
};

const FEEDBACK_SEVERITY_MAP = {
  blocker: { label: '阻塞', cls: 'pill pill-red' },
  bug: { label: '缺陷', cls: 'pill pill-amber' },
  ux: { label: '体验', cls: 'pill pill-purple' },
  feature: { label: '建议', cls: 'pill pill-blue' },
};

/**
 * §10.4.2 侧栏 5 个主导航（顺序即数字键 1–5）。
 * 「研究与实验」「协作与文档」是页内分段容器：分段即既有渲染器（state.activeView 仍是 gates / rqs / runs / tasks / docs），
 * 其中「文档」「实验笔记」两个分段共用 docs 渲染器，以 state.docsSubTab 区分。
 * 报 Bug / 反馈（feedback）与成员管理（users）不进主导航，只从身份菜单进入。
 */
const NAV_ORDER = ['live', 'overview', 'research', 'assets', 'collab', 'playground'];

const NAV_META = {
  live: { title: '群聊' },
  overview: { title: '总览' },
  research: {
    title: '研究与实验',
    segments: [
      { id: 'gates', label: '里程碑' },
      { id: 'rqs', label: '问题与假设' },
      { id: 'runs', label: '实验记录' },
    ],
  },
  assets: { title: '数据与模型' },
  collab: {
    title: '任务与文档',
    segments: [
      { id: 'tasks', label: '任务' },
      { id: 'specs', label: '文档' },
      { id: 'findings', label: '实验笔记' },
    ],
  },
  playground: { title: 'Playground' },
};

/** 渲染器视图 → 所属主导航；feedback / users 等非导航路由返回空串 */
function navIdForView(view) {
  if (view === 'gates' || view === 'rqs' || view === 'runs') return 'research';
  if (view === 'tasks' || view === 'docs') return 'collab';
  return NAV_META[view] ? view : '';
}

/** 当前视图在其分段容器中的分段 id（无分段时为空串） */
function currentSegmentId() {
  if (state.activeView === 'docs') return state.docsSubTab === 'findings' ? 'findings' : 'specs';
  return NAV_META[navIdForView(state.activeView)]?.segments ? state.activeView : '';
}

/**
 * 解析 ?view= 深链（含 v0.5 旧视图 id）：
 * gates / rqs / runs / tasks / docs / feedback / users 原样可用；
 * 另支持 research / collab（进入其上次分段）与 specs / findings（协作与文档的两个文档分段）。
 */
function applyViewParam(raw) {
  const view = String(raw || '').trim();
  if (view === 'research') {
    state.activeView = state.researchSegment;
  } else if (view === 'collab') {
    state.activeView = 'tasks';
  } else if (view === 'specs' || view === 'findings') {
    state.docsSubTab = view;
    state.activeView = 'docs';
  } else if (VIEW_META[view]) {
    state.activeView = view;
  }
}

const CHECKPOINT_STATUS_MAP = {
  upcoming: { label: '未开始', cls: 'pill' },
  active: { label: '进行中', cls: 'pill pill-blue pill-dot' },
  awaiting_signoff: { label: '待确认', cls: 'pill pill-purple pill-dot' },
  passed: { label: '已通过', cls: 'pill pill-green' },
  pivoted: { label: '已调整方向', cls: 'pill pill-amber' },
};

const VERDICT_MAP = {
  pending: { label: '待定', cls: 'pill' },
  keep: { label: '保留', cls: 'pill pill-green' },
  discard: { label: '舍弃', cls: 'pill pill-purple' },
  crash: { label: '报错', cls: 'pill pill-red' },
  inconclusive: { label: '待定论', cls: 'pill pill-amber' },
};

const FINDING_KIND_MAP = {
  observation: { label: '实验观察', cls: 'pill pill-blue' },
  postmortem: { label: '失败复盘', cls: 'pill pill-red' },
  pivot: { label: '方向调整', cls: 'pill pill-amber' },
  literature: { label: '论文笔记', cls: 'pill pill-purple' },
};

const LOCAL_BYPASS_AUTH_TYPE = 'localhost_bypass';

const USER_ROLE_MAP = {
  admin: { label: '管理员', cls: 'pill pill-amber' },
  member: { label: '成员', cls: 'pill pill-green' },
  agent: { label: 'Agent', cls: 'pill pill-blue' },
};

const state = {
  token: '',
  identityProbing: false,
  me: null, // { user_id, username, display_name, role, auth_type, token_id, token_label }
  operator: '',
  health: null,
  projects: [],
  currentProjectSlug: '',
  activeView: 'live', // §10.4.2：默认首页为 群聊
  // 分段容器各自记住上次停留的分段，重渲染 / 切换导航后保持
  researchSegment: 'gates', // gates | rqs | runs
  collabSegment: 'tasks', // tasks | specs | findings
  loading: false,
  lastSyncedAt: null,

  // 项目核心数据
  rqs: [],
  allRuns: [],
  runs: [],
  compare: { runs: [], metric_keys: [], best_by_metric: {}, grouped_by_exp_group: null },
  allTasks: [],
  tasks: [],
  docs: [],
  activeDocSlug: '',
  activeDoc: null,
  findings: [],
  brief: null,
  checkpoints: [],
  checkpointsSource: 'api', // 'api' | 'brief'（后端尚未提供列表接口时退回 brief.checkpoints）
  allFeedbacks: [],
  feedbacks: [],
  users: [],

  // 视图局部 UI 状态
  cpFilterStatus: 'all',
  cpEvidenceEditing: '', // `${cpId}:${criterionId}`
  cpBusyIds: new Set(),
  cpFlashId: null,

  rqFilterStatus: 'all',
  rqSearch: '',
  collapsedRqIds: new Set(),

  runFilterHypId: '',
  runFilterGroup: '',
  runFilterStatus: '',
  runSearch: '',
  metricDirections: {}, // { [metricKey]: 'max' | 'min' }
  showAllMetricCols: false,
  runViewMode: 'lineage', // 'lineage' 逐 Run 谱系 | 'grouped' 按组 mean ± std

  taskReadyOnly: false,
  taskFilterPriority: 'all',
  taskFilterRqId: '',
  taskSearch: '',

  docsSubTab: 'specs', // 'specs' | 'findings'
  docViewMode: 'read', // 'read' | 'split' | 'edit'
  docDraftTitle: '',
  docDraftContent: '',
  docBaseVersion: null,
  docDirty: false,
  docConflict: null, // { expectedVersion, serverVersion, serverDoc }
  commentFilter: 'open', // 'open' | 'resolved' | 'all'
  commentDraftAnchor: '',
  commentDraftBody: '',

  findingFilterKind: 'all', // 'all' | observation | postmortem | pivot | literature
  findingFilterRqId: '',
  findingFilterTag: '',
  findingSearch: '',

  feedbackFilterStatus: 'all', // 'all' | 'open' | 'fixing' | 'fixed' | 'wontfix'
  feedbackFilterSeverity: '',
  feedbackOnlyCurrentProject: false,
  feedbackSearch: '',
  feedbackQuickExpanded: false,

  userFilterRole: 'all', // 'all' | 'member' | 'agent' | 'admin'
  userFilterActive: 'all', // 'all' | 'active' | 'inactive'
  userSearch: '',
};

// 一次性签发 Token 弹窗的临时内存引用（严禁落 localStorage/state，关闭弹窗或登出立即清零）
let ephemeralIssuedSecrets = null;

// DOM 引用缓存
const dom = {};

function isAdmin() {
  return state.me?.role === 'admin';
}

/** 本机回环免密身份（§8.1：无 Authorization 头时由服务端赋予 local-admin） */
function isLocalBypass() {
  return !state.token && state.me?.auth_type === LOCAL_BYPASS_AUTH_TYPE;
}

/** 已进入工作区：持有 Token，或已被服务端识别为本机免密身份 */
function isSignedIn() {
  return Boolean(state.token) || Boolean(state.me);
}

/**
 * 兼容内网非 HTTPS（非 Secure Context）的一键剪贴板复制工具
 */
async function copyTextSafe(text, label = '内容') {
  const str = String(text ?? '');
  if (!str) return false;
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(str);
      showToast(`已复制${label}`, 'success', 2200);
      return true;
    }
  } catch {
    // 非 HTTPS 或权限受限时降级至隐藏 textarea + execCommand
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = str;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.pointerEvents = 'none';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, str.length);
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false;
    ta.remove();
    if (ok) {
      showToast(`已复制${label}`, 'success', 2200);
      return true;
    }
  } catch {
    // ignore
  }
  showToast(`自动复制受限，请手动选中复制${label}`, 'warn', 3600);
  return false;
}

// ============================================================================
// 2. 安全转义、格式化与无 XSS Markdown 渲染器
// ============================================================================

/**
 * 严格 HTML 实体转义，阻断所有 HTML / 属性注入 XSS
 */
function escapeHtml(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * 校验链接 URL 协议白名单，坚决阻止 javascript: / data: / vbscript:
 */
function sanitizeHref(rawUrl) {
  const cleaned = String(rawUrl || '')
    .trim()
    .replace(/[\u0000-\u001F\u007F\s]+/g, '');
  if (!cleaned || /[<>"'`]/.test(cleaned)) return null;
  // 反解码实体并二次清除控制字符后再判断协议，避免 &#x09;javascript: / &#106;avascript: 绕过
  const probe = cleaned
    .replace(/&amp;/gi, '&')
    .replace(/&#x([0-9a-f]+);?/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/&#(\d+);?/g, (_, dec) => String.fromCharCode(parseInt(dec, 10)))
    .replace(/[\u0000-\u001F\u007F\s]+/g, '');
  if (/^(https?:\/\/|mailto:|\/(?!\/)|#)/i.test(probe)) {
    return cleaned;
  }
  return null;
}

/**
 * 行内 Markdown 安全渲染（先全量 escapeHtml，再转换安全语法）
 */
function renderInlineMarkdown(raw) {
  let text = escapeHtml(String(raw ?? '').replace(/\u0000/g, ''));
  const inlineCodes = [];
  const inlineLinks = [];

  // 1) 保护行内代码 `...`
  text = text.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = inlineCodes.length;
    inlineCodes.push(`<code>${code}</code>`);
    return `\u0000ICODE${idx}\u0000`;
  });

  // 1.5) 安全同源科研图表 ![alt](/api/media/<id>/content)（严格白名单，受鉴权 Blob 加载，点击灯箱放大）
  text = text.replace(/!\[([^\]]*)\]\((\/api\/media\/\d+\/content)\)/g, (_, alt, mediaPath) => {
    const idx = inlineLinks.length;
    const cap = alt ? `<figcaption class="md-media-cap">${alt}</figcaption>` : '';
    inlineLinks.push(
      `<figure class="md-media-figure"><img class="md-media-img" data-media-src="${mediaPath}" alt="${alt || '科研图表'}" />${cap}</figure>`
    );
    return `\u0000ILINK${idx}\u0000`;
  });

  // 2) 安全链接 [label](url)（放入占位符防止 URL 内 * / ~~ 被后续格式正则破坏 HTML 结构）
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const safeUrl = sanitizeHref(url);
    if (!safeUrl) {
      return `${label} (${url})`;
    }
    const formattedLabel = label
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/~~([^~]+)~~/g, '<del>$1</del>')
      .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    const idx = inlineLinks.length;
    inlineLinks.push(`<a href="${safeUrl}" target="_blank" rel="noopener noreferrer">${formattedLabel}</a>`);
    return `\u0000ILINK${idx}\u0000`;
  });

  // 3) 粗体、删除线、斜体
  text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/~~([^~]+)~~/g, '<del>$1</del>');
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

  // 4) 还原安全链接与行内代码（链接 label 中可能包含行内代码占位符，先还原链接再还原代码）
  text = text.replace(/\u0000ILINK(\d+)\u0000/g, (_, idx) => inlineLinks[Number(idx)] || '');
  text = text.replace(/\u0000ICODE(\d+)\u0000/g, (_, idx) => inlineCodes[Number(idx)] || '');
  return text;
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|') && !trimmed.endsWith('\\|')) trimmed = trimmed.slice(0, -1);
  const cells = [];
  let current = '';
  let inCode = false;
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === '\\' && i + 1 < trimmed.length && trimmed[i + 1] === '|') {
      current += '|';
      i += 1;
      continue;
    }
    if (ch === '`') {
      inCode = !inCode;
      current += ch;
      continue;
    }
    if (ch === '|' && !inCode) {
      cells.push(current.trim());
      current = '';
      continue;
    }
    current += ch;
  }
  cells.push(current.trim());
  return cells;
}

function isTableSeparator(line) {
  const trimmed = line.trim();
  if (!trimmed.includes('|') || !trimmed.includes('-')) return false;
  const cells = splitTableRow(trimmed);
  return cells.length > 0 && cells.every((c) => /^:?-{1,}:?$/.test(c));
}

function parseTableAlignments(line) {
  return splitTableRow(line).map((cell) => {
    const left = cell.startsWith(':');
    const right = cell.endsWith(':');
    if (left && right) return 'center';
    if (right) return 'right';
    return 'left';
  });
}

/**
 * 零依赖安全 GFM Markdown 渲染器
 * - 完整支持标题、表格、围栏代码块、引用块、列表、分割线、加粗/斜体/代码/白名单链接
 * - 严禁直接透传原始 HTML 标签，100% 防范 XSS
 */
function renderMarkdownSafe(markdown) {
  if (!markdown || !String(markdown).trim()) {
    return '<p class="empty-desc">暂无内容</p>';
  }

  const normalized = String(markdown).replace(/\u0000/g, '').replace(/\r\n?/g, '\n');
  const codeBlocks = [];

  // 抽取围栏代码块（内容严格 escapeHtml）
  const withPlaceholders = normalized.replace(/```([a-zA-Z0-9_+-]*)[ \t]*\n([\s\S]*?)```/g, (_, lang, code) => {
    const safeLang = /^[a-zA-Z0-9_+-]+$/.test(lang) ? ` class="language-${lang}"` : '';
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre><code${safeLang}>${escapeHtml(code.replace(/\n$/, ''))}</code></pre>`);
    return `\n\u0000CODEBLOCK${idx}\u0000\n`;
  });

  const html = renderBlocks(withPlaceholders.split('\n'));
  return html.replace(/\u0000CODEBLOCK(\d+)\u0000/g, (_, idx) => codeBlocks[Number(idx)] || '');
}

function renderBlocks(lines) {
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // 代码块占位符
    if (/^\u0000CODEBLOCK\d+\u0000$/.test(trimmed)) {
      out.push(trimmed);
      i += 1;
      continue;
    }

    // 独立安全科研/聊天图片行：直接输出块级 <figure>，避免被 <p> 包裹导致结构拆分
    const mediaLineMatch = trimmed.match(/^!\[([^\]]*)\]\((\/api\/media\/\d+\/content)\)$/);
    if (mediaLineMatch) {
      const alt = escapeHtml(mediaLineMatch[1]);
      const mediaPath = mediaLineMatch[2];
      const cap = alt ? `<figcaption class="md-media-cap">${alt}</figcaption>` : '';
      out.push(
        `<figure class="md-media-figure"><img class="md-media-img" data-media-src="${mediaPath}" alt="${alt || '图片'}" />${cap}</figure>`
      );
      i += 1;
      continue;
    }

    // 标题 h1-h6
    const headingMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      out.push(`<h${level}>${renderInlineMarkdown(headingMatch[2].trim())}</h${level}>`);
      i += 1;
      continue;
    }

    // 水平分割线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push('<hr />');
      i += 1;
      continue;
    }

    // 引用块
    if (/^>\s?/.test(trimmed)) {
      const quoteLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      out.push(`<blockquote>${renderBlocks(quoteLines)}</blockquote>`);
      continue;
    }

    // GFM 表格
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(trimmed);
      const aligns = parseTableAlignments(lines[i + 1]);
      i += 2;
      const rows = [];
      while (i < lines.length) {
        const rowTrimmed = lines[i].trim();
        if (!rowTrimmed || !rowTrimmed.includes('|')) break;
        rows.push(splitTableRow(rowTrimmed));
        i += 1;
      }
      const thead = headers
        .map((cell, idx) => {
          const align = aligns[idx] || 'left';
          return `<th style="text-align:${align}">${renderInlineMarkdown(cell)}</th>`;
        })
        .join('');
      const tbody = rows
        .map((row) => {
          const tds = headers
            .map((_, idx) => {
              const align = aligns[idx] || 'left';
              return `<td style="text-align:${align}">${renderInlineMarkdown(row[idx] ?? '')}</td>`;
            })
            .join('');
          return `<tr>${tds}</tr>`;
        })
        .join('');
      out.push(`<div class="md-table-wrap"><table><thead><tr>${thead}</tr></thead><tbody>${tbody}</tbody></table></div>`);
      continue;
    }

    // 无序列表（保留缩进子项层级视觉）
    if (/^[-*+]\s+/.test(trimmed)) {
      const items = [];
      const baseIndent = (line.match(/^(\s*)/)?.[1] || '').length;
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const indent = (lines[i].match(/^(\s*)/)?.[1] || '').length;
        const subCls = indent > baseIndent ? ' class="md-sub-li"' : '';
        items.push(`<li${subCls}>${renderInlineMarkdown(lines[i].replace(/^\s*[-*+]\s+/, ''))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }

    // 有序列表
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ''))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }

    // 普通段落（合并连续非特殊行）
    const paraLines = [];
    while (i < lines.length) {
      const curr = lines[i].trim();
      if (
        !curr ||
        /^\u0000CODEBLOCK\d+\u0000$/.test(curr) ||
        /^(#{1,6})\s+/.test(curr) ||
        /^(-{3,}|\*{3,}|_{3,})$/.test(curr) ||
        /^>\s?/.test(curr) ||
        /^[-*+]\s+/.test(curr) ||
        /^\d+\.\s+/.test(curr) ||
        (curr.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
      ) {
        break;
      }
      paraLines.push(renderInlineMarkdown(curr));
      i += 1;
    }
    if (paraLines.length > 0) {
      out.push(`<p>${paraLines.join('<br />')}</p>`);
    }
  }

  return out.join('\n');
}

function formatDateTime(isoStr) {
  if (!isoStr) return '—';
  const date = new Date(isoStr);
  if (Number.isNaN(date.getTime())) return String(isoStr);
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatRelativeTime(isoStr) {
  if (!isoStr) return '—';
  const date = new Date(isoStr);
  if (Number.isNaN(date.getTime())) return String(isoStr);
  const diffSec = Math.floor((Date.now() - date.getTime()) / 1000);
  if (diffSec < 60) return '刚刚';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
  return formatDateTime(isoStr);
}

function formatMetricValue(val) {
  if (val === null || val === undefined || val === '') return '—';
  if (typeof val === 'number') {
    if (!Number.isFinite(val)) return String(val);
    if (Number.isInteger(val)) return String(val);
    return Math.abs(val) < 0.001 && val !== 0 ? val.toExponential(2) : Number(val.toFixed(4)).toString();
  }
  return String(val);
}

function parseIntList(raw) {
  return String(raw || '')
    .split(/[\s,，]+/)
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => Number.parseInt(s, 10))
    .filter((n) => Number.isInteger(n) && n > 0);
}

function parseStringList(raw) {
  return String(raw || '')
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseLineList(raw) {
  return String(raw || '')
    .split(/\r?\n+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseOptionalInt(raw) {
  const s = String(raw ?? '').trim();
  if (!s) return null;
  const n = Number.parseInt(s, 10);
  return Number.isInteger(n) ? n : null;
}

function parseJsonObjectInput(raw, fieldLabel) {
  const s = String(raw || '').trim();
  if (!s) return {};
  let parsed;
  try {
    parsed = JSON.parse(s);
  } catch {
    throw new Error(`${fieldLabel} 不是合法的 JSON 格式`);
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`${fieldLabel} 必须是 JSON 对象（例如 {"lr": 1e-4}）`);
  }
  return parsed;
}

function renderBadge(status, map) {
  const item = map[status] || { label: status || '未知', cls: 'pill' };
  return `<span class="${item.cls}">${escapeHtml(item.label)}</span>`;
}

// ---------------------------------------------------------------------------
// v0.4 字段容错归一化：后端未升级 / 旧数据缺字段时一律回落到契约默认值
// ---------------------------------------------------------------------------

function toIntOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = typeof value === 'number' ? value : Number.parseInt(String(value), 10);
  return Number.isInteger(n) ? n : null;
}

function clampConfidence(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 50;
  return Math.min(100, Math.max(0, Math.round(n)));
}

function normalizeHypothesis(h) {
  return {
    ...h,
    falsification_criteria: typeof h?.falsification_criteria === 'string' ? h.falsification_criteria : '',
    critique: typeof h?.critique === 'string' ? h.critique : '',
    confidence: clampConfidence(h?.confidence ?? 50),
  };
}

function normalizeRq(rq) {
  return {
    ...rq,
    hypotheses: Array.isArray(rq?.hypotheses) ? rq.hypotheses.map(normalizeHypothesis) : [],
  };
}

function normalizeRun(run) {
  const verdict = typeof run?.verdict === 'string' && VERDICT_MAP[run.verdict] ? run.verdict : 'pending';
  return {
    ...run,
    parent_run_id: toIntOrNull(run?.parent_run_id),
    delta_summary: typeof run?.delta_summary === 'string' ? run.delta_summary : '',
    seed: toIntOrNull(run?.seed),
    verdict,
    verdict_reason: typeof run?.verdict_reason === 'string' ? run.verdict_reason : '',
  };
}

function normalizeFinding(f) {
  const kind = typeof f?.kind === 'string' && FINDING_KIND_MAP[f.kind] ? f.kind : 'observation';
  return { ...f, kind };
}

function normalizeCriterion(c, index) {
  const obj = c && typeof c === 'object' ? c : { item: String(c ?? '') };
  return {
    id: String(obj.id ?? `c${index + 1}`),
    item: String(obj.item ?? ''),
    passed: Boolean(obj.passed),
    evidence_ref: String(obj.evidence_ref ?? ''),
  };
}

function normalizeCheckpoint(cp) {
  const criteria = (Array.isArray(cp?.gate_criteria) ? cp.gate_criteria : []).map(normalizeCriterion);
  const status = CHECKPOINT_STATUS_MAP[cp?.status] ? cp.status : 'upcoming';
  return {
    ...cp,
    code: String(cp?.code ?? ''),
    title: String(cp?.title ?? ''),
    stage: String(cp?.stage ?? ''),
    description: String(cp?.description ?? ''),
    status,
    decision_note: String(cp?.decision_note ?? ''),
    signed_off_by: String(cp?.signed_off_by ?? ''),
    signed_off_at: cp?.signed_off_at || null,
    gate_criteria: criteria,
    linked_rq_ids: (Array.isArray(cp?.linked_rq_ids) ? cp.linked_rq_ids : []).map(toIntOrNull).filter((n) => n !== null),
    linked_run_ids: (Array.isArray(cp?.linked_run_ids) ? cp.linked_run_ids : []).map(toIntOrNull).filter((n) => n !== null),
    passed_count: criteria.filter((c) => c.passed).length,
    total_count: criteria.length,
  };
}

/** 里程碑按编号自然排序（CP-1, CP-2 … CP-10） */
function compareCheckpoints(a, b) {
  const na = Number.parseInt(String(a.code).replace(/^\D+/, ''), 10);
  const nb = Number.parseInt(String(b.code).replace(/^\D+/, ''), 10);
  if (Number.isInteger(na) && Number.isInteger(nb) && na !== nb) return na - nb;
  const byCode = String(a.code).localeCompare(String(b.code), 'zh-CN', { numeric: true });
  return byCode !== 0 ? byCode : (a.id ?? 0) - (b.id ?? 0);
}

/**
 * 证据引用安全渲染：仅当通过 sanitizeHref 且为 http(s) 绝对链接时渲染为外链；
 * `#12` / `run #12` 渲染为可点 Run 芯片；其余一律实体转义为纯文本。
 */
function renderEvidenceRef(ref) {
  const raw = String(ref ?? '').trim();
  if (!raw) return '';
  const runMatch = raw.match(/^(?:run\s*)?#(\d+)$/i);
  if (runMatch) {
    return `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(runMatch[1])}" title="查看证据 Run">Run #${escapeHtml(runMatch[1])}</button>`;
  }
  const safe = sanitizeHref(raw);
  if (safe && /^https?:\/\//i.test(safe)) {
    return `<a href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer">${escapeHtml(raw)}</a>`;
  }
  return `<span class="ev-text">${escapeHtml(raw)}</span>`;
}

/** 样本统计（n ≥ 2 用样本标准差，n = 1 记 0），与契约 compare_runs 口径一致 */
function summarizeNumbers(values) {
  const nums = values.filter((v) => typeof v === 'number' && Number.isFinite(v));
  const n = nums.length;
  if (n === 0) return null;
  const mean = nums.reduce((a, b) => a + b, 0) / n;
  const std = n >= 2 ? Math.sqrt(nums.reduce((acc, v) => acc + (v - mean) ** 2, 0) / (n - 1)) : 0;
  return { n, mean, std, min: Math.min(...nums), max: Math.max(...nums) };
}

/** 后端未提供 grouped_by_exp_group 时的前端兜底聚合 */
function computeGroupedFallback(runs) {
  const groups = new Map();
  for (const r of runs) {
    const g = String(r.exp_group || '').trim();
    if (!g) continue;
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(r);
  }
  return [...groups.entries()]
    .sort(([a], [b]) => a.localeCompare(b, 'zh-CN', { numeric: true }))
    .map(([expGroup, list]) => {
      const verdicts = {};
      const seeds = [];
      const metricKeys = new Set();
      for (const r of list) {
        verdicts[r.verdict] = (verdicts[r.verdict] || 0) + 1;
        if (r.seed !== null && r.seed !== undefined) seeds.push(r.seed);
        for (const [k, v] of Object.entries(r.metrics || {})) {
          if (typeof v === 'number') metricKeys.add(k);
        }
      }
      const metricsSummary = {};
      for (const k of metricKeys) {
        const summary = summarizeNumbers(list.map((r) => r.metrics?.[k]));
        if (summary) metricsSummary[k] = summary;
      }
      return {
        exp_group: expGroup,
        run_ids: list.map((r) => r.id),
        n_runs: list.length,
        seeds,
        verdicts,
        metrics_summary: metricsSummary,
      };
    });
}

// ============================================================================
// 3. 鉴权管理与 REST API 客户端
// ============================================================================

class ApiError extends Error {
  constructor(status, message, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

/**
 * 启动时解析 ?token= 参数：写入 localStorage 并立即通过 history.replaceState 清洗 URL
 */
function bootstrapFromUrl() {
  const url = new URL(window.location.href);
  if (url.searchParams.has('token')) {
    const incoming = (url.searchParams.get('token') || '').trim();
    if (incoming) {
      localStorage.setItem(STORAGE_TOKEN_KEY, incoming);
    }
    url.searchParams.delete('token');
    const cleanSearch = url.searchParams.toString();
    const cleanUrl = `${url.pathname}${cleanSearch ? `?${cleanSearch}` : ''}${url.hash}`;
    window.history.replaceState({}, document.title, cleanUrl);
  }

  state.token = (localStorage.getItem(STORAGE_TOKEN_KEY) || '').trim();
  state.me = null;
  state.operator = '';

  const urlProject = (url.searchParams.get('project') || '').trim();
  const savedProject = (localStorage.getItem(STORAGE_PROJECT_KEY) || '').trim();
  state.currentProjectSlug = urlProject || savedProject;

  applyViewParam(url.searchParams.get('view'));
}

function unresolvedFeedbackCount() {
  return state.allFeedbacks.filter((f) => f.status === 'open' || f.status === 'fixing').length;
}

/**
 * §10.4.2 侧栏底部极简 1 行身份卡：头像 + 显示名 + 角色；点击弹出轻菜单。
 * 未识别身份时整行即「登录」入口。
 */
function updateTokenUi() {
  if (dom.btnCopyPrompt) {
    dom.btnCopyPrompt.disabled = !state.me;
  }
  if (dom.btnCopyMemberPrompt) {
    dom.btnCopyMemberPrompt.disabled = !state.me;
  }
  if (!dom.identityCard) return;

  const card = dom.identityCard;
  card.classList.toggle('is-local', isLocalBypass());
  card.classList.toggle('connected', Boolean(state.me));

  if (!state.me) {
    closeIdentityMenu();
    card.dataset.action = state.identityProbing ? '' : 'open-token-modal';
    card.removeAttribute('aria-haspopup');
    const text = state.identityProbing ? '正在识别身份…' : state.token ? '正在校验登录身份…' : '未登录 · 点击输入个人 Token';
    setHtmlIfChanged(card, `
      <span class="identity-avatar" aria-hidden="true">?</span>
      <span class="identity-text">${escapeHtml(text)}</span>
    `);
    return;
  }

  card.dataset.action = 'toggle-identity-menu';
  card.setAttribute('aria-haspopup', 'menu');
  const local = isLocalBypass();
  const displayName = local ? state.me.display_name || '本机管理员' : state.me.display_name || state.me.username || '未知用户';
  const role = state.me.role || (local ? 'admin' : 'member');
  const roleLabel = local ? '本机免密' : USER_ROLE_MAP[role]?.label || role;
  const roleCls = local ? 'role-local' : role === 'admin' ? 'role-admin' : role === 'agent' ? 'role-agent' : 'role-member';
  const avatarChar = local ? '本' : displayName.trim().slice(0, 1).toUpperCase() || '?';
  const alert = unresolvedFeedbackCount() > 0;

  card.title = `@${state.me.username || 'unknown'}`;
  setHtmlIfChanged(card, `
    <span class="identity-avatar ${roleCls}" aria-hidden="true">${escapeHtml(avatarChar)}${alert ? '<span class="identity-alert-dot"></span>' : ''}</span>
    <span class="identity-text">
      <span class="identity-display">${escapeHtml(displayName)}</span>
      <span class="identity-role">${escapeHtml(roleLabel)}</span>
    </span>
    <svg class="identity-chevron" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="7 15 12 10 17 15"></polyline></svg>
  `);
  if (isIdentityMenuOpen()) renderIdentityMenu();
}

/** 外壳区域频繁随数据刷新重绘：内容未变时不动 DOM，避免打断悬停 / 焦点 */
const lastShellHtml = new WeakMap();
function setHtmlIfChanged(el, html) {
  if (lastShellHtml.get(el) === html) return;
  lastShellHtml.set(el, html);
  el.innerHTML = html;
}

function isIdentityMenuOpen() {
  return Boolean(dom.identityMenu) && !dom.identityMenu.classList.contains('hidden');
}

/** 身份轻菜单：问题反馈（未解决红点）、管理员成员管理 / 邀请朋友、个人 Token 重置凭证、切换 / 退出登录 */
function renderIdentityMenu() {
  if (!dom.identityMenu || !state.me) return;
  const unresolved = unresolvedFeedbackCount();
  const local = isLocalBypass();
  const items = [];
  const item = (action, label, { extra = '', danger = false } = {}) =>
    `<button class="identity-menu-item${danger ? ' is-danger' : ''}" type="button" role="menuitem" data-action="${action}">
      <span>${escapeHtml(label)}</span>${extra}
    </button>`;

  items.push(
    item('menu-feedback', '问题反馈', {
      extra: unresolved > 0
        ? `<span class="menu-alert" title="${escapeHtml(unresolved)} 条未解决"><span class="menu-alert-dot" aria-hidden="true"></span>${escapeHtml(unresolved)}</span>`
        : '',
    })
  );
  if (isAdmin()) {
    items.push(item('menu-users', '成员管理'));
    items.push(item('menu-invite', '邀请朋友'));
  }
  if (state.me.auth_type === 'user_token' && state.token) {
    items.push(item('menu-rotate-token', '重置接入凭证'));
  }
  const tail = [];
  if (local) {
    tail.push(item('open-token-modal', '切换为个人 Token 登录'));
  } else {
    tail.push(item('open-token-modal', '切换账号'));
    if (state.token) tail.push(item('logout-session', '退出登录', { danger: true }));
  }

  const sub = local ? '本机回环免密直连' : `@${state.me.username || 'unknown'}${state.me.token_label ? ` · ${state.me.token_label}` : ''}`;
  setHtmlIfChanged(dom.identityMenu, `
    <div class="identity-menu-head">${escapeHtml(sub)}</div>
    <div class="identity-menu-group">${items.join('')}</div>
    <div class="identity-menu-group">${tail.join('')}</div>
  `);
}

function openIdentityMenu() {
  if (!dom.identityMenu || !state.me) return;
  renderIdentityMenu();
  dom.identityMenu.classList.remove('hidden');
  dom.identityCard.setAttribute('aria-expanded', 'true');
  dom.identityMenu.querySelector('.identity-menu-item')?.focus({ preventScroll: true });
}

function closeIdentityMenu() {
  if (!dom.identityMenu || dom.identityMenu.classList.contains('hidden')) return;
  dom.identityMenu.classList.add('hidden');
  dom.identityCard?.setAttribute('aria-expanded', 'false');
}

function openTokenModal(errorMessage = '') {
  const alreadyOpen = !dom.tokenOverlay.classList.contains('hidden');
  if (dom.btnTokenClear) {
    // 未持有 Token（含本机免密）时无「退出」可言
    dom.btnTokenClear.classList.toggle('hidden', !state.token);
  }
  if (!alreadyOpen) {
    dom.tokenInput.value = '';
  }
  if (errorMessage) {
    dom.tokenErrorBanner.textContent = errorMessage;
    dom.tokenErrorBanner.classList.remove('hidden');
  } else {
    dom.tokenErrorBanner.textContent = '';
    dom.tokenErrorBanner.classList.add('hidden');
  }
  dom.tokenOverlay.classList.remove('hidden');
  if (!alreadyOpen) {
    window.setTimeout(() => dom.tokenInput.focus(), 30);
  }
}

function closeTokenModal() {
  dom.tokenOverlay.classList.add('hidden');
  onLiveUiSettled();
}

function extractApiErrorMessage(status, data, fallbackText) {
  if (data && typeof data === 'object') {
    const detail = data.detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((d) => {
          const loc = Array.isArray(d.loc) ? d.loc.join('.') : '';
          return loc ? `${loc}: ${d.msg || JSON.stringify(d)}` : (d.msg || JSON.stringify(d));
        })
        .join('；');
    }
    if (detail && typeof detail === 'object') {
      return detail.message || detail.error || JSON.stringify(detail);
    }
    if (typeof data.message === 'string') return data.message;
    if (typeof data.error === 'string') return data.error;
  }
  return fallbackText || `请求失败（HTTP ${status}）`;
}

async function apiRequest(path, { method = 'GET', body = undefined, skipAuth = false } = {}) {
  const headers = { Accept: 'application/json' };
  if (!skipAuth && state.token) {
    headers.Authorization = `Bearer ${state.token}`;
  }
  const init = { method, headers };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }

  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    throw new ApiError(0, `网络请求失败：${err.message || '无法连接到后端服务'}`);
  }

  const contentType = res.headers.get('content-type') || '';
  let data = null;
  if (res.status !== 204) {
    if (contentType.includes('application/json')) {
      try {
        data = await res.json();
      } catch {
        data = null;
      }
    } else {
      const text = await res.text();
      data = text ? { detail: text } : null;
    }
  }

  if (res.status === 401 && !skipAuth) {
    openTokenModal(
      state.token
        ? '鉴权失败（401）：请检查或重新输入正确的 Bearer Token。'
        : '当前不是本机访问或本机免密已关闭（401），请输入个人 Token 登录。'
    );
    throw new ApiError(401, '未授权（401），请提供有效的 Bearer Token', data);
  }

  if (!res.ok) {
    const message = extractApiErrorMessage(res.status, data, res.statusText);
    throw new ApiError(res.status, message, data);
  }

  return data;
}

const api = {
  health: () => apiRequest('/health', { skipAuth: true }),
  getMe: () => apiRequest('/api/me'),
  listUsers: () => apiRequest('/api/admin/users'),
  createUser: (payload) => apiRequest('/api/admin/users', { method: 'POST', body: payload }),
  updateUser: (userId, payload) =>
    apiRequest(`/api/admin/users/${encodeURIComponent(userId)}`, { method: 'PATCH', body: payload }),
  issueUserToken: (userId, label = 'default') =>
    apiRequest(`/api/admin/users/${encodeURIComponent(userId)}/tokens`, { method: 'POST', body: { label } }),
  revokeToken: (tokenId) =>
    apiRequest(`/api/admin/tokens/${encodeURIComponent(tokenId)}`, { method: 'DELETE' }),
  // §10.5 / §11.5：主 / 独立辅 Agent 提示词（接口本身绝不返回明文 Token）、邀请地址、个人凭证轮换
  getAgentPrompt: (slug, origin, role = 'lead') =>
    apiRequest(
      `/api/projects/${encodeURIComponent(slug)}/agent-prompt?origin=${encodeURIComponent(origin)}&role=${encodeURIComponent(role)}`
    ),
  listInviteOrigins: () => apiRequest('/api/admin/invite-origins'),
  rotateMyToken: () => apiRequest('/api/me/token/rotate', { method: 'POST' }),
  listProjects: () => apiRequest('/api/projects'),
  createProject: (payload) => apiRequest('/api/projects', { method: 'POST', body: payload }),
  getBrief: (slug) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/brief?compact=true`),

  listRqs: (slug) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/rqs`),
  createRq: (slug, payload) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/rqs`, { method: 'POST', body: payload }),
  updateRq: (rqId, payload) => apiRequest(`/api/rqs/${encodeURIComponent(rqId)}`, { method: 'PATCH', body: payload }),

  createHypothesis: (slug, payload) =>
    apiRequest(`/api/projects/${encodeURIComponent(slug)}/hypotheses`, { method: 'POST', body: payload }),
  updateHypothesis: (hypId, payload) =>
    apiRequest(`/api/hypotheses/${encodeURIComponent(hypId)}`, { method: 'PATCH', body: payload }),

  listRuns: (slug, params = {}) => {
    const qs = new URLSearchParams();
    if (params.hypothesis_id) qs.set('hypothesis_id', String(params.hypothesis_id));
    if (params.exp_group) qs.set('exp_group', String(params.exp_group));
    if (params.status) qs.set('status', String(params.status));
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return apiRequest(`/api/projects/${encodeURIComponent(slug)}/runs${suffix}`);
  },
  createRun: (slug, payload) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/runs`, { method: 'POST', body: payload }),
  updateRun: (runId, payload) => apiRequest(`/api/runs/${encodeURIComponent(runId)}`, { method: 'PATCH', body: payload }),
  compareRuns: (slug, hypothesisId = '') => {
    const qs = hypothesisId ? `?hypothesis_id=${encodeURIComponent(hypothesisId)}` : '';
    return apiRequest(`/api/projects/${encodeURIComponent(slug)}/runs/compare${qs}`);
  },

  listTasks: (slug, params = {}) => {
    const qs = new URLSearchParams();
    if (params.status) qs.set('status', String(params.status));
    if (params.ready_only) qs.set('ready_only', 'true');
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return apiRequest(`/api/projects/${encodeURIComponent(slug)}/tasks${suffix}`);
  },
  createTask: (slug, payload) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/tasks`, { method: 'POST', body: payload }),
  claimTask: (taskId, assignee) =>
    apiRequest(`/api/tasks/${encodeURIComponent(taskId)}/claim`, { method: 'POST', body: { assignee } }),
  updateTask: (taskId, payload) => apiRequest(`/api/tasks/${encodeURIComponent(taskId)}`, { method: 'PATCH', body: payload }),

  listDocs: (slug) => apiRequest(`/api/projects/${encodeURIComponent(slug)}/docs`),
  getDoc: (slug, docSlug) =>
    apiRequest(`/api/projects/${encodeURIComponent(slug)}/docs/${encodeURIComponent(docSlug)}`),
  upsertDoc: (slug, docSlug, payload) =>
    apiRequest(`/api/projects/${encodeURIComponent(slug)}/docs/${encodeURIComponent(docSlug)}`, {
      method: 'PUT',
      body: payload,
    }),
  addDocComment: (docId, payload) =>
    apiRequest(`/api/docs/${encodeURIComponent(docId)}/comments`, { method: 'POST', body: payload }),
  updateComment: (commentId, status) =>
    apiRequest(`/api/comments/${encodeURIComponent(commentId)}`, { method: 'PATCH', body: { status } }),

  listFindings: (slug, params = {}) => {
    const qs = new URLSearchParams();
    if (params.rq_id) qs.set('rq_id', String(params.rq_id));
    if (params.kind) qs.set('kind', String(params.kind));
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return apiRequest(`/api/projects/${encodeURIComponent(slug)}/findings${suffix}`);
  },
  createFinding: (slug, payload) =>
    apiRequest(`/api/projects/${encodeURIComponent(slug)}/findings`, { method: 'POST', body: payload }),

  listCheckpoints: (slug, status = '') => {
    const qs = status ? `?status=${encodeURIComponent(status)}` : '';
    return apiRequest(`/api/projects/${encodeURIComponent(slug)}/checkpoints${qs}`);
  },
  createCheckpoint: (slug, payload) =>
    apiRequest(`/api/projects/${encodeURIComponent(slug)}/checkpoints`, { method: 'POST', body: payload }),
  updateCheckpoint: (cpId, payload) =>
    apiRequest(`/api/checkpoints/${encodeURIComponent(cpId)}`, { method: 'PATCH', body: payload }),
  signoffCheckpoint: (cpId, payload) =>
    apiRequest(`/api/checkpoints/${encodeURIComponent(cpId)}/signoff`, { method: 'POST', body: payload }),

  listFeedback: (params = {}) => {
    const qs = new URLSearchParams();
    if (params.status) qs.set('status', String(params.status));
    if (params.severity) qs.set('severity', String(params.severity));
    if (params.project_slug) qs.set('project_slug', String(params.project_slug));
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return apiRequest(`/api/feedback${suffix}`);
  },
  createFeedback: (payload) => apiRequest('/api/feedback', { method: 'POST', body: payload }),
  updateFeedback: (feedbackId, payload) =>
    apiRequest(`/api/feedback/${encodeURIComponent(feedbackId)}`, { method: 'PATCH', body: payload }),
};

// ============================================================================
// 4. Toast / 抽屉 / 模态框工具
// ============================================================================

function showToast(message, type = 'info', duration = 3400) {
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  dom.toastRoot.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, duration);
}

function openDrawer(title, subtitle, bodyHtml) {
  dom.drawerTitle.textContent = title;
  dom.drawerSubtitle.textContent = subtitle || '';
  dom.drawerBody.innerHTML = bodyHtml;
  dom.drawerOverlay.classList.remove('hidden');
  hydrateAuthMedia(dom.drawerBody, buildVizCtx());
}

function closeDrawer() {
  dom.drawerOverlay.classList.add('hidden');
  dom.drawerBody.innerHTML = '';
}

function openModal(title, subtitle, bodyHtml) {
  dom.modalTitle.textContent = title;
  dom.modalSubtitle.textContent = subtitle || '';
  dom.modalBody.innerHTML = bodyHtml;
  dom.modalOverlay.classList.remove('hidden');
}

function closeModal() {
  ephemeralIssuedSecrets = null;
  dom.modalOverlay.classList.add('hidden');
  dom.modalBody.innerHTML = '';
  onLiveUiSettled(); // 弹窗期间挂起的实时刷新 / 新版本切换在此补上
}

// ============================================================================
// 5. 数据加载与状态同步
// ============================================================================

async function checkHealth() {
  try {
    const info = await api.health();
    state.health = info;
    dom.healthBadge.classList.remove('err');
    dom.healthBadge.classList.add('ok');
    dom.healthBadge.querySelector('.health-label').textContent = `在线 · v${info?.version || '0.1.0'}`;
  } catch {
    dom.healthBadge.classList.remove('ok');
    dom.healthBadge.classList.add('err');
    dom.healthBadge.querySelector('.health-label').textContent = '服务不可达';
  }
  renderLiveDotTitle();
}

/**
 * 解析当前身份：
 * - 持有 Token：带 Bearer 调 /api/me（旧服务端 404 时平滑兜底为 Root 管理员）；
 * - 无 Token（§8.1）：不带 Authorization 头探测 /api/me，200 即本机免密进入，401 才需要登录。
 * 返回是否已识别出可用身份。
 */
async function resolveIdentity() {
  if (state.token) {
    try {
      state.me = await api.getMe();
    } catch (meErr) {
      if (meErr.status === 404) {
        state.me = {
          user_id: null,
          username: 'admin',
          display_name: '管理员',
          role: 'admin',
          auth_type: 'root_token',
          token_id: null,
          token_label: 'service-token',
        };
      } else {
        throw meErr;
      }
    }
    return Boolean(state.me);
  }

  try {
    // skipAuth：绝不附带 Authorization 头，且 401 不自动弹窗（由调用方决定）
    const me = await apiRequest('/api/me', { skipAuth: true });
    state.me = me && typeof me === 'object' && me.username ? me : null;
  } catch (probeErr) {
    state.me = null;
    if (![401, 403, 404].includes(probeErr.status)) {
      throw probeErr;
    }
  }
  return Boolean(state.me);
}

async function loadProjectsAndData() {
  state.loading = true;
  if (!state.token && !state.me) {
    state.identityProbing = true;
    updateTokenUi();
  }
  try {
    const identified = await resolveIdentity();
    state.identityProbing = false;
    if (!identified) {
      state.me = null;
      state.operator = '';
      state.users = [];
      updateTokenUi();
      renderNoTokenState();
      openTokenModal();
      return;
    }
    if (isLocalBypass()) {
      closeTokenModal();
    }
    state.operator = state.me?.username || 'admin';
    if (!isAdmin() && state.activeView === 'users') {
      state.activeView = 'live';
    }
    updateTokenUi();

    const [projects] = await Promise.all([
      api.listProjects(),
      isAdmin() ? reloadUsersOnly({ silentRender: true }) : Promise.resolve(),
    ]);
    state.projects = Array.isArray(projects) ? projects : [];
    renderProjectSelector();

    if (state.projects.length === 0) {
      state.currentProjectSlug = '';
      resetProjectData();
      await reloadFeedbackOnly({ silentRender: true });
      renderAll();
      return;
    }

    const exists = state.projects.some((p) => p.slug === state.currentProjectSlug);
    if (!exists) {
      const savedSlug = localStorage.getItem(STORAGE_PROJECT_KEY) || '';
      const preferred = state.projects.find((p) => p.slug === savedSlug) || state.projects[0];
      state.currentProjectSlug = preferred.slug;
    }
    localStorage.setItem(STORAGE_PROJECT_KEY, state.currentProjectSlug);
    dom.projectSelect.value = state.currentProjectSlug;
    renderProjectMeta();

    await loadProjectWorkspace();
  } catch (err) {
    state.identityProbing = false;
    if (err.status === 401) {
      state.me = null;
      state.operator = '';
      state.users = [];
      updateTokenUi();
    } else {
      updateTokenUi();
      showToast(err.message || '加载项目失败', 'error');
    }
  } finally {
    state.identityProbing = false;
    state.loading = false;
    // 身份可能已变化（初始化 / 登录 / 切换账号 / 退出 / 401）：按当前身份对齐实时订阅
    syncLiveSubscription();
  }
}

async function logoutCurrentSession() {
  const hadToken = Boolean(state.token);
  ephemeralIssuedSecrets = null;
  stopLiveSync(); // 立即断开旧身份的实时通道，重新识别身份后再按需订阅
  resetLiveRefreshQueue();
  state.token = '';
  state.me = null;
  state.operator = '';
  state.projects = [];
  state.currentProjectSlug = '';
  state.allFeedbacks = [];
  state.feedbacks = [];
  state.users = [];
  if (state.activeView === 'users') {
    state.activeView = 'live';
  }
  resetProjectData();
  resetViewModules(); // 视图模块缓存属于旧身份：一并清空
  localStorage.removeItem(STORAGE_TOKEN_KEY);
  closeDrawer();
  closeModal();
  closeIdentityMenu();
  updateTokenUi();
  renderProjectSelector();
  renderNavBadges();
  renderTopbar();
  closeTokenModal();
  renderNoTokenState();
  if (hadToken) showToast('已退出登录并清除本地 Token', 'info');
  // §8.1：清除 Token 后重新探测本机免密；本机访问直接回到「本机管理员」，远端则弹登录框
  await loadProjectsAndData();
  if (isLocalBypass()) {
    showToast('已切回本机免密身份（本机管理员）', 'success', 2600);
  }
}

async function reloadUsersOnly({ silentRender = false } = {}) {
  if (!isAdmin()) {
    state.users = [];
    return;
  }
  try {
    const users = await api.listUsers();
    state.users = Array.isArray(users) ? users : [];
    if (!silentRender) {
      renderNavBadges();
      if (state.activeView === 'users') renderActiveView();
    }
  } catch (err) {
    if (err.status === 403 || err.status === 404) {
      state.users = [];
      if (err.status === 403 && !silentRender) {
        showToast('权限不足：仅管理员可访问成员与 Token 管理', 'error');
      }
      return;
    }
    if (err.status !== 401 && !silentRender) {
      showToast(err.message || '加载成员列表失败', 'error');
    }
  }
}

function resetProjectData() {
  state.rqs = [];
  state.allRuns = [];
  state.runs = [];
  state.compare = normalizeCompare(null);
  state.allTasks = [];
  state.tasks = [];
  state.docs = [];
  state.activeDocSlug = '';
  state.activeDoc = null;
  state.docDirty = false;
  state.docConflict = null;
  state.findings = [];
  state.brief = null;
  state.checkpoints = [];
  state.checkpointsSource = 'api';
  state.cpEvidenceEditing = '';
}

/** 对 compare 返回值做字段容错：runs 归一化、grouped_by_exp_group 缺失时为 null（视图层兜底计算） */
function normalizeCompare(compare) {
  if (!compare || typeof compare !== 'object') {
    return { runs: [], metric_keys: [], best_by_metric: {}, grouped_by_exp_group: null };
  }
  return {
    ...compare,
    runs: Array.isArray(compare.runs) ? compare.runs.map(normalizeRun) : [],
    metric_keys: Array.isArray(compare.metric_keys) ? compare.metric_keys : [],
    best_by_metric: compare.best_by_metric && typeof compare.best_by_metric === 'object' ? compare.best_by_metric : {},
    grouped_by_exp_group: Array.isArray(compare.grouped_by_exp_group) ? compare.grouped_by_exp_group : null,
  };
}

/** 里程碑列表：优先 GET /checkpoints；接口未上线（404/405）时退回 brief.checkpoints */
function applyCheckpoints(listResult, brief) {
  if (Array.isArray(listResult)) {
    state.checkpoints = listResult.map(normalizeCheckpoint).sort(compareCheckpoints);
    state.checkpointsSource = 'api';
    return;
  }
  const fromBrief = Array.isArray(brief?.checkpoints) ? brief.checkpoints : [];
  state.checkpoints = fromBrief.map(normalizeCheckpoint).sort(compareCheckpoints);
  state.checkpointsSource = 'brief';
}

function fetchCheckpointsSafe(slug) {
  return api.listCheckpoints(slug).catch((err) => {
    if (err.status === 401) throw err;
    return null;
  });
}

function fetchFindingsForView(slug) {
  const kind = state.findingFilterKind !== 'all' ? state.findingFilterKind : '';
  return api.listFindings(slug, kind ? { kind } : {});
}

async function reloadCheckpointsOnly() {
  const slug = state.currentProjectSlug;
  if (!slug) return;
  try {
    const [list, brief] = await Promise.all([fetchCheckpointsSafe(slug), api.getBrief(slug).catch(() => null)]);
    if (brief) state.brief = brief;
    applyCheckpoints(list, state.brief);
    renderNavBadges();
    if (state.activeView === 'gates') renderActiveView();
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '刷新里程碑失败', 'error');
  }
}

async function reloadFindingsOnly() {
  const slug = state.currentProjectSlug;
  if (!slug) return;
  try {
    const findings = await fetchFindingsForView(slug);
    state.findings = (Array.isArray(findings) ? findings : []).map(normalizeFinding);
    renderNavBadges();
    if (state.activeView === 'docs') renderActiveView();
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '刷新实验笔记失败', 'error');
  }
}

async function loadProjectWorkspace() {
  const slug = state.currentProjectSlug;
  if (!slug) {
    resetProjectData();
    renderAll();
    return;
  }

  const hasRunFilter = Boolean(state.runFilterHypId || state.runFilterGroup || state.runFilterStatus);
  const feedbackQuery = buildFeedbackQuery();
  const hasFeedbackFilter = Boolean(feedbackQuery.status || feedbackQuery.severity || feedbackQuery.project_slug);
  const [rqs, allRuns, filteredRuns, compare, allTasks, filteredTasks, docs, findings, brief, allFeedbacks, filteredFeedbacks, checkpoints] =
    await Promise.all([
      api.listRqs(slug),
      api.listRuns(slug),
      hasRunFilter
        ? api.listRuns(slug, {
            hypothesis_id: state.runFilterHypId,
            exp_group: state.runFilterGroup,
            status: state.runFilterStatus,
          })
        : Promise.resolve(null),
      api.compareRuns(slug, state.runFilterHypId),
      api.listTasks(slug),
      state.taskReadyOnly ? api.listTasks(slug, { ready_only: true }) : Promise.resolve(null),
      api.listDocs(slug),
      fetchFindingsForView(slug),
      api.getBrief(slug).catch(() => null),
      api.listFeedback().catch(() => []),
      hasFeedbackFilter ? api.listFeedback(feedbackQuery).catch(() => []) : Promise.resolve(null),
      fetchCheckpointsSafe(slug),
    ]);

  state.rqs = (Array.isArray(rqs) ? rqs : []).map(normalizeRq);
  state.allRuns = (Array.isArray(allRuns) ? allRuns : []).map(normalizeRun);
  state.runs = hasRunFilter ? (Array.isArray(filteredRuns) ? filteredRuns : []).map(normalizeRun) : state.allRuns;
  state.compare = normalizeCompare(compare);
  state.allTasks = Array.isArray(allTasks) ? allTasks : [];
  state.tasks = state.taskReadyOnly ? (Array.isArray(filteredTasks) ? filteredTasks : []) : state.allTasks;
  state.docs = Array.isArray(docs) ? docs : [];
  state.findings = (Array.isArray(findings) ? findings : []).map(normalizeFinding);
  state.brief = brief;
  applyCheckpoints(checkpoints, brief);
  state.allFeedbacks = Array.isArray(allFeedbacks) ? allFeedbacks : [];
  state.feedbacks = hasFeedbackFilter
    ? (Array.isArray(filteredFeedbacks) ? filteredFeedbacks : [])
    : state.allFeedbacks;
  state.lastSyncedAt = new Date().toISOString();

  // 同步当前选中文档详情（若未处于未保存编辑状态）
  if (state.docs.length > 0) {
    const stillExists = state.docs.some((d) => d.slug === state.activeDocSlug);
    if (!stillExists) {
      const preferredDoc =
        state.docs.find((d) => d.slug === 'spec' || String(d.slug || '').startsWith('spec-')) || state.docs[0];
      state.activeDocSlug = preferredDoc.slug;
    }
    if (!state.docDirty) {
      await loadActiveDoc(state.activeDocSlug, { silentRender: true });
    }
  } else {
    state.activeDocSlug = '';
    state.activeDoc = null;
  }

  renderAll();
}

async function reloadRunsOnly() {
  const slug = state.currentProjectSlug;
  if (!slug) return;
  try {
    const hasRunFilter = Boolean(state.runFilterHypId || state.runFilterGroup || state.runFilterStatus);
    const [allRuns, filteredRuns, compare] = await Promise.all([
      api.listRuns(slug),
      hasRunFilter
        ? api.listRuns(slug, {
            hypothesis_id: state.runFilterHypId,
            exp_group: state.runFilterGroup,
            status: state.runFilterStatus,
          })
        : Promise.resolve(null),
      api.compareRuns(slug, state.runFilterHypId),
    ]);
    state.allRuns = (Array.isArray(allRuns) ? allRuns : []).map(normalizeRun);
    state.runs = hasRunFilter ? (Array.isArray(filteredRuns) ? filteredRuns : []).map(normalizeRun) : state.allRuns;
    state.compare = normalizeCompare(compare);
    renderNavBadges();
    if (state.activeView === 'runs' || state.activeView === 'rqs' || state.activeView === 'gates') renderActiveView();
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '刷新实验数据失败', 'error');
  }
}

async function reloadTasksOnly() {
  const slug = state.currentProjectSlug;
  if (!slug) return;
  try {
    const [allTasks, filteredTasks] = await Promise.all([
      api.listTasks(slug),
      state.taskReadyOnly ? api.listTasks(slug, { ready_only: true }) : Promise.resolve(null),
    ]);
    state.allTasks = Array.isArray(allTasks) ? allTasks : [];
    state.tasks = state.taskReadyOnly ? (Array.isArray(filteredTasks) ? filteredTasks : []) : state.allTasks;
    renderNavBadges();
    if (state.activeView === 'tasks' || state.activeView === 'rqs') renderActiveView();
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '刷新任务列表失败', 'error');
  }
}

async function loadActiveDoc(docSlug, { silentRender = false } = {}) {
  const slug = state.currentProjectSlug;
  if (!slug || !docSlug) return;
  try {
    const doc = await api.getDoc(slug, docSlug);
    state.activeDocSlug = docSlug;
    state.activeDoc = doc;
    state.docDraftTitle = doc?.title || '';
    state.docDraftContent = doc?.content_md || '';
    state.docBaseVersion = doc?.version ?? 1;
    state.docDirty = false;
    state.docConflict = null;
    // 同步更新文档目录中的版本与未解决批注计数，保证侧栏与 KPI 实时一致
    if (doc) {
      const comments = Array.isArray(doc.comments) ? doc.comments : [];
      const openCount = comments.filter((c) => c.status === 'open').length;
      const idx = state.docs.findIndex((d) => d.slug === docSlug);
      if (idx >= 0) {
        state.docs[idx] = {
          ...state.docs[idx],
          title: doc.title,
          version: doc.version,
          updated_by: doc.updated_by,
          updated_at: doc.updated_at,
          open_comments_count: openCount,
          total_comments_count: comments.length,
        };
      }
    }
    if (!silentRender) {
      renderNavBadges();
      if (state.activeView === 'docs') renderActiveView();
    }
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '读取文档失败', 'error');
  }
}

function buildFeedbackQuery() {
  const query = {};
  if (state.feedbackFilterStatus && state.feedbackFilterStatus !== 'all') {
    query.status = state.feedbackFilterStatus;
  }
  if (state.feedbackFilterSeverity) {
    query.severity = state.feedbackFilterSeverity;
  }
  if (state.feedbackOnlyCurrentProject && state.currentProjectSlug) {
    query.project_slug = state.currentProjectSlug;
  }
  return query;
}

async function reloadFeedbackOnly({ silentRender = false } = {}) {
  try {
    const query = buildFeedbackQuery();
    const hasFilter = Boolean(query.status || query.severity || query.project_slug);
    const [allFeedbacks, filteredFeedbacks] = await Promise.all([
      api.listFeedback(),
      hasFilter ? api.listFeedback(query) : Promise.resolve(null),
    ]);
    state.allFeedbacks = Array.isArray(allFeedbacks) ? allFeedbacks : [];
    state.feedbacks = hasFilter
      ? (Array.isArray(filteredFeedbacks) ? filteredFeedbacks : [])
      : state.allFeedbacks;
    if (!silentRender) {
      renderNavBadges();
      renderTopbar();
      if (state.activeView === 'feedback') renderActiveView();
    }
  } catch (err) {
    if (err.status === 404) {
      state.allFeedbacks = [];
      state.feedbacks = [];
      return;
    }
    if (err.status !== 401 && !silentRender) {
      showToast(err.message || '加载报 Bug / 反馈失败', 'error');
    }
  }
}

// ============================================================================
// 5b. v0.5 实时热更新（§9.2）：安全 fetch 流式 SSE 客户端 + 数据 / 代码双热更新
// ----------------------------------------------------------------------------
// - 安全红线：Bearer Token 只走请求头，绝不拼进 URL，因此不用 EventSource，改用
//   fetch + ReadableStream + TextDecoder 自行逐帧解析 SSE；
// - 向后兼容：/health 不带 build_id（v0.4 后端）时根本不发起订阅，避免 404 噪声；
//   万一仍遇 404 / 405 / 501，静默停用，不报错、不弹提示、不影响任何既有功能；
// - 数据热更新：data_changed 经 200ms 防抖后静默刷新，保留滚动、焦点、抽屉与筛选；
//   表单弹窗打开 / 文档编辑中 / 行内编辑中 / IME 输入中一律挂起，结束后自动补刷；
// - 代码热更新：build_id 变化时无未保存编辑则直接 reload，否则顶部提示条交给用户决定。
// ============================================================================

/** 断线重连退避：500ms → 1s → 2s → 5s，之后恒定 5s；连上（收到 hello）后重置 */
const LIVE_BACKOFF_MS = [500, 1000, 2000, 5000];
/** data_changed 防抖窗口；持续写入时最长 1s 内必刷一次，避免被连续事件饿死 */
const LIVE_DEBOUNCE_MS = 200;
const LIVE_DEBOUNCE_MAX_MS = 1000;
/** 服务端每 25s 一次 `: ping`；超过 60s 一个字节都没收到即视为假死，主动断开重连 */
const LIVE_STALL_MS = 60000;
/** 挂起中的刷新多久复查一次阻塞条件（仅在有挂起刷新时运行） */
const LIVE_BLOCKED_RECHECK_MS = 400;
/** 断线超过该时长才在状态点上显示「重连中」，避免服务秒级重启时闪烁 */
const LIVE_RETRY_INDICATOR_DELAY_MS = 1500;
/** 防 reload 死循环：同一目标版本在该窗口内只自动 reload 一次 */
const LIVE_RELOAD_GUARD_KEY = 'research_hub_live_reload';
const LIVE_RELOAD_GUARD_MS = 30000;

/** 与项目无关的全局 scope：即使 project_slug 不是当前项目也要按视图处理 */
const LIVE_GLOBAL_SCOPES = new Set(['users', 'tokens', 'feedback', 'projects']);

/**
 * 当前页面实际加载的前端版本：服务端把 /static/app.js 改写为 /static/app.js?v=<build_id>，
 * 以它作为 initialBuildId 比「首个 hello」更准确（避免发布瞬间首连就连到新版本而错过切换）。
 */
const LOADED_BUILD_ID = (() => {
  try {
    return (new URL(import.meta.url).searchParams.get('v') || '').trim();
  } catch {
    return '';
  }
})();

function emptyLiveRefreshPlan() {
  return { workspace: false, feedback: false, users: false, projects: false };
}

const live = {
  /** idle | connecting | open | retrying | unsupported | unauthorized */
  status: 'idle',
  controller: null,
  generation: 0,
  attempt: 0,
  authKey: '',
  retryTimer: null,
  retryIndicatorTimer: null,
  stallTimer: null,
  lastActivityAt: 0,
  connectedOnce: false,
  lastSeq: null,
  initialBuildId: LOADED_BUILD_ID,
  newBuildId: '',
  // 数据热更新调度
  pending: emptyLiveRefreshPlan(),
  hasPending: false,
  debounceTimer: null,
  firstQueuedAt: 0,
  blockedTimer: null,
  refreshRunning: false,
  imeComposing: false,
  silentRenderDepth: 0,
  silentViewKey: '',
};

// ---------------------------------------------------------------------------
// SSE 逐帧解析器（WHATWG text/event-stream 子集，跨 chunk 安全）
// ---------------------------------------------------------------------------

/**
 * 创建增量 SSE 解析器：push(text) 可接收任意切分的文本块。
 * - 行结束符兼容 \n、\r\n、\r（含 \r 恰好落在 chunk 末尾、\n 在下一块开头的情况）；
 * - `event:` / `data:`（多行以 \n 拼接）/ `id:` / `retry:`；以 `:` 开头的是注释（心跳），直接忽略；
 * - 空行派发一帧；data 为空的帧按规范丢弃。
 */
function createSseParser(onEvent) {
  let buffer = '';
  let pendingCR = false;
  let eventType = '';
  let dataLines = [];
  let lastEventId = '';
  let firstLine = true;

  function dispatch() {
    if (dataLines.length === 0) {
      eventType = '';
      return;
    }
    const frame = { event: eventType || 'message', data: dataLines.join('\n'), id: lastEventId };
    eventType = '';
    dataLines = [];
    onEvent(frame);
  }

  function processLine(rawLine) {
    let line = rawLine;
    if (firstLine) {
      firstLine = false;
      if (line.charCodeAt(0) === 0xfeff) line = line.slice(1);
    }
    if (line === '') {
      dispatch();
      return;
    }
    if (line[0] === ':') return; // 注释 / 心跳 `: ping`
    const colon = line.indexOf(':');
    let field = line;
    let value = '';
    if (colon >= 0) {
      field = line.slice(0, colon);
      value = line.slice(colon + 1);
      if (value[0] === ' ') value = value.slice(1);
    }
    if (field === 'event') eventType = value;
    else if (field === 'data') dataLines.push(value);
    else if (field === 'id') {
      if (!value.includes('\0')) lastEventId = value;
    }
    // retry: 由客户端固定退避策略接管，忽略服务端建议值；其余未知字段按规范忽略
  }

  return {
    push(text) {
      if (!text) return;
      let chunk = text;
      if (pendingCR) {
        pendingCR = false;
        if (chunk[0] === '\n') chunk = chunk.slice(1); // \r\n 被切在两个 chunk 之间
      }
      buffer += chunk;
      let start = 0;
      for (let i = 0; i < buffer.length; i += 1) {
        const ch = buffer[i];
        if (ch !== '\n' && ch !== '\r') continue;
        processLine(buffer.slice(start, i));
        if (ch === '\r') {
          if (i + 1 < buffer.length) {
            if (buffer[i + 1] === '\n') i += 1;
          } else {
            pendingCR = true;
          }
        }
        start = i + 1;
      }
      buffer = buffer.slice(start);
    },
    /** 流结束：残留的未完成帧按规范丢弃 */
    reset() {
      buffer = '';
      pendingCR = false;
      eventType = '';
      dataLines = [];
      firstLine = true;
    },
  };
}

// ---------------------------------------------------------------------------
// 连接管理：订阅 / 退避重连 / 401 / 不支持 / 假死检测
// ---------------------------------------------------------------------------

function liveAuthKey() {
  return state.token ? `token:${state.token}` : 'local';
}

/** 后端是否声明支持实时通道（v0.5 的 /health 带 build_id；v0.4 不带） */
function backendSupportsLive() {
  return Boolean(state.health && typeof state.health === 'object' && state.health.build_id);
}

function clearLiveTimer(name) {
  if (live[name]) {
    window.clearTimeout(live[name]);
    live[name] = null;
  }
}

function setLiveStatus(status) {
  const prevIndicator = dom.healthBadge?.dataset.live || '';
  live.status = status;
  if (status === 'retrying' || status === 'connecting') {
    // 秒级重启不打扰：断线持续超过阈值才把状态点切成「重连中」；首次建连不算重连
    if (prevIndicator === 'retry' || live.retryIndicatorTimer) return;
    if (status === 'connecting' && !live.connectedOnce) return;
    live.retryIndicatorTimer = window.setTimeout(() => {
      live.retryIndicatorTimer = null;
      if (live.status === 'retrying' || live.status === 'connecting') renderLiveIndicator('retry');
    }, LIVE_RETRY_INDICATOR_DELAY_MS);
    return;
  }
  clearLiveTimer('retryIndicatorTimer');
  renderLiveIndicator(status === 'open' ? 'on' : '');
  if (prevIndicator === 'retry' && status !== 'open') {
    // 离开「重连中」但未连上（退出登录 / 不支持）：按真实连通性恢复侧栏文案
    checkHealth();
  }
}

/** 顶栏实时同步点：已连接（绿点轻呼吸）/ 重连中（琥珀）/ 不支持或未订阅（按服务连通性） */
function renderLiveIndicator(mode) {
  const badge = dom.healthBadge;
  if (!badge) return;
  const label = badge.querySelector('.health-label');
  if (mode) badge.dataset.live = mode;
  else delete badge.dataset.live;

  if (mode === 'on') {
    if (label && state.health?.version) label.textContent = `在线 · v${state.health.version}`;
  } else if (mode === 'retry') {
    if (label) label.textContent = '重连中…';
  }
  renderLiveDotTitle();
}

/** 同步点悬停提示：连接状态 + 版本 + 最近同步时间（不再常驻「尚未同步」文字） */
function renderLiveDotTitle() {
  const badge = dom.healthBadge;
  if (!badge) return;
  const mode = badge.dataset.live || '';
  let status;
  if (mode === 'on') status = '实时同步已连接';
  else if (mode === 'retry') status = '实时同步中断，正在自动重连…';
  else if (badge.classList.contains('err')) status = '服务不可达';
  else if (live.status === 'unsupported') status = '服务在线 · 当前后端不支持实时同步（可按 R 手动刷新）';
  else status = badge.classList.contains('ok') ? '服务在线' : '正在连接服务…';
  const version = state.health?.version ? ` · v${state.health.version}` : '';
  const synced = state.lastSyncedAt
    ? `最近同步 ${formatDateTime(state.lastSyncedAt)}（${formatRelativeTime(state.lastSyncedAt)}）`
    : '尚未同步';
  const text = `${status}${version}\n${synced}`;
  badge.title = text;
  badge.setAttribute('aria-label', text.replace('\n', '，'));
}

function touchLiveActivity() {
  live.lastActivityAt = Date.now();
  clearLiveTimer('stallTimer');
  live.stallTimer = window.setTimeout(() => {
    live.stallTimer = null;
    if (live.status === 'open' || live.status === 'connecting') {
      // 心跳超时：连接可能被中间设备静默掐断，主动断开走重连
      abortLiveConnection();
      scheduleLiveReconnect();
    }
  }, LIVE_STALL_MS);
}

function abortLiveConnection() {
  live.generation += 1; // 让旧连接的回调全部失效
  clearLiveTimer('stallTimer');
  if (live.controller) {
    try {
      live.controller.abort();
    } catch {
      /* 忽略 */
    }
    live.controller = null;
  }
}

/** 彻底停止订阅（退出登录、身份失效、不支持时） */
function stopLiveSync(nextStatus = 'idle') {
  abortLiveConnection();
  clearLiveTimer('retryTimer');
  live.attempt = 0;
  live.authKey = '';
  setLiveStatus(nextStatus);
}

/**
 * 按当前身份对齐订阅：已登录则（必要时）建连，未登录则断开。
 * 在每次 loadProjectsAndData 结束时调用，天然覆盖初始化、登录、切换账号、退出登录与手动刷新。
 */
function syncLiveSubscription() {
  if (typeof window.fetch !== 'function' || typeof window.ReadableStream !== 'function' || typeof window.TextDecoder !== 'function') {
    return;
  }
  if (!isSignedIn() || !state.me) {
    if (live.status !== 'unsupported') stopLiveSync('idle');
    return;
  }
  if (!backendSupportsLive()) {
    // v0.4 后端：完全不发起订阅（不产生任何 404 请求），等手动刷新 / 回到前台时再探测
    if (live.status !== 'idle' && live.status !== 'unsupported') stopLiveSync('idle');
    return;
  }
  const key = liveAuthKey();
  const healthy = live.status === 'open' || live.status === 'connecting' || live.status === 'retrying';
  if (healthy && live.authKey === key) return;
  if (live.status === 'unsupported' && live.authKey === key) return;
  stopLiveSync('idle');
  live.authKey = key;
  connectLive();
}

function scheduleLiveReconnect() {
  clearLiveTimer('retryTimer');
  if (live.status === 'unsupported' || live.status === 'unauthorized') return;
  const delay = LIVE_BACKOFF_MS[Math.min(live.attempt, LIVE_BACKOFF_MS.length - 1)];
  live.attempt += 1;
  setLiveStatus('retrying');
  live.retryTimer = window.setTimeout(() => {
    live.retryTimer = null;
    connectLive();
  }, delay);
}

async function connectLive() {
  clearLiveTimer('retryTimer');
  abortLiveConnection();
  const gen = live.generation;
  const controller = new AbortController();
  live.controller = controller;
  setLiveStatus('connecting'); // 若已显示「重连中」则保持，直到真正收到 hello

  const headers = { Accept: 'text/event-stream' };
  // 三轨鉴权：持 Token 走 Authorization 头；本机免密不带头
  if (state.token) headers.Authorization = `Bearer ${state.token}`;

  let res;
  try {
    res = await fetch('/api/events', { headers, signal: controller.signal, cache: 'no-store', credentials: 'same-origin' });
  } catch {
    if (gen !== live.generation) return; // 主动中止
    scheduleLiveReconnect();
    return;
  }
  if (gen !== live.generation) {
    try { controller.abort(); } catch { /* 忽略 */ }
    return;
  }

  if (res.status === 401) {
    // 身份失效：停止重连，走与 REST 一致的登录弹窗流程；重新登录后 loadProjectsAndData 会重新订阅
    stopLiveSync('unauthorized');
    openTokenModal(
      state.token
        ? '登录已失效（401）：请重新输入有效的个人 Token，实时同步将在登录后自动恢复。'
        : '当前不是本机访问或本机免密已关闭（401），请输入个人 Token 登录。'
    );
    return;
  }
  if (res.status === 404 || res.status === 405 || res.status === 501 || res.status === 403) {
    // 后端不提供实时通道（或无权订阅）：静默停用，绝不打扰用户
    const key = live.authKey;
    stopLiveSync('unsupported');
    live.authKey = key;
    return;
  }
  if (!res.ok) {
    // 502 / 503 / 504 等：多为发布重启窗口，按退避重连
    scheduleLiveReconnect();
    return;
  }
  const contentType = (res.headers.get('content-type') || '').toLowerCase();
  if (!contentType.includes('text/event-stream') || !res.body) {
    // 被代理或兜底路由改写成了普通页面：视为不支持
    try { controller.abort(); } catch { /* 忽略 */ }
    const key = live.authKey;
    stopLiveSync('unsupported');
    live.authKey = key;
    return;
  }

  touchLiveActivity();
  const parser = createSseParser((frame) => {
    if (gen === live.generation) handleLiveFrame(frame);
  });
  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (gen !== live.generation) return;
      if (done) break;
      touchLiveActivity();
      parser.push(decoder.decode(value, { stream: true }));
    }
    parser.push(decoder.decode());
  } catch {
    if (gen !== live.generation) return; // 主动中止（切换账号 / 退出 / 假死重连）
  }
  if (gen !== live.generation) return;
  // 服务端结束了流（重启 / 发布）：退避重连，重连后的 hello 会带来新的 build_id
  parser.reset();
  live.controller = null;
  clearLiveTimer('stallTimer');
  scheduleLiveReconnect();
}

function parseLiveJson(raw) {
  try {
    const data = JSON.parse(raw);
    return data && typeof data === 'object' ? data : null;
  } catch {
    return null;
  }
}

function handleLiveFrame(frame) {
  if (frame.event === 'hello') {
    const hello = parseLiveJson(frame.data) || {};
    const reconnected = live.connectedOnce;
    live.connectedOnce = true;
    live.attempt = 0; // 连上即重置退避
    setLiveStatus('open');

    const buildId = String(hello.build_id || '');
    if (buildId) {
      if (!live.initialBuildId) live.initialBuildId = buildId;
      else if (buildId !== live.initialBuildId) handleNewBuild(buildId);
    }
    const seq = Number.isFinite(Number(hello.seq)) ? Number(hello.seq) : null;
    if (reconnected) {
      // 断线期间可能漏掉了事件：seq 不连续（或服务重启后归零）就补刷一次
      if (seq === null || live.lastSeq === null || seq !== live.lastSeq) {
        queueLiveRefresh({ workspace: true, feedback: true, users: true, projects: true });
      }
      // 顺便刷新侧栏版本号
      checkHealth().then(() => {
        if (live.status === 'open') renderLiveIndicator('on');
      });
    }
    if (seq !== null) live.lastSeq = seq;
    return;
  }

  if (frame.event === 'data_changed') {
    const evt = parseLiveJson(frame.data);
    if (!evt) return;
    state.lastSyncedAt = new Date().toISOString(); // 收到实时事件即视为一次同步（含交给视图模块的聊天 / 资产事件）
    const seq = Number(evt.seq);
    if (Number.isFinite(seq)) live.lastSeq = seq;
    if (evt.build_id && live.initialBuildId && String(evt.build_id) !== live.initialBuildId) {
      handleNewBuild(String(evt.build_id));
    }
    queueLiveRefresh(planForLiveEvent(evt));
  }
  // 其它事件类型：前向兼容，忽略
}

/** 根据 scope 与 project_slug 决定需要刷新的范围；返回 null 表示与当前页面无关 */
function planForLiveEvent(evt) {
  const scope = String(evt.scope || '');
  const projectSlug = String(evt.project_slug || '');
  const plan = emptyLiveRefreshPlan();
  const sameProject = !projectSlug || projectSlug === state.currentProjectSlug;

  if (scope === 'users' || scope === 'tokens') {
    if (!isAdmin()) return null;
    plan.users = true;
    return plan;
  }
  if (scope === 'feedback') {
    // 报 Bug / 反馈是跨项目全局视图：任意项目的反馈都影响徽章与反馈列表
    plan.feedback = true;
    return plan;
  }
  if (scope === 'projects') {
    plan.projects = true;
    if (projectSlug && projectSlug === state.currentProjectSlug) plan.workspace = true;
    return plan;
  }
  if (VIEW_MODULE_SCOPES.has(scope)) {
    // 聊天 / Agent 团队 / 资产：交给视图模块增量处理（各模块自行判断项目、防抖与编辑态）
    if (sameProject) dispatchViewModuleEvent(evt);
    return null;
  }
  if (scope === 'media') {
    if (sameProject) onVizEvent(evt, buildVizCtx());
    return null;
  }
  if (scope === 'run_metrics') {
    if (sameProject) {
      onVizEvent(evt, buildVizCtx());
      // 若正在看曲线视图，仅增量刷曲线不触发整工作区重渲染，避免交互中断
      if (state.activeView === 'runs' && state.runViewMode === 'curves') return null;
      plan.workspace = true;
      return plan;
    }
    return null;
  }
  if (!sameProject || LIVE_GLOBAL_SCOPES.has(scope)) return null;
  // rqs / hypotheses / checkpoints / runs / tasks / docs / comments / findings 及未来新增 scope
  plan.workspace = true;
  return plan;
}

// ---------------------------------------------------------------------------
// 数据热更新：防抖、编辑态挂起与静默刷新
// ---------------------------------------------------------------------------

function isOverlayOpen(el) {
  return Boolean(el) && !el.classList.contains('hidden');
}

/** 文档处于编辑态（编辑 / 分屏模式）或有未保存草稿 */
function isDocEditing() {
  const editingMode = state.activeView === 'docs' && state.docsSubTab === 'specs' && state.docViewMode !== 'read';
  return Boolean(state.currentProjectSlug) && (state.docDirty || editingMode);
}

/**
 * 容器内是否有「非 state 托管」且被用户改动过的表单控件（如反馈速报表单、抽屉内编辑表单）。
 * 带 data-input / data-change 的控件（搜索框、筛选、文档草稿、批注草稿）由 state 托管，重渲染会还原。
 */
function hasDirtyFields(root) {
  if (!root) return false;
  for (const el of root.querySelectorAll('input, textarea, select')) {
    if (el.disabled || el.dataset.input || el.dataset.change) continue;
    const type = String(el.type || '').toLowerCase();
    if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'reset') continue;
    if (type === 'checkbox' || type === 'radio') {
      if (el.checked !== el.defaultChecked) return true;
      continue;
    }
    if (el.tagName === 'SELECT') {
      const opts = Array.from(el.options);
      const hasDefault = opts.some((o) => o.defaultSelected);
      if (hasDefault ? opts.some((o) => o.selected !== o.defaultSelected) : el.selectedIndex > 0) return true;
      continue;
    }
    if (el.value !== el.defaultValue) return true;
  }
  return false;
}

/** 主视图当前是否不宜被重渲染（会冲掉行内编辑或输入法组字） */
function isViewEditing() {
  return (
    activeViewModuleDirty() ||
    isDocEditing() ||
    Boolean(state.cpEvidenceEditing) ||
    live.imeComposing ||
    hasDirtyFields(dom.viewRoot)
  );
}

/** 返回挂起原因；空串表示可以立即静默刷新 */
function liveRefreshBlockReason() {
  if (document.hidden) return 'hidden'; // 后台不浪费请求，回到前台再补
  if (state.loading) return 'loading';
  if (isOverlayOpen(dom.modalOverlay) || isOverlayOpen(dom.tokenOverlay)) return 'modal';
  if (isViewEditing()) return 'editing';
  return '';
}

/** 代码热更新判定用：是否存在一旦 reload 就会丢失的用户输入 */
function hasUnsavedEdits() {
  if (anyViewModuleDirty()) return true; // 例如 群聊输入框里还没发出的消息
  if (isOverlayOpen(dom.modalOverlay)) return true; // 表单弹窗，或一次性 Token 明文展示
  if (isOverlayOpen(dom.tokenOverlay) && dom.tokenInput?.value.trim()) return true;
  if (isDocEditing() || state.cpEvidenceEditing) return true;
  if (state.commentDraftBody.trim() || state.commentDraftAnchor.trim()) return true;
  if (hasDirtyFields(dom.viewRoot)) return true;
  if (isOverlayOpen(dom.drawerOverlay) && hasDirtyFields(dom.drawerBody)) return true;
  return false;
}

function queueLiveRefresh(plan) {
  if (!plan) return;
  for (const key of Object.keys(plan)) {
    if (plan[key]) live.pending[key] = true;
  }
  if (!live.hasPending) {
    live.hasPending = true;
    live.firstQueuedAt = Date.now();
  }
  clearLiveTimer('debounceTimer');
  const waited = Date.now() - live.firstQueuedAt;
  const delay = Math.max(0, Math.min(LIVE_DEBOUNCE_MS, LIVE_DEBOUNCE_MAX_MS - waited));
  live.debounceTimer = window.setTimeout(() => {
    live.debounceTimer = null;
    flushLiveRefresh();
  }, delay);
}

/** 尝试执行挂起的刷新；被阻塞时低频复查，直到弹窗关闭 / 编辑结束 */
function flushLiveRefresh() {
  clearLiveTimer('blockedTimer');
  if (!live.hasPending) return;
  if (!isSignedIn()) {
    live.pending = emptyLiveRefreshPlan();
    live.hasPending = false;
    return;
  }
  if (live.refreshRunning) return; // 当前刷新结束后会自动接着处理
  const reason = liveRefreshBlockReason();
  if (reason) {
    if (reason !== 'hidden') {
      live.blockedTimer = window.setTimeout(flushLiveRefresh, LIVE_BLOCKED_RECHECK_MS);
    }
    return;
  }
  runLiveRefresh();
}

async function runLiveRefresh() {
  const plan = live.pending;
  live.pending = emptyLiveRefreshPlan();
  live.hasPending = false;
  live.refreshRunning = true;
  live.silentRenderDepth += 1;
  live.silentViewKey = liveViewKey();
  try {
    if (plan.projects) {
      const projects = await api.listProjects();
      state.projects = Array.isArray(projects) ? projects : state.projects;
      if (state.currentProjectSlug && !state.projects.some((p) => p.slug === state.currentProjectSlug)) {
        // 当前项目已不存在：交给常规流程重新选定项目
        live.silentRenderDepth -= 1;
        try {
          await loadProjectsAndData();
        } finally {
          live.silentRenderDepth += 1;
        }
        return;
      }
      renderProjectSelector();
      if (!plan.workspace && state.projects.length > 0 && !state.currentProjectSlug) plan.workspace = true;
    }
    if (plan.workspace) {
      await loadProjectWorkspace(); // 已含反馈列表；尊重全部筛选条件与未保存文档草稿
    } else if (plan.feedback) {
      await reloadFeedbackOnly({ silentRender: true });
      renderNavBadges();
      renderTopbar();
      if (state.activeView === 'feedback') renderActiveView();
    }
    if (plan.users && isAdmin()) {
      await reloadUsersOnly({ silentRender: true });
      renderNavBadges();
      if (state.activeView === 'users') renderActiveView();
    }
  } catch {
    // 静默：401 已由 apiRequest 统一弹登录框；其余错误等下一次事件或手动刷新兜底
  } finally {
    live.silentRenderDepth -= 1;
    live.refreshRunning = false;
    if (live.hasPending) flushLiveRefresh();
  }
}

/** 切换项目时丢弃针对旧项目的挂起刷新（切换本身会完整加载新项目） */
function resetLiveRefreshQueue() {
  live.pending = emptyLiveRefreshPlan();
  live.hasPending = false;
  clearLiveTimer('debounceTimer');
  clearLiveTimer('blockedTimer');
}

/**
 * 弹窗关闭等时机立即尝试补刷。
 * 注意：新版本提示条一旦出现就交给用户点击决定，不在编辑结束后自动 reload，避免页面被突然抽走。
 */
function onLiveUiSettled() {
  window.setTimeout(() => {
    if (live.hasPending) flushLiveRefresh();
  }, 0);
}

// ---------------------------------------------------------------------------
// 静默渲染：保留滚动位置与焦点，关闭入场动画
// ---------------------------------------------------------------------------

function liveViewKey() {
  return `${state.currentProjectSlug}|${state.activeView}|${state.docsSubTab}|${state.activeDocSlug}`;
}

function elementPath(root, el) {
  const path = [];
  let node = el;
  while (node && node !== root) {
    const parent = node.parentElement;
    if (!parent) return null;
    path.unshift(Array.prototype.indexOf.call(parent.children, node));
    node = parent;
  }
  return node === root ? path : null;
}

function resolveElementPath(root, path) {
  let node = root;
  for (const idx of path) {
    node = node?.children?.[idx];
    if (!node) return null;
  }
  return node;
}

function captureViewUiState() {
  const root = dom.viewRoot;
  const scrolls = [{ path: [], top: root.scrollTop, left: root.scrollLeft, cls: root.className }];
  for (const el of root.querySelectorAll('*')) {
    if (el.scrollTop > 0 || el.scrollLeft > 0) {
      const path = elementPath(root, el);
      if (path) scrolls.push({ path, top: el.scrollTop, left: el.scrollLeft, cls: el.className });
    }
  }
  let focus = null;
  const active = document.activeElement;
  if (active && active !== root && root.contains(active)) {
    let selector = '';
    if (active.id) selector = `#${CSS.escape(active.id)}`;
    else if (active.dataset.input) selector = `[data-input="${CSS.escape(active.dataset.input)}"]`;
    else if (active.dataset.change) selector = `[data-change="${CSS.escape(active.dataset.change)}"]`;
    if (selector) {
      focus = { selector, start: null, end: null, scrollTop: active.scrollTop };
      try {
        focus.start = active.selectionStart;
        focus.end = active.selectionEnd;
      } catch {
        /* 非文本控件 */
      }
    }
  }
  return { key: liveViewKey(), scrolls, focus };
}

function restoreViewUiState(snapshot) {
  if (!snapshot || snapshot.key !== liveViewKey()) return;
  const root = dom.viewRoot;
  for (const s of snapshot.scrolls) {
    const el = s.path.length === 0 ? root : resolveElementPath(root, s.path);
    if (!el || el.className !== s.cls) continue;
    el.scrollTop = s.top;
    el.scrollLeft = s.left;
  }
  if (snapshot.focus) {
    const el = root.querySelector(snapshot.focus.selector);
    if (el && typeof el.focus === 'function') {
      el.focus({ preventScroll: true });
      if (snapshot.focus.start !== null && typeof el.setSelectionRange === 'function') {
        try {
          el.setSelectionRange(snapshot.focus.start, snapshot.focus.end ?? snapshot.focus.start);
        } catch {
          /* 忽略 */
        }
      }
      el.scrollTop = snapshot.focus.scrollTop;
    }
  }
}

// ---------------------------------------------------------------------------
// 代码热更新：新版本自动切换 / 顶部提示条
// ---------------------------------------------------------------------------

function readReloadGuard() {
  try {
    const raw = window.sessionStorage.getItem(LIVE_RELOAD_GUARD_KEY);
    const guard = raw ? JSON.parse(raw) : null;
    return guard && typeof guard === 'object' ? guard : null;
  } catch {
    return null;
  }
}

function handleNewBuild(buildId) {
  if (!buildId || buildId === live.initialBuildId) return;
  const guard = readReloadGuard();
  if (guard && guard.build === buildId && Date.now() - Number(guard.at || 0) < LIVE_RELOAD_GUARD_MS) {
    // 刚为这个版本 reload 过却仍不一致（例如资源地址未带 ?v=）：认定当前即新版，避免 reload 死循环
    live.initialBuildId = buildId;
    return;
  }
  live.newBuildId = buildId;
  maybeApplyNewBuild();
}

function maybeApplyNewBuild() {
  if (!live.newBuildId) return;
  if (!hasUnsavedEdits()) {
    reloadToNewBuild();
    return;
  }
  showNewBuildBar();
}

function reloadToNewBuild() {
  try {
    window.sessionStorage.setItem(LIVE_RELOAD_GUARD_KEY, JSON.stringify({ build: live.newBuildId, at: Date.now() }));
  } catch {
    /* 隐私模式等不可写时忽略 */
  }
  window.location.reload();
}

function showNewBuildBar() {
  let bar = document.getElementById('live-update-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'live-update-bar';
    bar.className = 'live-update-bar';
    bar.setAttribute('role', 'status');
    bar.setAttribute('aria-live', 'polite');
    bar.innerHTML = `
      <button class="live-update-btn" type="button" title="切换到新版本（页面将重新加载）">
        <span class="live-update-dot" aria-hidden="true"></span>
        <span class="live-update-text">发现新版本，点击立即切换</span>
        <span class="live-update-hint">你有未保存的编辑，建议先保存</span>
      </button>
    `;
    bar.querySelector('.live-update-btn').addEventListener('click', applyNewBuildFromBar);
    document.body.appendChild(bar);
    // 「有未保存编辑」副文案随编辑状态显隐（弹窗关闭、保存后自动收起）
    window.setInterval(updateNewBuildBarHint, 1000);
  }
  bar.classList.remove('hidden');
  updateNewBuildBarHint();
}

function updateNewBuildBarHint() {
  const hint = document.querySelector('#live-update-bar .live-update-hint');
  if (hint) hint.classList.toggle('hidden', !hasUnsavedEdits());
}

function applyNewBuildFromBar() {
  if (hasUnsavedEdits() && !window.confirm('当前还有未保存的编辑，切换到新版本会丢失这些内容。确定立即切换吗？')) {
    return;
  }
  reloadToNewBuild();
}

// ---------------------------------------------------------------------------
// 前台 / 网络恢复
// ---------------------------------------------------------------------------

async function handleLiveVisibilityChange() {
  if (document.hidden) return;
  if (live.status === 'retrying') {
    // 回到前台立刻重连，不必等退避计时器
    clearLiveTimer('retryTimer');
    connectLive();
  } else if (live.status === 'open' && Date.now() - live.lastActivityAt > LIVE_STALL_MS) {
    abortLiveConnection();
    connectLive();
  } else if (isSignedIn() && state.me && !backendSupportsLive() && live.status !== 'unsupported') {
    // v0.4 → v0.5 平滑升级：后端换代后，老页面回到前台时自动开始订阅
    await checkHealth();
    syncLiveSubscription();
  }
  if (live.hasPending) flushLiveRefresh();
}

function bindLiveEvents() {
  document.addEventListener('visibilitychange', handleLiveVisibilityChange);
  window.addEventListener('online', () => {
    if (live.status === 'retrying') {
      clearLiveTimer('retryTimer');
      connectLive();
    }
  });
  // 中文输入法组字期间绝不重渲染
  document.addEventListener('compositionstart', () => {
    live.imeComposing = true;
  });
  document.addEventListener('compositionend', () => {
    live.imeComposing = false;
  });
  // 离开页面时主动断流（允许浏览器 bfcache）；从 bfcache 恢复时重新订阅
  window.addEventListener('pagehide', () => abortLiveConnection());
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted) return;
    live.authKey = '';
    syncLiveSubscription();
  });
}

// ============================================================================
// 6. 顶层与公共区域渲染
// ============================================================================

function getAllHypotheses() {
  const list = [];
  for (const rq of state.rqs) {
    for (const h of rq.hypotheses || []) {
      list.push({ ...h, rq_code: rq.code, rq_title: rq.title });
    }
  }
  return list;
}

function getHypothesisMap() {
  const map = new Map();
  for (const h of getAllHypotheses()) {
    map.set(h.id, h);
  }
  return map;
}

function getRqMap() {
  const map = new Map();
  for (const rq of state.rqs) {
    map.set(rq.id, rq);
  }
  return map;
}

function renderProjectSelector() {
  if (state.projects.length === 0) {
    dom.projectSelect.innerHTML = '<option value="">暂无研究项目 · 点 + 新建</option>';
    dom.projectSelect.title = '点击右侧 + 创建首个研究项目';
    return;
  }
  dom.projectSelect.innerHTML = state.projects
    .map((p) => `<option value="${escapeHtml(p.slug)}">${escapeHtml(p.name)}</option>`)
    .join('');
  if (state.currentProjectSlug) {
    dom.projectSelect.value = state.currentProjectSlug;
  }
  renderProjectMeta();
}

/** 项目描述 / 仓库路径收进下拉框悬停提示，侧栏不再常驻一段说明文字 */
function renderProjectMeta() {
  const proj = state.projects.find((p) => p.slug === state.currentProjectSlug);
  if (!proj) {
    dom.projectSelect.title = '';
    return;
  }
  const parts = [`${proj.name} (${proj.slug})`];
  if (proj.description) parts.push(proj.description);
  if (proj.repo_path) parts.push(`仓库: ${proj.repo_path}`);
  dom.projectSelect.title = parts.join('\n');
}

/** 名称沿用旧调用点：侧栏不再有计数徽章，只同步身份卡红点、身份菜单与分段计数 */
function renderNavBadges() {
  updateTokenUi();
  renderSegmentBar();
}

/** 分段旁的轻量计数（仅一个数字，不加药丸色块） */
function segmentCount(segId) {
  switch (segId) {
    case 'gates': {
      const passed = state.checkpoints.filter((cp) => cp.status === 'passed').length;
      return state.checkpoints.length ? `${passed}/${state.checkpoints.length}` : '';
    }
    case 'rqs':
      return state.rqs.length ? String(state.rqs.length) : '';
    case 'runs':
      return state.allRuns.length ? String(state.allRuns.length) : '';
    case 'tasks':
      return state.allTasks.length ? String(state.allTasks.length) : '';
    case 'specs':
      return state.docs.length ? String(state.docs.length) : '';
    case 'findings':
      return state.findings.length ? String(state.findings.length) : '';
    default:
      return '';
  }
}

function renderSegmentBar() {
  if (!dom.segmentBar) return;
  const nav = NAV_META[navIdForView(state.activeView)];
  if (!nav?.segments || !isSignedIn() || !state.currentProjectSlug) {
    dom.segmentBar.classList.add('hidden');
    setHtmlIfChanged(dom.segmentBar, '');
    return;
  }
  const current = currentSegmentId();
  dom.segmentBar.setAttribute('aria-label', nav.title);
  setHtmlIfChanged(dom.segmentBar, nav.segments
    .map((seg) => {
      const active = seg.id === current;
      const count = segmentCount(seg.id);
      return `<button class="segment-btn${active ? ' active' : ''}" type="button" role="tab" aria-selected="${active}" data-action="switch-segment" data-seg="${escapeHtml(seg.id)}">
        <span>${escapeHtml(seg.label)}</span>${count ? `<span class="segment-count">${escapeHtml(count)}</span>` : ''}
      </button>`;
    })
    .join(''));
  dom.segmentBar.classList.remove('hidden');
}

/** 当前视图的唯一主动作文案；空串表示该视图没有主动作（按钮隐藏） */
function primaryCtaLabel() {
  if (state.activeView === 'docs' && state.docsSubTab === 'findings') return '+ 记录新发现';
  if (state.activeView === 'users' && !isAdmin()) return '';
  if (!state.currentProjectSlug && state.activeView !== 'feedback' && state.activeView !== 'users') {
    return state.me && state.projects.length === 0 ? '+ 新建研究项目' : '';
  }
  return VIEW_META[state.activeView]?.cta || '';
}

function renderTopbar() {
  const navId = navIdForView(state.activeView);
  const meta = VIEW_META[state.activeView] || VIEW_META.live;
  // 分段容器的标题取导航名，分段名在分段条里体现
  dom.viewTitle.textContent = NAV_META[navId]?.title || meta.title;
  dom.viewTitle.title = meta.subtitle || '';

  if (navId === 'research') state.researchSegment = state.activeView;
  if (navId === 'collab') state.collabSegment = currentSegmentId();

  const cta = isSignedIn() ? primaryCtaLabel() : '';
  dom.btnPrimaryAction.textContent = cta;
  dom.btnPrimaryAction.classList.toggle('hidden', !cta);

  for (const btn of dom.navItems || []) {
    const active = btn.dataset.nav === navId;
    btn.classList.toggle('active', active);
    if (active) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  }
  renderSegmentBar();
  renderLiveDotTitle();
}

function renderNoTokenState() {
  dom.viewRoot.innerHTML = `
    <div class="empty-state">
      <p class="empty-title">需要内网 Bearer Token 以访问 Research Hub</p>
      <p class="empty-desc">点击下方按钮输入 Token，或直接通过带有 <code>?token=...</code> 参数的链接打开页面。</p>
      <button class="btn btn-primary" type="button" data-action="open-token-modal">输入访问 Token</button>
    </div>
  `;
}

function renderAll() {
  renderTopbar();
  renderNavBadges();
  renderActiveView();
}

/**
 * 渲染当前视图。实时静默刷新期间（live.silentRenderDepth > 0）：
 * - 主视图有行内编辑 / 输入法组字 / 未保存字段时跳过重渲染并挂起，编辑结束后补刷；
 * - 关闭入场动画并还原滚动位置与输入焦点，做到不闪屏、不跳动。
 */
// ---------------------------------------------------------------------------
// v0.6b 视图模块宿主
// ---------------------------------------------------------------------------

function syncLiveUnreadBadge() {
  if (!dom.navLiveUnread) return;
  const n = Number(liveView.unreadCount?.() || 0);
  if (n > 0) {
    dom.navLiveUnread.textContent = n > 99 ? '99+' : String(n);
    dom.navLiveUnread.classList.remove('hidden');
  } else {
    dom.navLiveUnread.textContent = '';
    dom.navLiveUnread.classList.add('hidden');
  }
}

/** 注入给视图模块的能力集合（接口约定见 static/views/README.md） */
function buildViewCtx() {
  return {
    state,
    projectSlug: state.currentProjectSlug,
    isAdmin: isAdmin(),
    principal: state.me || null,
    api: (path, options) => apiRequest(path, options),
    escapeHtml,
    sanitizeHref,
    renderMarkdown: renderMarkdownSafe,
    formatDateTime,
    formatRelativeTime,
    showToast,
    openDrawer,
    closeDrawer,
    openModal,
    closeModal,
    copyText: copyTextSafe,
    onUnreadChanged: syncLiveUnreadBadge,
    isActive: (viewId) => state.activeView === viewId,
    rerender: () => {
      if (VIEW_MODULES[state.activeView]) renderActiveView();
    },
    navigate: (viewId, opts) => navigateFromModule(viewId, opts),
    isSilent: () => live.silentRenderDepth > 0,
  };
}

function dispatchViewModuleEvent(evt) {
  const ctx = buildViewCtx();
  for (const module of Object.values(VIEW_MODULES)) {
    try {
      module.onEvent?.(evt, ctx);
    } catch (err) {
      console.warn('视图模块处理实时事件失败', err);
    }
  }
}

function activeViewModuleDirty() {
  const module = VIEW_MODULES[state.activeView];
  try {
    return Boolean(module?.isDirty?.());
  } catch {
    return false;
  }
}

function anyViewModuleDirty() {
  return Object.values(VIEW_MODULES).some((module) => {
    try {
      return Boolean(module.isDirty?.());
    } catch {
      return false;
    }
  });
}

function buildVizCtx(visibleRuns = null) {
  return {
    projectSlug: state.currentProjectSlug,
    allRuns: state.allRuns,
    visibleRuns: visibleRuns || state.runs,
    compareMetricKeys: Array.isArray(state.compare?.metric_keys) ? state.compare.metric_keys : [],
    isAdmin: isAdmin(),
    principal: state.me || null,
    api: (path, options) => apiRequest(path, options),
    getToken: () => state.token || '',
    escapeHtml,
    getMetricDirection,
    showToast,
    openModal,
    closeModal,
    closeDrawer,
    copyText: copyTextSafe,
    rerenderRuns: () => {
      if (state.activeView === 'runs') renderRunsView();
    },
    switchRunViewMode: (mode) => {
      state.runViewMode = mode;
      state.activeView = 'runs';
      state.researchSegment = 'runs';
      renderTopbar();
      renderRunsView();
    },
    isRunsVizActive: (mode) => state.activeView === 'runs' && state.runViewMode === mode,
  };
}

function resetViewModules() {
  resetVizCache();
  for (const module of Object.values(VIEW_MODULES)) {
    try {
      module.reset?.();
    } catch {
      /* 忽略 */
    }
  }
  syncLiveUnreadBadge();
}

function renderActiveView() {
  // 用户在刷新途中切换了视图 / 项目 / 文档：那是用户主动渲染，按常规处理
  const silent = live.silentRenderDepth > 0 && live.silentViewKey === liveViewKey();
  if (silent && isSignedIn() && isViewEditing()) {
    queueLiveRefresh({ workspace: true });
    return;
  }
  const snapshot = silent ? captureViewUiState() : null;
  dom.viewRoot.classList.toggle('is-silent', silent);
  renderActiveViewContent();
  hydrateAuthMedia(dom.viewRoot, buildVizCtx());
  syncLiveUnreadBadge();
  if (snapshot) restoreViewUiState(snapshot);
}

function renderActiveViewContent() {
  if (!isSignedIn()) {
    renderNoTokenState();
    return;
  }
  if (state.activeView === 'feedback') {
    renderFeedbackView();
    return;
  }
  if (state.activeView === 'users') {
    renderUsersView();
    return;
  }
  const viewModule = VIEW_MODULES[state.activeView];
  if (viewModule && state.currentProjectSlug) {
    viewModule.render(dom.viewRoot, buildViewCtx());
    return;
  }
  if (!state.currentProjectSlug) {
    dom.viewRoot.innerHTML = `
      <div class="empty-state">
        <p class="empty-title">当前还没有研究项目</p>
        <p class="empty-desc">创建一个研究项目（例如 <code>llm-scaling-demo</code>）以开始管理研究问题、实验记录、协作任务与 Spec 文档。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-project">+ 创建第一个研究项目</button>
      </div>
    `;
    return;
  }

  switch (state.activeView) {
    case 'gates':
      renderGatesView();
      break;
    case 'rqs':
      renderRqsView();
      break;
    case 'runs':
      renderRunsView();
      break;
    case 'tasks':
      renderTasksView();
      break;
    case 'docs':
      renderDocsAndFindingsView();
      break;
    default:
      renderGatesView();
  }
}

/** 当前里程碑：brief.active_checkpoint 优先，其次首个 active / awaiting_signoff */
function getActiveCheckpoint() {
  const fromBriefId = state.brief?.active_checkpoint?.id;
  if (fromBriefId != null) {
    const hit = state.checkpoints.find((cp) => String(cp.id) === String(fromBriefId));
    if (hit) return hit;
  }
  const local = state.checkpoints.find((cp) => cp.status === 'active' || cp.status === 'awaiting_signoff');
  if (local) return local;
  if (state.brief?.active_checkpoint && typeof state.brief.active_checkpoint === 'object') {
    return normalizeCheckpoint(state.brief.active_checkpoint);
  }
  return null;
}

// ============================================================================
// 7.0 视图 ①：里程碑 (Checkpoints / Gates) —— CONTRACT §8.3 (1) / §8.4-1
// ============================================================================

const CHECK_ICON_SVG =
  '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>';

function findCheckpoint(cpId) {
  return state.checkpoints.find((cp) => String(cp.id) === String(cpId)) || null;
}

function getProgramDocMeta() {
  const fromBrief = state.brief?.program_doc;
  if (fromBrief && typeof fromBrief === 'object') return fromBrief;
  return state.docs.find((d) => d.slug === 'program') || null;
}

function renderGateTrack(cp, { extraCls = '' } = {}) {
  const total = cp.total_count;
  if (total === 0) {
    return `<div class="gate-rail-track is-empty ${extraCls}" aria-hidden="true"><span></span></div>`;
  }
  const segs = cp.gate_criteria.map((c) => `<span class="${c.passed ? 'on' : ''}"></span>`).join('');
  return `<div class="gate-rail-track ${extraCls}" aria-hidden="true">${segs}</div>`;
}

function renderGateRailHtml(cps) {
  const active = getActiveCheckpoint();
  return `
    <nav class="gate-rail" aria-label="阶段列表">
      ${cps
        .map(
          (cp, i) => `
        <button class="gate-rail-node st-${escapeHtml(cp.status)} ${active && String(active.id) === String(cp.id) ? 'is-current' : ''}" type="button" data-action="cp-jump" data-id="${escapeHtml(cp.id)}" title="${escapeHtml(cp.code)} · ${escapeHtml(cp.title)}">
          <div class="gate-rail-top">
            <span class="gate-rail-code">${escapeHtml(cp.code)}</span>
            ${renderBadge(cp.status, CHECKPOINT_STATUS_MAP)}
          </div>
          <span class="gate-rail-title">${escapeHtml(cp.title || '未命名里程碑')}</span>
          ${renderGateTrack(cp)}
          <span class="gate-rail-index tabular">${escapeHtml(String(i + 1).padStart(2, '0'))} · ${escapeHtml(cp.passed_count)}/${escapeHtml(cp.total_count)} 判据</span>
        </button>`
        )
        .join('')}
    </nav>
  `;
}

function renderCriterionRow(cp, c) {
  const key = `${cp.id}:${c.id}`;
  const isEditing = state.cpEvidenceEditing === key;
  const busy = state.cpBusyIds.has(String(cp.id));
  // 已确认（passed / pivoted）的里程碑验收项由后端冻结，需先改回进行中状态才能修改
  const locked = cp.status === 'passed' || cp.status === 'pivoted';
  const evidenceHtml = isEditing && !locked
    ? `<form class="crit-evidence-form" data-submit="cp-evidence" data-cp-id="${escapeHtml(cp.id)}" data-crit-id="${escapeHtml(c.id)}">
        <input class="input-compact" name="evidence_ref" type="text" value="${escapeHtml(c.evidence_ref)}" placeholder="证据引用：Run #12 / 报告路径 / https://…" aria-label="证据引用" data-autofocus="1" />
        <button class="btn btn-primary btn-xs" type="submit">保存</button>
        <button class="btn btn-ghost btn-xs" type="button" data-action="cp-cancel-evidence">取消</button>
      </form>`
    : c.evidence_ref
      ? `<div class="crit-evidence"><span>证据</span>${renderEvidenceRef(c.evidence_ref)}</div>`
      : '';
  return `
    <li class="crit-row ${c.passed ? 'is-passed' : ''}">
      <button class="crit-check" type="button" aria-pressed="${c.passed ? 'true' : 'false'}" ${busy || locked ? 'disabled' : ''}
        data-action="cp-toggle-criterion" data-cp-id="${escapeHtml(cp.id)}" data-crit-id="${escapeHtml(c.id)}"
        aria-label="${c.passed ? '取消勾选' : '勾选通过'}：${escapeHtml(c.item)}" title="${locked ? '已确认，验收项已冻结（编辑里程碑改回进行中可重新打开）' : c.passed ? '点击取消勾选' : '点击标记为已满足'}">${CHECK_ICON_SVG}</button>
      <div class="crit-main">
        <span class="crit-item">${escapeHtml(c.item || '（空判据）')}</span>
        ${evidenceHtml}
      </div>
      ${
        isEditing || locked
          ? ''
          : `<button class="btn btn-ghost btn-xs" type="button" data-action="cp-edit-evidence" data-cp-id="${escapeHtml(cp.id)}" data-crit-id="${escapeHtml(c.id)}">${c.evidence_ref ? '改证据' : '+ 证据'}</button>`
      }
    </li>
  `;
}

function renderGateDecisionHtml(cp) {
  const allPassed = cp.total_count > 0 && cp.passed_count === cp.total_count;
  if (cp.status === 'passed' || cp.status === 'pivoted') {
    const isGo = cp.status === 'passed';
    return `
      <div class="nest-block ${isGo ? 'tone-green' : 'tone-amber'}">
        <div class="nest-label">${isGo ? '决议 · Go（通过）' : '决议 · Pivot（转向）'}</div>
        <div class="nest-text ${cp.decision_note ? '' : 'is-empty'}">${escapeHtml(cp.decision_note || '未填写决策说明')}</div>
        <div class="gate-decision-meta">
          <span>拍板人 <strong>${escapeHtml(cp.signed_off_by || '—')}</strong></span>
          <span class="tabular">${escapeHtml(formatDateTime(cp.signed_off_at))}</span>
        </div>
        <div class="gate-decision-actions" style="margin-top:10px;">
          <button class="btn btn-ghost btn-xs" type="button" data-action="cp-open-signoff" data-id="${escapeHtml(cp.id)}" data-status="${isGo ? 'passed' : 'pivoted'}">重新拍板</button>
        </div>
      </div>
    `;
  }

  let quickStatusBtn = '';
  if (cp.status === 'upcoming') {
    quickStatusBtn = `<button class="btn btn-ghost btn-xs" type="button" data-action="cp-quick-status" data-id="${escapeHtml(cp.id)}" data-status="active">启动该里程碑</button>`;
  } else if (cp.status === 'active') {
    quickStatusBtn = `<button class="btn btn-ghost btn-xs" type="button" data-action="cp-quick-status" data-id="${escapeHtml(cp.id)}" data-status="awaiting_signoff">提请拍板</button>`;
  }

  const hint = allPassed
    ? '全部验收判据已满足，可以拍板放行（Go）。'
    : cp.total_count === 0
      ? '尚未设立验收判据，建议先编辑里程碑补充判据。'
      : `还有 ${cp.total_count - cp.passed_count} 条判据未满足；若证据否定了主线，可拍板转向（Pivot）。`;

  return `
    <div class="nest-block tone-accent">
      <div class="nest-label">拍板决策 (Sign-off)</div>
      <div class="nest-text">${escapeHtml(hint)}</div>
      <div class="gate-decision-actions" style="margin-top:12px;">
        <button class="btn btn-go btn-sm" type="button" data-action="cp-open-signoff" data-id="${escapeHtml(cp.id)}" data-status="passed">确认通过</button>
        <button class="btn btn-pivot btn-sm" type="button" data-action="cp-open-signoff" data-id="${escapeHtml(cp.id)}" data-status="pivoted">调整方向</button>
      </div>
      ${quickStatusBtn ? `<div class="gate-decision-actions" style="margin-top:8px;">${quickStatusBtn}</div>` : ''}
    </div>
  `;
}

function renderGateLinksHtml(cp) {
  const rqMap = getRqMap();
  const runById = new Map(state.allRuns.map((r) => [r.id, r]));
  const rqChips = cp.linked_rq_ids
    .map((id) => {
      const rq = rqMap.get(id);
      const label = rq ? `${rq.code} · ${rq.title}` : `RQ #${id}`;
      return `<button class="code-chip clickable" type="button" data-action="goto-view" data-view="rqs" title="${escapeHtml(label)}">${escapeHtml(rq ? rq.code : `RQ #${id}`)}</button>`;
    })
    .join('');
  const runChips = cp.linked_run_ids
    .map((id) => {
      const run = runById.get(id);
      const label = run ? `#${run.id} ${run.name}` : `Run #${id}`;
      return `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(id)}" title="${escapeHtml(label)}">${escapeHtml(label)}</button>`;
    })
    .join('');
  return `
    <div class="nest-block">
      <div class="nest-label">关联研究问题与实验</div>
      <div class="gate-links">
        <div class="gate-link-row"><span>RQ</span>${rqChips || '<span class="dash">未关联</span>'}</div>
        <div class="gate-link-row"><span>Run</span>${runChips || '<span class="dash">未关联</span>'}</div>
      </div>
    </div>
  `;
}

function renderGateCardHtml(cp) {
  const criteriaHtml =
    cp.gate_criteria.length > 0
      ? `<ul class="crit-list">${cp.gate_criteria.map((c) => renderCriterionRow(cp, c)).join('')}</ul>`
      : `<p class="empty-desc" style="margin:4px 0 2px;">暂无验收判据 · <button class="text-btn" type="button" data-action="cp-open-edit" data-id="${escapeHtml(cp.id)}">去添加</button></p>`;
  const pct = cp.total_count > 0 ? Math.round((cp.passed_count / cp.total_count) * 100) : 0;

  return `
    <article class="gate-card st-${escapeHtml(cp.status)}" id="gate-card-${escapeHtml(cp.id)}" aria-label="${escapeHtml(cp.code)} ${escapeHtml(cp.title)}">
      <div class="gate-head">
        <div class="gate-title-group">
          <div class="gate-headline">
            <span class="gate-code">${escapeHtml(cp.code || 'CP-?')}</span>
            ${renderBadge(cp.status, CHECKPOINT_STATUS_MAP)}
            ${cp.stage ? `<span class="gate-stage">${escapeHtml(cp.stage)}</span>` : ''}
          </div>
          <h2 class="gate-title">${escapeHtml(cp.title || '未命名里程碑')}</h2>
          ${cp.description ? `<p class="gate-desc">${escapeHtml(cp.description)}</p>` : ''}
        </div>
        <div class="gate-score" role="img" aria-label="验收判据通过 ${escapeHtml(cp.passed_count)} / ${escapeHtml(cp.total_count)}">
          <div class="gate-score-num">${escapeHtml(cp.passed_count)}<small> / ${escapeHtml(cp.total_count)}</small></div>
          ${renderGateTrack(cp)}
          <span class="gate-score-label tabular">验收判据通过 ${escapeHtml(pct)}%</span>
        </div>
      </div>

      <div class="gate-body">
        <div class="nest-block">
          <div class="nest-label">验收判据 (gate_criteria) · 点击方块即可勾选 / 取消</div>
          ${criteriaHtml}
        </div>
        <div class="gate-side">
          ${renderGateDecisionHtml(cp)}
          ${renderGateLinksHtml(cp)}
        </div>
      </div>

      <div class="gate-foot">
        <span>创建人 ${escapeHtml(cp.created_by || '—')} · 更新于 ${escapeHtml(formatRelativeTime(cp.updated_at || cp.created_at))}</span>
        <div class="task-actions">
          <button class="btn btn-ghost btn-xs" type="button" data-action="cp-open-edit" data-id="${escapeHtml(cp.id)}">编辑里程碑</button>
        </div>
      </div>
    </article>
  `;
}

function renderGatesView() {
  const cps = state.checkpoints;
  const counts = { all: cps.length, active: 0, awaiting_signoff: 0, upcoming: 0, passed: 0, pivoted: 0 };
  for (const cp of cps) {
    if (Object.prototype.hasOwnProperty.call(counts, cp.status)) counts[cp.status] += 1;
  }
  const tabs = [
    ['all', `全部 ${counts.all}`],
    ['active', `进行中 ${counts.active}`],
    ['awaiting_signoff', `待确认 ${counts.awaiting_signoff}`],
    ['upcoming', `未开始 ${counts.upcoming}`],
    ['passed', `已通过 ${counts.passed}`],
    ['pivoted', `已转向 ${counts.pivoted}`],
  ];

  const program = getProgramDocMeta();
  const charterHtml = program
    ? `
      <section class="charter-strip" aria-label="项目计划">
        <span class="charter-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l8 4v5c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V7z"></path><path d="M9 12l2 2 4-4"></path></svg>
        </span>
        <div class="charter-text">
          <span class="charter-title">${escapeHtml(program.title || 'program')} <span class="pill pill-purple" style="margin-left:6px;">项目计划</span></span>
          <span class="charter-sub tabular">v${escapeHtml(program.version ?? '—')} · ${escapeHtml(program.updated_by || '—')} 更新于 ${escapeHtml(formatRelativeTime(program.updated_at))} · 阶段目标与核心指标以项目计划为准</span>
        </div>
        <button class="btn btn-sm" type="button" data-action="open-program-doc">查看计划</button>
      </section>
    `
    : '';

  const sourceHint =
    state.checkpointsSource === 'brief' && cps.length > 0
      ? `<div class="alert alert-amber" style="margin-bottom:14px;"><span>里程碑列表接口暂不可用，当前展示的是项目简报中的只读快照，勾选与拍板可能无法保存。</span></div>`
      : '';

  if (cps.length === 0) {
    dom.viewRoot.innerHTML = `
      ${charterHtml}
      <div class="empty-state">
        <p class="empty-title">还没有设立里程碑</p>
        <p class="empty-desc">把研究拆成 CP-1…CP-N 阶段里程碑：每个里程碑写清可验证的验收判据，挂上证据，满足后由负责人拍板 Go 或 Pivot。</p>
        <button class="btn btn-primary" type="button" data-action="cp-open-create">+ 新建第一个里程碑</button>
      </div>
    `;
    return;
  }

  const visible = cps.filter((cp) => state.cpFilterStatus === 'all' || cp.status === state.cpFilterStatus);
  const toolbarHtml = `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="按里程碑状态筛选">
        ${tabs
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.cpFilterStatus === val ? 'active' : ''}" type="button" role="tab" aria-selected="${state.cpFilterStatus === val}" data-action="filter-cp-status" data-status="${val}">${escapeHtml(label)}</button>`
          )
          .join('')}
      </div>
      <div class="spacer"></div>
      <button class="btn btn-ghost btn-sm" type="button" data-action="cp-open-create">+ 新建里程碑</button>
    </div>
  `;

  const listHtml =
    visible.length === 0
      ? `<div class="empty-state"><p class="empty-title">当前筛选下没有里程碑</p><p class="empty-desc">切换上方状态筛选查看其他阶段。</p></div>`
      : `<div class="gate-list">${visible.map(renderGateCardHtml).join('')}</div>`;

  dom.viewRoot.innerHTML = `${charterHtml}${renderGateRailHtml(cps)}${sourceHint}${toolbarHtml}${listHtml}`;

  const autofocus = dom.viewRoot.querySelector('[data-autofocus="1"]');
  if (autofocus) {
    autofocus.focus();
    const len = autofocus.value.length;
    autofocus.setSelectionRange(len, len);
  }
  if (state.cpFlashId != null) {
    const el = document.getElementById(`gate-card-${state.cpFlashId}`);
    state.cpFlashId = null;
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      el.classList.add('is-flash');
    }
  }
}

/** PATCH 整个 gate_criteria 列表（乐观更新，失败回滚） */
async function patchCheckpointCriteria(cpId, nextCriteria, successMsg) {
  const cp = findCheckpoint(cpId);
  if (!cp) return;
  const key = String(cpId);
  const prev = cp;
  const optimistic = normalizeCheckpoint({ ...cp, gate_criteria: nextCriteria });
  state.checkpoints = state.checkpoints.map((x) => (String(x.id) === key ? optimistic : x));
  state.cpBusyIds.add(key);
  renderGatesView();
  renderNavBadges();
  try {
    const updated = await api.updateCheckpoint(cpId, { gate_criteria: nextCriteria });
    if (updated && typeof updated === 'object' && updated.id != null) {
      state.checkpoints = state.checkpoints.map((x) => (String(x.id) === key ? normalizeCheckpoint(updated) : x));
    }
    if (successMsg) showToast(successMsg, 'success', 2000);
  } catch (err) {
    state.checkpoints = state.checkpoints.map((x) => (String(x.id) === key ? prev : x));
    if (err.status !== 401) showToast(err.message || '保存验收判据失败，已回滚', 'error');
  } finally {
    state.cpBusyIds.delete(key);
    renderNavBadges();
    if (state.activeView === 'gates') renderGatesView();
  }
}

function criteriaPayload(cp) {
  return cp.gate_criteria.map((c) => ({ id: c.id, item: c.item, passed: Boolean(c.passed), evidence_ref: c.evidence_ref || '' }));
}

async function handleToggleCriterion(cpId, critId) {
  const cp = findCheckpoint(cpId);
  if (!cp || state.cpBusyIds.has(String(cpId))) return;
  const next = criteriaPayload(cp).map((c) => (c.id === String(critId) ? { ...c, passed: !c.passed } : c));
  const target = next.find((c) => c.id === String(critId));
  await patchCheckpointCriteria(cpId, next, target ? `${cp.code}：${target.passed ? '已勾选' : '已取消'}「${target.item.slice(0, 24)}」` : '');
}

function nextCheckpointCode() {
  let max = 0;
  for (const cp of state.checkpoints) {
    const m = String(cp.code).match(/(\d+)\s*$/);
    if (m) max = Math.max(max, Number.parseInt(m[1], 10));
  }
  return `CP-${max + 1}`;
}

function renderCritEditorRow(c, index) {
  return `
    <div class="crit-editor-row" data-crit-row>
      <span class="crit-idx tabular">${index + 1}</span>
      <input class="input-compact" name="crit_item" type="text" value="${escapeHtml(c?.item || '')}" placeholder="可验证的验收标准" aria-label="判据 ${index + 1}" />
      <input class="input-compact crit-ev-input mono" name="crit_evidence" type="text" value="${escapeHtml(c?.evidence_ref || '')}" placeholder="证据引用（可选）" aria-label="判据 ${index + 1} 证据引用" />
      <input type="hidden" name="crit_id" value="${escapeHtml(c?.id || '')}" />
      <input type="hidden" name="crit_passed" value="${c?.passed ? '1' : '0'}" />
      <button class="icon-btn" type="button" data-action="cp-remove-crit" aria-label="删除判据 ${index + 1}" title="删除该判据">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
      </button>
    </div>
  `;
}

function renumberCritEditor(editor) {
  const rows = editor.querySelectorAll('[data-crit-row]');
  rows.forEach((row, i) => {
    const idx = row.querySelector('.crit-idx');
    if (idx) idx.textContent = String(i + 1);
  });
  const empty = editor.querySelector('.crit-editor-empty');
  if (empty) empty.classList.toggle('hidden', rows.length > 0);
}

function openCheckpointModal(cp = null) {
  const isEdit = Boolean(cp);
  const criteria = isEdit ? cp.gate_criteria : [];
  const linkedRqIds = new Set(isEdit ? cp.linked_rq_ids : []);
  openModal(
    isEdit ? `编辑里程碑 ${cp.code}` : '新建里程碑',
    isEdit ? `PATCH /api/checkpoints/${cp.id}` : `POST /api/projects/${state.currentProjectSlug}/checkpoints`,
    `
    <form class="form-stack" data-submit="${isEdit ? 'edit-checkpoint' : 'create-checkpoint'}" ${isEdit ? `data-id="${escapeHtml(cp.id)}"` : ''}>
      <div class="form-row-3">
        <div class="field">
          <label class="field-label" for="cp-code">里程碑编号 (code)</label>
          <input id="cp-code" class="input mono" name="code" type="text" required value="${escapeHtml(cp?.code || nextCheckpointCode())}" />
        </div>
        <div class="field">
          <label class="field-label" for="cp-stage">阶段 (stage)</label>
          <input id="cp-stage" class="input" name="stage" type="text" value="${escapeHtml(cp?.stage || '')}" placeholder="如 数据 / 基线 / 评估" />
        </div>
        <div class="field">
          <label class="field-label" for="cp-status">状态 (status)</label>
          <select id="cp-status" class="select-input" name="status">
            ${Object.entries(CHECKPOINT_STATUS_MAP)
              // passed / pivoted 终态只能经「拍板」写入；仅当里程碑当前已处于该终态时保留该选项
              .filter(([k]) => (k !== 'passed' && k !== 'pivoted') || cp?.status === k)
              .map(([k, v]) => `<option value="${k}" ${(cp?.status || 'upcoming') === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
          <div class="field-hint">Go / Pivot 请用卡片上的「拍板」；改回进行中状态会清空原拍板记录。</div>
        </div>
      </div>
      <div class="field">
        <label class="field-label" for="cp-title">里程碑标题</label>
        <input id="cp-title" class="input" name="title" type="text" required value="${escapeHtml(cp?.title || '')}" placeholder="例如 数据与零泄漏里程碑" />
      </div>
      <div class="field">
        <label class="field-label" for="cp-desc">说明 (description)</label>
        <textarea id="cp-desc" class="textarea" name="description" placeholder="这一阶段要回答什么、为什么需要里程碑">${escapeHtml(cp?.description || '')}</textarea>
      </div>

      <div class="field">
        <div class="field-label-row">
          <span class="field-label">验收判据 (gate_criteria)</span>
          <button class="text-btn" type="button" data-action="cp-add-crit">+ 添加判据</button>
        </div>
        <div class="crit-editor" data-crit-editor>
          <div class="crit-editor-empty ${criteria.length > 0 ? 'hidden' : ''}">暂无判据，点击右上角「+ 添加判据」。空白行保存时会被忽略。</div>
          ${criteria.map((c, i) => renderCritEditorRow(c, i)).join('')}
        </div>
        <p class="field-hint">勾选状态请在里程碑卡片上一键操作；此处修改文字与证据引用，删除行即移除判据。</p>
      </div>

      <div class="form-row-2">
        <div class="field">
          <span class="field-label">关联研究问题</span>
          <div class="chip-row">
            ${
              state.rqs.length === 0
                ? '<span class="field-hint">当前项目暂无 RQ</span>'
                : state.rqs
                    .map(
                      (rq) => `<label class="checkbox-row"><input type="checkbox" name="linked_rq_ids" value="${escapeHtml(rq.id)}" ${linkedRqIds.has(rq.id) ? 'checked' : ''} /> <span class="mono">${escapeHtml(rq.code)}</span></label>`
                    )
                    .join('')
            }
          </div>
        </div>
        <div class="field">
          <label class="field-label" for="cp-runs">关联 Run ID（逗号分隔）</label>
          <input id="cp-runs" class="input mono" name="linked_run_ids" type="text" value="${escapeHtml((cp?.linked_run_ids || []).join(', '))}" placeholder="例如 3, 5, 8" />
        </div>
      </div>

      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">${isEdit ? '保存里程碑' : '创建里程碑'}</button>
      </div>
    </form>
  `
  );
}

function collectCriteriaFromForm(form) {
  const rows = [...form.querySelectorAll('[data-crit-row]')];
  const used = new Set(rows.map((r) => String(r.querySelector('[name="crit_id"]')?.value || '').trim()).filter(Boolean));
  let seq = 1;
  const nextId = () => {
    while (used.has(`c${seq}`)) seq += 1;
    const id = `c${seq}`;
    used.add(id);
    return id;
  };
  const list = [];
  for (const row of rows) {
    const item = String(row.querySelector('[name="crit_item"]')?.value || '').trim();
    if (!item) continue;
    const existingId = String(row.querySelector('[name="crit_id"]')?.value || '').trim();
    list.push({
      id: existingId || nextId(),
      item,
      passed: String(row.querySelector('[name="crit_passed"]')?.value || '0') === '1',
      evidence_ref: String(row.querySelector('[name="crit_evidence"]')?.value || '').trim(),
    });
  }
  return list;
}

function openSignoffModal(cp, presetStatus = 'passed') {
  const remaining = cp.total_count - cp.passed_count;
  const status = presetStatus === 'pivoted' ? 'pivoted' : 'passed';
  openModal(
    `拍板 ${cp.code} · ${cp.title}`,
    `POST /api/checkpoints/${cp.id}/signoff · 拍板人按当前身份 ${state.operator || '—'} 署名`,
    `
    <form class="form-stack" data-submit="cp-signoff" data-id="${escapeHtml(cp.id)}">
      <div class="decision-choice" role="radiogroup" aria-label="拍板结论">
        <label class="decision-option is-go">
          <input type="radio" name="status" value="passed" ${status === 'passed' ? 'checked' : ''} />
          <span class="decision-option-title">确认通过</span>
          <span class="decision-option-desc">判据满足，放行进入下一阶段</span>
        </label>
        <label class="decision-option is-pivot">
          <input type="radio" name="status" value="pivoted" ${status === 'pivoted' ? 'checked' : ''} />
          <span class="decision-option-title">调整方向</span>
          <span class="decision-option-desc">证据否定当前路线，调整方向</span>
        </label>
      </div>
      ${
        remaining > 0
          ? `<div class="alert alert-amber"><span>验收判据 ${escapeHtml(cp.passed_count)}/${escapeHtml(cp.total_count)}：仍有 ${escapeHtml(remaining)} 条未满足，选择 Go 前请确认豁免理由已写入决策说明。</span></div>`
          : `<div class="alert alert-info"><span>验收判据 ${escapeHtml(cp.passed_count)}/${escapeHtml(cp.total_count)} 全部满足。</span></div>`
      }
      <div class="field">
        <label class="field-label" for="cp-decision-note">决策说明 (decision_note)</label>
        <textarea id="cp-decision-note" class="textarea" name="decision_note" style="min-height:110px;" placeholder="为什么通过 / 为什么调整方向；可引用关键实验、笔记或计划要点">${escapeHtml(cp.decision_note || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">确认拍板</button>
      </div>
    </form>
  `
  );
}

// ============================================================================
// 7. 视图 ②：研究问题与假设树 (RQs & Hypotheses)
// ============================================================================

function renderRqsView() {
  const keyword = state.rqSearch.trim().toLowerCase();
  const runsByHyp = new Map();
  const runById = new Map();
  for (const run of state.allRuns) {
    runById.set(run.id, run);
    if (run.hypothesis_id != null) {
      if (!runsByHyp.has(run.hypothesis_id)) runsByHyp.set(run.hypothesis_id, []);
      runsByHyp.get(run.hypothesis_id).push(run);
    }
  }

  const filteredRqs = state.rqs.filter((rq) => {
    if (state.rqFilterStatus !== 'all' && rq.status !== state.rqFilterStatus) return false;
    if (!keyword) return true;
    const rqText = `${rq.code} ${rq.title} ${rq.description}`.toLowerCase();
    if (rqText.includes(keyword)) return true;
    return (rq.hypotheses || []).some((h) =>
      `${h.code} ${h.statement} ${h.prediction} ${h.evidence_summary} ${h.falsification_criteria} ${h.critique}`
        .toLowerCase()
        .includes(keyword)
    );
  });

  const statusTabs = [
    ['all', '全部'],
    ['active', '进行中'],
    ['open', '开放'],
    ['answered', '已解答'],
    ['parked', '搁置'],
  ];

  const toolbarHtml = `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="按 RQ 状态筛选">
        ${statusTabs
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.rqFilterStatus === val ? 'active' : ''}" type="button" data-action="filter-rq-status" data-status="${val}">
            ${label}
          </button>`
          )
          .join('')}
      </div>
      <input class="input search-input" type="search" placeholder="搜索 RQ / 假设 / 证据…" value="${escapeHtml(state.rqSearch)}" data-input="rq-search" />
      <div class="spacer"></div>
      <button class="btn btn-ghost btn-sm" type="button" data-action="toggle-all-rqs">
        ${state.collapsedRqIds.size > 0 ? '全部展开' : '全部折叠'}
      </button>
    </div>
  `;

  if (filteredRqs.length === 0) {
    dom.viewRoot.innerHTML = `${toolbarHtml}
      <div class="empty-state">
        <p class="empty-title">暂无匹配的研究问题</p>
        <p class="empty-desc">调整筛选条件，或创建新的研究问题（RQ）来组织假设与实验。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-rq">+ 新建研究问题</button>
      </div>`;
    return;
  }

  const cardsHtml = filteredRqs
    .map((rq) => {
      const hyps = Array.isArray(rq.hypotheses) ? rq.hypotheses : [];
      const isCollapsed = state.collapsedRqIds.has(rq.id);
      const taskCount = state.allTasks.filter((t) => t.rq_id === rq.id).length;
      const findingCount = state.findings.filter((f) => f.rq_id === rq.id).length;

      const hypNodesHtml =
        hyps.length === 0
          ? `<div class="empty-desc" style="padding:4px 0;">该研究问题下暂无假设，点击右上角「+ 假设」拆解可证伪假设。</div>`
          : hyps
              .map((h) => {
                const linkedRunIds = new Set(Array.isArray(h.evidence_run_ids) ? h.evidence_run_ids : []);
                for (const r of runsByHyp.get(h.id) || []) {
                  linkedRunIds.add(r.id);
                }
                const runChips = [...linkedRunIds]
                  .map((rid) => {
                    const r = runById.get(rid);
                    const label = r ? `#${r.id} ${r.name}` : `Run #${rid}`;
                    return `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(rid)}" title="查看关联实验详情">${escapeHtml(label)}</button>`;
                  })
                  .join('');

                const confidence = clampConfidence(h.confidence);
                const confTone = confidence >= 70 ? 'tone-green' : confidence >= 40 ? '' : confidence >= 20 ? 'tone-amber' : 'tone-red';
                return `
                  <article class="hyp-node">
                    <div class="hyp-top">
                      <div class="hyp-headline">
                        <span class="hyp-code">${escapeHtml(h.code)}</span>
                        ${renderBadge(h.status, HYP_STATUS_MAP)}
                        <span class="hyp-statement">${escapeHtml(h.statement)}</span>
                      </div>
                      <div class="rq-actions">
                        <button class="btn btn-ghost btn-xs" type="button" data-action="jump-runs-by-hyp" data-id="${escapeHtml(h.id)}">实验记录</button>
                        <button class="btn btn-ghost btn-xs" type="button" data-action="open-edit-hyp" data-rq-id="${escapeHtml(rq.id)}" data-id="${escapeHtml(h.id)}">编辑</button>
                      </div>
                    </div>
                    <div class="hyp-confidence">
                      <span class="hyp-confidence-label">置信度</span>
                      <div class="meter ${confTone}" role="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${escapeHtml(confidence)}" aria-label="${escapeHtml(h.code)} 置信度">
                        <div class="meter-fill" style="width:${escapeHtml(confidence)}%"></div>
                      </div>
                      <span class="hyp-confidence-num">${escapeHtml(confidence)}</span>
                    </div>
                    <div class="hyp-grid">
                      <div class="nest-block tone-accent">
                        <div class="nest-label">实验预测 (prediction)</div>
                        <div class="nest-text ${h.prediction ? '' : 'is-empty'}">${escapeHtml(h.prediction || '未填写预测基准')}</div>
                      </div>
                      <div class="nest-block tone-green">
                        <div class="nest-label">证据摘要 (evidence_summary)</div>
                        <div class="nest-text ${h.evidence_summary ? '' : 'is-empty'}">${escapeHtml(h.evidence_summary || '待实验结果回填')}</div>
                      </div>
                      <div class="nest-block tone-red">
                        <div class="nest-label">判定标准 (falsification_criteria)</div>
                        <div class="nest-text ${h.falsification_criteria ? '' : 'is-empty'}">${escapeHtml(h.falsification_criteria || '尚未预注册证伪标准——实验前写下「出现什么结果就承认假设错了」')}</div>
                      </div>
                      <div class="nest-block tone-amber">
                        <div class="nest-label">反方质疑 (critique)</div>
                        <div class="nest-text ${h.critique ? '' : 'is-empty'}">${escapeHtml(h.critique || '暂无反方质疑：混杂因素、数据泄漏、评测口径……')}</div>
                      </div>
                    </div>
                    <div class="hyp-footer">
                      <div class="chip-row">
                        <span>关联实验:</span>
                        ${runChips || '<span>暂无</span>'}
                      </div>
                      <span>更新人: ${escapeHtml(h.updated_by || '—')} · ${escapeHtml(formatRelativeTime(h.updated_at))}</span>
                    </div>
                  </article>
                `;
              })
              .join('');

      return `
        <section class="rq-card">
          <div class="rq-header">
            <div class="rq-title-group">
              <div class="rq-headline">
                <span class="rq-code">${escapeHtml(rq.code)}</span>
                ${renderBadge(rq.status, RQ_STATUS_MAP)}
                <h2 class="rq-title">${escapeHtml(rq.title)}</h2>
              </div>
              ${rq.description ? `<p class="rq-desc">${escapeHtml(rq.description)}</p>` : ''}
              <div class="rq-meta">
                <span>假设: <strong class="tabular">${hyps.length}</strong></span>
                <span>关联任务: <strong class="tabular">${taskCount}</strong></span>
                <span>关联发现: <strong class="tabular">${findingCount}</strong></span>
                <span>创建人: ${escapeHtml(rq.created_by || '—')}</span>
                <span>更新: ${escapeHtml(formatRelativeTime(rq.updated_at || rq.created_at))}</span>
              </div>
            </div>
            <div class="rq-actions">
              <button class="btn btn-ghost btn-sm" type="button" data-action="toggle-rq" data-id="${escapeHtml(rq.id)}">
                ${isCollapsed ? `展开 (${hyps.length})` : '收起'}
              </button>
              <button class="btn btn-ghost btn-sm" type="button" data-action="open-edit-rq" data-id="${escapeHtml(rq.id)}">编辑</button>
              <button class="btn btn-primary btn-sm" type="button" data-action="open-new-hyp" data-rq-id="${escapeHtml(rq.id)}">+ 假设</button>
            </div>
          </div>
          ${isCollapsed ? '' : `<div class="hyp-tree">${hypNodesHtml}</div>`}
        </section>
      `;
    })
    .join('');

  dom.viewRoot.innerHTML = `${toolbarHtml}<div class="rq-list">${cardsHtml}</div>`;
}

// ============================================================================
// 8. 视图 ③：实验记录 (Experiment Compare Matrix)
// ============================================================================

const LOWER_IS_BETTER_TOKENS = new Set([
  'loss', 'err', 'error', 'mae', 'mse', 'rmse', 'nll', 'ppl', 'perplexity',
  'bpb', 'wer', 'cer', 'kl', 'brier', 'latency', 'ms', 'sec', 'seconds',
  'time', 'runtime', 'cost', 'regret', 'illegal', 'deal_in', 'dealin',
  'houjuu', 'fangchong', 'ce',
]);

function defaultMetricDirection(metricKey) {
  const lower = String(metricKey || '').toLowerCase();
  const tokens = lower.split(/[^a-z0-9]+/).filter(Boolean);
  if (tokens.some((t) => LOWER_IS_BETTER_TOKENS.has(t))) {
    return 'min';
  }
  if (/(loss|error|latency|deal_in|deal-in|dealin|houjuu|fangchong|illegal)/.test(lower)) {
    return 'min';
  }
  if (tokens.includes('rank') && !tokens.includes('acc') && !tokens.includes('rate')) {
    return 'min';
  }
  return 'max';
}

function getMetricDirection(metricKey) {
  if (state.metricDirections[metricKey]) return state.metricDirections[metricKey];
  const serverDir = state.compare?.best_by_metric?.[metricKey]?.direction;
  if (serverDir === 'min' || serverDir === 'max') return serverDir;
  return defaultMetricDirection(metricKey);
}

/**
 * 结合后端 compare.best_by_metric 与前端列方向偏好，判定最优指标单元格
 */
function computeBestRunIdsByMetric(runs, metricKeys) {
  const bestMap = new Map(); // metricKey -> Set<runId>
  const serverBest = state.compare?.best_by_metric || {};
  const visibleIds = new Set(runs.map((r) => r.id));

  for (const key of metricKeys) {
    const manualOverride = Boolean(state.metricDirections[key]);
    const dir = getMetricDirection(key);

    // 若用户未手动翻转方向，且服务端 best_by_metric 在当前可见 runs 内有效，则优先使用服务端结论（支持并列 run_ids）
    if (!manualOverride && Object.prototype.hasOwnProperty.call(serverBest, key)) {
      const entry = serverBest[key];
      const matched = new Set();
      if (typeof entry === 'number' && visibleIds.has(entry)) {
        matched.add(entry);
      } else if (entry && typeof entry === 'object') {
        if (Array.isArray(entry.run_ids)) {
          for (const rid of entry.run_ids) {
            if (visibleIds.has(rid)) matched.add(rid);
          }
        }
        if (matched.size === 0 && visibleIds.has(entry.run_id)) {
          matched.add(entry.run_id);
        }
      } else if (typeof entry === 'number') {
        // 兼容 best_by_metric 直接给最优数值的情况
        for (const r of runs) {
          if (typeof r.metrics?.[key] === 'number' && r.metrics[key] === entry) {
            matched.add(r.id);
          }
        }
      }
      if (matched.size > 0) {
        bestMap.set(key, matched);
        continue;
      }
    }

    // 前端兜底或用户手动切换高优/低优时实时计算最优值
    let bestVal = null;
    for (const r of runs) {
      const v = r.metrics?.[key];
      if (typeof v !== 'number' || !Number.isFinite(v)) continue;
      if (bestVal === null || (dir === 'max' ? v > bestVal : v < bestVal)) {
        bestVal = v;
      }
    }
    if (bestVal !== null) {
      const winners = new Set();
      for (const r of runs) {
        if (typeof r.metrics?.[key] === 'number' && r.metrics[key] === bestVal) {
          winners.add(r.id);
        }
      }
      bestMap.set(key, winners);
    }
  }
  return bestMap;
}

/** 按 parent_run_id 构建谱系 DFS 顺序：父 run 不在可见集合内的视为根 */
function orderRunsByLineage(runs) {
  const byId = new Map(runs.map((r) => [r.id, r]));
  const children = new Map();
  const roots = [];
  for (const r of runs) {
    const pid = r.parent_run_id;
    if (pid != null && pid !== r.id && byId.has(pid)) {
      if (!children.has(pid)) children.set(pid, []);
      children.get(pid).push(r);
    } else {
      roots.push(r);
    }
  }
  const byIdAsc = (a, b) => (a.id ?? 0) - (b.id ?? 0);
  roots.sort(byIdAsc);
  const ordered = [];
  const seen = new Set();
  const walk = (run, depth) => {
    if (seen.has(run.id)) return; // 防御异常环
    seen.add(run.id);
    ordered.push({ run, depth });
    for (const child of (children.get(run.id) || []).sort(byIdAsc)) walk(child, Math.min(depth + 1, 8));
  };
  for (const r of roots) walk(r, 0);
  for (const r of runs) if (!seen.has(r.id)) walk(r, 0);
  return ordered;
}

function renderRunsToolbarHtml(groups, allHyps) {
  const modes = [
    ['lineage', '列表'],
    ['grouped', '分组对比'],
    ['curves', '训练曲线'],
    ['stats', '统计图表'],
    ['dag', '分支图'],
    ['gallery', '图表'],
  ];
  const showDetailFilters = state.runViewMode === 'lineage' || state.runViewMode === 'stats' || state.runViewMode === 'dag';
  return `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="实验视图切换">
        ${modes
          .map(
            ([id, label]) =>
              `<button class="segmented-btn ${state.runViewMode === id ? 'active' : ''}" type="button" role="tab" aria-selected="${state.runViewMode === id}" data-action="set-run-view" data-mode="${id}">${label}</button>`
          )
          .join('')}
      </div>

      <select class="select-input select-inline" data-change="run-filter-hyp" aria-label="按假设筛选">
        <option value="">全部假设</option>
        ${allHyps
          .map(
            (h) =>
              `<option value="${escapeHtml(h.id)}" ${String(state.runFilterHypId) === String(h.id) ? 'selected' : ''}>${escapeHtml(h.code)} · ${escapeHtml(h.rq_code)}</option>`
          )
          .join('')}
      </select>

      ${
        showDetailFilters
          ? `
      <select class="select-input select-inline" data-change="run-filter-group" aria-label="按实验组筛选">
        <option value="">全部实验组</option>
        ${groups
          .map((g) => `<option value="${escapeHtml(g)}" ${state.runFilterGroup === g ? 'selected' : ''}>${escapeHtml(g)}</option>`)
          .join('')}
      </select>

      <select class="select-input select-inline" data-change="run-filter-status" aria-label="按运行状态筛选">
        <option value="">全部状态</option>
        ${Object.entries(RUN_STATUS_MAP)
          .map(
            ([k, v]) =>
              `<option value="${k}" ${state.runFilterStatus === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`
          )
          .join('')}
      </select>

      <input class="input search-input" type="search" placeholder="搜索名称 / 改动 / Job / Commit…" value="${escapeHtml(state.runSearch)}" data-input="run-search" />`
          : ''
      }
      <div class="spacer"></div>
      ${
        state.runFilterHypId || state.runFilterGroup || state.runFilterStatus || state.runSearch
          ? '<button class="btn btn-ghost btn-sm" type="button" data-action="reset-run-filters">重置筛选</button>'
          : ''
      }
    </div>
  `;
}

function renderRunsView() {
  const hypMap = getHypothesisMap();
  const allHyps = getAllHypotheses();

  // 收集可用 exp_group 下拉选项（合并 allRuns、compare.runs 与当前 runs）
  const groupSet = new Set();
  for (const r of [...state.allRuns, ...(state.compare?.runs || []), ...state.runs]) {
    if (r.exp_group) groupSet.add(r.exp_group);
  }
  if (state.runFilterGroup) groupSet.add(state.runFilterGroup);
  const groups = [...groupSet].sort();
  const toolbarHtml = renderRunsToolbarHtml(groups, allHyps);

  if (state.runViewMode === 'grouped') {
    dom.viewRoot.innerHTML = `${toolbarHtml}${renderGroupedRunsHtml()}`;
    return;
  }

  const keyword = state.runSearch.trim().toLowerCase();
  const visibleRuns = state.runs.filter((r) => {
    if (!keyword) return true;
    const hyp = hypMap.get(r.hypothesis_id);
    const hay = `${r.id} ${r.name} ${r.exp_group} ${r.git_commit} ${r.gpuhub_job_id ?? ''} ${r.notes} ${r.delta_summary} ${r.verdict} ${r.verdict_reason} ${r.seed ?? ''} ${hyp?.code || ''}`.toLowerCase();
    return hay.includes(keyword);
  });

  if (RUN_VIZ_MODES.has(state.runViewMode)) {
    dom.viewRoot.innerHTML = `${toolbarHtml}<div id="vz-runs-pane"></div>`;
    const pane = dom.viewRoot.querySelector('#vz-runs-pane');
    if (pane) renderRunsVizPane(pane, state.runViewMode, buildVizCtx(visibleRuns));
    return;
  }

  if (visibleRuns.length === 0) {
    dom.viewRoot.innerHTML = `${toolbarHtml}
      <div class="empty-state">
        <p class="empty-title">暂无符合条件的实验 Run</p>
        <p class="empty-desc">记录第一组实验配置与指标，或重置筛选查看其他对照组。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-run">+ 记录实验 Run</button>
      </div>`;
    return;
  }

  // 合并 metric_keys 并按出现频次降序排布；超过 12 列时默认折叠低频列防止横向爆炸
  const MAX_DEFAULT_METRIC_COLS = 12;
  const metricKeySet = new Set(Array.isArray(state.compare?.metric_keys) ? state.compare.metric_keys : []);
  const metricFreq = new Map();
  for (const k of metricKeySet) metricFreq.set(k, 0);
  for (const r of visibleRuns) {
    if (r.metrics && typeof r.metrics === 'object') {
      for (const [k, v] of Object.entries(r.metrics)) {
        metricKeySet.add(k);
        if (v !== null && v !== undefined && v !== '') {
          metricFreq.set(k, (metricFreq.get(k) || 0) + 1);
        }
      }
    }
  }
  const allMetricKeys = [...metricKeySet].sort((a, b) => (metricFreq.get(b) || 0) - (metricFreq.get(a) || 0));
  const hasHiddenMetricCols = allMetricKeys.length > MAX_DEFAULT_METRIC_COLS;
  const metricKeys =
    hasHiddenMetricCols && !state.showAllMetricCols
      ? allMetricKeys.slice(0, MAX_DEFAULT_METRIC_COLS)
      : allMetricKeys;
  const bestByMetric = computeBestRunIdsByMetric(visibleRuns, metricKeys);
  const visibleIds = new Set(visibleRuns.map((r) => r.id));
  const ordered = orderRunsByLineage(visibleRuns);

  const metricHeadersHtml = metricKeys
    .map((key) => {
      const dir = getMetricDirection(key);
      const arrow = dir === 'max' ? '↑高优' : '↓低优';
      return `<th class="metric-col-header" data-action="toggle-metric-dir" data-metric="${escapeHtml(key)}" title="点击切换该指标最优值方向（当前：${arrow}）">
        ${escapeHtml(key)}<span class="metric-dir-tag">${arrow}</span>
      </th>`;
    })
    .join('');

  const dash = '<span class="dash">—</span>';
  const rowsHtml = ordered
    .map(({ run, depth }) => {
      const hyp = hypMap.get(run.hypothesis_id);
      const jobId = run.external_job_id ?? run.gpuhub_job_id;
      const jobBadge =
        jobId !== null && jobId !== undefined && jobId !== ''
          ? `<span class="gpuhub-chip">Job #${escapeHtml(jobId)}</span>`
          : dash;

      const commitShort = run.git_commit ? String(run.git_commit).slice(0, 7) : '';
      const metricCellsHtml = metricKeys
        .map((key) => {
          const val = run.metrics?.[key];
          const isBest = bestByMetric.get(key)?.has(run.id) || false;
          return `<td class="metric-cell ${isBest ? 'is-best' : ''}">
            ${isBest ? '<span class="best-star" title="该指标最优值">★</span>' : ''}${escapeHtml(formatMetricValue(val))}
          </td>`;
        })
        .join('');

      const hasParent = run.parent_run_id != null;
      const parentChip = hasParent
        ? `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(run.parent_run_id)}" title="父 Run${visibleIds.has(run.parent_run_id) ? '' : '（不在当前筛选中）'}">↳ 父 #${escapeHtml(run.parent_run_id)}</button>`
        : '';
      const deltaHtml = run.delta_summary
        ? `<div class="lineage-delta" title="${escapeHtml(run.delta_summary)}"><span class="delta-tag">Δ</span><span class="delta-text">${escapeHtml(run.delta_summary)}</span></div>`
        : `<div class="run-name-sub" title="${escapeHtml(run.notes || '')}">${escapeHtml(run.notes || `创建人 ${run.created_by || '—'} · ${formatRelativeTime(run.updated_at || run.created_at)}`)}</div>`;

      return `
        <tr data-action="open-run-drawer" data-id="${escapeHtml(run.id)}">
          <td class="sticky-col run-name-cell lineage-cell" style="--depth:${escapeHtml(depth)}">
            <div class="run-name-main">
              ${depth > 0 ? '<span class="lineage-branch" aria-hidden="true">↳</span>' : ''}
              <span class="run-id-tag">#${escapeHtml(run.id)}</span>
              <span>${escapeHtml(run.name)}</span>
            </div>
            ${deltaHtml}
          </td>
          <td>${hasParent ? parentChip : dash}</td>
          <td>${run.exp_group ? `<span class="pill pill-accent">${escapeHtml(run.exp_group)}</span>` : dash}</td>
          <td class="num-cell">${run.seed != null ? escapeHtml(run.seed) : dash}</td>
          <td>${renderBadge(run.status, RUN_STATUS_MAP)}</td>
          <td class="verdict-cell">
            ${renderBadge(run.verdict, VERDICT_MAP)}
            ${run.verdict_reason ? `<div class="verdict-reason" title="${escapeHtml(run.verdict_reason)}">${escapeHtml(run.verdict_reason)}</div>` : ''}
          </td>
          <td>${jobBadge}</td>
          <td>${hyp ? `<span class="code-chip">${escapeHtml(hyp.code)}</span>` : dash}</td>
          <td>${commitShort ? `<span class="code-chip" title="${escapeHtml(run.git_commit)}">${escapeHtml(commitShort)}</span>` : dash}</td>
          ${metricCellsHtml}
        </tr>
      `;
    })
    .join('');

  const verdictCounts = {};
  for (const r of visibleRuns) verdictCounts[r.verdict] = (verdictCounts[r.verdict] || 0) + 1;

  dom.viewRoot.innerHTML = `
    ${toolbarHtml}
    <div class="matrix-card">
      <div class="matrix-scroll">
        <table class="matrix-table">
          <thead>
            <tr>
              <th class="sticky-col">实验 · 相对父 Run 的改动 (Δ)</th>
              <th>父 Run</th>
              <th>实验组</th>
              <th class="num-col">Seed</th>
              <th>状态</th>
              <th>结论</th>
              <th>作业 ID</th>
              <th>关联假设</th>
              <th>Commit</th>
              ${metricHeadersHtml}
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
      <div class="matrix-legend">
        <span>共 <strong class="tabular">${visibleRuns.length}</strong> 条 Run · <strong class="tabular">${metricKeys.length}${hasHiddenMetricCols ? `/${allMetricKeys.length}` : ''}</strong> 个指标列 · 子 Run 按 parent_run_id 缩进${
          hasHiddenMetricCols
            ? ` <button class="btn btn-ghost btn-xs" type="button" data-action="toggle-all-metric-cols">${
                state.showAllMetricCols ? `收起至高频前 ${MAX_DEFAULT_METRIC_COLS} 列` : `展开全部 ${allMetricKeys.length} 列`
              }</button>`
            : ''
        }</span>
        <span class="chip-row">
          ${Object.entries(verdictCounts)
            .map(([k, n]) => `${renderBadge(k, VERDICT_MAP)}<span class="tabular">${escapeHtml(n)}</span>`)
            .join('')}
        </span>
        <span><span style="color:var(--green)">★</span> 列最优值 · 点击指标表头切换「↑高优 / ↓低优」</span>
      </div>
    </div>
  `;
}

/** 按组聚合视图：读 compare.grouped_by_exp_group；缺失时前端按同口径兜底计算 */
function renderGroupedRunsHtml() {
  const serverGroups = state.compare?.grouped_by_exp_group;
  const usingFallback = !Array.isArray(serverGroups);
  const groupsRaw = usingFallback ? computeGroupedFallback(state.compare?.runs?.length ? state.compare.runs : state.allRuns) : serverGroups;
  const groupsList = groupsRaw
    .filter((g) => g && typeof g === 'object')
    .map((g) => ({
      exp_group: String(g.exp_group ?? ''),
      run_ids: Array.isArray(g.run_ids) ? g.run_ids : [],
      n_runs: Number(g.n_runs ?? (Array.isArray(g.run_ids) ? g.run_ids.length : 0)) || 0,
      seeds: Array.isArray(g.seeds) ? g.seeds : [],
      verdicts: g.verdicts && typeof g.verdicts === 'object' ? g.verdicts : {},
      metrics_summary: g.metrics_summary && typeof g.metrics_summary === 'object' ? g.metrics_summary : {},
    }));

  if (groupsList.length === 0) {
    return `
      <div class="empty-state">
        <p class="empty-title">暂无可聚合的实验组</p>
        <p class="empty-desc">为 Run 填写 exp_group（如 Exp A / Exp C）并用不同 seed 重复，即可在此查看各组 mean ± std。</p>
      </div>`;
  }

  const metricKeys = [];
  const seen = new Set();
  for (const k of state.compare?.metric_keys || []) {
    if (!seen.has(k) && groupsList.some((g) => g.metrics_summary[k])) {
      seen.add(k);
      metricKeys.push(k);
    }
  }
  for (const g of groupsList) {
    for (const k of Object.keys(g.metrics_summary)) {
      if (!seen.has(k)) {
        seen.add(k);
        metricKeys.push(k);
      }
    }
  }

  // 各指标在组均值层面的最优组
  const bestGroupByMetric = new Map();
  for (const k of metricKeys) {
    const dir = getMetricDirection(k);
    let best = null;
    for (const g of groupsList) {
      const m = Number(g.metrics_summary[k]?.mean);
      if (!Number.isFinite(m)) continue;
      if (best === null || (dir === 'max' ? m > best : m < best)) best = m;
    }
    if (best !== null) {
      bestGroupByMetric.set(
        k,
        new Set(groupsList.filter((g) => Number(g.metrics_summary[k]?.mean) === best).map((g) => g.exp_group))
      );
    }
  }

  const headersHtml = metricKeys
    .map((key) => {
      const dir = getMetricDirection(key);
      const arrow = dir === 'max' ? '↑高优' : '↓低优';
      return `<th class="metric-col-header" data-action="toggle-metric-dir" data-metric="${escapeHtml(key)}" title="点击切换该指标最优方向（当前：${arrow}）">${escapeHtml(key)}<span class="metric-dir-tag">${arrow}</span></th>`;
    })
    .join('');

  const dash = '<span class="dash">—</span>';
  const rowsHtml = groupsList
    .map((g) => {
      const verdictHtml = Object.entries(g.verdicts)
        .filter(([, n]) => Number(n) > 0)
        .map(([k, n]) => `<span class="${(VERDICT_MAP[k] || { cls: 'pill' }).cls}">${escapeHtml((VERDICT_MAP[k]?.label || k).split(' ')[0])} ${escapeHtml(n)}</span>`)
        .join('');
      const seeds = g.seeds.filter((x) => x !== null && x !== undefined);
      const cells = metricKeys
        .map((k) => {
          const m = g.metrics_summary[k];
          if (!m || !Number.isFinite(Number(m.mean))) return `<td class="metric-cell">${dash}</td>`;
          const isBest = bestGroupByMetric.get(k)?.has(g.exp_group) || false;
          const n = Number(m.n ?? g.n_runs);
          return `<td class="metric-cell ${isBest ? 'is-best' : ''}" title="n=${escapeHtml(n)} · min ${escapeHtml(formatMetricValue(Number(m.min)))} · max ${escapeHtml(formatMetricValue(Number(m.max)))}">
              ${isBest ? '<span class="best-star">★</span>' : ''}<span class="agg-mean">${escapeHtml(formatMetricValue(Number(m.mean)))}</span>
              <span class="agg-std">± ${escapeHtml(formatMetricValue(Number(m.std ?? 0)))}</span>
              <span class="agg-range">[${escapeHtml(formatMetricValue(Number(m.min)))}, ${escapeHtml(formatMetricValue(Number(m.max)))}] · n=${escapeHtml(n)}</span>
            </td>`;
        })
        .join('');
      return `
        <tr>
          <td class="sticky-col run-name-cell">
            <div class="run-name-main"><span class="pill pill-accent">${escapeHtml(g.exp_group || '（未分组）')}</span></div>
            <div class="run-name-sub">Run ${g.run_ids.map((id) => `#${escapeHtml(id)}`).join(' ') || '—'}</div>
          </td>
          <td class="num-cell">${escapeHtml(g.n_runs)}</td>
          <td class="mono" style="font-size:11.5px;">${seeds.length > 0 ? escapeHtml(seeds.join(', ')) : dash}</td>
          <td><div class="verdict-tally">${verdictHtml || dash}</div></td>
          ${cells}
        </tr>`;
    })
    .join('');

  return `
    <div class="matrix-card">
      <div class="matrix-scroll">
        <table class="matrix-table is-static">
          <thead>
            <tr>
              <th class="sticky-col">实验组 (exp_group)</th>
              <th class="num-col">Runs</th>
              <th>Seeds</th>
              <th>结论分布</th>
              ${headersHtml}
            </tr>
          </thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
      <div class="matrix-legend">
        <span>共 <strong class="tabular">${groupsList.length}</strong> 组 · 单元格为 <strong>mean ± std</strong>（n ≥ 2 为样本标准差），下方为 [min, max]</span>
        <span>${usingFallback ? '后端暂未返回 grouped_by_exp_group，当前为前端同口径兜底聚合' : '数据来源：/runs/compare · grouped_by_exp_group'}</span>
      </div>
    </div>
  `;
}

// ============================================================================
// 9. 视图 ④：4 列极简任务板 (Tasks Board)
// ============================================================================

function renderTasksView() {
  const rqMap = getRqMap();
  const keyword = state.taskSearch.trim().toLowerCase();

  const visibleTasks = state.tasks.filter((t) => {
    if (state.taskFilterPriority !== 'all' && t.priority !== state.taskFilterPriority) return false;
    if (state.taskFilterRqId && String(t.rq_id ?? '') !== String(state.taskFilterRqId)) return false;
    if (!keyword) return true;
    const filesStr = (t.files || []).join(' ');
    const hay = `${t.id} ${t.title} ${t.description} ${t.assignee} ${t.reviewer} ${filesStr}`.toLowerCase();
    return hay.includes(keyword);
  });

  const toolbarHtml = `
    <div class="toolbar">
      <button class="toggle-chip ${state.taskReadyOnly ? 'active' : ''}" type="button" data-action="toggle-task-ready">
        <span>${state.taskReadyOnly ? '●' : '○'}</span>
        <span>仅看可认领 (ready_only)</span>
      </button>

      <div class="segmented" role="tablist" aria-label="按优先级筛选">
        ${[
          ['all', '全优先级'],
          ['p0', 'P0'],
          ['p1', 'P1'],
          ['p2', 'P2'],
        ]
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.taskFilterPriority === val ? 'active' : ''}" type="button" data-action="filter-task-priority" data-priority="${val}">
            ${label}
          </button>`
          )
          .join('')}
      </div>

      <select class="select-input select-inline" data-change="task-filter-rq" aria-label="按 RQ 筛选">
        <option value="">全部研究问题</option>
        ${state.rqs
          .map(
            (rq) =>
              `<option value="${escapeHtml(rq.id)}" ${String(state.taskFilterRqId) === String(rq.id) ? 'selected' : ''}>${escapeHtml(rq.code)} · ${escapeHtml(rq.title)}</option>`
          )
          .join('')}
      </select>

      <input class="input search-input" type="search" placeholder="搜索任务 / 负责人 / 独占文件…" value="${escapeHtml(state.taskSearch)}" data-input="task-search" />
    </div>
  `;

  // 4 列定义：显式 blocked 状态归入第一列顶部并带阻塞红标，保证 4 列极简且不漏项
  const columns = [
    { key: 'todo', title: '待办 / 阻塞', dot: 'todo', matcher: (t) => t.status === 'todo' || t.status === 'blocked' },
    { key: 'doing', title: '进行中', dot: 'doing', matcher: (t) => t.status === 'doing' },
    { key: 'review', title: '待评审', dot: 'review', matcher: (t) => t.status === 'review' },
    { key: 'done', title: '已完成', dot: 'done', matcher: (t) => t.status === 'done' },
  ];

  const colsHtml = columns
    .map((col) => {
      const colTasks = visibleTasks
        .filter(col.matcher)
        .sort((a, b) => {
          // 优先排可认领/P0，其次按 ID
          const pWeight = { p0: 0, p1: 1, p2: 2 };
          if ((a.status === 'blocked') !== (b.status === 'blocked')) return a.status === 'blocked' ? -1 : 1;
          const pa = pWeight[a.priority] ?? 9;
          const pb = pWeight[b.priority] ?? 9;
          if (pa !== pb) return pa - pb;
          return a.id - b.id;
        });

      const cardsHtml =
        colTasks.length === 0
          ? `<div class="empty-desc" style="text-align:center;padding:24px 8px;">暂无任务</div>`
          : colTasks
              .map((task) => {
                const rq = rqMap.get(task.rq_id);
                const deps = Array.isArray(task.depends_on) ? task.depends_on : [];
                const unmet = new Set(Array.isArray(task.unmet_deps) ? task.unmet_deps : []);
                const files = Array.isArray(task.files) ? task.files : [];
                const blockedFlag = Boolean(task.is_blocked || task.status === 'blocked');
                const canClaim = task.status === 'todo' && !task.is_blocked;

                const depsHtml =
                  deps.length > 0
                    ? `<div class="task-deps" title="前置依赖任务">
                        ${deps
                          .map((depId) => {
                            const isUnmet = unmet.has(depId);
                            return `<span class="dep-pill ${isUnmet ? 'unmet' : 'met'}">${isUnmet ? '🔒 待 #' : '✓ #'}${escapeHtml(depId)}</span>`;
                          })
                          .join('')}
                      </div>`
                    : '';

                const filesHtml =
                  files.length > 0
                    ? `<div class="task-files" title="独占文件边界">
                        ${files
                          .slice(0, 4)
                          .map((f) => `<span class="code-chip" title="${escapeHtml(f)}">${escapeHtml(f)}</span>`)
                          .join('')}
                        ${files.length > 4 ? `<span class="code-chip">+${files.length - 4}</span>` : ''}
                      </div>`
                    : '';

                let quickBtn = '';
                if (canClaim) {
                  quickBtn = `<button class="btn btn-primary btn-xs" type="button" data-action="claim-task" data-id="${escapeHtml(task.id)}">认领</button>`;
                } else if (task.status === 'doing') {
                  quickBtn = `<button class="btn btn-ghost btn-xs" type="button" data-action="quick-task-status" data-id="${escapeHtml(task.id)}" data-status="review">提审</button>`;
                } else if (task.status === 'review') {
                  quickBtn = `<button class="btn btn-ghost btn-xs" type="button" data-action="quick-task-status" data-id="${escapeHtml(task.id)}" data-status="done">通过</button>`;
                }

                return `
                  <article class="task-card ${blockedFlag ? 'is-blocked' : ''}">
                    <div class="task-card-top">
                      <div class="task-id-row">
                        <span class="task-id">#${escapeHtml(task.id)}</span>
                        ${renderBadge(task.priority, PRIORITY_MAP)}
                        ${rq ? `<span class="code-chip">${escapeHtml(rq.code)}</span>` : ''}
                      </div>
                      ${blockedFlag ? '<span class="pill pill-red">阻塞中</span>' : ''}
                    </div>
                    <h3 class="task-title" data-action="open-task-drawer" data-id="${escapeHtml(task.id)}">${escapeHtml(task.title)}</h3>
                    ${task.description ? `<p class="task-desc">${escapeHtml(task.description)}</p>` : ''}
                    ${depsHtml}
                    ${filesHtml}
                    ${task.review_note ? `<div class="task-review-note">评审备注：${escapeHtml(task.review_note)}</div>` : ''}
                    <div class="task-card-footer">
                      <span>${task.assignee ? `负责: ${escapeHtml(task.assignee)}` : '待认领'}${task.reviewer ? ` · 审: ${escapeHtml(task.reviewer)}` : ''}</span>
                      <div class="task-actions">
                        ${quickBtn}
                        <button class="btn btn-ghost btn-xs" type="button" data-action="open-task-drawer" data-id="${escapeHtml(task.id)}">详情</button>
                      </div>
                    </div>
                  </article>
                `;
              })
              .join('');

      return `
        <section class="kanban-col">
          <div class="kanban-col-header">
            <div class="kanban-col-title">
              <span class="col-dot ${col.dot}"></span>
              <span>${col.title}</span>
            </div>
            <span class="nav-badge">${colTasks.length}</span>
          </div>
          <div class="kanban-col-body">${cardsHtml}</div>
        </section>
      `;
    })
    .join('');

  dom.viewRoot.innerHTML = `${toolbarHtml}<div class="kanban-grid">${colsHtml}</div>`;
}

// ============================================================================
// 10. 视图 ⑤：共享 Spec 文档（Markdown + 乐观锁 + 批注）与实验笔记
// ============================================================================

/** 「协作与文档」的 文档 / 实验笔记两个分段（分段条由宿主顶部统一渲染） */
function renderDocsAndFindingsView() {
  dom.viewRoot.innerHTML = state.docsSubTab === 'findings' ? renderFindingsSectionHtml() : renderSpecsSectionHtml();
}

function renderSpecsSectionHtml() {
  if (state.docs.length === 0) {
    return `
      <div class="empty-state">
        <p class="empty-title">暂无共享 Spec 文档</p>
        <p class="empty-desc">创建项目的 Schema / 接口规范文档，支持 Markdown 渲染、乐观锁防覆盖编辑与行内批注。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-doc">+ 新建文档</button>
      </div>
    `;
  }

  const doc = state.activeDoc;
  // §8.4-4：slug == "program" 的项目计划永远置顶
  const orderedDocs = [...state.docs].sort((a, b) => (a.slug === 'program' ? -1 : b.slug === 'program' ? 1 : 0));
  const docListHtml = orderedDocs
    .map(
      (d) => `
      <button class="doc-list-item ${d.slug === state.activeDocSlug ? 'active' : ''} ${d.slug === 'program' ? 'is-program' : ''}" type="button" data-action="select-doc" data-slug="${escapeHtml(d.slug)}">
        ${d.slug === 'program' ? '<span class="pill pill-purple doc-item-badge">项目计划</span>' : ''}
        <span class="doc-item-title">${escapeHtml(d.title || d.slug)}</span>
        <div class="doc-item-meta">
          <span>${escapeHtml(d.slug)}</span>
          <span>v${escapeHtml(d.version)}${d.open_comments_count > 0 ? ` · ${escapeHtml(d.open_comments_count)}批注` : ''}</span>
        </div>
      </button>
    `
    )
    .join('');

  if (!doc) {
    return `
      <div class="docs-workspace">
        <aside class="panel-card">
          <div class="panel-header"><h2 class="panel-title">文档列表</h2></div>
          <div class="doc-list">${docListHtml}</div>
        </aside>
        <section class="panel-card"><div class="doc-main-body"><p class="empty-desc">正在加载文档…</p></div></section>
        <aside class="panel-card docs-comments-panel"><div class="panel-header"><h2 class="panel-title">侧边批注</h2></div></aside>
      </div>
    `;
  }

  const comments = Array.isArray(doc.comments) ? doc.comments : [];
  const openCount = comments.filter((c) => c.status === 'open').length;
  const resolvedCount = comments.filter((c) => c.status === 'resolved').length;
  const filteredComments = comments.filter((c) => {
    if (state.commentFilter === 'all') return true;
    return c.status === state.commentFilter;
  });

  // 乐观锁 409 冲突警示条
  const conflictHtml = state.docConflict
    ? `
      <div class="alert alert-danger" style="margin:12px 16px 0;">
        <div>
          <strong>版本冲突（HTTP 409）</strong>：你的草稿基于 <code>v${escapeHtml(state.docConflict.expectedVersion)}</code>，
          但服务端已更新至 <code>v${escapeHtml(state.docConflict.serverVersion ?? '更高版本')}</code>。未覆盖对方修改，草稿已保留。
        </div>
        <div class="toolbar-group">
          <button class="btn btn-sm" type="button" data-action="doc-load-latest-compare">拉取最新版对比</button>
          <button class="btn btn-ghost btn-sm" type="button" data-action="doc-reload-latest">放弃草稿并加载最新版</button>
          <button class="btn btn-primary btn-sm" type="button" data-action="doc-force-save">以最新版为基线覆盖保存</button>
        </div>
      </div>
      ${
        state.docConflict.serverDoc
          ? `<div style="margin:10px 16px 0;">
              <div class="detail-section-title">服务端当前最新版（v${escapeHtml(state.docConflict.serverDoc.version)} · ${escapeHtml(state.docConflict.serverDoc.updated_by || '—')}）</div>
              <pre class="json-pre" style="max-height:220px;">${escapeHtml(state.docConflict.serverDoc.content_md || '')}</pre>
            </div>`
          : ''
      }
    `
    : '';

  let mainContentHtml = '';
  if (state.docViewMode === 'read') {
    mainContentHtml = `
      <div id="doc-md-reader" class="doc-main-body md-body">
        ${renderMarkdownSafe(doc.content_md)}
      </div>
    `;
  } else {
    const isSplit = state.docViewMode === 'split';
    mainContentHtml = `
      ${conflictHtml}
      <div class="doc-editor-wrap">
        <div class="field">
          <label for="doc-edit-title" class="field-label">文档标题（乐观锁基线：v${escapeHtml(state.docBaseVersion ?? doc.version)}）</label>
          <input id="doc-edit-title" class="input" type="text" value="${escapeHtml(state.docDraftTitle)}" data-input="doc-draft-title" />
        </div>
        <div class="${isSplit ? 'doc-split-grid' : ''}">
          <div class="field">
            <label for="doc-edit-md" class="field-label">Markdown 正文（支持 Ctrl/Cmd+S 保存）</label>
            <textarea id="doc-edit-md" class="textarea doc-md-textarea" data-input="doc-draft-content">${escapeHtml(state.docDraftContent)}</textarea>
          </div>
          ${
            isSplit
              ? `<div class="field">
                  <span class="field-label">实时安全预览</span>
                  <div id="doc-live-preview" class="doc-preview-pane md-body">${renderMarkdownSafe(state.docDraftContent)}</div>
                </div>`
              : ''
          }
        </div>
        <div class="modal-actions">
          <span id="doc-dirty-hint" class="field-hint">${state.docDirty ? '有未保存的本地改动' : '内容与当前版本同步'}</span>
          <div class="spacer"></div>
          <button class="btn btn-ghost btn-sm" type="button" data-action="doc-discard">放弃编辑</button>
          <button class="btn btn-primary btn-sm" type="button" data-action="doc-save">保存新版本 (v${escapeHtml((state.docBaseVersion ?? doc.version) + 1)})</button>
        </div>
      </div>
    `;
  }

  const commentsHtml =
    filteredComments.length === 0
      ? `<div class="empty-desc" style="text-align:center;padding:18px 8px;">当前筛选下暂无批注</div>`
      : filteredComments
          .map((c) => {
            const isResolved = c.status === 'resolved';
            return `
              <article class="comment-card ${isResolved ? 'resolved' : ''}">
                ${c.anchor_quote ? `<div class="comment-quote">“${escapeHtml(c.anchor_quote)}”</div>` : ''}
                <div class="comment-text">${escapeHtml(c.body)}</div>
                <div class="comment-footer">
                  <span>${escapeHtml(c.author || '—')} · ${escapeHtml(formatRelativeTime(c.created_at))}</span>
                  <button class="btn btn-ghost btn-xs" type="button" data-action="toggle-comment-status" data-id="${escapeHtml(c.id)}" data-next-status="${isResolved ? 'open' : 'resolved'}">
                    ${isResolved ? '重新打开' : '标记已解决'}
                  </button>
                </div>
              </article>
            `;
          })
          .join('');

  return `
    <div class="docs-workspace">
      <aside class="panel-card">
        <div class="panel-header">
          <h2 class="panel-title">Spec 目录</h2>
          <span class="nav-badge">${state.docs.length}</span>
        </div>
        <div class="doc-list">${docListHtml}</div>
      </aside>

      <section class="panel-card">
        <div class="panel-header" style="flex-wrap:wrap;">
          <div class="toolbar-group" style="min-width:0;">
            <h2 class="panel-title">${escapeHtml(doc.title)}</h2>
            ${doc.slug === 'program' ? '<span class="pill pill-purple">项目计划</span>' : ''}
            <span class="code-chip">${escapeHtml(doc.slug)}</span>
            <span class="pill pill-accent tabular">v${escapeHtml(doc.version)}</span>
            <span style="font-size:11.5px;color:var(--text-muted)">
              ${escapeHtml(doc.updated_by || '—')} 更新于 ${escapeHtml(formatRelativeTime(doc.updated_at))}
            </span>
          </div>
          <div class="toolbar-group">
            ${
              state.docViewMode === 'read'
                ? '<button class="btn btn-ghost btn-xs" type="button" data-action="quote-selection" title="先在正文拖选文本，再点击此处引用到右侧批注框">引用选中文本批注</button>'
                : ''
            }
            <div class="segmented" role="tablist" aria-label="文档模式">
              <button class="segmented-btn ${state.docViewMode === 'read' ? 'active' : ''}" type="button" data-action="set-doc-mode" data-mode="read">阅读</button>
              <button class="segmented-btn ${state.docViewMode === 'split' ? 'active' : ''}" type="button" data-action="set-doc-mode" data-mode="split">分屏</button>
              <button class="segmented-btn ${state.docViewMode === 'edit' ? 'active' : ''}" type="button" data-action="set-doc-mode" data-mode="edit">编辑</button>
            </div>
          </div>
        </div>
        ${mainContentHtml}
      </section>

      <aside class="panel-card docs-comments-panel">
        <div class="panel-header">
          <h2 class="panel-title">侧边批注</h2>
          <div class="segmented">
            <button class="segmented-btn ${state.commentFilter === 'open' ? 'active' : ''}" type="button" data-action="filter-comments" data-status="open">待解 ${openCount}</button>
            <button class="segmented-btn ${state.commentFilter === 'resolved' ? 'active' : ''}" type="button" data-action="filter-comments" data-status="resolved">已解 ${resolvedCount}</button>
            <button class="segmented-btn ${state.commentFilter === 'all' ? 'active' : ''}" type="button" data-action="filter-comments" data-status="all">全部</button>
          </div>
        </div>
        <div class="comments-body">${commentsHtml}</div>
        <form class="comment-form" data-submit="add-comment">
          <input id="comment-anchor-input" class="input-compact" type="text" placeholder="锚点原文引用（可选，可在正文选中后点引用）" value="${escapeHtml(state.commentDraftAnchor)}" data-input="comment-anchor" />
          <textarea id="comment-body-input" class="textarea" style="min-height:66px;" placeholder="输入评审意见或修改建议…" required data-input="comment-body">${escapeHtml(state.commentDraftBody)}</textarea>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span id="comment-operator-label" style="font-size:11px;color:var(--text-muted)">身份: ${escapeHtml(state.operator)}</span>
            <button class="btn btn-primary btn-xs" type="submit">发表批注</button>
          </div>
        </form>
      </aside>
    </div>
  `;
}

function renderFindingsSectionHtml() {
  const rqMap = getRqMap();
  const tagSet = new Set();
  for (const f of state.findings) {
    for (const tag of f.tags || []) tagSet.add(tag);
  }
  const allTags = [...tagSet].sort();
  const keyword = state.findingSearch.trim().toLowerCase();

  const filtered = state.findings.filter((f) => {
    // 服务端已按 ?kind= 过滤；此处再做一次客户端兜底（兼容尚未支持 kind 参数的后端）
    if (state.findingFilterKind !== 'all' && f.kind !== state.findingFilterKind) return false;
    if (state.findingFilterRqId && String(f.rq_id ?? '') !== String(state.findingFilterRqId)) return false;
    if (state.findingFilterTag && !(f.tags || []).includes(state.findingFilterTag)) return false;
    if (!keyword) return true;
    const hay = `${f.title} ${f.summary_md} ${f.source_ref} ${f.author} ${(f.tags || []).join(' ')}`.toLowerCase();
    return hay.includes(keyword);
  });

  const kindTabs = [['all', '全部'], ...Object.entries(FINDING_KIND_MAP).map(([k, v]) => [k, v.label])];
  const toolbarHtml = `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="按发现类型筛选">
        ${kindTabs
          .map(
            ([val, label]) =>
              `<button class="segmented-btn ${state.findingFilterKind === val ? 'active' : ''}" type="button" role="tab" aria-selected="${state.findingFilterKind === val}" data-action="filter-finding-kind" data-kind="${escapeHtml(val)}">${escapeHtml(label)}</button>`
          )
          .join('')}
      </div>
      <select class="select-input select-inline" data-change="finding-filter-rq" aria-label="按 RQ 筛选发现">
        <option value="">全部研究问题</option>
        ${state.rqs
          .map(
            (rq) =>
              `<option value="${escapeHtml(rq.id)}" ${String(state.findingFilterRqId) === String(rq.id) ? 'selected' : ''}>${escapeHtml(rq.code)} · ${escapeHtml(rq.title)}</option>`
          )
          .join('')}
      </select>
      <select class="select-input select-inline" data-change="finding-filter-tag" aria-label="按标签筛选发现">
        <option value="">全部标签</option>
        ${allTags
          .map((t) => `<option value="${escapeHtml(t)}" ${state.findingFilterTag === t ? 'selected' : ''}>#${escapeHtml(t)}</option>`)
          .join('')}
      </select>
      <input class="input search-input" type="search" placeholder="搜索发现标题 / 摘要 / 来源…" value="${escapeHtml(state.findingSearch)}" data-input="finding-search" />
    </div>
  `;

  if (filtered.length === 0) {
    return `${toolbarHtml}
      <div class="empty-state">
        <p class="empty-title">暂无匹配的实测发现</p>
        <p class="empty-desc">把数据分析、消融现象、踩坑边界记录进实验笔记，供全队人与 Agent 复用。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-finding">+ 记录新发现</button>
      </div>`;
  }

  const cardsHtml = filtered
    .map((f) => {
      const rq = rqMap.get(f.rq_id);
      const tags = Array.isArray(f.tags) ? f.tags : [];
      return `
        <article class="finding-card kind-${escapeHtml(f.kind)}">
          <div class="finding-header">
            <div class="finding-headline">
              <span>${renderBadge(f.kind, FINDING_KIND_MAP)}</span>
              <h3 class="finding-title">${escapeHtml(f.title)}</h3>
            </div>
            ${rq ? `<span class="code-chip">${escapeHtml(rq.code)}</span>` : ''}
          </div>
          <div class="md-body">${renderMarkdownSafe(f.summary_md)}</div>
          <div class="chip-row">
            ${tags.map((t) => `<span class="pill pill-accent">#${escapeHtml(t)}</span>`).join('')}
            ${f.source_ref ? `<span class="code-chip" title="来源引用">${escapeHtml(f.source_ref)}</span>` : ''}
          </div>
          <div class="finding-footer">
            <span>记录人: ${escapeHtml(f.author || '—')}</span>
            <span>${escapeHtml(formatDateTime(f.created_at))}</span>
          </div>
        </article>
      `;
    })
    .join('');

  return `${toolbarHtml}<div class="findings-grid">${cardsHtml}</div>`;
}

// ============================================================================
// 10.5 视图 ⑥：报 Bug / 反馈与常驻修复闭环 (Tool Feedback)
// ============================================================================

function renderFeedbackView() {
  const counts = { all: state.allFeedbacks.length, open: 0, fixing: 0, fixed: 0, wontfix: 0 };
  for (const fb of state.allFeedbacks) {
    if (Object.prototype.hasOwnProperty.call(counts, fb.status)) {
      counts[fb.status] += 1;
    }
  }
  const unresolvedCount = counts.open + counts.fixing;

  const quickFormHtml = `
    <section class="feedback-quick-card">
      <div class="feedback-quick-header">
        <div class="toolbar-group">
          <h2 class="panel-title">一键反馈工具问题</h2>
          <span class="pill ${unresolvedCount > 0 ? 'pill-red' : 'pill-green'}">${unresolvedCount > 0 ? `${unresolvedCount} 项待解决` : '全部已清零'}</span>
        </div>
        <button class="text-btn" type="button" data-action="toggle-feedback-quick-extra">
          ${state.feedbackQuickExpanded ? '收起详细补充 ▲' : '补充详细描述 / 复现 JSON ▼'}
        </button>
      </div>
      <form data-submit="quick-feedback">
        <div class="feedback-quick-row">
          <input class="input" name="title" type="text" required maxlength="512" placeholder="一句话描述遇到的报错、卡点或工具易用性问题（仅此项必填）…" />
          <select class="select-input" name="severity" aria-label="严重程度">
            <option value="bug" selected>缺陷 (bug)</option>
            <option value="blocker">阻塞 (blocker)</option>
            <option value="ux">体验 (ux)</option>
            <option value="feature">建议 (feature)</option>
          </select>
          <input class="input mono" name="tool_name" type="text" placeholder="工具名（如 exp_compare / web）" />
          <button class="btn btn-primary" type="submit">一键上报</button>
        </div>
        ${
          state.feedbackQuickExpanded
            ? `<div class="feedback-quick-extra">
                <div class="field">
                  <label class="field-label">详细说明 / 期望行为（可选）</label>
                  <textarea class="textarea" name="description" style="min-height:68px;" placeholder="复现步骤、报错日志或建议改进点…"></textarea>
                </div>
                <div class="field">
                  <label class="field-label">复现上下文 JSON (repro_payload，可选)</label>
                  <textarea class="textarea mono" name="repro_payload" style="min-height:68px;" placeholder='{"endpoint": "/api/runs", "args": {}}'></textarea>
                </div>
              </div>`
            : ''
        }
      </form>
    </section>
  `;

  const statusTabs = [
    ['all', `全部 (${counts.all})`],
    ['open', `待处理 (${counts.open})`],
    ['fixing', `修复中 (${counts.fixing})`],
    ['fixed', `已修复 (${counts.fixed})`],
    ['wontfix', `暂不修复 (${counts.wontfix})`],
  ];

  const toolbarHtml = `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="按反馈状态筛选">
        ${statusTabs
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.feedbackFilterStatus === val ? 'active' : ''}" type="button" data-action="filter-feedback-status" data-status="${val}">
            ${label}
          </button>`
          )
          .join('')}
      </div>

      <select class="select-input select-inline" data-change="feedback-filter-severity" aria-label="按严重度筛选">
        <option value="">全部严重度</option>
        ${Object.entries(FEEDBACK_SEVERITY_MAP)
          .map(
            ([k, v]) =>
              `<option value="${k}" ${state.feedbackFilterSeverity === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`
          )
          .join('')}
      </select>

      ${
        state.currentProjectSlug
          ? `<button class="toggle-chip ${state.feedbackOnlyCurrentProject ? 'active' : ''}" type="button" data-action="toggle-feedback-project">
              <span>${state.feedbackOnlyCurrentProject ? '●' : '○'}</span>
              <span>仅当前项目 (${escapeHtml(state.currentProjectSlug)})</span>
            </button>`
          : ''
      }

      <input class="input search-input" type="search" placeholder="搜索标题 / 工具名 / 报告人 / Commit…" value="${escapeHtml(state.feedbackSearch)}" data-input="feedback-search" />
    </div>
  `;

  const keyword = state.feedbackSearch.trim().toLowerCase();
  const visibleFeedbacks = state.feedbacks.filter((fb) => {
    if (!keyword) return true;
    const hay = `${fb.id} ${fb.title} ${fb.description} ${fb.tool_name} ${fb.project_slug} ${fb.reporter} ${fb.assigned_to} ${fb.fix_commit} ${fb.resolution_note}`.toLowerCase();
    return hay.includes(keyword);
  });

  if (visibleFeedbacks.length === 0) {
    dom.viewRoot.innerHTML = `${quickFormHtml}${toolbarHtml}
      <div class="empty-state">
        <p class="empty-title">暂无符合条件的报 Bug / 反馈</p>
        <p class="empty-desc">所有工具运行顺畅，或切换上方状态筛选查看历史已修复记录。</p>
      </div>`;
    return;
  }

  const cardsHtml = visibleFeedbacks
    .map((fb) => {
      const hasRepro = fb.repro_payload && typeof fb.repro_payload === 'object' && Object.keys(fb.repro_payload).length > 0;
      const statusCls = `is-${escapeHtml(fb.status || 'open')}`;

      let quickActions = '';
      if (fb.status === 'open') {
        quickActions = `
          <button class="btn btn-primary btn-xs" type="button" data-action="quick-feedback-status" data-id="${escapeHtml(fb.id)}" data-status="fixing">接单修复</button>
          <button class="btn btn-ghost btn-xs" type="button" data-action="open-resolve-feedback" data-id="${escapeHtml(fb.id)}">结单已修复</button>
        `;
      } else if (fb.status === 'fixing') {
        quickActions = `
          <button class="btn btn-primary btn-xs" type="button" data-action="open-resolve-feedback" data-id="${escapeHtml(fb.id)}">结单已修复</button>
          <button class="btn btn-ghost btn-xs" type="button" data-action="quick-feedback-status" data-id="${escapeHtml(fb.id)}" data-status="open">退回待处理</button>
        `;
      } else {
        quickActions = `
          <button class="btn btn-ghost btn-xs" type="button" data-action="quick-feedback-status" data-id="${escapeHtml(fb.id)}" data-status="open">重新打开</button>
        `;
      }

      return `
        <article class="feedback-card ${statusCls}">
          <div class="feedback-card-top">
            <div class="feedback-headline">
              <span class="task-id">#${escapeHtml(fb.id)}</span>
              ${renderBadge(fb.status, FEEDBACK_STATUS_MAP)}
              ${renderBadge(fb.severity, FEEDBACK_SEVERITY_MAP)}
              ${fb.tool_name ? `<span class="code-chip" title="涉及工具">${escapeHtml(fb.tool_name)}</span>` : ''}
              ${fb.project_slug ? `<span class="pill pill-accent">${escapeHtml(fb.project_slug)}</span>` : ''}
              <h3 class="feedback-title" data-action="open-feedback-drawer" data-id="${escapeHtml(fb.id)}">${escapeHtml(fb.title)}</h3>
            </div>
            <div class="task-actions">
              ${quickActions}
              <button class="btn btn-ghost btn-xs" type="button" data-action="open-feedback-drawer" data-id="${escapeHtml(fb.id)}">详情</button>
            </div>
          </div>
          ${fb.description ? `<p class="feedback-desc">${escapeHtml(fb.description)}</p>` : ''}
          ${
            hasRepro
              ? `<pre class="json-pre" style="max-height:140px;">${escapeHtml(JSON.stringify(fb.repro_payload, null, 2))}</pre>`
              : ''
          }
          ${
            fb.fix_commit || fb.resolution_note
              ? `<div class="feedback-resolution">
                  ${fb.fix_commit ? `<span class="code-chip" title="修复 Commit">commit: ${escapeHtml(fb.fix_commit)}</span>` : ''}
                  ${fb.resolution_note ? `<span>修复说明：${escapeHtml(fb.resolution_note)}</span>` : ''}
                </div>`
              : ''
          }
          <div class="feedback-meta-row">
            <div class="feedback-meta-items">
              <span>报告人: <strong>${escapeHtml(fb.reporter || '—')}</strong></span>
              <span>处理人: <strong>${escapeHtml(fb.assigned_to || '待接单')}</strong></span>
            </div>
            <div class="feedback-meta-items">
              <span>上报于 ${escapeHtml(formatRelativeTime(fb.created_at))}</span>
              ${fb.resolved_at ? `<span>· 结单于 ${escapeHtml(formatRelativeTime(fb.resolved_at))}</span>` : ''}
            </div>
          </div>
        </article>
      `;
    })
    .join('');

  dom.viewRoot.innerHTML = `${quickFormHtml}${toolbarHtml}<div class="feedback-list">${cardsHtml}</div>`;
}

// ============================================================================
// 10.6 视图 ⑦：成员与个人 Token 管理 (Admin Only)
// ============================================================================

function renderUsersView() {
  if (!isAdmin()) {
    dom.viewRoot.innerHTML = `
      <div class="empty-state">
        <p class="empty-title">仅管理员可访问成员与 Token 管理</p>
        <p class="empty-desc">当前登录身份为 <code>@${escapeHtml(state.me?.username || 'unknown')}</code>（${escapeHtml(USER_ROLE_MAP[state.me?.role]?.label || state.me?.role || '普通成员')}），无权管理其他成员的访问凭证。</p>
        <button class="btn btn-primary" type="button" data-action="goto-view" data-view="rqs">返回研究工作区</button>
      </div>
    `;
    return;
  }

  const counts = { all: state.users.length, member: 0, agent: 0, admin: 0, active: 0, inactive: 0 };
  for (const u of state.users) {
    if (Object.prototype.hasOwnProperty.call(counts, u.role)) counts[u.role] += 1;
    if (u.is_active) counts.active += 1;
    else counts.inactive += 1;
  }

  const keyword = state.userSearch.trim().toLowerCase();
  const visibleUsers = state.users.filter((u) => {
    if (state.userFilterRole !== 'all' && u.role !== state.userFilterRole) return false;
    if (state.userFilterActive === 'active' && !u.is_active) return false;
    if (state.userFilterActive === 'inactive' && u.is_active) return false;
    if (!keyword) return true;
    const tokenHay = (u.tokens || []).map((t) => `${t.label} ${t.token_prefix}`).join(' ');
    const hay = `${u.id} ${u.username} ${u.display_name} ${u.role} ${tokenHay}`.toLowerCase();
    return hay.includes(keyword);
  });

  const roleTabs = [
    ['all', `全部 (${counts.all})`],
    ['member', `人类成员 (${counts.member})`],
    ['agent', `AI Agent (${counts.agent})`],
    ['admin', `管理员 (${counts.admin})`],
  ];

  const activeTabs = [
    ['all', '全部状态'],
    ['active', `已启用 (${counts.active})`],
    ['inactive', `已禁用 (${counts.inactive})`],
  ];

  const toolbarHtml = `
    <div class="toolbar">
      <div class="segmented" role="tablist" aria-label="按成员角色筛选">
        ${roleTabs
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.userFilterRole === val ? 'active' : ''}" type="button" data-action="filter-user-role" data-role="${val}">
            ${label}
          </button>`
          )
          .join('')}
      </div>
      <div class="segmented" role="tablist" aria-label="按账号启用状态筛选">
        ${activeTabs
          .map(
            ([val, label]) => `
          <button class="segmented-btn ${state.userFilterActive === val ? 'active' : ''}" type="button" data-action="filter-user-active" data-active="${val}">
            ${label}
          </button>`
          )
          .join('')}
      </div>
      <input class="input search-input" type="search" placeholder="搜索用户名 / 名称 / Token 前缀…" value="${escapeHtml(state.userSearch)}" data-input="user-search" />
      <div class="spacer"></div>
      <button class="btn btn-primary btn-sm" type="button" data-action="open-new-user">+ 新增成员 / Agent</button>
    </div>
  `;

  if (visibleUsers.length === 0) {
    dom.viewRoot.innerHTML = `${toolbarHtml}
      <div class="empty-state">
        <p class="empty-title">暂无匹配的成员或 Agent 账号</p>
        <p class="empty-desc">为团队每位人类成员与 AI Agent 单独签发个人 Token，操作署名自动绑定真实身份，并支持随时单独吊销。</p>
        <button class="btn btn-primary" type="button" data-action="open-new-user">+ 创建第一个成员 / Agent</button>
      </div>`;
    return;
  }

  const cardsHtml = visibleUsers
    .map((u) => {
      const tokens = Array.isArray(u.tokens) ? u.tokens : [];
      const activeTokens = tokens.filter((t) => !t.revoked_at).length;
      const isSelf = state.me?.user_id != null && Number(state.me.user_id) === Number(u.id);

      const tokensHtml =
        tokens.length === 0
          ? `<div class="empty-desc" style="margin:6px 0 0;">尚未签发个人 Token，点击右上角「+ 增发 Token」立即生成。</div>`
          : `<table class="tokens-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>标签 (label)</th>
                  <th>Token 前缀</th>
                  <th>状态</th>
                  <th>签发时间</th>
                  <th>最近使用</th>
                  <th style="text-align:right;">操作</th>
                </tr>
              </thead>
              <tbody>
                ${tokens
                  .map((t) => {
                    const isRevoked = Boolean(t.revoked_at);
                    return `
                      <tr class="${isRevoked ? 'is-revoked' : ''}">
                        <td class="mono">#${escapeHtml(t.id)}</td>
                        <td>${escapeHtml(t.label || 'default')}</td>
                        <td><span class="code-chip">${escapeHtml(t.token_prefix)}…</span></td>
                        <td>${isRevoked ? `<span class="pill pill-red">已吊销</span>` : `<span class="pill pill-green">有效</span>`}</td>
                        <td class="mono">${escapeHtml(formatDateTime(t.created_at))}</td>
                        <td class="mono">${t.last_used_at ? escapeHtml(formatRelativeTime(t.last_used_at)) : '从未使用'}</td>
                        <td style="text-align:right;">
                          ${
                            isRevoked
                              ? `<span style="font-size:11px;color:var(--text-muted)">${escapeHtml(formatDateTime(t.revoked_at))}</span>`
                              : `<button class="btn btn-ghost-danger btn-xs" type="button" data-action="revoke-token" data-id="${escapeHtml(t.id)}" data-username="${escapeHtml(u.username)}" data-label="${escapeHtml(t.label || 'default')}">吊销</button>`
                          }
                        </td>
                      </tr>
                    `;
                  })
                  .join('')}
              </tbody>
            </table>`;

      return `
        <section class="user-card ${u.is_active ? '' : 'is-inactive'}">
          <div class="user-card-header">
            <div class="user-headline">
              <h3 class="user-display-name">${escapeHtml(u.display_name || u.username)}</h3>
              <span class="code-chip">@${escapeHtml(u.username)}</span>
              ${renderBadge(u.role, USER_ROLE_MAP)}
              ${u.is_active ? '<span class="pill pill-green">已启用</span>' : '<span class="pill pill-red">已禁用</span>'}
              ${isSelf ? '<span class="pill pill-accent">当前账号</span>' : ''}
              <span style="font-size:11.5px;color:var(--text-muted)">
                有效 Token: <strong class="tabular">${activeTokens}</strong>/${tokens.length} · 创建于 ${escapeHtml(formatDateTime(u.created_at))}
              </span>
            </div>
            <div class="rq-actions">
              <button class="btn btn-primary btn-xs" type="button" data-action="open-issue-token" data-id="${escapeHtml(u.id)}">+ 增发 Token</button>
              <button class="btn btn-ghost btn-xs" type="button" data-action="open-edit-user" data-id="${escapeHtml(u.id)}">编辑</button>
              <button class="btn ${u.is_active ? 'btn-ghost-danger' : 'btn-ghost'} btn-xs" type="button" data-action="toggle-user-active" data-id="${escapeHtml(u.id)}" data-next-active="${u.is_active ? '0' : '1'}">
                ${u.is_active ? '禁用' : '启用'}
              </button>
            </div>
          </div>
          <div class="user-tokens-wrap">${tokensHtml}</div>
        </section>
      `;
    })
    .join('');

  dom.viewRoot.innerHTML = `${toolbarHtml}<div class="users-list">${cardsHtml}</div>`;
}

// ============================================================================
// 11. 详情抽屉（实验 Run / 任务 / 项目 Brief）
// ============================================================================

/** 新建 / 编辑 run 共用：可裁决实验树 5 个字段（§8.3 (2)） */
function renderRunLineageFieldsHtml(run = null) {
  const selfId = run?.id;
  const candidates = state.allRuns.filter((r) => r.id !== selfId).sort((a, b) => b.id - a.id);
  const verdict = run?.verdict || 'pending';
  return `
    <h3 class="form-section-title">来源与结论</h3>
    <div class="form-row-2">
      <div class="field">
        <label class="field-label">父 Run (parent_run_id)</label>
        <select class="select-input" name="parent_run_id">
          <option value="">无（根实验）</option>
          ${candidates
            .map(
              (r) =>
                `<option value="${escapeHtml(r.id)}" ${String(run?.parent_run_id ?? '') === String(r.id) ? 'selected' : ''}>#${escapeHtml(r.id)} · ${escapeHtml(r.name)}${r.exp_group ? ` (${escapeHtml(r.exp_group)})` : ''}</option>`
            )
            .join('')}
        </select>
      </div>
      <div class="field">
        <label class="field-label">随机种子 (seed)</label>
        <input class="input mono" name="seed" type="number" step="1" placeholder="例如 42；留空表示未记录" value="${escapeHtml(run?.seed ?? '')}" />
      </div>
    </div>
    <div class="field">
      <label class="field-label">相对父 Run 的唯一改动 (delta_summary)</label>
      <input class="input" name="delta_summary" type="text" maxlength="500" placeholder="只改了哪一件事，例如 lr 3e-4 → 1e-4" value="${escapeHtml(run?.delta_summary || '')}" />
    </div>
    <div class="form-row-2">
      <div class="field">
        <label class="field-label">结论</label>
        <select class="select-input" name="verdict">
          ${Object.entries(VERDICT_MAP)
            .map(([k, v]) => `<option value="${k}" ${verdict === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
            .join('')}
        </select>
      </div>
      <div class="field">
        <label class="field-label">结论说明</label>
        <input class="input" name="verdict_reason" type="text" placeholder="为什么保留 / 舍弃 / 判无定论" value="${escapeHtml(run?.verdict_reason || '')}" />
      </div>
    </div>
  `;
}

function readRunLineageFields(fd) {
  const verdict = String(fd.get('verdict') || 'pending');
  return {
    parent_run_id: parseOptionalInt(fd.get('parent_run_id')),
    seed: parseOptionalInt(fd.get('seed')),
    delta_summary: String(fd.get('delta_summary') || '').trim(),
    verdict: VERDICT_MAP[verdict] ? verdict : 'pending',
    verdict_reason: String(fd.get('verdict_reason') || '').trim(),
  };
}

function openRunDrawer(runId) {
  const run =
    state.runs.find((r) => String(r.id) === String(runId)) ||
    state.allRuns.find((r) => String(r.id) === String(runId)) ||
    (state.compare?.runs || []).find((r) => String(r.id) === String(runId));
  if (!run) {
    showToast(`未找到实验 Run #${runId}`, 'warn');
    return;
  }
  const hypMap = getHypothesisMap();
  const hyp = hypMap.get(run.hypothesis_id);
  const allHyps = getAllHypotheses();

  const html = `
    <div class="detail-section">
      <div class="kv-grid">
        <div class="kv-item">
          <div class="kv-key">状态 / 实验组</div>
          <div class="kv-val" style="display:flex;gap:6px;align-items:center;margin-top:4px;">
            ${renderBadge(run.status, RUN_STATUS_MAP)}
            ${run.exp_group ? `<span class="pill pill-accent">${escapeHtml(run.exp_group)}</span>` : ''}
          </div>
        </div>
        <div class="kv-item">
          <div class="kv-key">外部作业 ID</div>
          <div class="kv-val" style="margin-top:4px;">
            ${(run.external_job_id ?? run.gpuhub_job_id) != null ? `<span class="gpuhub-chip">Job #${escapeHtml(run.external_job_id ?? run.gpuhub_job_id)}</span>` : '未绑定'}
          </div>
        </div>
        <div class="kv-item">
          <div class="kv-key">关联假设</div>
          <div class="kv-val">${hyp ? `${escapeHtml(hyp.code)} · ${escapeHtml(hyp.statement)}` : '未关联'}</div>
        </div>
        <div class="kv-item">
          <div class="kv-key">Git Commit / 创建人</div>
          <div class="kv-val mono">${escapeHtml(run.git_commit || '—')} · ${escapeHtml(run.created_by || '—')}</div>
        </div>
      </div>
    </div>

    <div class="detail-section">
      <h3 class="detail-section-title">来源与结论</h3>
      <div class="kv-grid">
        <div class="kv-item">
          <div class="kv-key">父 Run / Seed</div>
          <div class="kv-val" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:4px;">
            ${run.parent_run_id != null ? `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(run.parent_run_id)}">↳ 父 #${escapeHtml(run.parent_run_id)}</button>` : '<span class="dash">根实验</span>'}
            <span class="code-chip">seed ${run.seed != null ? escapeHtml(run.seed) : '—'}</span>
          </div>
        </div>
        <div class="kv-item">
          <div class="kv-key">结论</div>
          <div class="kv-val" style="margin-top:4px;">${renderBadge(run.verdict, VERDICT_MAP)}</div>
        </div>
        <div class="kv-item">
          <div class="kv-key">相对父 Run 的改动 (Δ)</div>
          <div class="kv-val">${escapeHtml(run.delta_summary || '—')}</div>
        </div>
        <div class="kv-item">
          <div class="kv-key">结论说明</div>
          <div class="kv-val">${escapeHtml(run.verdict_reason || '—')}</div>
        </div>
      </div>
      ${(() => {
        const kids = state.allRuns.filter((r) => r.parent_run_id === run.id);
        return kids.length > 0
          ? `<div class="chip-row" style="margin-top:8px;"><span class="field-hint">子 Run：</span>${kids
              .map((k) => `<button class="code-chip clickable" type="button" data-action="open-run-drawer" data-id="${escapeHtml(k.id)}">#${escapeHtml(k.id)} ${escapeHtml(k.name)}</button>`)
              .join('')}</div>`
          : '';
      })()}
    </div>

    <div class="detail-section">
      <h3 class="detail-section-title">评测指标 (metrics)</h3>
      ${
        run.metrics && Object.keys(run.metrics).length > 0
          ? `<div class="kv-grid">${Object.entries(run.metrics)
              .map(
                ([k, v]) =>
                  `<div class="kv-item"><div class="kv-key mono">${escapeHtml(k)}</div><div class="kv-val mono tabular">${escapeHtml(formatMetricValue(v))}</div></div>`
              )
              .join('')}</div>`
          : '<p class="empty-desc">暂无评测指标</p>'
      }
    </div>

    <div data-vz-drawer-slot></div>

    <div class="detail-section">
      <h3 class="detail-section-title">配置参数 (config)</h3>
      <pre class="json-pre">${escapeHtml(JSON.stringify(run.config || {}, null, 2))}</pre>
    </div>

    <div class="detail-section">
      <h3 class="detail-section-title">输出文件</h3>
      ${
        (run.artifact_paths || []).length > 0
          ? `<div class="chip-row">${run.artifact_paths.map((p) => `<span class="code-chip">${escapeHtml(p)}</span>`).join('')}</div>`
          : '<p class="empty-desc">暂无输出文件</p>'
      }
    </div>

    <form class="form-stack detail-section" data-submit="edit-run" data-id="${escapeHtml(run.id)}">
      <h3 class="detail-section-title">更新实验状态与指标</h3>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">运行状态</label>
          <select class="select-input" name="status">
            ${Object.entries(RUN_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${run.status === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">外部作业 ID（Job ID）</label>
          <input class="input mono" name="gpuhub_job_id" type="number" placeholder="例如 42" value="${escapeHtml(run.external_job_id ?? run.gpuhub_job_id ?? '')}" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">实验组 (exp_group)</label>
          <input class="input" name="exp_group" type="text" value="${escapeHtml(run.exp_group || '')}" placeholder="Exp A / Exp C" />
        </div>
        <div class="field">
          <label class="field-label">关联假设</label>
          <select class="select-input" name="hypothesis_id">
            <option value="">不关联</option>
            ${allHyps
              .map(
                (h) =>
                  `<option value="${escapeHtml(h.id)}" ${String(run.hypothesis_id ?? '') === String(h.id) ? 'selected' : ''}>${escapeHtml(h.code)} · ${escapeHtml(h.rq_code)}</option>`
              )
              .join('')}
          </select>
        </div>
      </div>
      ${renderRunLineageFieldsHtml(run)}
      <h3 class="form-section-title">指标与输出文件</h3>
      <div class="field">
        <label class="field-label">指标 JSON (metrics)</label>
        <textarea class="textarea mono" name="metrics_json">${escapeHtml(JSON.stringify(run.metrics || {}, null, 2))}</textarea>
      </div>
      <div class="field">
        <label class="field-label">输出文件（每行一个）</label>
        <textarea class="textarea mono" name="artifact_paths" style="min-height:58px;">${escapeHtml((run.artifact_paths || []).join('\n'))}</textarea>
      </div>
      <div class="field">
        <label class="field-label">实验备注 (notes)</label>
        <textarea class="textarea" name="notes">${escapeHtml(run.notes || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary" type="submit">保存更新</button>
      </div>
    </form>
  `;

  openDrawer(`Run #${run.id} · ${run.name}`, `创建于 ${formatDateTime(run.created_at)} · 更新于 ${formatDateTime(run.updated_at)}`, html);
  mountRunDrawerViz(dom.drawerBody, run, buildVizCtx());
}

function openTaskDrawer(taskId) {
  const task =
    state.tasks.find((t) => String(t.id) === String(taskId)) ||
    state.allTasks.find((t) => String(t.id) === String(taskId));
  if (!task) {
    showToast(`未找到任务 #${taskId}`, 'warn');
    return;
  }

  const canClaim = task.status === 'todo' && !task.is_blocked;
  const html = `
    <div class="detail-section">
      <div class="chip-row" style="margin-bottom:10px;">
        ${renderBadge(task.status, TASK_STATUS_MAP)}
        ${renderBadge(task.priority, PRIORITY_MAP)}
        ${task.is_blocked ? `<span class="pill pill-red">阻塞：等待前置 #${escapeHtml((task.unmet_deps || []).join(', #'))}</span>` : ''}
        ${canClaim ? `<button class="btn btn-primary btn-xs" type="button" data-action="claim-task" data-id="${escapeHtml(task.id)}">由 ${escapeHtml(state.operator)} 认领</button>` : ''}
      </div>
    </div>

    <form class="form-stack" data-submit="edit-task" data-id="${escapeHtml(task.id)}">
      <div class="field">
        <label class="field-label">任务标题</label>
        <input class="input" name="title" type="text" value="${escapeHtml(task.title)}" required />
      </div>
      <div class="field">
        <label class="field-label">任务描述</label>
        <textarea class="textarea" name="description">${escapeHtml(task.description || '')}</textarea>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">状态</label>
          <select class="select-input" name="status">
            ${Object.entries(TASK_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${task.status === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">优先级</label>
          <select class="select-input" name="priority">
            <option value="p0" ${task.priority === 'p0' ? 'selected' : ''}>P0 (紧急核心)</option>
            <option value="p1" ${task.priority === 'p1' ? 'selected' : ''}>P1 (常规)</option>
            <option value="p2" ${task.priority === 'p2' ? 'selected' : ''}>P2 (低优)</option>
          </select>
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">负责人 (assignee)</label>
          <input class="input" name="assignee" type="text" value="${escapeHtml(task.assignee || '')}" placeholder="如 @backend / human" />
        </div>
        <div class="field">
          <label class="field-label">评审人 (reviewer)</label>
          <input class="input" name="reviewer" type="text" value="${escapeHtml(task.reviewer || '')}" placeholder="如 @lead" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">关联 RQ</label>
          <select class="select-input" name="rq_id">
            <option value="">不关联</option>
            ${state.rqs
              .map(
                (rq) =>
                  `<option value="${escapeHtml(rq.id)}" ${String(task.rq_id ?? '') === String(rq.id) ? 'selected' : ''}>${escapeHtml(rq.code)} · ${escapeHtml(rq.title)}</option>`
              )
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">前置依赖任务 ID（逗号分隔）</label>
          <input class="input mono" name="depends_on" type="text" value="${escapeHtml((task.depends_on || []).join(', '))}" placeholder="例如 1, 2" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">独占文件边界（每行一个路径）</label>
        <textarea class="textarea mono" name="files" style="min-height:68px;">${escapeHtml((task.files || []).join('\n'))}</textarea>
      </div>
      <div class="field">
        <label class="field-label">评审备注 (review_note)</label>
        <textarea class="textarea" name="review_note" style="min-height:60px;">${escapeHtml(task.review_note || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary" type="submit">保存任务更改</button>
      </div>
    </form>
  `;

  openDrawer(`任务 #${task.id}`, `创建人: ${task.created_by || '—'} · 更新于 ${formatDateTime(task.updated_at)}`, html);
}

function openFeedbackDrawer(feedbackId) {
  const fb =
    state.feedbacks.find((f) => String(f.id) === String(feedbackId)) ||
    state.allFeedbacks.find((f) => String(f.id) === String(feedbackId));
  if (!fb) {
    showToast(`未找到报 Bug / 反馈 #${feedbackId}`, 'warn');
    return;
  }
  const hasRepro = fb.repro_payload && typeof fb.repro_payload === 'object' && Object.keys(fb.repro_payload).length > 0;
  const html = `
    <div class="detail-section">
      <div class="chip-row" style="margin-bottom:10px;">
        ${renderBadge(fb.status, FEEDBACK_STATUS_MAP)}
        ${renderBadge(fb.severity, FEEDBACK_SEVERITY_MAP)}
        ${fb.tool_name ? `<span class="code-chip">${escapeHtml(fb.tool_name)}</span>` : ''}
        ${fb.project_slug ? `<span class="pill pill-accent">${escapeHtml(fb.project_slug)}</span>` : ''}
      </div>
      <div class="kv-grid">
        <div class="kv-item"><div class="kv-key">报告人 (reporter)</div><div class="kv-val">${escapeHtml(fb.reporter || '—')}</div></div>
        <div class="kv-item"><div class="kv-key">处理人 (assigned_to)</div><div class="kv-val">${escapeHtml(fb.assigned_to || '待接单')}</div></div>
        <div class="kv-item"><div class="kv-key">上报时间</div><div class="kv-val mono">${escapeHtml(formatDateTime(fb.created_at))}</div></div>
        <div class="kv-item"><div class="kv-key">结单时间</div><div class="kv-val mono">${escapeHtml(formatDateTime(fb.resolved_at))}</div></div>
      </div>
    </div>

    ${
      hasRepro
        ? `<div class="detail-section">
            <h3 class="detail-section-title">复现上下文 (repro_payload)</h3>
            <pre class="json-pre">${escapeHtml(JSON.stringify(fb.repro_payload, null, 2))}</pre>
          </div>`
        : ''
    }

    <form class="form-stack detail-section" data-submit="edit-feedback" data-id="${escapeHtml(fb.id)}">
      <h3 class="detail-section-title">更新修复进度与结单信息</h3>
      <div class="field">
        <label class="field-label">问题标题</label>
        <input class="input" name="title" type="text" required value="${escapeHtml(fb.title)}" />
      </div>
      <div class="field">
        <label class="field-label">问题描述</label>
        <textarea class="textarea" name="description">${escapeHtml(fb.description || '')}</textarea>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">处理状态</label>
          <select class="select-input" name="status">
            ${Object.entries(FEEDBACK_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${fb.status === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">严重程度</label>
          <select class="select-input" name="severity">
            ${Object.entries(FEEDBACK_SEVERITY_MAP)
              .map(([k, v]) => `<option value="${k}" ${fb.severity === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">接单处理人 (assigned_to)</label>
          <input class="input" name="assigned_to" type="text" value="${escapeHtml(fb.assigned_to || '')}" placeholder="例如 @oncall" />
        </div>
        <div class="field">
          <label class="field-label">修复 Commit (fix_commit)</label>
          <input class="input mono" name="fix_commit" type="text" value="${escapeHtml(fb.fix_commit || '')}" placeholder="例如 a1b2c3d" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">修复/结单说明 (resolution_note)</label>
        <textarea class="textarea" name="resolution_note" placeholder="说明根因、改动文件与回归验证结果…">${escapeHtml(fb.resolution_note || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary" type="submit">保存更新</button>
      </div>
    </form>
  `;

  openDrawer(`报 Bug / 反馈 #${fb.id}`, `更新于 ${formatDateTime(fb.updated_at)}`, html);
}

function openNewFeedbackModal() {
  openModal(
    '上报工具问题反馈',
    'POST /api/feedback · 仅标题必填，入库即触发常驻修复工程师唤醒',
    `
    <form class="form-stack" data-submit="create-feedback">
      <div class="field">
        <label class="field-label">问题标题（必填）</label>
        <input class="input" name="title" type="text" required maxlength="512" placeholder="例如：exp_compare 遇到 NaN 指标时报错不清晰" />
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">严重程度 (severity)</label>
          <select class="select-input" name="severity">
            <option value="blocker">阻塞 (blocker)</option>
            <option value="bug" selected>缺陷 (bug)</option>
            <option value="ux">体验不便 (ux)</option>
            <option value="feature">功能建议 (feature)</option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">涉及工具/模块 (tool_name)</label>
          <input class="input mono" name="tool_name" type="text" placeholder="如 exp_update_run / rh / web" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">关联项目 Slug（可选）</label>
        <input class="input mono" name="project_slug" type="text" value="${escapeHtml(state.currentProjectSlug || '')}" placeholder="留空表示全局工具问题" />
      </div>
      <div class="field">
        <label class="field-label">详细描述 / 复现步骤（可选）</label>
        <textarea class="textarea" name="description" placeholder="说明实际行为、期望行为或报错信息…"></textarea>
      </div>
      <div class="field">
        <label class="field-label">复现上下文 JSON (repro_payload，可选)</label>
        <textarea class="textarea mono" name="repro_payload" style="min-height:66px;" placeholder='{"tool": "exp_compare", "args": {}}'></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">提交反馈</button>
      </div>
    </form>
  `
  );
}

function openResolveFeedbackModal(feedbackId) {
  const fb =
    state.feedbacks.find((f) => String(f.id) === String(feedbackId)) ||
    state.allFeedbacks.find((f) => String(f.id) === String(feedbackId));
  if (!fb) return;

  openModal(
    `结单报 Bug / 反馈 #${fb.id}`,
    `PATCH /api/feedback/${fb.id}`,
    `
    <form class="form-stack" data-submit="resolve-feedback" data-id="${escapeHtml(fb.id)}">
      <div class="kv-item">
        <div class="kv-key">反馈标题</div>
        <div class="kv-val">${escapeHtml(fb.title)}</div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">结单状态</label>
          <select class="select-input" name="status">
            <option value="fixed" selected>已修复 (fixed)</option>
            <option value="wontfix">暂不修复 (wontfix)</option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">修复 Commit（可选）</label>
          <input class="input mono" name="fix_commit" type="text" value="${escapeHtml(fb.fix_commit || '')}" placeholder="如 8f3a1c2" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">处理人 (assigned_to)</label>
        <input class="input" name="assigned_to" type="text" value="${escapeHtml(fb.assigned_to || state.operator)}" />
      </div>
      <div class="field">
        <label class="field-label">修复说明 (resolution_note)</label>
        <textarea class="textarea" name="resolution_note" placeholder="简述修复内容与回归测试结论…">${escapeHtml(fb.resolution_note || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">确认结单</button>
      </div>
    </form>
  `
  );
}

function openNewUserModal() {
  openModal(
    '新增成员 / AI Agent',
    'POST /api/admin/users · 服务端仅保存 Token SHA-256 哈希，明文仅签发时展示一次',
    `
    <form class="form-stack" data-submit="create-user">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">用户名 (username，唯一)</label>
          <input class="input mono" name="username" type="text" required pattern="[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}" maxlength="64" placeholder="如 alice / agent-coder" />
        </div>
        <div class="field">
          <label class="field-label">显示名称 (display_name)</label>
          <input class="input" name="display_name" type="text" maxlength="128" placeholder="如 张三 / 编码 Agent" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">角色 (role)</label>
          <select class="select-input" name="role">
            <option value="member" selected>人类成员 (member)</option>
            <option value="admin">管理员 (admin)</option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">初始 Token 标签 (token_label)</label>
          <input class="input mono" name="token_label" type="text" value="default" placeholder="如 macbook / claude-code" />
        </div>
      </div>
      <label class="checkbox-row">
        <input type="checkbox" name="issue_token" value="1" checked />
        <span>创建后立即签发个人访问 Token（弹窗一次性展示复制）</span>
      </label>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">创建成员</button>
      </div>
    </form>
  `
  );
}

function openEditUserModal(user) {
  if (!user) return;
  openModal(
    `编辑成员 @${user.username}`,
    `PATCH /api/admin/users/${user.id}`,
    `
    <form class="form-stack" data-submit="edit-user" data-id="${escapeHtml(user.id)}">
      <div class="field">
        <label class="field-label">显示名称 (display_name)</label>
        <input class="input" name="display_name" type="text" maxlength="128" value="${escapeHtml(user.display_name || '')}" />
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">角色 (role)</label>
          <select class="select-input" name="role">
            <option value="member" ${user.role === 'member' ? 'selected' : ''}>人类成员 (member)</option>
            ${user.role === 'agent' ? '<option value="agent" selected>旧版 Agent 账号 (agent)</option>' : ''}
            <option value="admin" ${user.role === 'admin' ? 'selected' : ''}>管理员 (admin)</option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">账号状态</label>
          <select class="select-input" name="is_active">
            <option value="1" ${user.is_active ? 'selected' : ''}>已启用</option>
            <option value="0" ${!user.is_active ? 'selected' : ''}>已禁用（Token 立即失效）</option>
          </select>
        </div>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">保存更改</button>
      </div>
    </form>
  `
  );
}

function openIssueTokenModal(user) {
  if (!user) return;
  openModal(
    `为 @${user.username} 增发个人 Token`,
    `POST /api/admin/users/${user.id}/tokens`,
    `
    <form class="form-stack" data-submit="issue-token" data-id="${escapeHtml(user.id)}">
      <div class="kv-item">
        <div class="kv-key">目标成员</div>
        <div class="kv-val">${escapeHtml(user.display_name || user.username)} (<span class="mono">@${escapeHtml(user.username)}</span>)</div>
      </div>
      <div class="field">
        <label class="field-label">Token 标签 (label，用于区分设备或 Agent 终端)</label>
        <input class="input mono" name="label" type="text" value="default" maxlength="128" placeholder="例如 macbook / claude-code / cursor" required />
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">立即签发</button>
      </div>
    </form>
  `
  );
}

/**
 * 一次性个人 Token 交付弹窗（明文绝不写入 localStorage/state，关闭弹窗立即销毁内存引用）
 */
function openIssuedTokenModal(user, tokenObj) {
  const rawToken = String(tokenObj?.token || '');
  if (!rawToken) return;
  const origin = window.location.origin || `${window.location.protocol}//${window.location.host}`;
  const loginUrl = `${origin}/?token=${encodeURIComponent(rawToken)}`;
  const mcpJson = JSON.stringify(
    {
      mcpServers: {
        'research-hub': {
          type: 'http',
          url: `${origin}/mcp`,
          headers: {
            Authorization: `Bearer ${rawToken}`,
          },
        },
      },
    },
    null,
    2
  );

  // 仅保存在临时变量，closeModal() 时立即置空
  ephemeralIssuedSecrets = { raw: rawToken, loginUrl, mcpJson };

  openModal(
    `个人 Token 已签发 · @${user?.username || 'member'}`,
    `标签: ${tokenObj?.label || 'default'} · 前缀: ${tokenObj?.token_prefix || rawToken.slice(0, 12)}…`,
    `
    <div class="form-stack">
      <div class="alert alert-amber">
        <span><strong>安全提示：</strong>明文 Token 仅此一次展示，数据库与浏览器均不保存该明文；关闭弹窗后无法再次查看，请立刻复制并安全交付。</span>
      </div>

      <div class="copy-secret-block">
        <div class="copy-secret-header">
          <span class="field-label">1. 纯个人 Bearer Token</span>
          <button class="btn btn-primary btn-xs" type="button" data-action="copy-issued-secret" data-secret-key="raw">一键复制 Token</button>
        </div>
        <pre class="copy-secret-code">${escapeHtml(rawToken)}</pre>
      </div>

      <div class="copy-secret-block">
        <div class="copy-secret-header">
          <span class="field-label">2. 免输 Token 一键登录链接（打开后自动清洗地址栏）</span>
          <button class="btn btn-ghost btn-xs" type="button" data-action="copy-issued-secret" data-secret-key="loginUrl">复制登录链接</button>
        </div>
        <pre class="copy-secret-code">${escapeHtml(loginUrl)}</pre>
      </div>

      <div class="copy-secret-block">
        <div class="copy-secret-header">
          <span class="field-label">3. MCP 客户端 JSON 配置（Streamable HTTP）</span>
          <button class="btn btn-ghost btn-xs" type="button" data-action="copy-issued-secret" data-secret-key="mcpJson">复制 MCP JSON</button>
        </div>
        <pre class="copy-secret-code">${escapeHtml(mcpJson)}</pre>
      </div>

      <div class="modal-actions">
        <button class="btn btn-primary" type="button" data-action="close-modal">我已妥善保存，关闭弹窗</button>
      </div>
    </div>
  `
  );
}

// ============================================================================
// 11b. §10.5 一键接入：管理 Agent 提示词、邀请朋友、重置个人接入凭证
// ----------------------------------------------------------------------------
// 安全红线：明文 Token 只在内存里短暂存在——提示词在内存中填入后直接写剪贴板，绝不渲染进 DOM；
// 邀请明文只挂在 ephemeralIssuedSecrets 上，关闭弹窗（closeModal）立即清零；Token 绝不拼进请求 URL。
// ============================================================================

let agentPromptBusy = false;

async function copyAgentPrompt(button) {
  if (agentPromptBusy) return;
  if (!state.me) {
    openTokenModal();
    return;
  }
  if (state.me.auth_type === 'root_token') {
    // §10.5.3：提示词只能携带「当前登录者的个人 Token」；Root 服务令牌绝不下发给 Agent
    showToast('当前用 Root 服务令牌登录，不能把它交给 Agent。请先为自己签发个人 Token（身份菜单 → 邀请朋友 / 成员管理），用它登录后再复制', 'warn', 6000);
    return;
  }
  const slug = state.currentProjectSlug;
  if (!slug) {
    showToast('请先选择或创建一个研究项目', 'warn');
    return;
  }
  const role = button?.dataset?.role === 'member' ? 'member' : 'lead';
  const roleLabel =
    role === 'member'
      ? '独立辅 Agent 提示词（粘给 Antigravity / Codex 等外部 Agent 即可自我介绍并入群协作）'
      : '主管理 Agent 提示词（粘给你的主 AI Agent 即可接入）';
  agentPromptBusy = true;
  button?.classList.add('is-busy');
  try {
    const res = await api.getAgentPrompt(slug, window.location.origin, role);
    let prompt = String(res?.prompt_md || '');
    if (!prompt) {
      showToast('服务端没有返回提示词内容', 'error');
      return;
    }
    if (res.auth_mode === 'bearer_token' && res.token_placeholder) {
      if (!state.token) {
        showToast('当前会话没有个人 Token 可填入提示词，请先用个人 Token 登录', 'warn');
        return;
      }
      // 仅在内存中替换占位符，替换结果直接进剪贴板
      prompt = prompt.split(String(res.token_placeholder)).join(state.token);
    }
    const ok = await copyTextSafe(prompt, roleLabel);
    prompt = '';
    if (ok) button?.classList.add('is-done');
    window.setTimeout(() => button?.classList.remove('is-done'), 1600);
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '获取 Agent 提示词失败', 'error');
  } finally {
    agentPromptBusy = false;
    button?.classList.remove('is-busy');
  }
}

const INVITE_ORIGIN_KIND_LABEL = {
  public: '公网地址',
  lan: '局域网',
  tailscale: 'Tailscale',
  current: '当前访问地址',
};

/** 规范化自定义访问地址：仅 http(s)://主机[:端口]，不允许路径、查询、片段与账号信息 */
function normalizeInviteOrigin(raw) {
  const text = String(raw || '').trim();
  if (!text) return '';
  let url;
  try {
    url = new URL(text);
  } catch {
    return '';
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return '';
  if (url.username || url.password || url.search || url.hash) return '';
  if (url.pathname && url.pathname !== '/') return '';
  // 与后端 normalize_origin 对齐：主机名只允许字母数字 . -（或方括号 IPv6），杜绝 $() / 引号等进入邀请语
  const host = url.hostname;
  if (!/^[a-z0-9.-]+$/i.test(host) && !/^\[[0-9a-f:.]+\]$/i.test(host)) return '';
  return `${url.protocol}//${url.host}`;
}

function buildInviteSentence(origin, token) {
  return `点开链接直接进入我们的 Research Hub 看板（自动登录你的账号）：${origin}/?token=${encodeURIComponent(token)} ，进页面点左下角「一键复制管理 Agent 提示词」粘给你的 AI Agent 就能直接接入团队协作。`;
}

async function openInviteModal() {
  if (!isAdmin()) return;
  openModal('邀请朋友', '为朋友签发个人账号，生成一句话邀请', '<p class="empty-desc">正在读取本机可用访问地址…</p>');
  const [origins] = await Promise.all([
    api.listInviteOrigins().catch((err) => {
      if (err.status === 401) throw err;
      return [];
    }),
    state.users.length === 0 ? reloadUsersOnly({ silentRender: true }) : Promise.resolve(),
  ]).catch(() => [null]);
  if (!origins || dom.modalTitle.textContent !== '邀请朋友' || dom.modalOverlay.classList.contains('hidden')) return;

  const choices = [];
  const seen = new Set();
  for (const o of Array.isArray(origins) ? origins : []) {
    const url = normalizeInviteOrigin(o?.url);
    if (!url || seen.has(url)) continue;
    seen.add(url);
    choices.push({ kind: String(o.kind || ''), url });
  }
  const current = normalizeInviteOrigin(window.location.origin);
  if (current && !seen.has(current)) choices.push({ kind: 'current', url: current });

  const originRows = choices
    .map(
      (c, i) => `
      <label class="choice-row">
        <input type="radio" name="origin_choice" value="${escapeHtml(c.url)}" ${i === 0 ? 'checked' : ''} />
        <span class="choice-kind">${escapeHtml(INVITE_ORIGIN_KIND_LABEL[c.kind] || c.kind || '地址')}</span>
        <span class="choice-val mono">${escapeHtml(c.url)}</span>
      </label>`
    )
    .join('');

  const existing = state.users.filter((u) => u.is_active !== false && u.role !== 'agent');
  const userOptions = existing
    .map((u) => `<option value="${escapeHtml(u.id)}">${escapeHtml(u.display_name || u.username)} (@${escapeHtml(u.username)})</option>`)
    .join('');

  dom.modalBody.innerHTML = `
    <form class="form-stack invite-form" data-submit="invite-friend">
      <div class="field">
        <span class="field-label">朋友从哪个地址打开</span>
        <div class="choice-list">
          ${originRows}
          <label class="choice-row">
            <input type="radio" name="origin_choice" value="custom" ${choices.length === 0 ? 'checked' : ''} />
            <span class="choice-kind">自定义</span>
            <input class="input-compact mono choice-custom" name="custom_origin" type="text" inputmode="url" placeholder="https://hub.example.com" autocomplete="off" spellcheck="false" />
          </label>
        </div>
      </div>

      <div class="field">
        <span class="field-label">朋友的账号</span>
        <div class="segmented invite-mode">
          <label class="segmented-btn"><input type="radio" name="account_mode" value="new" checked />新建账号</label>
          <label class="segmented-btn ${existing.length ? '' : 'is-disabled'}"><input type="radio" name="account_mode" value="existing" ${existing.length ? '' : 'disabled'} />已有成员</label>
        </div>
      </div>

      <div class="invite-new form-row-2">
        <div class="field">
          <label class="field-label">用户名</label>
          <input class="input mono" name="username" type="text" maxlength="64" placeholder="如 alice" autocomplete="off" spellcheck="false" />
        </div>
        <div class="field">
          <label class="field-label">显示名称</label>
          <input class="input" name="display_name" type="text" maxlength="128" placeholder="如 张三" autocomplete="off" />
        </div>
        <div class="field">
          <label class="field-label">角色</label>
          <select class="select-input" name="role">
            <option value="member" selected>成员</option>
            <option value="admin">管理员</option>
          </select>
        </div>
      </div>

      <div class="invite-existing field">
        <label class="field-label">选择成员（为其新签发一把个人 Token）</label>
        <select class="select-input" name="user_id">${userOptions}</select>
      </div>

      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">生成邀请</button>
      </div>
    </form>
  `;
  // 点进自定义地址输入框即选中「自定义」
  const customInput = dom.modalBody.querySelector('[name="custom_origin"]');
  customInput?.addEventListener('focus', () => {
    const radio = dom.modalBody.querySelector('input[name="origin_choice"][value="custom"]');
    if (radio) radio.checked = true;
  });
  dom.modalBody.querySelector('[name="username"]')?.focus();
}

async function submitInviteForm(form, fd) {
  const choice = String(fd.get('origin_choice') || '');
  const origin = choice === 'custom' ? normalizeInviteOrigin(fd.get('custom_origin')) : normalizeInviteOrigin(choice);
  if (!origin) {
    showToast('访问地址需形如 http(s)://主机[:端口]，不含路径', 'warn');
    form.querySelector('[name="custom_origin"]')?.focus();
    return;
  }

  let user;
  let tokenObj;
  if (String(fd.get('account_mode')) === 'existing') {
    user = state.users.find((u) => String(u.id) === String(fd.get('user_id')));
    if (!user) {
      showToast('请选择一位成员', 'warn');
      return;
    }
    tokenObj = await api.issueUserToken(user.id, 'invite');
  } else {
    const username = String(fd.get('username') || '').trim();
    if (!/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(username)) {
      showToast('用户名需以字母或数字开头，仅含字母、数字、. _ -', 'warn');
      form.querySelector('[name="username"]')?.focus();
      return;
    }
    const role = String(fd.get('role')) === 'admin' ? 'admin' : 'member';
    const res = await api.createUser({
      username,
      display_name: String(fd.get('display_name') || '').trim(),
      role,
      issue_token: true,
      token_label: 'invite',
    });
    user = res?.user;
    tokenObj = res?.token;
  }
  if (!tokenObj?.token) {
    showToast('服务端没有返回新签发的 Token', 'error');
    return;
  }
  closeModal();
  openInviteResultModal(user, tokenObj, origin);
  reloadUsersOnly();
}

/** 邀请结果：置顶「一键复制一句话发给朋友」；明文只在本弹窗的内存引用里，关闭即清零，预览里打码 */
function openInviteResultModal(user, tokenObj, origin) {
  const raw = String(tokenObj.token);
  const sentence = buildInviteSentence(origin, raw);
  ephemeralIssuedSecrets = { raw, sentence, loginUrl: `${origin}/?token=${encodeURIComponent(raw)}` };
  const masked = `${tokenObj.token_prefix || raw.slice(0, 8)}…`;
  const preview = buildInviteSentence(origin, '__MASK__').replace(encodeURIComponent('__MASK__'), masked);

  openModal(
    `邀请已就绪 · @${user?.username || 'member'}`,
    '明文凭证只保存在这个弹窗里，关闭后立即清除、无法再次查看',
    `
    <div class="form-stack invite-result">
      <button class="btn btn-primary invite-hero-btn" type="button" data-action="copy-issued-secret" data-secret-key="sentence">
        一键复制一句话发给朋友
      </button>
      <p class="invite-preview">${escapeHtml(preview)}</p>
      <div class="modal-actions">
        <button class="btn btn-ghost btn-sm" type="button" data-action="copy-issued-secret" data-secret-key="loginUrl">只复制登录链接</button>
        <div class="spacer"></div>
        <button class="btn btn-ghost" type="button" data-action="close-modal">完成</button>
      </div>
    </div>
  `
  );
}

/** §10.1.2 重置个人接入凭证：新 Token 替换内存与既有本地存储，旧 Token 立即失效，实时通道以新身份重连 */
async function rotateMyToken() {
  if (state.me?.auth_type !== 'user_token' || !state.token) return;
  if (
    !window.confirm(
      '重置后旧的接入凭证立即失效：已用旧凭证接入的 Agent 需要重新「一键复制管理 Agent 提示词」。确定重置吗？'
    )
  ) {
    return;
  }
  try {
    const res = await api.rotateMyToken();
    const next = String(res?.token || '');
    if (!next) throw new Error('服务端没有返回新凭证');
    state.token = next;
    localStorage.setItem(STORAGE_TOKEN_KEY, next);
    try {
      state.me = await api.getMe();
      state.operator = state.me?.username || state.operator;
    } finally {
      updateTokenUi();
      syncLiveSubscription(); // 鉴权键已变：无论 /api/me 是否成功，都断开旧连接并用新凭证重连
    }
    showToast('接入凭证已重置，旧凭证已失效。记得重新复制提示词给你的 Agent', 'success', 4200);
  } catch (err) {
    if (err.status !== 401) showToast(err.message || '重置接入凭证失败', 'error');
  }
}

// ============================================================================
// 12. 各类新建 / 编辑模态框
// ============================================================================

function openNewProjectModal() {
  openModal(
    '新建研究项目',
    '对应 POST /api/projects',
    `
    <form class="form-stack" data-submit="create-project">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">项目 Slug（唯一标识）</label>
          <input class="input mono" name="slug" type="text" required placeholder="例如 llm-scaling" pattern="[a-zA-Z0-9][a-zA-Z0-9._-]*" />
        </div>
        <div class="field">
          <label class="field-label">项目名称</label>
          <input class="input" name="name" type="text" required placeholder="例如 LLM Scaling Experiments" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">仓库本地路径</label>
        <input class="input mono" name="repo_path" type="text" placeholder="/workspace/projects/my-lab" />
      </div>
      <div class="field">
        <label class="field-label">项目简介</label>
        <textarea class="textarea" name="description" placeholder="核心研究目标与范围说明"></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">创建项目</button>
      </div>
    </form>
  `
  );
}

function openRqModal(rq = null) {
  const isEdit = Boolean(rq);
  openModal(
    isEdit ? `编辑研究问题 ${rq.code}` : '新建研究问题 (RQ)',
    isEdit ? `PATCH /api/rqs/${rq.id}` : `POST /api/projects/${state.currentProjectSlug}/rqs`,
    `
    <form class="form-stack" data-submit="${isEdit ? 'edit-rq' : 'create-rq'}" ${isEdit ? `data-id="${escapeHtml(rq.id)}"` : ''}>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">编号 (code)</label>
          <input class="input mono" name="code" type="text" required value="${escapeHtml(rq?.code || `RQ-${state.rqs.length + 1}`)}" />
        </div>
        <div class="field">
          <label class="field-label">状态</label>
          <select class="select-input" name="status">
            ${Object.entries(RQ_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${(rq?.status || 'active') === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
      </div>
      <div class="field">
        <label class="field-label">标题</label>
        <input class="input" name="title" type="text" required value="${escapeHtml(rq?.title || '')}" placeholder="核心要回答的研究问题" />
      </div>
      <div class="field">
        <label class="field-label">详细说明</label>
        <textarea class="textarea" name="description" placeholder="研究背景、边界与评估口径">${escapeHtml(rq?.description || '')}</textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">${isEdit ? '保存更改' : '创建 RQ'}</button>
      </div>
    </form>
  `
  );
}

function openHypothesisModal(rqId, hyp = null) {
  const isEdit = Boolean(hyp);
  const rq = state.rqs.find((r) => String(r.id) === String(rqId));
  const nextIndex = (rq?.hypotheses?.length || 0) + 1;
  const defaultCode = rq ? `H-${String(rq.code).replace(/^RQ-/i, '')}.${nextIndex}` : `H-1.${nextIndex}`;

  openModal(
    isEdit ? `编辑假设 ${hyp.code}` : `在 ${rq?.code || 'RQ'} 下新增假设`,
    isEdit ? `PATCH /api/hypotheses/${hyp.id}` : `POST /api/projects/${state.currentProjectSlug}/hypotheses`,
    `
    <form class="form-stack" data-submit="${isEdit ? 'edit-hyp' : 'create-hyp'}" data-rq-id="${escapeHtml(rqId)}" ${isEdit ? `data-id="${escapeHtml(hyp.id)}"` : ''}>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">假设编号 (code)</label>
          <input class="input mono" name="code" type="text" required value="${escapeHtml(hyp?.code || defaultCode)}" />
        </div>
        <div class="field">
          <label class="field-label">验证状态</label>
          <select class="select-input" name="status">
            ${Object.entries(HYP_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${(hyp?.status || 'open') === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
      </div>
      <div class="field">
        <label class="field-label">假设陈述 (statement)</label>
        <textarea class="textarea" name="statement" required placeholder="清晰、可证伪的科学假设陈述">${escapeHtml(hyp?.statement || '')}</textarea>
      </div>
      <div class="field">
        <label class="field-label">预期预测 (prediction)</label>
        <textarea class="textarea" name="prediction" placeholder="若假设成立，预期指标将如何变化">${escapeHtml(hyp?.prediction || '')}</textarea>
      </div>
      <div class="field">
        <label class="field-label" for="hyp-confidence-range">置信度 (confidence, 0–100)</label>
        <div class="range-row">
          <input id="hyp-confidence-range" class="input" type="range" min="0" max="100" step="1" value="${escapeHtml(clampConfidence(hyp?.confidence ?? 50))}" data-sync-target="hyp-confidence-num" aria-label="置信度滑块" />
          <input id="hyp-confidence-num" class="input tabular" name="confidence" type="number" min="0" max="100" step="1" required value="${escapeHtml(clampConfidence(hyp?.confidence ?? 50))}" data-sync-target="hyp-confidence-range" aria-label="置信度数值" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">判定标准（实验前约定）</label>
        <textarea class="textarea" name="falsification_criteria" placeholder="出现什么结果就承认该假设被证伪？例如：3 seed 平均提升 < 0.5pt 或方差覆盖差值">${escapeHtml(hyp?.falsification_criteria || '')}</textarea>
      </div>
      <div class="field">
        <label class="field-label">反方质疑 (critique)</label>
        <textarea class="textarea" name="critique" placeholder="Red-team：可能的混杂因素、数据泄漏、评测口径偏差……">${escapeHtml(hyp?.critique || '')}</textarea>
      </div>
      ${
        isEdit
          ? `
        <div class="field">
          <label class="field-label">证据摘要 (evidence_summary)</label>
          <textarea class="textarea" name="evidence_summary" placeholder="归纳支撑或证伪该假设的实验结果">${escapeHtml(hyp?.evidence_summary || '')}</textarea>
        </div>
        <div class="field">
          <label class="field-label">关联证据 Run ID（逗号分隔）</label>
          <input class="input mono" name="evidence_run_ids" type="text" value="${escapeHtml((hyp?.evidence_run_ids || []).join(', '))}" placeholder="例如 1, 3, 5" />
        </div>
      `
          : ''
      }
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">${isEdit ? '保存假设' : '创建假设'}</button>
      </div>
    </form>
  `
  );
}

function openNewRunModal() {
  const allHyps = getAllHypotheses();
  openModal(
    '记录新实验 Run',
    `POST /api/projects/${state.currentProjectSlug}/runs`,
    `
    <form class="form-stack" data-submit="create-run">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">实验名称</label>
          <input class="input" name="name" type="text" required placeholder="例如 exp-a-baseline-v1" />
        </div>
        <div class="field">
          <label class="field-label">实验分组 (exp_group)</label>
          <input class="input" name="exp_group" type="text" placeholder="例如 Exp A / Exp C / Exp D" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">关联假设</label>
          <select class="select-input" name="hypothesis_id">
            <option value="">不关联</option>
            ${allHyps.map((h) => `<option value="${escapeHtml(h.id)}">${escapeHtml(h.code)} · ${escapeHtml(h.rq_code)}</option>`).join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">初始状态</label>
          <select class="select-input" name="status">
            ${Object.entries(RUN_STATUS_MAP)
              .map(([k, v]) => `<option value="${k}" ${k === 'planned' ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`)
              .join('')}
          </select>
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">外部作业 ID（可选）</label>
          <input class="input mono" name="gpuhub_job_id" type="number" placeholder="例如 108" />
        </div>
        <div class="field">
          <label class="field-label">Git Commit（可选）</label>
          <input class="input mono" name="git_commit" type="text" placeholder="abc1234" />
        </div>
      </div>
      ${renderRunLineageFieldsHtml(null)}
      <h3 class="form-section-title">配置与指标</h3>
      <div class="field">
        <label class="field-label">超参配置 JSON (config)</label>
        <textarea class="textarea mono" name="config_json" style="min-height:66px;" placeholder='{"lr": 3e-4, "batch_size": 256}'></textarea>
      </div>
      <div class="field">
        <label class="field-label">评测指标 JSON (metrics)</label>
        <textarea class="textarea mono" name="metrics_json" style="min-height:66px;" placeholder='{"val_loss": 0.912, "top1_acc": 0.742}'></textarea>
      </div>
      <div class="field">
        <label class="field-label">输出文件（每行一个）</label>
        <textarea class="textarea mono" name="artifact_paths" style="min-height:52px;" placeholder="checkpoints/exp-a"></textarea>
      </div>
      <div class="field">
        <label class="field-label">备注 (notes)</label>
        <textarea class="textarea" name="notes" style="min-height:58px;" placeholder="实验设置要点与观察"></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">创建实验记录</button>
      </div>
    </form>
  `
  );
}

function openNewTaskModal() {
  openModal(
    '新建协作任务',
    `POST /api/projects/${state.currentProjectSlug}/tasks`,
    `
    <form class="form-stack" data-submit="create-task">
      <div class="field">
        <label class="field-label">任务标题</label>
        <input class="input" name="title" type="text" required placeholder="简明描述可交付成果" />
      </div>
      <div class="field">
        <label class="field-label">详细要求</label>
        <textarea class="textarea" name="description" placeholder="验收标准与上下文说明"></textarea>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">优先级</label>
          <select class="select-input" name="priority">
            <option value="p0">P0 (高优)</option>
            <option value="p1" selected>P1 (常规)</option>
            <option value="p2">P2 (低优)</option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">关联 RQ（可选）</label>
          <select class="select-input" name="rq_id">
            <option value="">不关联</option>
            ${state.rqs.map((rq) => `<option value="${escapeHtml(rq.id)}">${escapeHtml(rq.code)} · ${escapeHtml(rq.title)}</option>`).join('')}
          </select>
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">负责人（留空即待认领）</label>
          <input class="input" name="assignee" type="text" placeholder="可留空" />
        </div>
        <div class="field">
          <label class="field-label">前置依赖任务 ID（逗号分隔）</label>
          <input class="input mono" name="depends_on" type="text" placeholder="例如 1, 2" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">独占文件边界（每行一个路径）</label>
        <textarea class="textarea mono" name="files" style="min-height:66px;" placeholder="src/model/encoder.py"></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">创建任务</button>
      </div>
    </form>
  `
  );
}

function openNewDocModal() {
  openModal(
    '新建共享 Spec 文档',
    `PUT /api/projects/${state.currentProjectSlug}/docs/{slug_doc}`,
    `
    <form class="form-stack" data-submit="create-doc">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">文档 Slug</label>
          <input class="input mono" name="doc_slug" type="text" required placeholder="例如 eval-protocol" pattern="[a-zA-Z0-9._-]+" />
        </div>
        <div class="field">
          <label class="field-label">文档标题</label>
          <input class="input" name="title" type="text" required placeholder="例如 评测协议 v1.0" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">初始 Markdown 内容</label>
        <textarea class="textarea mono" name="content_md" style="min-height:180px;" required placeholder="# 标题&#10;&#10;正文内容…"></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">创建文档</button>
      </div>
    </form>
  `
  );
}

function openNewFindingModal() {
  openModal(
    '记录实验发现 (Finding)',
    `POST /api/projects/${state.currentProjectSlug}/findings`,
    `
    <form class="form-stack" data-submit="create-finding">
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">发现类型 (kind)</label>
          <select class="select-input" name="kind">
            ${Object.entries(FINDING_KIND_MAP)
              .map(
                ([k, v]) =>
                  `<option value="${k}" ${(state.findingFilterKind !== 'all' ? state.findingFilterKind : 'observation') === k ? 'selected' : ''}>${escapeHtml(v.label)} (${k})</option>`
              )
              .join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">发现标题</label>
          <input class="input" name="title" type="text" required placeholder="用一句话概括核心结论" />
        </div>
      </div>
      <div class="form-row-2">
        <div class="field">
          <label class="field-label">关联 RQ（可选）</label>
          <select class="select-input" name="rq_id">
            <option value="">不关联</option>
            ${state.rqs.map((rq) => `<option value="${escapeHtml(rq.id)}">${escapeHtml(rq.code)} · ${escapeHtml(rq.title)}</option>`).join('')}
          </select>
        </div>
        <div class="field">
          <label class="field-label">来源引用 (source_ref)</label>
          <input class="input mono" name="source_ref" type="text" placeholder="如 reports/2009-audit.md" />
        </div>
      </div>
      <div class="field">
        <label class="field-label">标签（逗号分隔）</label>
        <input class="input" name="tags" type="text" placeholder="例如 data-audit, red-five, libriichi" />
      </div>
      <div class="field">
        <label class="field-label">Markdown 摘要 (summary_md)</label>
        <textarea class="textarea mono" name="summary_md" style="min-height:130px;" required placeholder="详细数据、复现条件与结论…"></textarea>
      </div>
      <div class="modal-actions">
        <button class="btn btn-ghost" type="button" data-action="close-modal">取消</button>
        <button class="btn btn-primary" type="submit">记录发现</button>
      </div>
    </form>
  `
  );
}

// ============================================================================
// 13. 业务动作处理（文档乐观锁、任务认领、表单提交）
// ============================================================================

async function saveActiveDoc({ forceLatestVersion = false } = {}) {
  const slug = state.currentProjectSlug;
  const doc = state.activeDoc;
  if (!slug || !doc) return;

  let expectedVersion = state.docBaseVersion ?? doc.version;
  if (forceLatestVersion) {
    try {
      const latest = await api.getDoc(slug, doc.slug);
      expectedVersion = latest?.version ?? expectedVersion;
    } catch (err) {
      if (err.status !== 401) showToast(err.message || '拉取最新版本失败', 'error');
      return;
    }
  }

  try {
    const updated = await api.upsertDoc(slug, doc.slug, {
      title: state.docDraftTitle.trim() || doc.title,
      content_md: state.docDraftContent,
      expected_version: expectedVersion,
      updated_by: state.operator,
    });
    // 重新拉取含 comments 的完整文档与文档列表
    const [fullDoc, docs] = await Promise.all([api.getDoc(slug, doc.slug), api.listDocs(slug)]);
    state.docs = Array.isArray(docs) ? docs : state.docs;
    state.activeDoc = fullDoc || { ...doc, ...updated };
    state.docDraftTitle = state.activeDoc.title || '';
    state.docDraftContent = state.activeDoc.content_md || '';
    state.docBaseVersion = state.activeDoc.version;
    state.docDirty = false;
    state.docConflict = null;
    showToast(`已保存 ${doc.slug}（v${state.activeDoc.version}）`, 'success');
    renderAll();
  } catch (err) {
    if (err.status === 409) {
      const detail = err.data?.detail;
      const serverVersion =
        err.data?.current_version ??
        (detail && typeof detail === 'object' ? detail.current_version : null) ??
        extractVersionFromText(err.message);
      state.docConflict = {
        expectedVersion,
        serverVersion,
        serverDoc: null,
      };
      showToast('保存冲突（409）：文档已被其他人或 Agent 更新，请先对比再决定是否覆盖。', 'warn', 5000);
      renderActiveView();
      return;
    }
    if (err.status !== 401) {
      showToast(err.message || '保存文档失败', 'error');
    }
  }
}

function extractVersionFromText(msg) {
  const m = String(msg || '').match(/v(?:ersion)?\s*[:=]?\s*(\d+)/i);
  return m ? Number.parseInt(m[1], 10) : null;
}

async function handleClaimTask(taskId) {
  try {
    await api.claimTask(taskId, state.operator);
    showToast(`任务 #${taskId} 已由 ${state.operator} 认领`, 'success');
    await reloadTasksOnly();
    if (!dom.drawerOverlay.classList.contains('hidden')) {
      openTaskDrawer(taskId);
    }
  } catch (err) {
    if (err.status !== 401) {
      const unmet = Array.isArray(err.data?.unmet_deps) ? err.data.unmet_deps : [];
      const msg =
        unmet.length > 0
          ? `任务 #${taskId} 被前置依赖阻塞（待完成 ${unmet.map((id) => `#${id}`).join(', ')}）`
          : err.message || `认领任务 #${taskId} 失败（可能存在未满足依赖）`;
      showToast(msg, 'error', 4200);
    }
  }
}

async function handleFormSubmit(form) {
  const kind = form.dataset.submit;
  const fd = new FormData(form);
  const slug = state.currentProjectSlug;

  try {
    if (kind === 'create-checkpoint' || kind === 'edit-checkpoint') {
      const payload = {
        code: String(fd.get('code') || '').trim(),
        title: String(fd.get('title') || '').trim(),
        stage: String(fd.get('stage') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        status: CHECKPOINT_STATUS_MAP[String(fd.get('status'))] ? String(fd.get('status')) : 'upcoming',
        gate_criteria: collectCriteriaFromForm(form),
        linked_rq_ids: fd.getAll('linked_rq_ids').map((v) => toIntOrNull(v)).filter((n) => n !== null),
        linked_run_ids: parseIntList(fd.get('linked_run_ids')),
      };
      if (kind === 'create-checkpoint') {
        const created = await api.createCheckpoint(slug, { ...payload, created_by: state.operator });
        state.cpFlashId = created?.id ?? null;
        showToast(`已创建里程碑 ${payload.code}`, 'success');
      } else {
        await api.updateCheckpoint(form.dataset.id, payload);
        state.cpFlashId = form.dataset.id;
        showToast(`已保存里程碑 ${payload.code}`, 'success');
      }
      closeModal();
      state.cpFilterStatus = 'all';
      await reloadCheckpointsOnly();
      return;
    }

    if (kind === 'cp-signoff') {
      const status = String(fd.get('status') || '') === 'pivoted' ? 'pivoted' : 'passed';
      const cp = findCheckpoint(form.dataset.id);
      await api.signoffCheckpoint(form.dataset.id, {
        status,
        decision_note: String(fd.get('decision_note') || '').trim(),
      });
      closeModal();
      state.cpFlashId = form.dataset.id;
      showToast(`${cp?.code || '里程碑'} 已确认：${status === 'passed' ? '确认通过' : '调整方向'}`, 'success');
      await reloadCheckpointsOnly();
      return;
    }

    if (kind === 'cp-evidence') {
      const cp = findCheckpoint(form.dataset.cpId);
      if (!cp) return;
      const critId = String(form.dataset.critId || '');
      const ref = String(fd.get('evidence_ref') || '').trim();
      state.cpEvidenceEditing = '';
      const next = criteriaPayload(cp).map((c) => (c.id === critId ? { ...c, evidence_ref: ref } : c));
      await patchCheckpointCriteria(cp.id, next, ref ? '证据引用已保存' : '证据引用已清空');
      return;
    }

    if (kind === 'create-project') {
      const created = await api.createProject({
        slug: String(fd.get('slug') || '').trim(),
        name: String(fd.get('name') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        repo_path: String(fd.get('repo_path') || '').trim(),
      });
      closeModal();
      state.currentProjectSlug = created.slug;
      localStorage.setItem(STORAGE_PROJECT_KEY, created.slug);
      showToast(`已创建项目 ${created.name}`, 'success');
      await loadProjectsAndData();
      return;
    }

    if (kind === 'create-rq') {
      await api.createRq(slug, {
        code: String(fd.get('code') || '').trim(),
        title: String(fd.get('title') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        status: String(fd.get('status') || 'open'),
        created_by: state.operator,
      });
      closeModal();
      showToast('已新建研究问题', 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'edit-rq') {
      await api.updateRq(form.dataset.id, {
        code: String(fd.get('code') || '').trim(),
        title: String(fd.get('title') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        status: String(fd.get('status') || 'open'),
      });
      closeModal();
      showToast('已更新研究问题', 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'create-hyp') {
      await api.createHypothesis(slug, {
        rq_id: Number.parseInt(form.dataset.rqId, 10),
        code: String(fd.get('code') || '').trim(),
        statement: String(fd.get('statement') || '').trim(),
        prediction: String(fd.get('prediction') || '').trim(),
        status: String(fd.get('status') || 'open'),
        confidence: clampConfidence(fd.get('confidence')),
        falsification_criteria: String(fd.get('falsification_criteria') || '').trim(),
        critique: String(fd.get('critique') || '').trim(),
        updated_by: state.operator,
      });
      closeModal();
      showToast('已新增假设', 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'edit-hyp') {
      await api.updateHypothesis(form.dataset.id, {
        code: String(fd.get('code') || '').trim(),
        statement: String(fd.get('statement') || '').trim(),
        prediction: String(fd.get('prediction') || '').trim(),
        status: String(fd.get('status') || 'open'),
        evidence_summary: String(fd.get('evidence_summary') || '').trim(),
        evidence_run_ids: parseIntList(fd.get('evidence_run_ids')),
        confidence: clampConfidence(fd.get('confidence')),
        falsification_criteria: String(fd.get('falsification_criteria') || '').trim(),
        critique: String(fd.get('critique') || '').trim(),
        updated_by: state.operator,
      });
      closeModal();
      showToast('已更新假设结论', 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'create-run') {
      const config = parseJsonObjectInput(fd.get('config_json'), 'config');
      const metrics = parseJsonObjectInput(fd.get('metrics_json'), 'metrics');
      await api.createRun(slug, {
        name: String(fd.get('name') || '').trim(),
        exp_group: String(fd.get('exp_group') || '').trim(),
        hypothesis_id: parseOptionalInt(fd.get('hypothesis_id')),
        status: String(fd.get('status') || 'planned'),
        gpuhub_job_id: parseOptionalInt(fd.get('gpuhub_job_id')),
        git_commit: String(fd.get('git_commit') || '').trim(),
        config,
        metrics,
        artifact_paths: parseLineList(fd.get('artifact_paths')),
        notes: String(fd.get('notes') || '').trim(),
        ...readRunLineageFields(fd),
        created_by: state.operator,
      });
      closeModal();
      showToast('已记录新实验 Run', 'success');
      await reloadRunsOnly();
      return;
    }

    if (kind === 'edit-run') {
      const metrics = parseJsonObjectInput(fd.get('metrics_json'), 'metrics');
      await api.updateRun(form.dataset.id, {
        status: String(fd.get('status') || 'planned'),
        gpuhub_job_id: parseOptionalInt(fd.get('gpuhub_job_id')),
        exp_group: String(fd.get('exp_group') || '').trim(),
        hypothesis_id: parseOptionalInt(fd.get('hypothesis_id')),
        metrics,
        merge_metrics: false,
        artifact_paths: parseLineList(fd.get('artifact_paths')),
        notes: String(fd.get('notes') || '').trim(),
        // 显式传 null 以清空 parent_run_id / seed（契约 §8.3 (2) 支持）
        ...readRunLineageFields(fd),
      });
      showToast(`已更新 Run #${form.dataset.id}`, 'success');
      await reloadRunsOnly();
      openRunDrawer(form.dataset.id);
      return;
    }

    if (kind === 'create-task') {
      await api.createTask(slug, {
        title: String(fd.get('title') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        priority: String(fd.get('priority') || 'p1'),
        rq_id: parseOptionalInt(fd.get('rq_id')),
        assignee: String(fd.get('assignee') || '').trim(),
        files: parseLineList(fd.get('files')),
        depends_on: parseIntList(fd.get('depends_on')),
        created_by: state.operator,
      });
      closeModal();
      showToast('已创建任务', 'success');
      await reloadTasksOnly();
      return;
    }

    if (kind === 'edit-task') {
      await api.updateTask(form.dataset.id, {
        title: String(fd.get('title') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        status: String(fd.get('status') || 'todo'),
        priority: String(fd.get('priority') || 'p1'),
        assignee: String(fd.get('assignee') || '').trim(),
        reviewer: String(fd.get('reviewer') || '').trim(),
        rq_id: parseOptionalInt(fd.get('rq_id')),
        files: parseLineList(fd.get('files')),
        depends_on: parseIntList(fd.get('depends_on')),
        review_note: String(fd.get('review_note') || '').trim(),
      });
      showToast(`已更新任务 #${form.dataset.id}`, 'success');
      await reloadTasksOnly();
      closeDrawer();
      return;
    }

    if (kind === 'create-doc') {
      const docSlug = String(fd.get('doc_slug') || '').trim();
      if (state.docs.some((d) => d.slug === docSlug)) {
        showToast(`文档 slug "${docSlug}" 已存在，请直接选择该文档进行编辑以避免覆盖`, 'warn', 4200);
        return;
      }
      await api.upsertDoc(slug, docSlug, {
        title: String(fd.get('title') || '').trim(),
        content_md: String(fd.get('content_md') || ''),
        expected_version: null,
        updated_by: state.operator,
      });
      closeModal();
      state.activeDocSlug = docSlug;
      state.docsSubTab = 'specs';
      state.docViewMode = 'read';
      showToast(`已创建文档 ${docSlug}`, 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'add-comment') {
      if (!state.activeDoc?.id) return;
      const body = state.commentDraftBody.trim();
      if (!body) return;
      await api.addDocComment(state.activeDoc.id, {
        body,
        author: state.operator,
        anchor_quote: state.commentDraftAnchor.trim(),
      });
      state.commentDraftAnchor = '';
      state.commentDraftBody = '';
      showToast('批注已发布', 'success');
      await loadActiveDoc(state.activeDoc.slug);
      return;
    }

    if (kind === 'create-finding') {
      await api.createFinding(slug, {
        title: String(fd.get('title') || '').trim(),
        summary_md: String(fd.get('summary_md') || ''),
        author: state.operator,
        rq_id: parseOptionalInt(fd.get('rq_id')),
        source_ref: String(fd.get('source_ref') || '').trim(),
        tags: parseStringList(fd.get('tags')),
        kind: FINDING_KIND_MAP[String(fd.get('kind'))] ? String(fd.get('kind')) : 'observation',
      });
      closeModal();
      state.docsSubTab = 'findings';
      showToast('已记录实验发现', 'success');
      await loadProjectWorkspace();
      return;
    }

    if (kind === 'quick-feedback' || kind === 'create-feedback') {
      const reproRaw = fd.get('repro_payload');
      const reproPayload = reproRaw && String(reproRaw).trim()
        ? parseJsonObjectInput(reproRaw, 'repro_payload')
        : {};
      const projectSlug = kind === 'create-feedback'
        ? String(fd.get('project_slug') || '').trim()
        : (state.currentProjectSlug || '');
      await api.createFeedback({
        title: String(fd.get('title') || '').trim(),
        tool_name: String(fd.get('tool_name') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        severity: String(fd.get('severity') || 'bug'),
        repro_payload: reproPayload,
        reporter: state.operator,
        project_slug: projectSlug,
      });
      if (kind === 'create-feedback') closeModal();
      state.feedbackQuickExpanded = false;
      showToast('报 Bug / 反馈已上报，值守工程师将自动收到唤醒通知', 'success');
      await reloadFeedbackOnly();
      return;
    }

    if (kind === 'edit-feedback') {
      await api.updateFeedback(form.dataset.id, {
        title: String(fd.get('title') || '').trim(),
        description: String(fd.get('description') || '').trim(),
        status: String(fd.get('status') || 'open'),
        severity: String(fd.get('severity') || 'bug'),
        assigned_to: String(fd.get('assigned_to') || '').trim(),
        fix_commit: String(fd.get('fix_commit') || '').trim(),
        resolution_note: String(fd.get('resolution_note') || '').trim(),
      });
      showToast(`已更新报 Bug / 反馈 #${form.dataset.id}`, 'success');
      await reloadFeedbackOnly();
      closeDrawer();
      return;
    }

    if (kind === 'resolve-feedback') {
      const nextStatus = String(fd.get('status') || 'fixed');
      await api.updateFeedback(form.dataset.id, {
        status: nextStatus,
        assigned_to: String(fd.get('assigned_to') || state.operator).trim(),
        fix_commit: String(fd.get('fix_commit') || '').trim(),
        resolution_note: String(fd.get('resolution_note') || '').trim(),
      });
      closeModal();
      showToast(`报 Bug / 反馈 #${form.dataset.id} 已标记为 ${FEEDBACK_STATUS_MAP[nextStatus]?.label || nextStatus}`, 'success');
      await reloadFeedbackOnly();
      return;
    }

    if (kind === 'create-user') {
      const issueToken = fd.get('issue_token') !== null;
      const res = await api.createUser({
        username: String(fd.get('username') || '').trim(),
        display_name: String(fd.get('display_name') || '').trim(),
        role: String(fd.get('role') || 'member'),
        issue_token: issueToken,
        token_label: String(fd.get('token_label') || 'default').trim() || 'default',
      });
      closeModal();
      showToast(`已创建成员 @${res?.user?.username || ''}`, 'success');
      await reloadUsersOnly();
      if (res?.token?.token) {
        openIssuedTokenModal(res.user, res.token);
      }
      return;
    }

    if (kind === 'invite-friend') {
      await submitInviteForm(form, fd);
      return;
    }

    if (kind === 'edit-user') {
      await api.updateUser(form.dataset.id, {
        display_name: String(fd.get('display_name') || '').trim(),
        role: String(fd.get('role') || 'member'),
        is_active: String(fd.get('is_active') || '1') === '1',
      });
      closeModal();
      showToast('成员信息已更新', 'success');
      await reloadUsersOnly();
      return;
    }

    if (kind === 'issue-token') {
      const user = state.users.find((u) => String(u.id) === String(form.dataset.id));
      const label = String(fd.get('label') || 'default').trim() || 'default';
      const issued = await api.issueUserToken(form.dataset.id, label);
      closeModal();
      showToast(`已为 @${user?.username || form.dataset.id} 签发新 Token`, 'success');
      await reloadUsersOnly();
      if (issued?.token) {
        openIssuedTokenModal(user || { username: `#${form.dataset.id}` }, issued);
      }
    }
  } catch (err) {
    if (err.status !== 401) {
      showToast(err.message || '提交失败', 'error');
    }
  }
}

// ============================================================================
// 14. 事件绑定与初始化
// ============================================================================

function openShortcutsModal() {
  const rows = [
    ...NAV_ORDER.map((navId, i) => [String(i + 1), NAV_META[navId].title]),
    ['R', '刷新当前项目数据'],
    ['Ctrl/⌘ + S', '文档编辑模式下保存新版本'],
    ['Esc', '关闭弹窗 / 抽屉'],
    ['?', '打开本帮助'],
  ];
  openModal(
    '键盘快捷键',
    '在输入框之外按下即可生效',
    `
    <div class="form-stack">
      <div class="shortcut-grid">
        ${rows.map(([k, label]) => `<kbd>${escapeHtml(k)}</kbd><span>${escapeHtml(label)}</span>`).join('')}
      </div>
      <div class="modal-actions">
        <button class="btn btn-primary" type="button" data-action="close-modal">知道了</button>
      </div>
    </div>
  `
  );
}

async function openProgramDoc() {
  const exists = state.docs.some((d) => d.slug === 'program') || Boolean(state.brief?.program_doc);
  if (!exists) {
    showToast('当前项目还没有 program 项目计划文档', 'warn');
    return;
  }
  if (state.docDirty && state.activeDocSlug !== 'program' && !window.confirm('当前文档有未保存修改，确定切换到项目计划并放弃草稿吗？')) {
    return;
  }
  state.docsSubTab = 'specs';
  state.docViewMode = 'read';
  switchView('docs');
  if (state.activeDocSlug !== 'program') {
    await loadActiveDoc('program');
  }
}

function switchView(view) {
  if (!VIEW_META[view]) return;
  if (view === 'users' && !isAdmin()) {
    showToast('仅管理员可访问成员管理', 'warn');
    return;
  }
  state.activeView = view;
  closeMobileSidebar();
  closeIdentityMenu();
  renderTopbar();
  renderActiveView();
  if (view === 'users' && state.users.length === 0) {
    reloadUsersOnly();
  }
}

/** 视图模块跳转：{segment} 优先（gates/rqs/runs/tasks/specs/findings），其次主导航 id，最后渲染器视图 id */
function navigateFromModule(viewId, opts) {
  const segment = opts && typeof opts === 'object' ? String(opts.segment || '') : '';
  if (segment && ['gates', 'rqs', 'runs', 'tasks', 'specs', 'findings'].includes(segment)) {
    switchSegment(segment);
  } else if (NAV_META[viewId]) {
    switchNav(viewId);
  } else {
    switchView(viewId);
  }
}

/** 主导航：分段容器回到上次停留的分段 */
function switchNav(navId) {
  if (navId === 'research') {
    switchView(state.researchSegment);
  } else if (navId === 'collab') {
    switchSegment(state.collabSegment);
  } else if (NAV_META[navId]) {
    switchView(navId);
  }
}

/** 分段切换：specs / findings 共用 docs 渲染器 */
function switchSegment(segId) {
  if (segId === 'specs' || segId === 'findings') {
    state.docsSubTab = segId;
    switchView('docs');
  } else if (segId === 'gates' || segId === 'rqs' || segId === 'runs' || segId === 'tasks') {
    switchView(segId);
  }
}

/** 静默刷新全部数据（R 键；顶栏不再常驻手动刷新按钮） */
async function refreshEverything() {
  await checkHealth();
  await loadProjectsAndData();
  showToast('已同步最新科研数据', 'success', 2000);
}

function closeMobileSidebar() {
  dom.sidebar.classList.remove('open');
  dom.sidebarBackdrop.classList.add('hidden');
}

function handlePrimaryCta() {
  if (state.activeView === 'feedback') {
    openNewFeedbackModal();
    return;
  }
  if (state.activeView === 'users') {
    if (isAdmin()) openNewUserModal();
    return;
  }
  if (!state.currentProjectSlug) {
    openNewProjectModal();
    return;
  }
  if (VIEW_MODULES[state.activeView]?.onPrimaryAction) {
    VIEW_MODULES[state.activeView].onPrimaryAction(buildViewCtx());
    return;
  }
  switch (state.activeView) {
    case 'gates':
      openCheckpointModal(null);
      break;
    case 'rqs':
      openRqModal(null);
      break;
    case 'runs':
      openNewRunModal();
      break;
    case 'tasks':
      openNewTaskModal();
      break;
    case 'docs':
      if (state.docsSubTab === 'findings') openNewFindingModal();
      else openNewDocModal();
      break;
    default:
      break;
  }
}

async function handleDelegatedClick(event) {
  const target = event.target.closest('[data-action]');
  if (!target) return;
  const action = target.dataset.action;
  // 身份菜单项点完即收起
  if (dom.identityMenu?.contains(target)) closeIdentityMenu();

  switch (action) {
    case 'open-token-modal':
      openTokenModal();
      break;
    case 'logout-session':
      logoutCurrentSession();
      break;
    case 'open-new-project':
      openNewProjectModal();
      break;
    case 'close-modal':
      closeModal();
      break;
    case 'goto-view':
      switchView(target.dataset.view);
      break;
    case 'switch-segment':
      switchSegment(target.dataset.seg);
      break;

    // 侧栏底部：一键复制管理 Agent 提示词 + 身份轻菜单
    case 'copy-agent-prompt':
      await copyAgentPrompt(target);
      break;
    case 'toggle-identity-menu':
      if (isIdentityMenuOpen()) closeIdentityMenu();
      else openIdentityMenu();
      break;
    case 'menu-feedback':
      switchView('feedback');
      break;
    case 'menu-users':
      switchView('users');
      break;
    case 'menu-invite':
      closeMobileSidebar();
      await openInviteModal();
      break;
    case 'menu-rotate-token':
      await rotateMyToken();
      break;

    case 'open-shortcuts':
      openShortcutsModal();
      break;
    case 'open-program-doc':
      closeDrawer();
      await openProgramDoc();
      break;
    case 'goto-gate':
      closeDrawer();
      state.cpFilterStatus = 'all';
      state.cpFlashId = target.dataset.id;
      switchView('gates');
      break;

    // 视图 ①：里程碑
    case 'filter-cp-status':
      state.cpFilterStatus = target.dataset.status || 'all';
      renderGatesView();
      break;
    case 'cp-jump':
      state.cpFilterStatus = 'all';
      state.cpFlashId = target.dataset.id;
      renderGatesView();
      break;
    case 'cp-open-create':
      openCheckpointModal(null);
      break;
    case 'cp-open-edit': {
      const cp = findCheckpoint(target.dataset.id);
      if (cp) openCheckpointModal(cp);
      break;
    }
    case 'cp-toggle-criterion':
      await handleToggleCriterion(target.dataset.cpId, target.dataset.critId);
      break;
    case 'cp-edit-evidence':
      state.cpEvidenceEditing = `${target.dataset.cpId}:${target.dataset.critId}`;
      renderGatesView();
      break;
    case 'cp-cancel-evidence':
      state.cpEvidenceEditing = '';
      renderGatesView();
      break;
    case 'cp-open-signoff': {
      const cp = findCheckpoint(target.dataset.id);
      if (cp) openSignoffModal(cp, target.dataset.status);
      break;
    }
    case 'cp-quick-status': {
      const cp = findCheckpoint(target.dataset.id);
      const nextStatus = target.dataset.status;
      if (!cp || !CHECKPOINT_STATUS_MAP[nextStatus]) break;
      try {
        await api.updateCheckpoint(cp.id, { status: nextStatus });
        showToast(`${cp.code} 状态已更新为 ${CHECKPOINT_STATUS_MAP[nextStatus].label}`, 'success');
        await reloadCheckpointsOnly();
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '更新里程碑状态失败', 'error');
      }
      break;
    }
    case 'cp-add-crit': {
      const editor = target.closest('form')?.querySelector('[data-crit-editor]');
      if (editor) {
        const count = editor.querySelectorAll('[data-crit-row]').length;
        editor.insertAdjacentHTML('beforeend', renderCritEditorRow(null, count));
        renumberCritEditor(editor);
        const rows = editor.querySelectorAll('[data-crit-row]');
        rows[rows.length - 1]?.querySelector('[name="crit_item"]')?.focus();
      }
      break;
    }
    case 'cp-remove-crit': {
      const row = target.closest('[data-crit-row]');
      const editor = target.closest('[data-crit-editor]');
      if (row && editor) {
        row.remove();
        renumberCritEditor(editor);
      }
      break;
    }

    // 视图 ②：RQs & Hypotheses
    case 'filter-rq-status':
      state.rqFilterStatus = target.dataset.status || 'all';
      renderRqsView();
      break;
    case 'toggle-rq': {
      const id = Number.parseInt(target.dataset.id, 10);
      if (state.collapsedRqIds.has(id)) state.collapsedRqIds.delete(id);
      else state.collapsedRqIds.add(id);
      renderRqsView();
      break;
    }
    case 'toggle-all-rqs':
      if (state.collapsedRqIds.size > 0) {
        state.collapsedRqIds.clear();
      } else {
        for (const rq of state.rqs) state.collapsedRqIds.add(rq.id);
      }
      renderRqsView();
      break;
    case 'open-new-rq':
      openRqModal(null);
      break;
    case 'open-edit-rq': {
      const rq = state.rqs.find((r) => String(r.id) === String(target.dataset.id));
      if (rq) openRqModal(rq);
      break;
    }
    case 'open-new-hyp':
      openHypothesisModal(target.dataset.rqId, null);
      break;
    case 'open-edit-hyp': {
      const rq = state.rqs.find((r) => String(r.id) === String(target.dataset.rqId));
      const hyp = (rq?.hypotheses || []).find((h) => String(h.id) === String(target.dataset.id));
      if (hyp) openHypothesisModal(rq.id, hyp);
      break;
    }
    case 'jump-runs-by-hyp':
      state.runFilterHypId = String(target.dataset.id || '');
      state.activeView = 'runs';
      renderTopbar();
      await reloadRunsOnly();
      break;

    // 视图 ③：实验记录与四合一科研可视化
    case 'set-run-view': {
      const m = String(target.dataset.mode || 'lineage');
      state.runViewMode = m === 'grouped' || RUN_VIZ_MODES.has(m) ? m : 'lineage';
      renderRunsView();
      break;
    }
    case 'open-new-run':
      openNewRunModal();
      break;
    case 'open-run-drawer':
      openRunDrawer(target.dataset.id);
      break;
    case 'toggle-metric-dir': {
      const key = target.dataset.metric;
      if (key) {
        const current = getMetricDirection(key);
        state.metricDirections[key] = current === 'max' ? 'min' : 'max';
        renderRunsView();
      }
      break;
    }
    case 'toggle-all-metric-cols':
      state.showAllMetricCols = !state.showAllMetricCols;
      renderRunsView();
      break;
    case 'reset-run-filters':
      state.runFilterHypId = '';
      state.runFilterGroup = '';
      state.runFilterStatus = '';
      state.runSearch = '';
      await reloadRunsOnly();
      break;

    // 视图 ③：任务板
    case 'toggle-task-ready':
      state.taskReadyOnly = !state.taskReadyOnly;
      await reloadTasksOnly();
      break;
    case 'filter-task-priority':
      state.taskFilterPriority = target.dataset.priority || 'all';
      renderTasksView();
      break;
    case 'open-task-drawer':
      openTaskDrawer(target.dataset.id);
      break;
    case 'claim-task':
      await handleClaimTask(target.dataset.id);
      break;
    case 'quick-task-status': {
      const nextStatus = target.dataset.status;
      const payload = { status: nextStatus };
      if (nextStatus === 'done') payload.reviewer = state.operator;
      try {
        await api.updateTask(target.dataset.id, payload);
        showToast(`任务 #${target.dataset.id} 状态已更新为 ${TASK_STATUS_MAP[nextStatus]?.label || nextStatus}`, 'success');
        await reloadTasksOnly();
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '更新任务状态失败', 'error');
      }
      break;
    }

    // 视图 ④：Spec 与实验笔记
    case 'open-new-doc':
      openNewDocModal();
      break;
    case 'open-new-finding':
      openNewFindingModal();
      break;
    case 'filter-finding-kind': {
      const nextKind = target.dataset.kind;
      state.findingFilterKind = nextKind === 'all' || FINDING_KIND_MAP[nextKind] ? nextKind : 'all';
      await reloadFindingsOnly();
      break;
    }
    case 'select-doc': {
      const nextSlug = target.dataset.slug;
      if (!nextSlug || nextSlug === state.activeDocSlug) break;
      if (state.docDirty && !window.confirm('当前文档有未保存修改，确定切换并放弃草稿吗？')) {
        break;
      }
      state.docViewMode = 'read';
      await loadActiveDoc(nextSlug);
      break;
    }
    case 'set-doc-mode': {
      const mode = target.dataset.mode;
      if (mode === 'read' && state.docDirty && !window.confirm('当前有未保存修改，返回阅读模式会隐藏未保存草稿（草稿仍保留至切换文档前），继续？')) {
        break;
      }
      state.docViewMode = mode;
      renderActiveView();
      break;
    }
    case 'doc-discard':
      if (state.activeDoc) {
        if (state.docConflict) {
          state.docViewMode = 'read';
          await loadActiveDoc(state.activeDoc.slug);
          showToast('已放弃草稿并加载服务端最新版本', 'info');
        } else {
          state.docDraftTitle = state.activeDoc.title || '';
          state.docDraftContent = state.activeDoc.content_md || '';
          state.docBaseVersion = state.activeDoc.version;
          state.docDirty = false;
          state.docConflict = null;
          state.docViewMode = 'read';
          renderActiveView();
        }
      }
      break;
    case 'doc-reload-latest':
      if (state.activeDoc) {
        await loadActiveDoc(state.activeDoc.slug);
        showToast(`已加载服务端最新版本 v${state.activeDoc?.version ?? ''}`, 'info');
      }
      break;
    case 'doc-save':
      await saveActiveDoc({ forceLatestVersion: false });
      break;
    case 'doc-load-latest-compare':
      if (state.activeDoc) {
        try {
          const latest = await api.getDoc(state.currentProjectSlug, state.activeDoc.slug);
          state.docConflict = {
            expectedVersion: state.docBaseVersion,
            serverVersion: latest.version,
            serverDoc: latest,
          };
          renderActiveView();
        } catch (err) {
          if (err.status !== 401) showToast(err.message || '拉取最新版失败', 'error');
        }
      }
      break;
    case 'doc-force-save':
      await saveActiveDoc({ forceLatestVersion: true });
      break;
    case 'filter-comments':
      state.commentFilter = target.dataset.status || 'open';
      renderActiveView();
      break;
    case 'toggle-comment-status':
      try {
        await api.updateComment(target.dataset.id, target.dataset.nextStatus);
        showToast(target.dataset.nextStatus === 'resolved' ? '批注已标记解决' : '批注已重新打开', 'success');
        if (state.activeDoc) await loadActiveDoc(state.activeDoc.slug);
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '更新批注状态失败', 'error');
      }
      break;
    case 'quote-selection': {
      const selected = (window.getSelection()?.toString() || '').trim();
      if (!selected) {
        showToast('请先在文档正文中拖选一段需要批注的文字', 'warn');
        break;
      }
      state.commentDraftAnchor = selected.slice(0, 240);
      const anchorInput = document.getElementById('comment-anchor-input');
      const bodyInput = document.getElementById('comment-body-input');
      if (anchorInput) anchorInput.value = state.commentDraftAnchor;
      if (bodyInput) bodyInput.focus();
      showToast('已引用选中文本至右侧批注栏', 'info', 2000);
      break;
    }

    // 视图 ⑤：报 Bug / 反馈
    case 'toggle-feedback-quick-extra':
      state.feedbackQuickExpanded = !state.feedbackQuickExpanded;
      renderFeedbackView();
      break;
    case 'filter-feedback-status':
      state.feedbackFilterStatus = target.dataset.status || 'all';
      await reloadFeedbackOnly();
      break;
    case 'toggle-feedback-project':
      state.feedbackOnlyCurrentProject = !state.feedbackOnlyCurrentProject;
      await reloadFeedbackOnly();
      break;
    case 'open-feedback-drawer':
      openFeedbackDrawer(target.dataset.id);
      break;
    case 'open-resolve-feedback':
      openResolveFeedbackModal(target.dataset.id);
      break;
    case 'quick-feedback-status': {
      const nextStatus = target.dataset.status;
      const payload = { status: nextStatus };
      if (nextStatus === 'fixing') payload.assigned_to = state.operator;
      try {
        await api.updateFeedback(target.dataset.id, payload);
        showToast(
          `反馈 #${target.dataset.id} 已流转为 ${FEEDBACK_STATUS_MAP[nextStatus]?.label || nextStatus}`,
          'success'
        );
        await reloadFeedbackOnly();
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '更新反馈状态失败', 'error');
      }
      break;
    }

    // 视图 ⑥：成员与 Token 管理（Admin）
    case 'filter-user-role':
      state.userFilterRole = target.dataset.role || 'all';
      renderUsersView();
      break;
    case 'filter-user-active':
      state.userFilterActive = target.dataset.active || 'all';
      renderUsersView();
      break;
    case 'open-new-user':
      if (isAdmin()) openNewUserModal();
      break;
    case 'open-edit-user': {
      const user = state.users.find((u) => String(u.id) === String(target.dataset.id));
      if (user) openEditUserModal(user);
      break;
    }
    case 'open-issue-token': {
      const user = state.users.find((u) => String(u.id) === String(target.dataset.id));
      if (user) openIssueTokenModal(user);
      break;
    }
    case 'toggle-user-active': {
      const user = state.users.find((u) => String(u.id) === String(target.dataset.id));
      const nextActive = target.dataset.nextActive === '1';
      if (
        !nextActive &&
        !window.confirm(`确定禁用 @${user?.username || target.dataset.id} 吗？禁用后该成员所有个人 Token 将立即失效（401）。`)
      ) {
        break;
      }
      try {
        await api.updateUser(target.dataset.id, { is_active: nextActive });
        showToast(nextActive ? `已重新启用 @${user?.username || target.dataset.id}` : `已禁用 @${user?.username || target.dataset.id}`, 'success');
        await reloadUsersOnly();
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '更新成员状态失败', 'error');
      }
      break;
    }
    case 'revoke-token': {
      const uname = target.dataset.username || '';
      const label = target.dataset.label || 'default';
      if (!window.confirm(`确定立即吊销 @${uname} 的 Token #${target.dataset.id}（${label}）吗？此操作不可撤销。`)) {
        break;
      }
      try {
        await api.revokeToken(target.dataset.id);
        showToast(`已吊销 Token #${target.dataset.id}`, 'success');
        await reloadUsersOnly();
      } catch (err) {
        if (err.status !== 401) showToast(err.message || '吊销 Token 失败', 'error');
      }
      break;
    }
    case 'copy-issued-secret': {
      const key = target.dataset.secretKey;
      const labels = {
        raw: '个人 Token',
        loginUrl: '一键登录链接',
        mcpJson: 'MCP JSON 配置',
        sentence: '邀请语，直接发给朋友即可',
      };
      const value = ephemeralIssuedSecrets?.[key];
      if (value) {
        await copyTextSafe(value, labels[key] || '内容');
      }
      break;
    }

    default:
      break;
  }
}

function handleDelegatedInput(event) {
  // 置信度滑块与数值框双向同步
  const syncTargetId = event.target.dataset?.syncTarget;
  if (syncTargetId) {
    const other = document.getElementById(syncTargetId);
    if (other) other.value = String(clampConfidence(event.target.value));
  }
  const kind = event.target.dataset.input;
  if (!kind) return;
  const val = event.target.value;

  if (kind === 'rq-search') {
    state.rqSearch = val;
    renderRqsView();
    restoreSearchFocus('rq-search', val);
  } else if (kind === 'run-search') {
    state.runSearch = val;
    renderRunsView();
    restoreSearchFocus('run-search', val);
  } else if (kind === 'task-search') {
    state.taskSearch = val;
    renderTasksView();
    restoreSearchFocus('task-search', val);
  } else if (kind === 'finding-search') {
    state.findingSearch = val;
    renderDocsAndFindingsView();
    restoreSearchFocus('finding-search', val);
  } else if (kind === 'feedback-search') {
    state.feedbackSearch = val;
    renderFeedbackView();
    restoreSearchFocus('feedback-search', val);
  } else if (kind === 'user-search') {
    state.userSearch = val;
    renderUsersView();
    restoreSearchFocus('user-search', val);
  } else if (kind === 'doc-draft-title') {
    state.docDraftTitle = val;
    state.docDirty = true;
    const hint = document.getElementById('doc-dirty-hint');
    if (hint) hint.textContent = '有未保存的本地改动';
  } else if (kind === 'doc-draft-content') {
    state.docDraftContent = val;
    state.docDirty = true;
    const hint = document.getElementById('doc-dirty-hint');
    if (hint) hint.textContent = '有未保存的本地改动';
    const preview = document.getElementById('doc-live-preview');
    if (preview) {
      preview.innerHTML = renderMarkdownSafe(val);
    }
  } else if (kind === 'comment-anchor') {
    state.commentDraftAnchor = val;
  } else if (kind === 'comment-body') {
    state.commentDraftBody = val;
  }
}

function restoreSearchFocus(inputKey, value) {
  const el = dom.viewRoot.querySelector(`[data-input="${inputKey}"]`);
  if (el) {
    el.focus();
    const len = value.length;
    el.setSelectionRange(len, len);
  }
}

async function handleDelegatedChange(event) {
  const kind = event.target.dataset.change;
  if (!kind) return;
  const val = event.target.value;

  if (kind === 'run-filter-hyp') {
    state.runFilterHypId = val;
    await reloadRunsOnly();
  } else if (kind === 'run-filter-group') {
    state.runFilterGroup = val;
    await reloadRunsOnly();
  } else if (kind === 'run-filter-status') {
    state.runFilterStatus = val;
    await reloadRunsOnly();
  } else if (kind === 'task-filter-rq') {
    state.taskFilterRqId = val;
    renderTasksView();
  } else if (kind === 'finding-filter-rq') {
    state.findingFilterRqId = val;
    renderDocsAndFindingsView();
  } else if (kind === 'finding-filter-tag') {
    state.findingFilterTag = val;
    renderDocsAndFindingsView();
  } else if (kind === 'feedback-filter-severity') {
    state.feedbackFilterSeverity = val;
    await reloadFeedbackOnly();
  }
}

function bindGlobalEvents() {
  // 左侧 5 个主导航
  for (const btn of dom.navItems) {
    btn.addEventListener('click', () => switchNav(btn.dataset.nav));
  }

  // 项目切换
  dom.projectSelect.addEventListener('change', async () => {
    const next = dom.projectSelect.value;
    if (!next || next === state.currentProjectSlug) return;
    state.currentProjectSlug = next;
    resetLiveRefreshQueue(); // 旧项目的挂起刷新作废，切换本身会完整加载新项目
    state.activeDocSlug = '';
    state.docDirty = false;
    state.docConflict = null;
    state.runFilterHypId = '';
    state.runFilterGroup = '';
    state.runFilterStatus = '';
    resetViewModules(); // 聊天 / 总览 / 资产模块缓存属于旧项目
    localStorage.setItem(STORAGE_PROJECT_KEY, next);
    renderProjectMeta();
    try {
      await loadProjectWorkspace();
    } catch (err) {
      if (err.status !== 401) showToast(err.message || '切换项目失败', 'error');
    }
  });

  // 顶栏与侧栏固定按钮
  dom.btnNewProject.addEventListener('click', openNewProjectModal);
  dom.btnPrimaryAction.addEventListener('click', handlePrimaryCta);
  // 悬停同步点时刷新「x 分钟前」
  dom.healthBadge.addEventListener('mouseenter', renderLiveDotTitle);
  dom.healthBadge.addEventListener('focus', renderLiveDotTitle);

  // 身份菜单：点菜单外任意处收起
  document.addEventListener('pointerdown', (e) => {
    if (!isIdentityMenuOpen()) return;
    if (dom.identityMenu.contains(e.target) || dom.identityCard.contains(e.target)) return;
    closeIdentityMenu();
  });

  // 移动端侧栏开关
  dom.btnSidebarOpen.addEventListener('click', () => {
    dom.sidebar.classList.add('open');
    dom.sidebarBackdrop.classList.remove('hidden');
  });
  dom.btnSidebarClose.addEventListener('click', closeMobileSidebar);
  dom.sidebarBackdrop.addEventListener('click', closeMobileSidebar);

  // 抽屉 / 模态框关闭
  dom.btnDrawerClose.addEventListener('click', closeDrawer);
  dom.drawerOverlay.addEventListener('click', (e) => {
    if (e.target === dom.drawerOverlay) closeDrawer();
  });
  dom.btnModalClose.addEventListener('click', closeModal);
  dom.modalOverlay.addEventListener('click', (e) => {
    if (e.target === dom.modalOverlay) closeModal();
  });
  dom.btnTokenClose.addEventListener('click', closeTokenModal);
  dom.tokenOverlay.addEventListener('click', (e) => {
    if (e.target === dom.tokenOverlay) closeTokenModal();
  });

  // Token 表单提交与退出登录
  dom.tokenForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const token = dom.tokenInput.value.trim();
    if (!token) {
      openTokenModal('Token 不能为空');
      return;
    }
    ephemeralIssuedSecrets = null;
    state.token = token;
    state.me = null;
    state.users = [];
    localStorage.setItem(STORAGE_TOKEN_KEY, token);
    dom.tokenInput.value = '';
    updateTokenUi();
    closeTokenModal();
    await loadProjectsAndData();
  });

  dom.btnTokenClear.addEventListener('click', () => {
    logoutCurrentSession();
  });

  // 其它标签页重置了凭证或切换了账号：本页同步采用新 Token，避免旧凭证 401 弹登录框
  window.addEventListener('storage', async (e) => {
    if (e.key !== STORAGE_TOKEN_KEY || !e.newValue || !state.token) return;
    const next = e.newValue.trim();
    if (!next || next === state.token) return;
    const prevUser = state.me?.username || '';
    state.token = next;
    try {
      state.me = await api.getMe();
    } catch {
      return; // 401 已由 apiRequest 统一处理
    } finally {
      updateTokenUi();
      syncLiveSubscription();
    }
    if ((state.me?.username || '') !== prevUser) {
      resetViewModules();
      await loadProjectsAndData();
    }
  });

  // v0.5 实时同步：前台恢复、网络恢复、输入法组字
  bindLiveEvents();

  // 全局事件委托（主视图、KPI、抽屉、弹窗）
  document.addEventListener('click', handleDelegatedClick);
  document.addEventListener('input', handleDelegatedInput);
  document.addEventListener('change', handleDelegatedChange);
  document.addEventListener('submit', (e) => {
    const form = e.target.closest('form[data-submit]');
    if (!form) return;
    e.preventDefault();
    handleFormSubmit(form);
  });

  // 键盘快捷键
  document.addEventListener('keydown', (e) => {
    // 文档编辑 Ctrl/Cmd + S 保存
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      if (state.activeView === 'docs' && state.docsSubTab === 'specs' && state.docViewMode !== 'read') {
        e.preventDefault();
        saveActiveDoc({ forceLatestVersion: false });
      }
      return;
    }

    if (e.key === 'Escape') {
      if (isIdentityMenuOpen()) {
        closeIdentityMenu();
        dom.identityCard.focus();
      } else if (!dom.modalOverlay.classList.contains('hidden')) closeModal();
      else if (!dom.drawerOverlay.classList.contains('hidden')) closeDrawer();
      else if (!dom.tokenOverlay.classList.contains('hidden')) closeTokenModal();
      return;
    }

    const tag = (document.activeElement?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.ctrlKey || e.metaKey || e.altKey) {
      return;
    }
    // 弹窗打开时（如一次性邀请链接）不响应快捷键，避免 ? 覆盖弹窗内容、数字键在背后切页
    if (e.isComposing || document.activeElement?.isContentEditable) return;
    if (isOverlayOpen(dom.modalOverlay) || isOverlayOpen(dom.tokenOverlay)) return;
    // 1–5 依侧栏顺序切换主导航；? 静默呼出快捷键帮助；R 静默刷新
    const idx = /^[1-9]$/.test(e.key) ? Number.parseInt(e.key, 10) - 1 : -1;
    if (idx >= 0 && idx < NAV_ORDER.length) {
      switchNav(NAV_ORDER[idx]);
    } else if (e.key === '?') {
      openShortcutsModal();
    } else if (e.key.toLowerCase() === 'r' && isSignedIn()) {
      refreshEverything();
    }
  });
}

function cacheDom() {
  dom.sidebar = document.getElementById('sidebar');
  dom.sidebarBackdrop = document.getElementById('sidebar-backdrop');
  dom.btnSidebarOpen = document.getElementById('btn-sidebar-open');
  dom.btnSidebarClose = document.getElementById('btn-sidebar-close');
  dom.healthBadge = document.getElementById('health-badge');
  dom.projectSelect = document.getElementById('project-select');
  dom.btnNewProject = document.getElementById('btn-new-project');
  dom.navItems = Array.from(document.querySelectorAll('.nav-item[data-nav]'));
  dom.navLiveUnread = document.getElementById('nav-live-unread');
  dom.btnCopyPrompt = document.getElementById('btn-copy-agent-prompt');
  dom.btnCopyMemberPrompt = document.getElementById('btn-copy-member-prompt');
  dom.identityCard = document.getElementById('identity-card');
  dom.identityMenu = document.getElementById('identity-menu');
  dom.viewTitle = document.getElementById('view-title');
  dom.btnPrimaryAction = document.getElementById('btn-primary-action');
  dom.segmentBar = document.getElementById('segment-bar');
  dom.viewRoot = document.getElementById('view-root');
  dom.drawerOverlay = document.getElementById('drawer-overlay');
  dom.drawerTitle = document.getElementById('drawer-title');
  dom.drawerSubtitle = document.getElementById('drawer-subtitle');
  dom.drawerBody = document.getElementById('drawer-body');
  dom.btnDrawerClose = document.getElementById('btn-drawer-close');
  dom.modalOverlay = document.getElementById('modal-overlay');
  dom.modalTitle = document.getElementById('modal-title');
  dom.modalSubtitle = document.getElementById('modal-subtitle');
  dom.modalBody = document.getElementById('modal-body');
  dom.btnModalClose = document.getElementById('btn-modal-close');
  dom.tokenOverlay = document.getElementById('token-overlay');
  dom.tokenForm = document.getElementById('token-form');
  dom.tokenInput = document.getElementById('token-input');
  dom.tokenErrorBanner = document.getElementById('token-error-banner');
  dom.btnTokenClose = document.getElementById('btn-token-close');
  dom.btnTokenClear = document.getElementById('btn-token-clear');
  dom.toastRoot = document.getElementById('toast-root');
}

async function init() {
  cacheDom();
  bootstrapFromUrl();
  updateTokenUi();
  bindGlobalEvents();
  renderTopbar();
  // 自动鉴权加载异步插入的 Markdown / 群聊科研图片（live.js 增量消息、分屏预览等零改造成本）
  if (typeof MutationObserver !== 'undefined' && dom.viewRoot) {
    let mediaHydrateScheduled = false;
    const obs = new MutationObserver((mutations) => {
      if (mediaHydrateScheduled) return;
      for (const mut of mutations) {
        for (const node of mut.addedNodes) {
          if (node.nodeType === 1 && (node.matches?.('img[data-media-src]') || node.querySelector?.('img[data-media-src]'))) {
            mediaHydrateScheduled = true;
            queueMicrotask(() => {
              mediaHydrateScheduled = false;
              hydrateAuthMedia(dom.viewRoot, buildVizCtx());
            });
            return;
          }
        }
      }
    });
    obs.observe(dom.viewRoot, { childList: true, subtree: true });
  }

  await checkHealth();
  await loadProjectsAndData();
}

init();
