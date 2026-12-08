// v0.6b 视图模块：总览（CONTRACT.md §10.4.2-2；接口约定见 ./README.md）
// 一屏汇聚：活跃 Checkpoint 里程碑进度 · 待人类拍板事项 · 最近实验对比 · 活体 项目计划要点。
// 数据优先读取宿主已加载的 ctx.state（brief / checkpoints / allRuns / allTasks / docs），仅在缺失时自行拉取并按项目缓存。

const CP_STATUS = {
  upcoming: { label: '未开始', tone: 'mute' },
  active: { label: '进行中', tone: 'blue' },
  awaiting_signoff: { label: '待确认', tone: 'purple' },
  passed: { label: 'Go · 已通过', tone: 'green' },
  pivoted: { label: 'Pivot · 已转向', tone: 'amber' },
};

const VERDICT = {
  pending: { label: '待定', tone: 'mute' },
  keep: { label: '保留', tone: 'green' },
  discard: { label: '舍弃', tone: 'purple' },
  crash: { label: '崩溃', tone: 'red' },
  inconclusive: { label: '无定论', tone: 'amber' },
};

const RUN_STATUS = {
  planned: '计划中',
  queued: '排队中',
  running: '运行中',
  succeeded: '已完成',
  failed: '失败',
};

const TASK_PRIORITY = { p0: 'P0', p1: 'P1', p2: 'P2' };

// 宿主导航候选：渲染器视图 id（gates / runs / tasks / docs，即「研究与实验」「协作与文档」的分段）优先，
// 若宿主日后只接受主导航 id（research / collab）则兜底；navigate 后以 isActive 判定是否生效
const NAV_TARGETS = {
  gates: { views: ['gates', 'research'], segment: 'gates' },
  runs: { views: ['runs', 'research'], segment: 'runs' },
  tasks: { views: ['tasks', 'collab'], segment: 'tasks' },
  docs: { views: ['docs', 'collab'], segment: 'specs' },
  feedback: { views: ['feedback'], segment: '' },
  live: { views: ['live'], segment: '' },
};

const RECENT_RUN_LIMIT = 5;
const LOWER_IS_BETTER = /(loss|err|error|perplexity|ppl|mae|mse|rmse|latency|nan|illegal|deal_?in|mass|rank)/i;

// ---------------------------------------------------------------------------
// 模块缓存（按项目隔离，reset() 清空）
// ---------------------------------------------------------------------------

const cache = {
  slug: '',
  brief: null, // 宿主未提供 state.brief 时的自取副本
  briefStatus: 'idle', // idle | loading | done | error
  program: null, // { title, version, updated_at, updated_by, content_md }
  programStatus: 'idle',
  animated: false, // 首次渲染才播放进度动画，实时重渲染不闪动
};

let lastCtx = null;
const boundRoots = new WeakSet();

function ensureProjectCache(slug) {
  if (cache.slug === slug) return;
  cache.slug = slug;
  cache.brief = null;
  cache.briefStatus = 'idle';
  cache.program = null;
  cache.programStatus = 'idle';
  cache.animated = false;
}

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function toArray(value) {
  return Array.isArray(value) ? value : [];
}

function toInt(value) {
  const n = Number.parseInt(value, 10);
  return Number.isFinite(n) ? n : null;
}

function encodeSlug(slug) {
  return encodeURIComponent(String(slug || ''));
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

function plainText(md) {
  return String(md || '')
    .replace(/`([^`]*)`/g, '$1')
    .replace(/\*\*([^*]*)\*\*/g, '$1')
    .replace(/__([^_]*)__/g, '$1')
    .replace(/\*([^*]*)\*/g, '$1')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/^\s*(?:>+|[-*+]|\d+[.、)])\s*/, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function truncate(text, max) {
  const str = String(text || '');
  return str.length > max ? `${str.slice(0, max - 1)}…` : str;
}

function normalizeCriteria(cp) {
  return toArray(cp?.gate_criteria).map((c, i) => {
    const obj = c && typeof c === 'object' ? c : { item: String(c ?? '') };
    return {
      id: String(obj.id ?? `c${i + 1}`),
      item: String(obj.item ?? ''),
      passed: Boolean(obj.passed),
      evidence_ref: String(obj.evidence_ref ?? ''),
    };
  });
}

function cpOrder(a, b) {
  const na = Number.parseInt(String(a.code || '').replace(/^\D+/, ''), 10);
  const nb = Number.parseInt(String(b.code || '').replace(/^\D+/, ''), 10);
  if (Number.isInteger(na) && Number.isInteger(nb) && na !== nb) return na - nb;
  const byCode = String(a.code || '').localeCompare(String(b.code || ''), 'zh-CN', { numeric: true });
  return byCode !== 0 ? byCode : (a.id ?? 0) - (b.id ?? 0);
}

function runTimeKey(run) {
  const t = Date.parse(run?.created_at || '');
  return Number.isFinite(t) ? t : 0;
}

function statusLight(ctx, label, tone) {
  return `<span class="ov-light is-${ctx.escapeHtml(tone)}">${ctx.escapeHtml(label)}</span>`;
}

// ---------------------------------------------------------------------------
// 数据汇聚（宿主 state 优先，缺失时用模块自取缓存）
// ---------------------------------------------------------------------------

function getBrief(ctx) {
  return ctx.state?.brief || cache.brief || null;
}

function getCheckpoints(ctx) {
  const fromState = toArray(ctx.state?.checkpoints);
  const list = fromState.length > 0 ? fromState : toArray(getBrief(ctx)?.checkpoints);
  return list
    .map((cp) => {
      const criteria = normalizeCriteria(cp);
      return {
        ...cp,
        code: String(cp?.code ?? ''),
        title: String(cp?.title ?? ''),
        stage: String(cp?.stage ?? ''),
        status: CP_STATUS[cp?.status] ? cp.status : 'upcoming',
        gate_criteria: criteria,
        passed_count: criteria.filter((c) => c.passed).length,
        total_count: criteria.length,
      };
    })
    .sort(cpOrder);
}

function getFocusCheckpoint(ctx, checkpoints) {
  const briefActiveId = getBrief(ctx)?.active_checkpoint?.id;
  if (briefActiveId != null) {
    const hit = checkpoints.find((cp) => String(cp.id) === String(briefActiveId));
    if (hit) return { cp: hit, mode: 'active' };
  }
  const active = checkpoints.find((cp) => cp.status === 'active' || cp.status === 'awaiting_signoff');
  if (active) return { cp: active, mode: 'active' };
  const next = checkpoints.find((cp) => cp.status === 'upcoming');
  if (next) return { cp: next, mode: 'next' };
  if (checkpoints.length > 0) return { cp: checkpoints[checkpoints.length - 1], mode: 'done' };
  return null;
}

function getRuns(ctx) {
  const fromState = toArray(ctx.state?.allRuns);
  const list = fromState.length > 0 ? fromState : toArray(getBrief(ctx)?.recent_runs);
  return [...list].sort((a, b) => runTimeKey(b) - runTimeKey(a) || (b.id ?? 0) - (a.id ?? 0));
}

function findRun(ctx, runId) {
  const pools = [ctx.state?.allRuns, ctx.state?.runs, getBrief(ctx)?.recent_runs, ctx.state?.compare?.runs];
  for (const pool of pools) {
    const hit = toArray(pool).find((r) => String(r.id) === String(runId));
    if (hit) return hit;
  }
  return null;
}

function getReviewTasks(ctx) {
  const all = toArray(ctx.state?.allTasks);
  if (all.length > 0) return all.filter((t) => t.status === 'review');
  return toArray(getBrief(ctx)?.review_tasks);
}

function findTask(ctx, taskId) {
  return (
    toArray(ctx.state?.allTasks).find((t) => String(t.id) === String(taskId)) ||
    toArray(getBrief(ctx)?.review_tasks).find((t) => String(t.id) === String(taskId)) ||
    null
  );
}

function getOpenFeedbackCount(ctx) {
  const counts = getBrief(ctx)?.counts;
  if (counts && Number.isFinite(counts.open_feedback)) return counts.open_feedback;
  const slug = ctx.projectSlug;
  return toArray(ctx.state?.allFeedbacks).filter(
    (f) => f.status === 'open' && (!f.project_slug || f.project_slug === slug)
  ).length;
}

function getOpenCommentCount(ctx) {
  const counts = getBrief(ctx)?.counts;
  if (counts && Number.isFinite(counts.open_comments)) return counts.open_comments;
  return toArray(ctx.state?.docs).reduce((sum, d) => sum + (toInt(d.open_comments_count) || 0), 0);
}

function hasProgramDocListed(ctx) {
  return toArray(ctx.state?.docs).some((d) => d.slug === 'program') || toArray(getBrief(ctx)?.docs).some((d) => d.slug === 'program');
}

function getProgram(ctx) {
  const fromBrief = getBrief(ctx)?.program_doc;
  if (fromBrief && typeof fromBrief.content_md === 'string') return fromBrief;
  const activeDoc = ctx.state?.activeDoc;
  if (activeDoc && activeDoc.slug === 'program' && typeof activeDoc.content_md === 'string') return activeDoc;
  return cache.program;
}

/** 把 项目计划拆成「## 小节」要点：标题 + 一句话主旨 + 小节原文（抽屉里渲染） */
function parseCharter(md) {
  const lines = String(md || '').split(/\r?\n/);
  const headingLevel = lines.some((l) => /^##\s+/.test(l)) ? 2 : lines.some((l) => /^###\s+/.test(l)) ? 3 : 0;
  const lede = [];
  const sections = [];
  let current = null;
  let inFence = false;
  for (const line of lines) {
    if (/^\s*(```|~~~)/.test(line)) inFence = !inFence;
    const m = !inFence && headingLevel ? line.match(headingLevel === 2 ? /^##\s+(.*)$/ : /^###\s+(.*)$/) : null;
    if (m) {
      current = { heading: m[1].replace(/^\d+[.、)]\s*/, '').replace(/[#*`]/g, '').trim(), lines: [line] };
      sections.push(current);
      continue;
    }
    if (current) current.lines.push(line);
    else if (!/^#\s+/.test(line)) lede.push(line);
  }
  const gistOf = (bodyLines) => {
    let fence = false;
    for (const l of bodyLines) {
      if (/^\s*(```|~~~)/.test(l)) {
        fence = !fence;
        continue;
      }
      if (fence || !l.trim() || /^#{1,6}\s/.test(l) || /^\s*\|/.test(l) || /^\s*[-*_]{3,}\s*$/.test(l)) continue;
      const text = plainText(l);
      if (text) return text;
    }
    return '';
  };
  return {
    lede: gistOf(lede),
    sections: sections.map((s) => ({ heading: s.heading, gist: gistOf(s.lines.slice(1)), md: s.lines.join('\n').trim() })),
  };
}

function pickPrimaryMetric(ctx, runs) {
  const counts = new Map();
  for (const run of runs) {
    for (const [key, val] of Object.entries(run?.metrics || {})) {
      if (typeof val !== 'number' || !Number.isFinite(val)) continue;
      counts.set(key, (counts.get(key) || 0) + 1);
    }
  }
  if (counts.size === 0) return null;
  const order = toArray(ctx.state?.compare?.metric_keys || getBrief(ctx)?.runs_compare?.metric_keys);
  const rank = (k) => {
    const i = order.indexOf(k);
    return i === -1 ? Number.MAX_SAFE_INTEGER : i;
  };
  const key = [...counts.keys()].sort((a, b) => counts.get(b) - counts.get(a) || rank(a) - rank(b))[0];
  const serverDir =
    ctx.state?.compare?.best_by_metric?.[key]?.direction || getBrief(ctx)?.runs_compare?.best_by_metric?.[key]?.direction;
  const direction = serverDir === 'min' || serverDir === 'max' ? serverDir : LOWER_IS_BETTER.test(key) ? 'min' : 'max';
  return { key, direction };
}

// ---------------------------------------------------------------------------
// 缺失数据的懒加载（仅宿主未提供时）
// ---------------------------------------------------------------------------

function hostSynced(ctx) {
  return Boolean(ctx.state?.lastSyncedAt) || Boolean(ctx.state?.brief);
}

function maybeFetchMissing(ctx) {
  const slug = ctx.projectSlug;
  if (!slug || !hostSynced(ctx)) return;

  if (!ctx.state?.brief && cache.briefStatus === 'idle') {
    cache.briefStatus = 'loading';
    ctx
      .api(`/api/projects/${encodeSlug(slug)}/brief?compact=true`)
      .then((brief) => {
        if (cache.slug !== slug) return;
        cache.brief = brief && typeof brief === 'object' ? brief : null;
        cache.briefStatus = 'done';
      })
      .catch(() => {
        if (cache.slug === slug) cache.briefStatus = 'error';
      })
      .finally(() => {
        if (cache.slug === slug && lastCtx?.isActive('overview')) lastCtx.rerender();
      });
  }

  const briefReady = Boolean(ctx.state?.brief) || cache.briefStatus === 'done' || cache.briefStatus === 'error';
  if (briefReady && !getProgram(ctx) && hasProgramDocListed(ctx) && cache.programStatus === 'idle') {
    cache.programStatus = 'loading';
    ctx
      .api(`/api/projects/${encodeSlug(slug)}/docs/program`)
      .then((doc) => {
        if (cache.slug !== slug) return;
        cache.program = doc && typeof doc.content_md === 'string' ? doc : null;
        cache.programStatus = 'done';
      })
      .catch(() => {
        if (cache.slug === slug) cache.programStatus = 'error';
      })
      .finally(() => {
        if (cache.slug === slug && lastCtx?.isActive('overview')) lastCtx.rerender();
      });
  }
}

function isAwaitingData(ctx) {
  if (!hostSynced(ctx)) return true;
  return !ctx.state?.brief && (cache.briefStatus === 'idle' || cache.briefStatus === 'loading');
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

function renderSkeleton() {
  return `
    <section class="ov ov-is-loading" aria-busy="true" aria-label="总览加载中">
      <div class="ov-grid">
        <div class="ov-card ov-span-gate ov-skel"><i></i><i></i><i></i></div>
        <div class="ov-card ov-span-decide ov-skel"><i></i><i></i></div>
        <div class="ov-card ov-span-runs ov-skel"><i></i><i></i><i></i></div>
        <div class="ov-card ov-span-charter ov-skel"><i></i><i></i></div>
      </div>
    </section>`;
}

function renderEmptyProject(ctx) {
  const esc = ctx.escapeHtml;
  const projectName = toArray(ctx.state?.projects).find((p) => p.slug === ctx.projectSlug)?.name || ctx.projectSlug;
  return `
    <section class="ov ov-welcome" aria-labelledby="ov-welcome-title">
      <div class="ov-welcome-card">
        <div class="ov-orbit" aria-hidden="true"><span></span><span></span><span></span><i></i></div>
        <p class="ov-eyebrow">${esc(projectName)}</p>
        <h2 id="ov-welcome-title" class="ov-welcome-title">项目已就绪，正等第一位 Agent 入场</h2>
        <p class="ov-welcome-desc">这里会安静地汇总活跃里程碑、项目计划、最近实验与需要你拍板的事项。你只需让管理 Agent 接入，剩下的交给团队。</p>
        <ol class="ov-steps">
          <li>
            <span class="ov-step-no">1</span>
            <div><strong>复制接入提示词</strong><p>点击左下角「一键复制管理 Agent 提示词」，粘贴给你电脑上的 Claude Code / Codex / Cursor。</p></div>
          </li>
          <li>
            <span class="ov-step-no">2</span>
            <div><strong>Agent 写计划、建里程碑</strong><p>它会先写下 <code>program</code> 项目计划，并设立第一个 Checkpoint 验收里程碑。</p></div>
          </li>
          <li>
            <span class="ov-step-no">3</span>
            <div><strong>回到这里监控与拍板</strong><p>实验对比与待确认事项会实时出现在本页，无需刷新。</p></div>
          </li>
        </ol>
        <button class="btn btn-ghost btn-sm ov-welcome-cta" type="button" data-ov-act="nav" data-ov-target="live">去 群聊看看 →</button>
      </div>
    </section>`;
}

function renderGateCard(ctx, checkpoints) {
  const esc = ctx.escapeHtml;
  const focus = getFocusCheckpoint(ctx, checkpoints);
  if (!focus) {
    return `
      <article class="ov-card ov-span-gate ov-gate is-empty" aria-labelledby="ov-gate-h">
        <header class="ov-card-head"><h3 id="ov-gate-h" class="ov-eyebrow">当前里程碑</h3></header>
        <p class="ov-calm">还没有设立 Checkpoint。管理 Agent 通常会在写完项目计划后设立第一个阶段里程碑。</p>
      </article>`;
  }
  const { cp, mode } = focus;
  const meta = CP_STATUS[cp.status] || CP_STATUS.upcoming;
  const eyebrow = mode === 'active' ? '当前里程碑' : mode === 'next' ? '下一个里程碑' : '里程碑已全部确认';
  const total = cp.total_count;
  const passed = cp.passed_count;
  const pct = total > 0 ? Math.round((passed / total) * 100) : 0;
  const nextCrit = cp.gate_criteria.find((c) => !c.passed);
  const ticks = cp.gate_criteria
    .map(
      (c, i) =>
        `<i class="${c.passed ? 'is-on' : ''}" style="--i:${i}" title="${esc(`${c.passed ? '已通过' : '待验收'} · ${c.item}`)}"></i>`
    )
    .join('');
  const rail = checkpoints
    .map((item) => {
      const m = CP_STATUS[item.status] || CP_STATUS.upcoming;
      const isFocus = String(item.id) === String(cp.id);
      return `<li><button class="ov-rail-node is-${esc(m.tone)}${isFocus ? ' is-focus' : ''}" type="button" data-ov-act="cp" data-ov-id="${esc(item.id)}" title="${esc(`${item.code} · ${item.title} · ${m.label}`)}"><span class="ov-rail-dot" aria-hidden="true"></span><span class="ov-rail-code">${esc(item.code)}</span></button></li>`;
    })
    .join('');

  let footnote = '';
  if (cp.status === 'awaiting_signoff') footnote = '全部验收项已就绪，等待人类确认通过 / 调整方向。';
  else if (nextCrit) footnote = `下一项待验收：${truncate(nextCrit.item, 90)}`;
  else if (total === 0) footnote = '该里程碑尚未填写验收项。';
  else if (mode === 'done') footnote = `最终决议：${truncate(cp.decision_note || meta.label, 90)}`;

  return `
    <article class="ov-card ov-span-gate ov-gate" aria-labelledby="ov-gate-h">
      <header class="ov-card-head">
        <h3 id="ov-gate-h" class="ov-eyebrow">${esc(eyebrow)}</h3>
        <button class="ov-link" type="button" data-ov-act="nav" data-ov-target="gates">研究与实验 →</button>
      </header>
      <div class="ov-gate-main">
        <button class="ov-gate-id" type="button" data-ov-act="cp" data-ov-id="${esc(cp.id)}" aria-label="${esc(`查看 ${cp.code} 验收项`)}">
          <span class="ov-gate-code">${esc(cp.code)}${cp.stage ? ` · ${esc(cp.stage)}` : ''}</span>
          <span class="ov-gate-title">${esc(cp.title)}</span>
          ${statusLight(ctx, meta.label, meta.tone)}
        </button>
        <div class="ov-gate-score" aria-label="${esc(`验收项已通过 ${passed} / ${total}`)}">
          <span class="ov-big">${esc(passed)}</span><span class="ov-of">/ ${esc(total)}</span>
          <span class="ov-score-label">验收通过 · ${esc(pct)}%</span>
        </div>
      </div>
      ${total > 0 ? `<div class="ov-ticks" role="img" aria-label="${esc(`${total} 项验收中已通过 ${passed} 项`)}" style="--n:${total}">${ticks}</div>` : ''}
      ${footnote ? `<p class="ov-gate-foot">${esc(footnote)}</p>` : ''}
      ${checkpoints.length > 1 ? `<ol class="ov-rail" aria-label="全部里程碑">${rail}</ol>` : ''}
    </article>`;
}

function collectDecisions(ctx, checkpoints) {
  const items = [];
  for (const cp of checkpoints.filter((c) => c.status === 'awaiting_signoff')) {
    items.push({ act: 'cp', id: cp.id, tone: 'purple', label: `${cp.code} · ${cp.title}`, meta: '里程碑待确认' });
  }
  for (const t of getReviewTasks(ctx)) {
    items.push({ act: 'task', id: t.id, tone: 'amber', label: t.title || `任务 #${t.id}`, meta: '任务待评审' });
  }
  const fb = getOpenFeedbackCount(ctx);
  if (fb > 0) items.push({ act: 'nav', target: 'feedback', tone: 'red', label: `${fb} 条报 Bug / 反馈待处理`, meta: '报 Bug / 反馈' });
  const comments = getOpenCommentCount(ctx);
  if (comments > 0) items.push({ act: 'nav', target: 'docs', tone: 'blue', label: `${comments} 条文档批注未解决`, meta: 'Spec 批注' });
  return items;
}

function renderDecideCard(ctx, items) {
  const esc = ctx.escapeHtml;
  const body =
    items.length === 0
      ? `<div class="ov-clear">
          <span class="ov-clear-mark" aria-hidden="true"></span>
          <p class="ov-calm">暂无需要你拍板的事项。<br />里程碑待确认、任务待评审时会出现在这里。</p>
        </div>`
      : `<ul class="ov-list">${items
          .slice(0, 6)
          .map(
            (it) => `
            <li><button class="ov-row ov-decide-row" type="button" data-ov-act="${esc(it.act)}"${it.id != null ? ` data-ov-id="${esc(it.id)}"` : ''}${it.target ? ` data-ov-target="${esc(it.target)}"` : ''}>
              <span class="ov-row-title"><span class="ov-tone-dot is-${esc(it.tone)}" aria-hidden="true"></span>${esc(it.label)}</span>
              <span class="ov-row-meta">${esc(it.meta)}</span>
            </button></li>`
          )
          .join('')}</ul>${items.length > 6 ? `<p class="ov-more">另有 ${esc(items.length - 6)} 项</p>` : ''}`;
  return `
    <article class="ov-card ov-span-decide ov-decide${items.length ? ' has-items' : ''}" aria-labelledby="ov-decide-h">
      <header class="ov-card-head">
        <h3 id="ov-decide-h" class="ov-eyebrow">待你确认</h3>
        ${items.length ? `<span class="ov-count">${esc(items.length)}</span>` : ''}
      </header>
      ${body}
    </article>`;
}

function renderRunsCard(ctx, runs) {
  const esc = ctx.escapeHtml;
  const recent = runs.slice(0, RECENT_RUN_LIMIT);
  if (recent.length === 0) {
    return `
      <article class="ov-card ov-span-runs ov-runs" aria-labelledby="ov-runs-h">
        <header class="ov-card-head"><h3 id="ov-runs-h" class="ov-eyebrow">最近实验</h3></header>
        <p class="ov-calm">还没有实验记录。Agent 用 <code>exp_log_run</code> 登记实验后，最近几次的核心指标与结论会在这里并排对比。</p>
      </article>`;
  }
  const metric = pickPrimaryMetric(ctx, recent);
  const values = metric ? recent.map((r) => r?.metrics?.[metric.key]).filter((v) => typeof v === 'number' && Number.isFinite(v)) : [];
  const best = values.length ? (metric.direction === 'min' ? Math.min(...values) : Math.max(...values)) : null;
  const allPositive = values.length > 0 && values.every((v) => v > 0);

  const rows = recent
    .map((run, i) => {
      const v = VERDICT[run.verdict] || VERDICT.pending;
      const raw = metric ? run?.metrics?.[metric.key] : undefined;
      const hasVal = typeof raw === 'number' && Number.isFinite(raw);
      const isBest = hasVal && best !== null && raw === best && values.length > 1;
      let ratio = 0;
      if (hasVal && allPositive) ratio = metric.direction === 'min' ? best / raw : raw / best;
      const valueHtml = hasVal
        ? `<span class="ov-metric${isBest ? ' is-best' : ''}">${esc(formatMetric(raw))}</span>${
            allPositive ? `<span class="ov-bar" aria-hidden="true"><i style="--w:${Math.max(0.04, Math.min(1, ratio)).toFixed(3)}"></i></span>` : ''
          }`
        : `<span class="ov-metric is-na">${esc(RUN_STATUS[run.status] || run.status || '—')}</span>`;
      return `
        <li><button class="ov-row ov-run-row" type="button" data-ov-act="run" data-ov-id="${esc(run.id)}" style="--i:${i}">
          <span class="ov-row-title"><span class="ov-run-name">${esc(run.name || `Run #${run.id}`)}</span>${
            run.exp_group ? `<span class="ov-row-sub">${esc(run.exp_group)}</span>` : ''
          }</span>
          ${statusLight(ctx, v.label, v.tone)}
          <span class="ov-run-val">${valueHtml}</span>
        </button></li>`;
    })
    .join('');

  return `
    <article class="ov-card ov-span-runs ov-runs" aria-labelledby="ov-runs-h">
      <header class="ov-card-head">
        <h3 id="ov-runs-h" class="ov-eyebrow">最近实验</h3>
        <span class="ov-head-note">${
          metric ? `主指标 <code>${esc(metric.key)}</code> ${metric.direction === 'min' ? '↓ 越低越好' : '↑ 越高越好'}` : '尚无数值指标'
        }</span>
        <button class="ov-link" type="button" data-ov-act="nav" data-ov-target="runs">实验记录 →</button>
      </header>
      <ul class="ov-list ov-run-list">${rows}</ul>
    </article>`;
}

function renderCharterCard(ctx) {
  const esc = ctx.escapeHtml;
  const program = getProgram(ctx);
  if (!program) {
    const loading = cache.programStatus === 'loading';
    return `
      <article class="ov-card ov-span-charter ov-charter" aria-labelledby="ov-charter-h">
        <header class="ov-card-head"><h3 id="ov-charter-h" class="ov-eyebrow">项目计划</h3></header>
        <p class="ov-calm">${
          loading ? '正在读取 项目计划…' : '还没有 <code>program</code> 项目计划。它记录研究目标、红线、预算与里程碑纪律，由管理 Agent 起草并随拍板修订。'
        }</p>
      </article>`;
  }
  const { lede, sections } = parseCharter(program.content_md);
  const points = sections.slice(0, 6);
  const metaBits = [
    program.version != null ? `v${program.version}` : '',
    program.updated_at ? `${ctx.formatRelativeTime(program.updated_at)}修订` : '',
  ].filter(Boolean);
  const list =
    points.length > 0
      ? `<ol class="ov-points">${points
          .map(
            (s, i) => `
          <li><button class="ov-point" type="button" data-ov-act="charter" data-ov-idx="${esc(i)}">
            <span class="ov-point-no">${esc(String(i + 1).padStart(2, '0'))}</span>
            <span class="ov-point-body"><span class="ov-point-title">${esc(s.heading)}</span>${
              s.gist ? `<span class="ov-point-gist">${esc(truncate(s.gist, 72))}</span>` : ''
            }</span>
          </button></li>`
          )
          .join('')}</ol>`
      : `<p class="ov-calm">${esc(truncate(lede || plainText(program.content_md), 160))}</p>`;
  return `
    <article class="ov-card ov-span-charter ov-charter" aria-labelledby="ov-charter-h">
      <header class="ov-card-head">
        <h3 id="ov-charter-h" class="ov-eyebrow">项目计划</h3>
        ${metaBits.length ? `<span class="ov-head-note">${esc(metaBits.join(' · '))}</span>` : ''}
        <button class="ov-link" type="button" data-ov-act="charter-full">阅读全文 →</button>
      </header>
      ${list}
      ${sections.length > points.length ? `<p class="ov-more">另有 ${esc(sections.length - points.length)} 节，见全文</p>` : ''}
    </article>`;
}

function renderOverview(ctx) {
  if (isAwaitingData(ctx)) return renderSkeleton();
  const checkpoints = getCheckpoints(ctx);
  const runs = getRuns(ctx);
  const decisions = collectDecisions(ctx, checkpoints);
  const program = getProgram(ctx);
  const programPending = !program && hasProgramDocListed(ctx) && cache.programStatus !== 'error';
  const nothingYet = checkpoints.length === 0 && runs.length === 0 && decisions.length === 0 && !program && !programPending;
  if (nothingYet) return renderEmptyProject(ctx);

  const animate = !cache.animated && !ctx.isSilent?.();
  cache.animated = true;
  return `
    <section class="ov${animate ? ' ov-animate' : ''}" aria-label="总览">
      <div class="ov-grid">
        ${renderGateCard(ctx, checkpoints)}
        ${renderDecideCard(ctx, decisions)}
        ${renderRunsCard(ctx, runs)}
        ${renderCharterCard(ctx)}
      </div>
    </section>`;
}

// ---------------------------------------------------------------------------
// 抽屉
// ---------------------------------------------------------------------------

function drawerAction(ctx, label, act, extra = '') {
  return `<button class="btn btn-sm" type="button" data-ov-act="${ctx.escapeHtml(act)}"${extra}>${ctx.escapeHtml(label)}</button>`;
}

function openCheckpointDrawer(ctx, cpId) {
  const esc = ctx.escapeHtml;
  const cp = getCheckpoints(ctx).find((c) => String(c.id) === String(cpId));
  if (!cp) {
    ctx.showToast('未找到该里程碑，可能已被删除', 'warn');
    return;
  }
  const meta = CP_STATUS[cp.status] || CP_STATUS.upcoming;
  const crits =
    cp.gate_criteria.length === 0
      ? '<p class="ov-calm">尚未填写验收项。</p>'
      : `<ul class="ov-crit-list">${cp.gate_criteria
          .map(
            (c) => `
          <li class="ov-crit${c.passed ? ' is-on' : ''}">
            <span class="ov-crit-mark" aria-label="${c.passed ? '已通过' : '待验收'}"></span>
            <div class="ov-crit-body"><p>${esc(c.item)}</p>${c.evidence_ref ? `<span class="ov-crit-ev">证据 · ${esc(c.evidence_ref)}</span>` : ''}</div>
          </li>`
          )
          .join('')}</ul>`;
  const html = `
    <div class="ov-drawer" data-ov-drawer>
      <div class="ov-drawer-head">
        ${statusLight(ctx, meta.label, meta.tone)}
        <span class="ov-drawer-kv">验收 <b>${esc(cp.passed_count)} / ${esc(cp.total_count)}</b></span>
      </div>
      ${cp.description ? `<div class="md-body ov-drawer-md">${ctx.renderMarkdown(cp.description)}</div>` : ''}
      <h4 class="ov-drawer-h">验收项</h4>
      ${crits}
      ${cp.decision_note ? `<h4 class="ov-drawer-h">决策说明</h4><div class="ov-nest">${esc(cp.decision_note)}${cp.signed_off_by ? `<span class="ov-nest-by">— ${esc(cp.signed_off_by)} · ${esc(ctx.formatDateTime(cp.signed_off_at))}</span>` : ''}</div>` : ''}
      <div class="ov-drawer-actions">${drawerAction(ctx, cp.status === 'awaiting_signoff' ? '去确认 →' : '在研究与实验中打开 →', 'nav', ' data-ov-target="gates"')}</div>
    </div>`;
  ctx.openDrawer(`${cp.code} · ${cp.title}`, cp.stage ? `阶段：${cp.stage}` : '里程碑', html);
  bindDrawer();
}

function openRunDrawer(ctx, runId) {
  const esc = ctx.escapeHtml;
  const run = findRun(ctx, runId);
  if (!run) {
    ctx.showToast(`未找到实验 Run #${runId}`, 'warn');
    return;
  }
  const v = VERDICT[run.verdict] || VERDICT.pending;
  const metrics = Object.entries(run.metrics || {});
  const html = `
    <div class="ov-drawer" data-ov-drawer>
      <div class="ov-drawer-head">
        ${statusLight(ctx, v.label, v.tone)}
        <span class="ov-drawer-kv">${esc(RUN_STATUS[run.status] || run.status || '—')}</span>
        ${run.exp_group ? `<span class="ov-drawer-kv">${esc(run.exp_group)}</span>` : ''}
        ${run.seed != null ? `<span class="ov-drawer-kv">seed ${esc(run.seed)}</span>` : ''}
      </div>
      ${run.delta_summary ? `<h4 class="ov-drawer-h">相对父 Run 的改动</h4><div class="ov-nest">${esc(run.delta_summary)}</div>` : ''}
      ${run.verdict_reason ? `<h4 class="ov-drawer-h">结论说明</h4><div class="ov-nest">${esc(run.verdict_reason)}</div>` : ''}
      <h4 class="ov-drawer-h">指标</h4>
      ${
        metrics.length
          ? `<dl class="ov-metrics">${metrics.map(([k, val]) => `<div><dt>${esc(k)}</dt><dd>${esc(formatMetric(val))}</dd></div>`).join('')}</dl>`
          : '<p class="ov-calm">尚未上报指标。</p>'
      }
      ${run.notes ? `<h4 class="ov-drawer-h">备注</h4><div class="md-body ov-drawer-md">${ctx.renderMarkdown(run.notes)}</div>` : ''}
      <p class="ov-drawer-foot">${esc(run.created_by || '—')} · ${esc(ctx.formatDateTime(run.created_at))}${run.git_commit ? ` · <code>${esc(String(run.git_commit).slice(0, 12))}</code>` : ''}</p>
      <div class="ov-drawer-actions">${drawerAction(ctx, '在实验记录中打开 →', 'nav', ' data-ov-target="runs"')}</div>
    </div>`;
  ctx.openDrawer(run.name || `Run #${run.id}`, `实验 Run #${run.id}`, html);
  bindDrawer();
}

function openTaskDrawer(ctx, taskId) {
  const esc = ctx.escapeHtml;
  const task = findTask(ctx, taskId);
  if (!task) {
    ctx.showToast(`未找到任务 #${taskId}`, 'warn');
    return;
  }
  const html = `
    <div class="ov-drawer" data-ov-drawer>
      <div class="ov-drawer-head">
        ${statusLight(ctx, '待评审', 'amber')}
        ${task.priority ? `<span class="ov-drawer-kv">${esc(TASK_PRIORITY[task.priority] || task.priority)}</span>` : ''}
        ${task.assignee ? `<span class="ov-drawer-kv">负责人 @${esc(task.assignee)}</span>` : ''}
      </div>
      ${
        task.description
          ? `<div class="md-body ov-drawer-md">${ctx.renderMarkdown(task.description)}</div>`
          : '<p class="ov-calm">该任务没有填写描述。</p>'
      }
      <p class="ov-drawer-foot">更新于 ${esc(ctx.formatDateTime(task.updated_at || task.created_at))}</p>
      <div class="ov-drawer-actions">${drawerAction(ctx, '去任务板评审 →', 'nav', ' data-ov-target="tasks"')}</div>
    </div>`;
  ctx.openDrawer(task.title || `任务 #${task.id}`, `任务 #${task.id}`, html);
  bindDrawer();
}

function openCharterDrawer(ctx, idx) {
  const program = getProgram(ctx);
  if (!program) return;
  const title = program.title || 'program 项目计划';
  const subtitle = [program.version != null ? `v${program.version}` : '', program.updated_by ? `@${program.updated_by}` : '', program.updated_at ? ctx.formatDateTime(program.updated_at) : '']
    .filter(Boolean)
    .join(' · ');
  let md = program.content_md;
  let heading = title;
  if (idx != null) {
    const section = parseCharter(program.content_md).sections[idx];
    if (section) {
      md = section.md;
      heading = section.heading;
    }
  }
  const html = `
    <div class="ov-drawer" data-ov-drawer>
      <div class="md-body ov-drawer-md">${ctx.renderMarkdown(md)}</div>
      ${idx != null ? `<div class="ov-drawer-actions">${drawerAction(ctx, '阅读全文', 'charter-full')}</div>` : ''}
    </div>`;
  ctx.openDrawer(heading, idx != null ? `${title}${subtitle ? ` · ${subtitle}` : ''}` : subtitle || '项目计划', html);
  bindDrawer();
}

// ---------------------------------------------------------------------------
// 交互
// ---------------------------------------------------------------------------

function navigateTo(ctx, key) {
  const target = NAV_TARGETS[key];
  if (!target) return;
  for (const view of target.views) {
    ctx.navigate(view, target.segment ? { segment: target.segment } : undefined);
    if (ctx.isActive(view)) {
      ctx.closeDrawer();
      return;
    }
  }
  ctx.showToast('该视图暂不可用', 'warn');
}

function handleAction(el) {
  const ctx = lastCtx;
  if (!ctx) return;
  const act = el.dataset.ovAct;
  if (act === 'nav') navigateTo(ctx, el.dataset.ovTarget);
  else if (act === 'cp') openCheckpointDrawer(ctx, el.dataset.ovId);
  else if (act === 'run') openRunDrawer(ctx, el.dataset.ovId);
  else if (act === 'task') openTaskDrawer(ctx, el.dataset.ovId);
  else if (act === 'charter') openCharterDrawer(ctx, toInt(el.dataset.ovIdx));
  else if (act === 'charter-full') openCharterDrawer(ctx, null);
}

function onRootClick(event) {
  const el = event.target.closest?.('[data-ov-act]');
  if (!el || !event.currentTarget.contains(el)) return;
  handleAction(el);
}

/** 抽屉在宿主 DOM 中（不在 root 内）：每次打开后对本模块抽屉内容单独绑定，内容被替换即随之释放 */
function bindDrawer() {
  const node = document.querySelector('[data-ov-drawer]');
  if (!node || node.dataset.ovBound) return;
  node.dataset.ovBound = '1';
  node.addEventListener('click', (event) => {
    const el = event.target.closest('[data-ov-act]');
    if (el && node.contains(el)) handleAction(el);
  });
}

export const overviewView = {
  id: 'overview',
  render(root, ctx) {
    lastCtx = ctx;
    ensureProjectCache(ctx.projectSlug);
    if (!boundRoots.has(root)) {
      boundRoots.add(root);
      root.addEventListener('click', onRootClick);
    }
    maybeFetchMissing(ctx);
    root.innerHTML = renderOverview(ctx);
  },
  isDirty() {
    return false;
  },
  reset() {
    cache.slug = '';
    cache.brief = null;
    cache.briefStatus = 'idle';
    cache.program = null;
    cache.programStatus = 'idle';
    cache.animated = false;
  },
};
