/* 虚拟公司 v2 · M1 前端
 * 三栏：群聊列表 / 群聊 / 全员在场（头像墙，无下拉框）
 */
(() => {
  'use strict';

  const ICONS = {
    crown: '<path d="M12 42 L18 24 L26 34 L32 22 L38 34 L46 24 L52 42 Z"/>',
    compass: '<circle cx="32" cy="32" r="15" fill="none" stroke="currentColor" stroke-width="3"/>'
      + '<path d="M32 19 L38 32 L32 45 L26 32 Z" fill="currentColor"/>',
    note: '<rect x="18" y="14" width="28" height="36" rx="4"/>'
      + '<path d="M24 24h16M24 32h16M24 40h10" stroke="rgba(0,0,0,.35)" stroke-width="3" fill="none"/>',
    gear: '<circle cx="32" cy="32" r="9"/>'
      + '<path d="M32 10v8M32 46v8M10 32h8M46 32h8M16 16l6 6M42 42l6 6M48 16l-6 6M22 42l-6 6" stroke="currentColor" stroke-width="3"/>',
    brush: '<path d="M18 46 L40 24 L46 30 L26 52 Z"/>'
      + '<rect x="42" y="14" width="8" height="12" rx="3"/>',
    bolt: '<path d="M34 10 L20 36 H30 L28 54 L44 26 H34 Z"/>',
    search: '<circle cx="28" cy="28" r="11" fill="none" stroke="currentColor" stroke-width="3"/>'
      + '<path d="M36 36 L48 48" stroke="currentColor" stroke-width="3"/>',
  };

  const STATE_META = {
    idle: { label: '空闲中', cls: 's-idle' },
    thinking: { label: '思考中', cls: 's-thinking' },
    working: { label: '工作中', cls: 's-working' },
    in_meeting: { label: '会议中', cls: 's-meeting' },
    waiting: { label: '等你回答', cls: 's-waiting' },
    queued: { label: '排队中', cls: 's-queued' },
    blocked: { label: '卡住了', cls: 's-blocked' },
  };

  const TAG_LABELS = {
    ASK: '需拍板', ESCALATE: '升级', USER: '答复', ROUND: '轮次', RESULT: '交付',
    ACK: '回执', UNDERSTAND: '理解确认', CLARIFY: '提问', PLAN: '安排',
    ASSIGN: '派工', ACTION: '留痕', OBJECT: '异议', AGREE: '同意',
    HIRE: '招人', RECOMMEND: '推荐', ROLE_CARD: '角色卡', ONBOARD: '入职',
    PRD: '需求', HANDOFF: '交接', ACCEPTANCE: '验收标准', CONFIRM: '确认',
    ANSWER: '回答', MEETING: '评审会',
  };
  const TRACE_TAGS = new Set(['ASSIGN', 'ACTION', 'RESULT', 'ESCALATE', 'OBJECT', 'HIRE', 'ONBOARD']);
  const PENDING_TAGS = new Set(['ASK', 'CLARIFY', 'OBJECT']);
  // 「重点消息」默认视图：只留 BOSS 需要看见的内容，过程流水收进「全部消息」。
  // - BOSS 自己说的每句话；
  // - 直接发给 BOSS 的最终回复（RESULT）和需要你拍板 / 回答的消息；
  // - 招人、角色卡、入职这类组织变动（无论发给谁都要让 BOSS 看见）。
  const KEY_TO_USER_TAGS = new Set([
    'ASK', 'CLARIFY', 'ANSWER', 'HIRE', 'RECOMMEND', 'ROLE_CARD', 'ONBOARD',
    'OBJECT', 'BLOCKED', 'ACCEPTANCE', 'CHANGE',
  ]);
  const KEY_ORG_TAGS = new Set(['HIRE', 'RECOMMEND', 'ROLE_CARD', 'ONBOARD']);
  const TOOL_LABELS = {
    read: '读文件与资料', write: '写文档或代码', edit: '修改文件', glob: '按文件名查找',
    grep: '检索文件内容', pwsh: '运行命令、构建与测试', web_fetch: '抓取网页资料',
    web_search: '联网检索', read_image: '查看图片 / 截图', docx: '产出 Word 文档',
    xlsx: '产出 Excel 表格', talent_search: '检索人才池', ask_user: '向你提问确认',
    todo: '维护任务清单', schedule: '设置定时提醒 / 催办', present: '提交可查看的交付物',
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const app = {
    state: null,
    groupId: null,
    lastHash: '',
    lastStamp: null,
    timer: null,
    drawerRole: null,
    filter: 'key',
    timelineTask: null,
    pendingScanGroup: null,
    pool: null,
    taskSelected: null,
    taskScope: 'group',
    mergeToken: null,
    pendingFiles: [],
    orgTab: 'employees',
    talentSelected: null,
    gov: null,
    growth: null,
    govTab: 'documents',
    todoSelected: null,
    todoChoices: {},
  };

  function escapeHtml(text) {
    return String(text ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#39;');
  }

  function fmtTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const today = new Date();
    const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
    return d.toDateString() === today.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  function toast(text, kind = 'ok') {
    const el = $('#toast');
    if (!el) return;
    el.textContent = text;
    el.className = `toast ${kind}`;
    el.hidden = false;
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.hidden = true; }, 2600);
  }

  async function api(method, path, body, timeoutMs = 8000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetch(path, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
        signal: controller.signal,
        cache: 'no-store',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
      return data;
    } catch (err) {
      if (err.name === 'AbortError') {
        throw new Error('请求超时（8 秒）：可能是代理拦截了 127.0.0.1，或服务没起来');
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  function setConn(ok, text) {
    const el = $('#conn-status');
    if (!el) return;
    el.textContent = text;
    el.className = `conn-status ${ok ? 'ok' : 'bad'}`;
    el.title = ok ? '与本地公司服务连接正常' : text;
  }

  function activeGroup() {
    if (!app.state) return null;
    return app.state.groups.find((g) => g.id === app.groupId) || null;
  }

  function activeCard() {
    if (!app.state) return null;
    return app.state.groupCards.find((g) => g.id === app.groupId) || null;
  }

  function memberOf(role) {
    const group = activeGroup();
    return group ? group.members.find((m) => m.role === role) : null;
  }

  function orgEmployee(role) {
    return (app.state?.org?.employees || []).find((item) => item.roleId === role) || null;
  }

  // ── 头像（T-24：使用 index.html 里的自绘 SVG symbol） ────────────────────
  const AVATAR_SYMBOL = {
    user: 'av-user', cto: 'av-cto', pm: 'av-pm', 'dev-manager': 'av-pm', backend: 'av-backend',
    frontend: 'av-frontend', electrical: 'av-electrical', qa: 'av-qa',
    hr: 'av-cto', 'internet-frontend-web': 'av-frontend',
  };

  function avatarSvg(member, size = 44) {
    const card = member || {};
    const symbol = AVATAR_SYMBOL[card.role] || AVATAR_SYMBOL[card.family] || 'av-user';
    return `<svg class="avatar-svg" width="${size}" height="${size}" viewBox="0 0 64 64"
      role="img" aria-label="${escapeHtml(card.name || '')}">
      <use href="#${symbol}"></use>
    </svg>`;
  }

  // ── 数据 ────────────────────────────────────────────────────────────────
  function stateStamp(payload) {
    if (!payload || !payload.rev) return null;
    const q = payload.quota || {};
    const running = Array.isArray(q.running) ? q.running.join(',') : '';
    return `${payload.rev}|${q.used ?? ''}|${q.limit ?? ''}|${running}`;
  }

  async function refresh(force = false) {
    try {
      // 平时每 2 秒只问一次轻量心跳（约百字节）；数据没变就不拉几 MB 的全量状态。
      // 兼容旧服务：/api/pulse 不存在时自动退回原来的全量轮询。
      if (!force && app.lastStamp) {
        let pulse = null;
        try {
          pulse = await api('GET', '/api/pulse', null, 4000);
        } catch (err) {
          pulse = null;
        }
        if (pulse && stateStamp(pulse) === app.lastStamp) {
          setConn(true, `已连接 · ${new Date().toLocaleTimeString()}`);
          hideOffline();
          return;
        }
      }
      const next = await api('GET', '/api/state');
      app.lastStamp = stateStamp(next);
      const hash = JSON.stringify([
        next.activeGroupId,
        next.settings,
        next.groupCards,
        next.hires,
        next.recommend,
        next.pool && next.pool.counts,
        next.org && {
          tab: app.orgTab,
          employees: next.org.employees.map((e) => [e.roleId, e.positionId, e.status]),
          pool: next.org.pool.entries.map((e) => [
            e.entryId, e.positionId, e.status,
            e.evaluation ? [e.evaluation.probability, e.evaluation.keep] : null,
          ]),
        },
        (next.tasks || []).map((t) => [t.id, t.status, t.updatedAt]),
        (next.runs || []).map((r) => [r.id, r.state, r.status]),
        (next.teams || []).map((t) => [t.id, t.updatedAt, t.members]),
        (next.bossTodos || []).map((t) => [t.id, t.status, t.sourceSeq]),
        next.roleGrowth && {
          counts: next.roleGrowth.counts,
          pending: (next.roleGrowth.pending || []).map((p) => [p.id, p.revision, p.updatedAt]),
          profiles: Object.values(next.roleGrowth.profiles || {}).map(
            (p) => [p.roleId, p.version, (p.entries || []).length]
          ),
        },
        next.groups.map((g) => [g.id, g.messages.length, g.members.map((m) => m.state + (m.currentTask || ''))]),
      ]);
      app.state = next;
      if (next.activeGroupId && next.activeGroupId !== app.groupId) app.groupId = next.activeGroupId;
      if (!app.groupId && next.groups[0]) app.groupId = next.groups[0].id;
      if (!app.groupId && next.groupCards[0]) app.groupId = next.groupCards[0].id;
      if (force || hash !== app.lastHash) {
        app.lastHash = hash;
        render();
      }
      setConn(true, `已连接 · ${new Date().toLocaleTimeString()}`);
      hideOffline();
    } catch (err) {
      setConn(false, '未连接');
      showOffline(err.message);
      // 即使连不上，也把已知数据（或空状态）画出来，别停在「加载中…」
      render();
    }
  }

  function showOffline(message) {
    let el = $('#offline-banner');
    if (!el) {
      el = document.createElement('div');
      el.id = 'offline-banner';
      el.className = 'offline-banner';
      document.body.appendChild(el);
    }
    el.innerHTML = `
      <span>连不上公司服务：${escapeHtml(message)}</span>
      <span class="offline-actions">
        <button type="button" class="btn btn-mini btn-ghost" id="btn-retry">重试</button>
        <code>python output/virtual-company/app/server.py --port 8850</code>
      </span>`;
    el.hidden = false;
    $('#btn-retry')?.addEventListener('click', () => refresh(true));
  }

  function hideOffline() {
    const el = $('#offline-banner');
    if (el) el.hidden = true;
  }

  // 左上角是「我」：用当前群的 user 成员画头像，没群/没 BOSS 就留空不显示
  function renderBossAvatar() {
    const button = $('#boss-avatar');
    if (!button) return;
    const group = activeGroup();
    const boss = group ? group.members.find((m) => m.role === 'user') : null;
    if (!boss) {
      button.hidden = true;
      button.innerHTML = '';
      return;
    }
    button.hidden = false;
    button.innerHTML = avatarSvg(boss, 34);
  }

  function openBossTodos() {
    return (app.state?.bossTodos || []).filter((item) => item.status === 'open');
  }

  function renderBossTodos() {
    const count = openBossTodos().length;
    const badge = $('#boss-todo-count');
    const bell = $('#btn-boss-todos');
    if (badge) {
      badge.textContent = count > 99 ? '99+' : String(count);
      badge.hidden = count === 0;
    }
    if (bell) {
      bell.setAttribute('aria-label', count ? `我的待办，${count} 条待处理` : '我的待办');
      bell.title = count ? `我的待办（${count}）` : '我的待办';
    }
    const modal = $('#todo-modal');
    if (modal && !modal.hidden) renderTodos();
  }

  function openTodos() {
    const modal = $('#todo-modal');
    if (!modal) return;
    modal.hidden = false;
    const rows = openBossTodos();
    if (!rows.some((item) => item.id === app.todoSelected)) {
      app.todoSelected = rows[0]?.id || null;
    }
    renderTodos();
  }

  function closeTodos() {
    const modal = $('#todo-modal');
    if (modal) modal.hidden = true;
    const input = $('#todo-reply-input');
    if (input) input.value = '';
    app.todoSelected = null;
  }

  function renderTodos() {
    const rows = openBossTodos();
    const list = $('#todo-list');
    const detail = $('#todo-detail');
    const count = $('#todo-count');
    const input = $('#todo-reply-input');
    const send = $('#btn-todo-send');
    if (!list || !detail) return;
    if (count) count.textContent = rows.length ? `${rows.length} 条待办 · 点击一条查看详情` : '暂无待办';
    if (!rows.length) {
      app.todoSelected = null;
      list.innerHTML = '<p class="muted">现在没有需要你拍板的事项。</p>';
      detail.innerHTML = '<p class="muted">有需要你决定的事项时，会出现在这里。</p>';
      if (input) { input.disabled = true; input.value = ''; }
      if (send) send.disabled = true;
      return;
    }
    if (!rows.some((item) => item.id === app.todoSelected)) {
      app.todoSelected = rows[0].id;
    }
    list.innerHTML = rows.map((item) => `
      <button type="button" class="todo-item${item.id === app.todoSelected ? ' selected' : ''}" data-todo="${escapeHtml(item.id)}">
        <span class="todo-item-title">${escapeHtml(item.groupTitle || item.title || '待办')}</span>
        <span class="todo-item-summary">${escapeHtml(item.summary || item.detail || '')}</span>
      </button>`).join('');
    const selected = rows.find((item) => item.id === app.todoSelected) || rows[0];
    const options = selected.options || [];
    const choices = app.todoChoices[selected.id] || [];
    const optionType = selected.selection === 'multi' ? 'checkbox' : 'radio';
    const optionsHtml = options.length
      ? `<div class="todo-options-head"><span class="todo-choice-mode">${selected.selection === 'multi' ? '多选' : '单选'}</span><span class="muted">${selected.selection === 'multi' ? '可选择多项' : '只能选择一项'}</span></div>
         <div class="todo-options">
           ${options.map((option) => `
             <label class="todo-option">
               <input type="${optionType}" name="todo-option-${escapeHtml(selected.id)}" value="${escapeHtml(option.id)}" ${choices.includes(option.id) ? 'checked' : ''}>
               <span>${escapeHtml(option.label || '')}</span>
             </label>`).join('')}
         </div>`
      : '';
    detail.innerHTML = `
      <div class="todo-detail-title">${escapeHtml(selected.title || '需要你拍板')}</div>
      <div class="todo-detail-meta">${escapeHtml(selected.groupTitle || '')} · ${escapeHtml(fmtTime(selected.updatedAt || selected.createdAt))}</div>
      ${optionsHtml}
      <pre class="todo-detail-text">${escapeHtml(selected.detail || selected.summary || '')}</pre>`;
    if (input) input.disabled = false;
    if (send) send.disabled = false;
  }

  async function sendTodoReply() {
    const todoId = app.todoSelected;
    const input = $('#todo-reply-input');
    const send = $('#btn-todo-send');
    const selected = [...new Set(app.todoChoices[todoId] || [])];
    const text = (input?.value || '').trim();
    if (!todoId) { toast('先点击一条待办', 'warn'); return; }
    if (!selected.length && !text) {
      toast('请选择至少一个选项，或填写其他想法', 'warn');
      input?.focus();
      return;
    }
    if (send) send.disabled = true;
    try {
      const res = await api('POST', '/api/todos/reply', {
        id: todoId, selected, otherText: text,
      });
      if (input) input.value = '';
      delete app.todoChoices[todoId];
      toast('答复已发送到群里，并已通知 CTO');
      app.todoSelected = (res.todos || [])[0]?.id || null;
      await refresh(true);
      renderTodos();
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      if (send) send.disabled = !app.todoSelected;
    }
  }

  // 760px 顶部头像条（效果图）：一排头像 + 名字，点开即抽屉
  function renderMemberStrip() {
    const strip = $('#member-strip');
    const group = activeGroup();
    if (!strip) return;
    strip.innerHTML = '';
    if (!group) return;
    const order = ['user', 'cto', 'pm', 'dev-manager', 'backend', 'frontend', 'electrical', 'qa'];
    const rank = (role) => {
      const index = order.indexOf(role);
      return index < 0 ? 50 : index;
    };
    // 内置 7 人按固定顺序在前；其余成员（如 hired 的 UI 设计师）按现有顺序追加
    const members = [...group.members].sort(
      (a, b) => rank(a.role) - rank(b.role) || String(a.role).localeCompare(String(b.role))
    );
    for (const member of members) {
      const state = STATE_META[member.state] || STATE_META.idle;
      const item = document.createElement('button');
      item.type = 'button';
      item.className = `strip-item ${state.cls}`;
      item.dataset.role = member.role;
      item.setAttribute('aria-label', `${member.name}：打开资料`);
      item.innerHTML = `
        <span class="strip-avatar">${avatarSvg(member, 36)}<span class="state-dot"></span></span>
        <b>${escapeHtml(member.name)}</b>
      `;
      item.addEventListener('click', () => openDrawer(member.role));
      strip.appendChild(item);
    }
  }

  function render() {
    if (!app.state) {
      renderShell();
      return;
    }
    renderGroups();
    renderHeader();
    renderCtoSteps();
    renderMessages();
    renderTeam();
    renderOrg();
    if ($('#talent-overlay') && !$('#talent-overlay').hidden) {
      fillTalentFilters();
      renderTalent();
      if (app.talentSelected) renderTalentDetail(app.talentSelected);
    }
    renderHireBar();
    renderTaskBoard();
    if ($('#governance-overlay') && !$('#governance-overlay').hidden) renderGovernance();
    renderBossAvatar();
    renderBossTodos();
    renderMemberStrip();
    renderQueue();
  }

  // ── 排队面板（M3.1） ───────────────────────────────────────────────────
  const PRIORITY_LABELS = { 0: 'P0', 1: 'P1', 2: 'P2', 3: 'P3' };

  function renderQueue() {
    const list = $('#queue-list');
    const count = $('#queue-count');
    const button = $('#btn-pause');
    if (!list || !app.state) return;
    const queue = app.state.queue || [];
    const paused = Boolean(app.state.paused);
    if (count) count.textContent = String(queue.length);
    if (button) {
      button.textContent = paused ? '继续' : '暂停';
      button.classList.toggle('btn-warn', paused);
    }
    if (!queue.length) {
      list.innerHTML = `<p class="muted queue-empty">${paused ? '调度已暂停' : '没有排队任务'}</p>`;
      return;
    }
    list.innerHTML = '';
    for (const item of queue.slice(0, 8)) {
      const member = (activeGroup() || { members: [] }).members.find((m) => m.role === item.role);
      const roleName = member ? member.name : item.role;
      const text = (item.payload.text || item.payload.instruction || '').replace(/\n/g, ' ').slice(0, 42);
      const row = document.createElement('div');
      row.className = 'queue-item';
      row.innerHTML = `
        <span class="queue-role">${escapeHtml(roleName)}</span>
        <span class="queue-prio">${PRIORITY_LABELS[item.priority] || 'P2'}</span>
        <span class="queue-text" title="${escapeHtml(text)}">${escapeHtml(text)}</span>
        <button type="button" class="queue-btn" data-action="bump" title="提到队首">催</button>
        <button type="button" class="queue-btn" data-action="cancel" title="取消">×</button>
      `;
      row.querySelectorAll('.queue-btn').forEach((btn) => {
        btn.addEventListener('click', async (event) => {
          event.stopPropagation();
          try {
            await api('PATCH', '/api/queue', { action: btn.dataset.action, itemId: item.id });
            toast(btn.dataset.action === 'bump' ? '已提到队首' : '已取消');
            await refresh(true);
          } catch (err) { toast(err.message, 'error'); }
        });
      });
      list.appendChild(row);
    }
  }

  // ── CTO 工作步骤条：理解 → 确认 → 安排 → 交付 ──────────────────────────
  function renderCtoSteps() {
    const strip = $('#cto-steps');
    const group = activeGroup();
    if (!strip) return;
    if (!group) { strip.hidden = true; return; }
    let lastUser = -1;
    group.messages.forEach((m, i) => { if (m.from === 'user') lastUser = i; });
    if (lastUser < 0) { strip.hidden = true; return; }
    const ctoAfter = group.messages.slice(lastUser + 1).filter((m) => m.from === 'cto');
    const stages = [
      { tag: 'UNDERSTAND', label: '理解' },
      { tag: 'CLARIFY', label: '确认' },
      { tag: 'PLAN', label: '安排' },
      { tag: 'RESULT', label: '交付' },
    ].map((s) => ({ ...s, done: ctoAfter.some((m) => m.tag === s.tag) }));
    const lastDone = stages.reduce((acc, s, i) => (s.done ? i : acc), -1);
    const allDone = stages.every((s) => s.done);
    const active = allDone ? -1 : Math.min(stages.length - 1, lastDone + 1);
    strip.hidden = false;
    strip.innerHTML = stages
      .map((s, i) => {
        const skipped = !s.done && i < lastDone;
        return `<span class="step${s.done ? ' done' : ''}${i === active ? ' active' : ''}${skipped ? ' skipped' : ''}"><b>${i + 1}</b>${s.label}</span>`;
      })
      .join('<span class="step-arrow">→</span>')
      + `<span class="step-note muted">${allDone ? '本轮已交付；你继续提，我重新走一遍' : `CTO 正在第 ${active + 1} 步：${stages[active].label}`}</span>`;
  }

  function renderShell() {
    const list = $('#message-list');
    if (list) {
      list.innerHTML = `<div class="empty-state">
        <p>还没有连上公司服务。</p>
        <p>确认本地服务已启动（端口 8850），然后点顶部横幅的「重试」。</p>
      </div>`;
    }
    const grid = $('#team-grid');
    if (grid) grid.innerHTML = '';
    const title = $('#chat-title');
    if (title) title.textContent = '等待连接…';
    const sub = $('#chat-subtitle');
    if (sub) sub.textContent = '服务未就绪';
  }

  // ── 渲染：群聊列表 ──────────────────────────────────────────────────────
  function renderGroups() {
    const list = $('#group-list');
    if (!list || !app.state) return;
    list.innerHTML = '';
    for (const card of app.state.groupCards) {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = `group-item${card.id === app.groupId ? ' active' : ''}${card.status === 'closed' ? ' closed' : ''}`;
      item.dataset.groupId = card.id;
      const last = card.lastMessage
        ? `${card.lastMessage.from === 'user' ? '你' : card.lastMessage.from.toUpperCase()}：${card.lastMessage.text}`
        : '还没人说话';
      const members = card.members || [];
      const working = members.filter((m) => ['working', 'thinking'].includes(m.state)).length;
      const isHr = card.kind === 'hr';
      item.innerHTML = `
        <span class="group-avatar">${isHr ? '招' : (card.kind === 'temp' ? '临' : '群')}</span>
        <span class="group-body">
          <span class="group-title">${escapeHtml(card.title)}${isHr ? '<span class="kind-badge">人才</span>' : ''}${card.kind === 'temp' ? '<span class="kind-badge">临时</span>' : ''}${card.status === 'closed' ? '<span class="kind-badge closed">已归档</span>' : ''}</span>
          <span class="group-ws">${escapeHtml((card.workspace || '').split('\\').pop() || card.workspace || '未绑定')}</span>
          <span class="group-last">${escapeHtml(last)}</span>
        </span>
        ${working ? `<span class="group-busy" title="${working} 人在忙">${working}</span>` : ''}
      `;
      item.addEventListener('click', () => switchGroup(card.id));
      list.appendChild(item);
    }
  }

  async function switchGroup(groupId) {
    if (!groupId || groupId === app.groupId) return;
    app.groupId = groupId;
    try { await api('POST', '/api/active', { groupId }); } catch { /* 本地也切 */ }
    render();
    refresh(true);
  }

  // ── 渲染：头部 ──────────────────────────────────────────────────────────
  function renderHeader() {
    const card = activeCard();
    if (!card) {
      $('#chat-title').textContent = '还没有群聊';
      $('#chat-subtitle').textContent = '点右上「+ 建群」，绑定一个工作区，七个人就会进群';
      return;
    }
    const closed = card.status === 'closed';
    $('#chat-title').textContent = card.title + (closed ? '（已归档）' : '');
    const ws = card.workspace || '未绑定工作区';
    const members = card.members || [];
    const busy = members.filter((m) => ['thinking', 'working', 'in_meeting'].includes(m.state)).length;
    const kindLabel = card.kind === 'temp' ? '临时群' : (card.kind === 'hr' ? '人才中心' : '项目群');
    const lifecycle = card.kind === 'project' && card.lifecycle
      ? (LIFECYCLE_META[card.lifecycle] || card.lifecycle) : '';
    const stage = card.stage ? `阶段：${STAGE_LABELS[card.stage] || card.stage}` : '';
    const parts = [kindLabel, lifecycle, stage, `${members.length} 人`];
    if (busy) parts.push(`${busy} 人在忙`);
    const subtitle = $('#chat-subtitle');
    subtitle.textContent = parts.filter(Boolean).join(' · ');
    subtitle.title = `工作区：${ws}`;
    const hint = $('#composer-hint');
    if (hint) {
      hint.textContent = card.kind === 'hr'
        ? '说清楚缺什么人、要解决什么问题：HR 先搜人才池，有合适的就推荐，没有才出角色卡等你批。'
        : '说清楚你要什么就行——不用 @ 任何人，协调人会接单、必要时问你问题、再把任务派给对应部门。';
    }
    const toggle = $('#btn-toggle-status');
    if (toggle) {
      toggle.textContent = closed ? '重开群聊' : '归档';
      toggle.dataset.status = closed ? 'closed' : 'active';
      toggle.hidden = card.kind === 'hr';
    }
    const rescan = $('#btn-rescan');
    if (rescan) rescan.hidden = card.kind === 'hr';
  }

  // ── 渲染：消息 ──────────────────────────────────────────────────────────
  function isKeyMessage(message) {
    if (message.from === 'user') return true;
    if (message.to === 'user') {
      if (message.tag === 'RESULT') return true;
      if (message.tag && KEY_TO_USER_TAGS.has(message.tag)) return true;
      return false;
    }
    return Boolean(message.tag && KEY_ORG_TAGS.has(message.tag));
  }

  function isPendingForBoss(message) {
    return message.from !== 'user' && message.to === 'user' && PENDING_TAGS.has(message.tag);
  }

  function matchesMessageFilter(message) {
    if (app.filter === 'all') return true;
    if (app.filter === 'trace') return TRACE_TAGS.has(message.tag);
    if (app.filter === 'pending') return isPendingForBoss(message);
    return isKeyMessage(message);
  }

  function renderMessages() {
    const list = $('#message-list');
    const group = activeGroup();
    if (!list) return;
    if (!group) {
      list.innerHTML = `<div class="empty-state">
        <p>公司里还没有群聊。</p>
        <p>点右上「+ 建群」，选一个工作区文件夹，七名成员会自动进群。</p>
      </div>`;
      return;
    }
    if (!['all', 'key', 'trace', 'pending'].includes(app.filter)) app.filter = 'key';
    const viewKey = `${group.id}:${app.filter}`;
    const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 80 || !list.dataset.viewKey;
    const prevTop = list.scrollTop;
    const sameGroup = list.dataset.viewKey === viewKey;
    list.innerHTML = '';
    list.dataset.groupId = group.id;
    list.dataset.viewKey = viewKey;

    if (!group.messages.length) {
      const isHr = group.kind === 'hr';
      list.innerHTML = `<div class="empty-state">
        <p>${isHr ? '人才中心已就绪：这里只谈招人。' : `办公室已就绪：这里是「${escapeHtml(group.title)}」。`}</p>
        <p>${isHr
          ? '说一句「我要个懂 Modbus 的后端」就行：HR 先搜人才池，有 70 分以上就推荐，没有才出角色卡等你批。'
          : '说一句话就行——CTO 会接单，问你两三个关键问题，再把任务派给对应部门。'}</p>
      </div>`;
      return;
    }

    let shown = 0;
    for (const message of group.messages) {
      if (!matchesMessageFilter(message)) continue;
      shown += 1;
      list.appendChild(messageRow(message, group));
    }
    const hidden = group.messages.length - shown;
    if (app.filter !== 'all' && hidden > 0) {
      const note = document.createElement('div');
      note.className = 'filter-note';
      note.innerHTML = `<span>${app.filter === 'key'
        ? `已折叠 ${hidden} 条过程记录，只显示需要你知道的消息`
        : `另外 ${hidden} 条消息已收起`}</span>
        <button type="button" class="link-btn" data-show-all>查看全部消息</button>`;
      list.prepend(note);
    }
    if (app.filter !== 'all' && shown === 0) {
      const tips = {
        pending: ['现在没有等你回应的消息。', '切到「重点消息」看进展，或点上面的「查看全部消息」。'],
        trace: ['还没有关键动作留痕。', '派工、留痕、交付、升级会出现在这里。'],
        key: ['暂时没有需要你关注的新消息。', '过程记录还在后台继续，点「查看全部消息」可以看全过程。'],
      }[app.filter] || ['当前筛选下没有消息。', '切回「全部消息」看完整对话。'];
      list.insertAdjacentHTML('beforeend',
        `<div class="empty-state"><p>${tips[0]}</p><p>${tips[1]}</p></div>`);
      list.scrollTop = list.scrollHeight;
      return;
    }
    list.scrollTop = sameGroup ? (stick ? list.scrollHeight : prevTop) : list.scrollHeight;
  }

  function messageRow(message, group) {
    const mine = message.from === 'user';
    const member = group.members.find((m) => m.role === message.from) || {
      name: message.from, color: '#999', icon: 'crown', quote: '',
    };
    const toMember = message.to
      ? group.members.find((m) => m.role === message.to) || { name: message.to }
      : null;
    const target = toMember ? `<span class="msg-target">→ @${escapeHtml(toMember.name)}</span>` : '';
    const assigned = message.assignedTo
      ? `<span class="msg-assigned">已转给 ${escapeHtml((group.members.find((m) => m.role === message.assignedTo) || {}).name || 'CTO')}</span>`
      : '';
    const systemChip = message.system
      ? '<span class="msg-system" title="由编排器按汇报链代写/代发，不是该角色会话原文">编排器代发</span>'
      : '';
    const tag = message.tag
      ? `<span class="msg-tag tag-${message.tag.toLowerCase()}">${TAG_LABELS[message.tag] || message.tag}</span>`
      : '';
    const viaTip = message.via ? escapeHtml(`来自该角色自己的 DSH 会话：${message.via}`) : '';
    const messageTask = message.task ? taskByMessageId(message.task) : null;
    const taskChip = message.task
      ? `<button type="button" class="task-chip" data-task="${escapeHtml(message.task)}" title="看这个任务的时间线">${escapeHtml(localizeTaskRefs(messageTask ? taskDisplayName(messageTask) : '任务记录'))}</button>`
      : '';
    const attachHtml = (message.attachments || []).map((item) => {
      const url = escapeHtml(item.url || `/api/attachments/${item.id}`);
      const name = escapeHtml(item.name || '附件');
      if (item.kind === 'image') {
        return `<a href="${url}" target="_blank" rel="noopener"><img class="msg-attach-img" src="${url}" alt="${name}" /></a>`;
      }
      return `<a class="msg-attach-doc" href="${url}" target="_blank" rel="noopener">📄 ${name}
        <span class="muted">· ${formatSize(item.size || 0)}</span></a>`;
    }).join('');
    const textHtml = message.text
      ? `<div class="msg-text">${escapeHtml(localizeTaskRefs(message.text)).replace(/\n/g, '<br>')}</div>` : '';
    const row = document.createElement('div');
    row.className = `msg${mine ? ' mine' : ''}`;
    row.dataset.seq = message.seq;
    row.dataset.from = message.from;
    row.innerHTML = `
      <div class="msg-avatar">${mine ? '' : avatarSvg(member, 34)}</div>
      <div class="msg-main">
        <div class="msg-name">${escapeHtml(member.name || message.from)}${target}${assigned}${systemChip}<span class="msg-time"${viaTip ? ` title="${viaTip}"` : ''}>${fmtTime(message.ts)}</span>${taskChip}</div>
        <div class="msg-bubble" style="${mine ? '' : `border-left:3px solid ${member.color || '#ccc'}`}">
          ${textHtml}
          ${attachHtml ? `<div class="msg-attachments">${attachHtml}</div>` : ''}
          ${tag}
        </div>
      </div>
    `;
    if (message.from !== 'user') {
      row.querySelector('.msg-avatar').addEventListener('click', () => openDrawer(message.from));
    }
    return row;
  }

  // ── 渲染：全员在场 ──────────────────────────────────────────────────────
  // ── 渲染：全员在场（T-24 效果图：头像 + 名字 + 职位 + 状态词） ──────────
  const SHORT_STATE = {
    idle: '空闲', thinking: '思考中', working: '进行中', in_meeting: '会议中',
    waiting: '等待', queued: '排队中', blocked: '阻塞',
  };

  function renderTeam() {
    const grid = $('#team-grid');
    const group = activeGroup();
    if (!grid || !group) return;
    grid.innerHTML = '';
    // 效果图口径：BOSS 也列进成员名单，7 人按角色顺序排
    const order = ['user', 'cto', 'pm', 'dev-manager', 'backend', 'frontend', 'electrical', 'qa'];
    const rank = (role) => {
      const index = order.indexOf(role);
      return index < 0 ? 50 : index;
    };
    // 内置 7 人按固定顺序在前；其余成员（如 hired 的 UI 设计师）按现有顺序追加
    const members = [...group.members].sort(
      (a, b) => rank(a.role) - rank(b.role) || String(a.role).localeCompare(String(b.role))
    );
    const caption = $('#roster-caption');
    if (caption) {
      caption.textContent = `${members.length} 人在群 · 状态与岗位实时同步`;
    }
    for (const member of members) {
      const state = STATE_META[member.state] || STATE_META.idle;
      const orgEmp = orgEmployee(member.role);
      const positionText = orgEmp
        ? `${orgEmp.positionName}${orgEmp.departmentName ? ` · ${orgEmp.departmentName}` : ''}`
        : (member.title || '');
      const card = document.createElement('button');
      card.type = 'button';
      card.className = `member-row ${state.cls}`;
      card.dataset.role = member.role;
      const busy = member.state === 'working' || member.state === 'thinking';
      const maxSteps = member.maxSteps || 14;
      const stepPct = member.step ? Math.min(100, Math.round((member.step / maxSteps) * 100)) : 0;
      card.innerHTML = `
        <span class="member-avatar">${avatarSvg(member, 44)}<span class="state-dot"></span></span>
        <span class="member-info">
          <b class="member-name">${escapeHtml(member.name)}</b>
          <small class="member-title">${escapeHtml(positionText)}</small>
          ${busy && member.step ? `<span class="member-bar"><i style="width:${stepPct}%"></i></span>` : ''}
        </span>
        <span class="member-status">${SHORT_STATE[member.state] || '空闲'}</span>
      `;
      card.addEventListener('click', () => openDrawer(member.role));
      grid.appendChild(card);
    }
    const quota = $('#team-quota');
    if (quota) {
      const q = app.state.quota;
      if (q) {
        const tail = q.resetIn ? ` · ${q.resetIn}s 后回满` : '';
        quota.textContent = `额度 ${q.used}/${q.limit}${tail} · ${q.running.length} 个在跑`;
        quota.title = '只统计免费模型（JAI-WORK）的请求；付费模型不占额度，安全水位低于 provider 上限';
      } else if (app.state.settings) {
        quota.textContent = `额度 0/${app.state.settings.quotaSafety}`;
      }
    }
  }

  // ── M4：人才池 / 招聘 ──────────────────────────────────────────────────
  const INDUSTRY_META = {
    internet: { label: '互联网', color: '#2D7FF9' },
    iot: { label: '物联网', color: '#14B8A6' },
    electrical: { label: '电气', color: '#EB5757' },
    manufacturing: { label: '制造', color: '#8A6D3B' },
    general: { label: '通用', color: '#6B7280' },
  };

  function poolRole(roleId) {
    return (app.state?.pool?.roles || []).find((r) => r.roleId === roleId) || null;
  }

  function projectGroups() {
    return (app.state?.groups || []).filter((g) => g.kind !== 'hr');
  }

  function withAvatar(card) {
    return {
      ...card,
      color: card.color || (INDUSTRY_META[card.industry] || {}).color || '#6B7280',
      icon: card.icon || 'gear',
    };
  }

  function renderHireBar() {
    const bar = $('#hire-bar');
    if (!bar) return;
    const group = activeGroup();
    if (!group || group.kind !== 'hr' || !app.state) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    const hires = (app.state.hires || []).filter((h) => h.groupId === group.id);
    const pending = [...hires].reverse().find((h) => h.state === 'pending');
    const approved = [...hires].reverse().find((h) => h.state === 'approved');
    const rec = app.state.recommend && app.state.recommend.groupId === group.id ? app.state.recommend : null;
    if (!pending && !rec && !approved) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    const targets = projectGroups();
    const options = targets.map((g) => `<option value="${g.id}">${escapeHtml(g.title)}</option>`).join('');
    const select = targets.length
      ? `<select id="hire-target" aria-label="入职到哪个项目群">${options}</select>`
      : '<span class="muted">先建一个项目群，才能拉人</span>';
    bar.hidden = false;

    if (rec) {
      const role = poolRole(rec.roleId);
      bar.innerHTML = `
        <span class="hire-badge">推荐</span>
        <span class="hire-name">${escapeHtml(role ? role.name : rec.roleId)}</span>
        <span>匹配度 ${Number(rec.score) || 0} 分</span>
        ${select}
        <button type="button" id="btn-hire-accept" class="btn btn-mini btn-primary">就用他</button>
        <button type="button" id="btn-hire-again" class="btn btn-mini btn-ghost">换一个</button>`;
      $('#btn-hire-accept')?.addEventListener('click', acceptRecommendation);
      $('#btn-hire-again')?.addEventListener('click', () => {
        $('#composer-input')?.focus();
        toast('直接说新要求，HR 会重新检索（不会造人）', 'warn');
      });
      return;
    }

    if (pending) {
      const card = pending.card || {};
      bar.innerHTML = `
        <span class="hire-badge">待批</span>
        <span class="hire-name">${escapeHtml(card.name || '角色卡')}</span>
        <code class="talent-id">${escapeHtml(card.id || '')}</code>
        <span>${escapeHtml(card.industry || '')}/${escapeHtml(card.family || '')}/${escapeHtml(card.specialty || '')}</span>
        ${select}
        <button type="button" id="btn-hire-approve" class="btn btn-mini btn-primary">批准入职</button>
        <button type="button" id="btn-hire-reject" class="btn btn-mini btn-ghost">拒绝</button>`;
      $('#btn-hire-approve')?.addEventListener('click', () => decideHire(true));
      $('#btn-hire-reject')?.addEventListener('click', () => decideHire(false));
      return;
    }

    const card = approved.card || {};
    bar.innerHTML = `
      <span class="hire-badge ok">已入职</span>
      <span class="hire-name">${escapeHtml(card.name || '')}</span>
      <span>${escapeHtml(card.industry || '')}/${escapeHtml(card.family || '')}/${escapeHtml(card.specialty || '')}</span>
      <button type="button" id="btn-hire-retire" class="btn btn-mini btn-ghost">停用</button>`;
    $('#btn-hire-retire')?.addEventListener('click', () => setRoleActive(card.id, false));
  }

  async function acceptRecommendation() {
    const rec = app.state && app.state.recommend;
    const target = $('#hire-target')?.value;
    if (!rec) return;
    if (!target) { toast('先建一个项目群，才能把人拉进去', 'warn'); return; }
    try {
      await api('POST', '/api/hire/accept', { roleId: rec.roleId, targetGroupId: target });
      toast('已入职：CTO 会派人给他第一个任务');
      await refresh(true);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function decideHire(approve) {
    const hires = (app.state?.hires || []).filter((h) => h.groupId === app.groupId);
    const pending = [...hires].reverse().find((h) => h.state === 'pending');
    if (!pending) return;
    const target = $('#hire-target')?.value;
    try {
      await api('POST', '/api/hire/approve', {
        hireId: pending.id, approve, targetGroupId: target || undefined,
      });
      toast(approve ? '已批准入职' : '已拒绝，招聘记录留档');
      await refresh(true);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function setRoleActive(roleId, active) {
    if (!roleId) return;
    try {
      await api('PATCH', '/api/roles/status', { roleId, active });
      toast(active ? '已恢复' : '已停用：不占招聘额度，历史记录保留');
      await refresh(true);
      if (app.pool && $('#talent-overlay') && !$('#talent-overlay').hidden) {
        app.pool = await api('GET', '/api/pool');
        renderTalent();
      }
    } catch (err) { toast(err.message, 'error'); }
  }

  async function openTalent() {
    const overlay = $('#talent-overlay');
    if (!overlay) return;
    overlay.hidden = false;
    app.talentSelected = null;
    fillTalentFilters();
    renderTalent();
  }

  function closeTalent() {
    const overlay = $('#talent-overlay');
    if (overlay) overlay.hidden = true;
  }

  function fillTalentFilters() {
    const tax = app.state?.taxonomy || {};
    const industry = $('#talent-industry');
    if (industry) {
      const current = industry.value;
      const keys = new Set(Object.keys(tax.industries || {}));
      for (const entry of (app.state?.org?.pool?.entries || [])) {
        if (entry.industry) keys.add(entry.industry);
      }
      industry.innerHTML = '<option value="">全部行业</option>'
        + [...keys].map((key) => `<option value="${escapeHtml(key)}">${escapeHtml(industryLabel(key))}</option>`).join('');
      industry.value = [...industry.options].some((opt) => opt.value === current) ? current : '';
    }
    const position = $('#talent-position');
    if (position) {
      const current = position.value;
      const positions = app.state?.org?.positions || [];
      position.innerHTML = '<option value="">全部岗位</option>'
        + positions.map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}</option>`).join('');
      position.value = [...position.options].some((opt) => opt.value === current) ? current : '';
    }
  }

  function industryLabel(key) {
    return app.state?.taxonomy?.industries?.[key]
      || (INDUSTRY_META[key] || {}).label
      || key || '—';
  }

  function orgData() {
    return app.state?.org || {
      positions: [], departments: [], employees: [], leftEmployees: [], candidates: [],
      pool: { entries: [], counts: {} }, statusLabels: {},
    };
  }

  function poolStatusLabel(status) {
    return orgData().statusLabels?.[status] || ({
      active: '在岗', left: '已离职', candidate: '招聘未通过',
    }[status] || status || '—');
  }

  function renderTalent() {
    const grid = $('#talent-grid');
    if (!grid) return;
    const rows = (orgData().pool.entries || []).filter((role) => {
      const query = ($('#talent-search')?.value || '').trim().toLowerCase();
      if ($('#talent-industry')?.value && role.industry !== $('#talent-industry').value) return false;
      if ($('#talent-position')?.value && role.positionId !== $('#talent-position').value) return false;
      if ($('#talent-status')?.value && role.status !== $('#talent-status').value) return false;
      if (!query) return true;
      const haystack = [role.name, role.roleId, role.industry, role.family, role.specialty,
        role.positionName, ...(role.skills || []), ...(role.duties || [])].join(' ').toLowerCase();
      return haystack.includes(query);
    });
    const counts = orgData().pool.counts || {};
    const head = $('#talent-detail');
    if (head && !app.talentSelected) {
      head.innerHTML = `<p class="muted">HR 档案管理：在岗 ${counts.employees || 0} 人 · 已离职 ${counts.left || 0} 人 · 招聘未通过 ${counts.candidates || 0} 人。点一个头像查看档案。</p>`;
    }
    if (!rows.length) {
      grid.innerHTML = '<p class="muted">没有匹配的档案。换个筛选试试。</p>';
      return;
    }
    grid.innerHTML = rows.map((role) => {
      const status = role.status;
      const evalInfo = role.evaluation
        ? ` · 评估 ${role.evaluation.probability}%${role.evaluation.keep ? ' 保留' : ' 不保留'}`
        : '';
      const tags = `<span class="talent-tag">${escapeHtml(poolStatusLabel(status))}</span>`
        + `${role.origin === 'hired' ? '<span class="talent-tag">招聘</span>' : ''}`;
      return `<button type="button" class="member-card talent-item${status !== 'active' ? ' retired' : ''}"
        data-entry="${escapeHtml(role.entryId)}">
        <div class="member-avatar">${avatarSvg(withAvatar(role), 52)}<span class="state-dot"></span></div>
        <span class="member-name">${escapeHtml(role.name)}${tags}</span>
        <span class="member-state">${escapeHtml(industryLabel(role.industry))} · ${escapeHtml(role.positionName || '—')}</span>
        <span class="member-task">${escapeHtml(status === 'candidate' ? '招聘未通过' : status === 'left' ? `已离职${evalInfo}` : `在 ${role.departmentName || '—'}`)}</span>
      </button>`;
    }).join('');
    $$('.talent-item', grid).forEach((el) => {
      el.addEventListener('click', () => {
        app.talentSelected = el.dataset.entry;
        renderTalentDetail(el.dataset.entry);
      });
    });
  }

  function renderTalentDetail(entryId) {
    const detail = $('#talent-detail');
    if (!detail) return;
    const role = (orgData().pool.entries || []).find((entry) => entry.entryId === entryId);
    if (!role) { detail.innerHTML = '<p class="muted">找不到这个角色。</p>'; return; }
    const can = (role.can || []).map((c) => `<li class="rule-can">✓ ${escapeHtml(c)}</li>`).join('');
    const cannot = (role.cannot || []).map((c) => `<li class="rule-cannot">✗ ${escapeHtml(c)}</li>`).join('');
    const evaluation = role.evaluation || null;
    let archive = '';
    if (role.status === 'left') {
      const current = evaluation ? `本次评估：<b>${escapeHtml(evaluation.probability)}%</b> → `
        + `${evaluation.keep ? '<b>保留在人才池</b>' : '<b>不保留（可删除）</b>'}`
        + `${evaluation.note ? `；备注：${escapeHtml(evaluation.note)}` : ''}` : 'HR 尚未评估。';
      archive = `
        <h4>HR 使用概率评估</h4>
        <p class="muted">${current}</p>
        <label class="org-field-label" for="pool-probability">未来项目使用概率（0-100%）</label>
        <input type="number" id="pool-probability" class="field-input" min="0" max="100"
          value="${evaluation ? escapeHtml(evaluation.probability) : 70}" />
        <textarea id="pool-note" class="field-input org-note" rows="2"
          placeholder="评估理由 / 可能用到的项目">${evaluation ? escapeHtml(evaluation.note || '') : ''}</textarea>
        <div class="org-actions">
          <button type="button" class="btn btn-mini btn-primary" id="btn-pool-evaluate">保存 HR 评估</button>
          ${evaluation && !evaluation.keep
            ? '<button type="button" class="btn btn-mini btn-danger" id="btn-pool-delete">从人才池删除</button>' : ''}
        </div>`;
    } else if (role.status === 'candidate') {
      archive = `<h4>档案来源</h4><p>招聘未通过的角色卡（${escapeHtml(role.hireId || '—')}）</p>
        <p class="muted">${escapeHtml(role.hireNote || '招聘记录留档；HR 可按行业 / 岗位筛选管理。')}</p>`;
    } else {
      archive = `<h4>在岗员工</h4><p class="muted">岗位任命与裁员由 BOSS 在「员工」界面操作。</p>`;
    }
    detail.innerHTML = `
      <h3 class="drawer-name">${escapeHtml(role.name)}</h3>
      <p class="talent-id">${escapeHtml(role.roleId)} · ${escapeHtml(poolStatusLabel(role.status))}</p>
      <blockquote class="drawer-quote">“${escapeHtml(role.quote || '')}”</blockquote>
      <h4>岗位 / 部门</h4>
      <p>${escapeHtml(role.positionName || '—')} · ${escapeHtml(role.departmentName || '—')}</p>
      <h4>行业 / 职能 / 专精</h4>
      <p>${escapeHtml(industryLabel(role.industry))}
        · ${escapeHtml(role.family || '—')} · ${escapeHtml(role.specialty || '—')}</p>
      <h4>擅长</h4><p>${escapeHtml((role.skills || []).join('、') || '—')}</p>
      <h4>角色卡特性 / 职责</h4><ul>${(role.duties || []).map((d) => `<li>${escapeHtml(d)}</li>`).join('') || '<li class="muted">—</li>'}</ul>
      <h4>边界</h4><ul>${can}${cannot}</ul>
      <h4>工具</h4><p>${escapeHtml((role.tools || []).join('、') || '—')}</p>
      <h4>被哪些群用过</h4><p>${escapeHtml((role.usedIn || []).join('、') || '还没进过群')}</p>
      ${archive}`;
    $('#btn-pool-evaluate')?.addEventListener('click', () => evaluatePool(role.roleId));
    $('#btn-pool-delete')?.addEventListener('click', () => deletePoolEntry(role.roleId, role.name));
  }

  async function evaluatePool(roleId) {
    const probability = Number($('#pool-probability')?.value);
    if (!Number.isFinite(probability) || probability < 0 || probability > 100) {
      toast('使用概率必须是 0-100 的数字', 'warn');
      return;
    }
    const note = $('#pool-note')?.value || '';
    try {
      const res = await api('POST', '/api/org/evaluate', { roleId, probability, note });
      const entry = (res.org?.pool?.entries || []).find((item) => item.roleId === roleId);
      const keep = entry?.evaluation?.keep;
      toast(keep ? 'HR 评估已保存：≥70%，保留在人才池' : 'HR 评估已保存：<70%，不保留，可由 HR 删除');
      app.talentSelected = entry?.entryId || app.talentSelected;
      await refresh(true);
    } catch (err) { toast(err.message, 'error'); }
  }

  async function deletePoolEntry(roleId, name) {
    if (!window.confirm(`从人才池删除「${name}」的角色卡档案？此操作不可恢复。`)) return;
    try {
      await api('POST', '/api/org/pool/delete', { roleId });
      toast('已从人才池删除');
      app.talentSelected = null;
      await refresh(true);
      fillTalentFilters();
      renderTalent();
    } catch (err) { toast(err.message, 'error'); }
  }

  // ── 公司员工 / 岗位任命（BOSS） ───────────────────────────────────────
  function openOrg(tab) {
    const overlay = $('#org-overlay');
    if (!overlay) return;
    overlay.hidden = false;
    app.orgTab = tab || 'employees';
    renderOrg();
  }

  function closeOrg() {
    const overlay = $('#org-overlay');
    if (overlay) overlay.hidden = true;
  }

  function renderOrg() {
    const overlay = $('#org-overlay');
    if (!overlay || overlay.hidden) return;
    const org = orgData();
    const body = $('#org-body');
    if (!body) return;
    app.orgTab = app.orgTab || 'employees';
    $('#btn-org-employees')?.classList.toggle('active', app.orgTab === 'employees');
    $('#btn-org-departments')?.classList.toggle('active', app.orgTab === 'departments');
    const summary = $('#org-summary');
    if (summary) {
      summary.textContent = `${org.employees.length} 名在岗 · ${org.departments.length} 个部门 · ${org.leftEmployees.length} 名离职待评估`;
    }
    if (app.orgTab === 'departments') {
      body.innerHTML = `<div class="org-dept-grid">${org.departments.map((dept) => {
        const positions = org.positions.filter((item) => item.departmentId === dept.id);
        const manager = dept.manager
          ? `${escapeHtml(dept.manager.name)}（${escapeHtml(dept.managerPositionName)}）`
          : `<span class="muted">${escapeHtml(dept.managerPositionName || '—')} 空缺</span>`;
        return `<section class="org-dept-card">
          <h4>${escapeHtml(dept.name)} <small>${dept.memberCount} 人</small></h4>
          <p class="org-dept-manager">负责人：${manager}</p>
          <p class="muted org-dept-desc">${escapeHtml(dept.description || '')}</p>
          <p class="org-dept-positions">岗位：${positions.map((item) => escapeHtml(item.name)).join('、') || '—'}</p>
          <ul class="org-dept-members">${(dept.members || []).map((member) =>
            `<li><b>${escapeHtml(member.name)}</b> <small>${escapeHtml(member.positionName)}</small></li>`
          ).join('') || '<li class="muted">暂无在岗员工</li>'}</ul>
        </section>`;
      }).join('')}</div>`;
      return;
    }
    const employees = org.employees || [];
    if (!employees.length) {
      body.innerHTML = '<p class="muted">没有在岗员工。</p>';
      return;
    }
    const deptSections = org.departments.map((dept) => {
      const members = employees.filter((emp) => emp.departmentId === dept.id);
      if (!members.length) return '';
      return `<section class="org-section">
        <h4 class="org-section-title">${escapeHtml(dept.name)} <small>${members.length} 人</small></h4>
        <div class="org-emp-grid">${members.map((emp) => {
          const options = org.positions.map((pos) =>
            `<option value="${escapeHtml(pos.id)}"${pos.id === emp.positionId ? ' selected' : ''}>${escapeHtml(pos.name)}</option>`
          ).join('');
          const busy = emp.busy ? '<span class="talent-tag">工作中</span>' : '';
          return `<article class="org-emp-card" data-employee="${escapeHtml(emp.roleId)}">
            <div class="org-emp-top">
              <span class="member-avatar">${avatarSvg(withAvatar(emp), 44)}</span>
              <div class="org-emp-identity">
                <b>${escapeHtml(emp.name)}</b> ${busy}
                <small>${escapeHtml(emp.title || '')} · ${escapeHtml(emp.origin === 'hired' ? '招聘入职' : '内置员工')}</small>
              </div>
            </div>
            <label class="org-field-label">岗位（BOSS 任命）</label>
            <select class="field-input org-pos-select" data-employee="${escapeHtml(emp.roleId)}">${options}</select>
            <p class="org-emp-meta">${escapeHtml(emp.departmentName)} · ${escapeHtml(industryLabel(emp.industry))} · ${escapeHtml((emp.skills || []).slice(0, 3).join('、') || '—')}</p>
            <div class="org-actions">
              <span class="muted">在 ${(emp.usedIn || []).length} 个群 · 权限来自岗位</span>
              <button type="button" class="btn btn-mini btn-danger" data-layoff="${escapeHtml(emp.roleId)}" data-name="${escapeHtml(emp.name)}">裁员</button>
            </div>
          </article>`;
        }).join('')}</div>
      </section>`;
    }).join('');
    const orphans = employees.filter((emp) => !org.departments.some((dept) => dept.id === emp.departmentId));
    body.innerHTML = `<p class="org-hint muted">岗位的权限由岗位决定，角色卡提供能力与特性；调整岗位立即生效。裁员后角色卡进入人才池，由 HR 评估是否保留。</p>`
      + deptSections
      + (orphans.length ? `<section class="org-section"><h4 class="org-section-title">未分配部门</h4>${orphans.map((emp) => `<span class="org-emp-meta">${escapeHtml(emp.name)}</span>`).join('')}</section>` : '');
    $$('.org-pos-select', body).forEach((select) => {
      select.addEventListener('change', () => appointEmployee(select.dataset.employee, select.value));
    });
    $$('[data-layoff]', body).forEach((button) => {
      button.addEventListener('click', () => layoffEmployee(button.dataset.layoff, button.dataset.name));
    });
  }

  async function appointEmployee(roleId, positionId) {
    try {
      await api('POST', '/api/org/appoint', { roleId, positionId });
      toast('已调整岗位');
      await refresh(true);
    } catch (err) {
      toast(err.message, 'error');
      await refresh(true);
    }
  }

  async function layoffEmployee(roleId, name) {
    if (!window.confirm(`确认裁掉「${name}」？角色卡不会立即删除，而是进入人才池，由 HR 评估是否保留。`)) return;
    try {
      await api('POST', '/api/org/layoff', { roleId });
      toast('已裁员：角色卡进入人才池，等待 HR 评估');
      await refresh(true);
    } catch (err) { toast(err.message, 'error'); }
  }

  // ── 评审档案 / 版本副本 / 技能规则（只读查看） ──────────────────────────
  const GOV_STATUS = {
    draft: '草稿', in_review: '评审中', changes_requested: '待修改', escalated: '待裁决',
    conditions_pending: '待条件核对', approved: '已通过并归档', interim: '阶段性记录（未通过）',
    rejected: '已否决', terminated: '已终止',
  };
  const GOV_DECISION = {
    approved: '通过', approved_with_conditions: '附条件通过', scope_reduced: '缩范围通过',
    rejected: '退回重做', terminated: '终止',
  };
  const GOV_SESSION_STATUS = {
    waiting: '等待评委到齐', open: '评审会进行中', approved: '通过',
    changes_requested: '需修改', escalated: '待裁决',
  };

  async function openGovernance() {
    const overlay = $('#governance-overlay');
    if (!overlay) return;
    overlay.hidden = false;
    try {
      app.gov = await api('GET', '/api/governance');
    } catch (err) { toast(err.message, 'error'); }
    renderGovernance();
  }

  function closeGovernance() {
    const overlay = $('#governance-overlay');
    if (overlay) overlay.hidden = true;
  }

  // ── 角色成长：待审草稿 → BOSS / CTO 确认 → 追加实践手册并版本化 ──────────
  const GROWTH_SOURCE_LABELS = {
    qa_failure: 'QA 验收失败', document_review: '文档评审采纳意见', manual: '手动整理', learning: '工作经验',
  };
  const GROWTH_REVIEWERS = { user: 'BOSS', cto: 'CTO' };

  function currentGrowth() {
    return app.state?.roleGrowth || app.growth || {
      counts: { pending: 0, accepted: 0, rejected: 0, entries: 0, profiles: 0 },
      pending: [], decided: [], profiles: {},
    };
  }

  function growthReviewerLabel(id) { return GROWTH_REVIEWERS[id] || id || '—'; }

  function renderGrowthBody(growth) {
    const pending = growth.pending || [];
    const profiles = Object.values(growth.profiles || {})
      .filter((p) => (p.entries || []).length)
      .sort((a, b) => String(b.updatedAt || '').localeCompare(String(a.updatedAt || '')));
    const rejected = (growth.decided || []).filter((p) => p.status === 'rejected').slice(0, 6);
    const pendingHtml = pending.length ? pending.map((p) => `
      <article class="gov-item growth-item" data-growth-proposal="${escapeHtml(p.id)}">
        <div class="growth-head">
          <span class="growth-role">${escapeHtml(p.roleName || p.roleId)}</span>
          <span class="growth-pill">待审</span>
          <small>${escapeHtml(p.id)} · ${escapeHtml(p.sourceLabel || GROWTH_SOURCE_LABELS[p.source] || p.source || '')}${(p.revision || 1) > 1 ? ` · 第 ${escapeHtml(p.revision)} 版草稿` : ''} · 证据：${escapeHtml((p.evidence || []).join('、') || '—')} · ${escapeHtml(fmtTime(p.updatedAt || p.createdAt))}</small>
        </div>
        <label class="growth-field"><span>条目标题</span>
          <input type="text" class="field-input growth-title" data-growth-title maxlength="120" value="${escapeHtml(p.title || '')}" />
        </label>
        <label class="growth-field"><span>实践内容（每行一条；可在采纳前直接修订）</span>
          <textarea class="field-input growth-body" data-growth-body rows="4" maxlength="2000">${escapeHtml(p.body || '')}</textarea>
        </label>
        ${(p.tags || []).length ? `<p class="growth-tags muted">${(p.tags || []).map((t) => `<span>${escapeHtml(t)}</span>`).join('')}</p>` : ''}
        <div class="growth-actions">
          <button type="button" class="btn btn-primary btn-mini" data-growth-accept="${escapeHtml(p.id)}">采纳生效</button>
          <button type="button" class="btn btn-mini btn-ghost" data-growth-reject="${escapeHtml(p.id)}">驳回</button>
          <span class="muted growth-actor">确认人：BOSS（你）</span>
        </div>
      </article>`).join('')
      : '<p class="muted">没有待确认的提案。新的 QA 验收失败、评审采纳意见会自动沉淀到这里；只有 CTO 或 BOSS 确认后才会生效。</p>';
    const profileHtml = profiles.length ? profiles.map((p) => `
      <article class="gov-item growth-profile">
        <div class="growth-head">
          <span class="growth-role">${escapeHtml(p.roleName || p.roleId)}</span>
          <span class="growth-pill is-version">实践手册 v${escapeHtml(p.version)}</span>
          <small>${escapeHtml(p.roleId)} · ${(p.entries || []).length} 条已生效 · 更新于 ${escapeHtml(fmtTime(p.updatedAt))}</small>
        </div>
        ${(p.entries || []).map((e) => `
          <div class="growth-entry">
            <b>${escapeHtml(e.title || '')}</b>
            <small>${escapeHtml(e.id || '')} · 自 v${escapeHtml(e.version)} 生效 · ${escapeHtml(GROWTH_SOURCE_LABELS[e.source] || e.source || '')} · 确认人 ${escapeHtml(growthReviewerLabel(e.addedBy))} · 证据 ${escapeHtml((e.evidence || []).join('、') || '—')}</small>
            <p>${escapeHtml(e.body || '')}</p>
          </div>`).join('')}
      </article>`).join('')
      : '<p class="muted">实践手册还没有生效条目。先在待审提案里确认一条，或等待真实工作事件自动沉淀草稿。</p>';
    const rejectedHtml = rejected.length ? `
      <section class="org-section">
        <h4 class="org-section-title">最近驳回 <small>${rejected.length}</small></h4>
        ${rejected.map((p) => `<article class="gov-item growth-rejected">
          <div class="growth-head"><span class="growth-role">${escapeHtml(p.roleName || p.roleId)}</span><span class="growth-pill is-rejected">已驳回</span>
            <small>${escapeHtml(p.id)} · ${escapeHtml(p.decidedByLabel || growthReviewerLabel(p.decidedBy))} · ${escapeHtml(fmtTime(p.decidedAt))}</small></div>
          <b>${escapeHtml(p.title || '')}</b>
          ${p.decisionNote ? `<p class="muted">驳回理由：${escapeHtml(p.decisionNote)}</p>` : ''}
        </article>`).join('')}
      </section>` : '';
    return `
      <p class="growth-intro muted">这里只维护角色的<strong>成长层（实践手册）</strong>：由 QA 失败、评审采纳意见自动起草，经 CTO 或 BOSS 确认后追加并生成新版本，下一次执行会按任务匹配带入提示词。不改职责、边界、工具与权限，已生效的旧条目不回写。</p>
      <section class="org-section">
        <h4 class="org-section-title">待确认提案 <small>${pending.length}</small></h4>
        ${pendingHtml}
      </section>
      <section class="org-section">
        <h4 class="org-section-title">已生效的实践手册 <small>${profiles.length} 个角色 · ${growth.counts?.entries || 0} 条</small></h4>
        ${profileHtml}
      </section>
      ${rejectedHtml}`;
  }

  function renderGovernance() {
    const overlay = $('#governance-overlay');
    if (!overlay || overlay.hidden) return;
    const gov = app.gov || { documents: [], skills: [], rules: [], lessons: [], maxRounds: 3 };
    app.govTab = app.govTab || 'documents';
    $('#btn-gov-docs')?.classList.toggle('active', app.govTab === 'documents');
    $('#btn-gov-knowledge')?.classList.toggle('active', app.govTab === 'knowledge');
    $('#btn-gov-growth')?.classList.toggle('active', app.govTab === 'growth');
    const growthNow = currentGrowth();
    const growthPending = Number(growthNow.counts?.pending || 0);
    const summary = $('#gov-summary');
    if (summary && app.govTab === 'growth') {
      summary.textContent = `待审 ${growthPending} 条 · 已生效 ${growthNow.counts?.entries || 0} 条 / ${growthNow.counts?.profiles || 0} 个角色 · 已驳回 ${growthNow.counts?.rejected || 0} 条`;
    } else if (summary) {
      summary.textContent = `${(gov.documents || []).length} 份文档 · ${(gov.skills || []).length} 条技能 · ${(gov.rules || []).length} 条规则${growthPending ? ` · 成长待审 ${growthPending} 条` : ''} · 最多 ${gov.maxRounds || 3} 轮`;
    }
    const body = $('#gov-body');
    if (!body) return;
    if (app.govTab === 'growth') {
      body.innerHTML = renderGrowthBody(growthNow);
      return;
    }
    if (app.govTab === 'knowledge') {
      const skills = gov.skills || [];
      const rules = gov.rules || [];
      const lessons = gov.lessons || [];
      if (!skills.length && !rules.length && !lessons.length) {
        body.innerHTML = '<p class="muted">还没有沉淀的技能与规则。评审意见被采纳、QA 发现缺陷后会自动生成经验，再由角色/评审人整理为技能或规则。</p>';
        return;
      }
      body.innerHTML = `
        <section class="org-section"><h4 class="org-section-title">规则 <small>${rules.length}</small></h4>
          ${rules.map((rule) => `<article class="gov-item"><b>${escapeHtml(rule.title || '')}</b>
            <small>${escapeHtml(rule.scope || 'company')} · ${escapeHtml(rule.id || '')}</small>
            <p>${escapeHtml(rule.body || '')}</p></article>`).join('') || '<p class="muted">无</p>'}
        </section>
        <section class="org-section"><h4 class="org-section-title">角色技能 <small>${skills.length}</small></h4>
          ${skills.map((skill) => `<article class="gov-item"><b>${escapeHtml(skill.title || '')}</b>
            <small>${escapeHtml(skill.roleId || '')} · v${escapeHtml(skill.version || 1)} · ${escapeHtml((skill.tags || []).join('、'))}</small>
            <p>${escapeHtml(skill.body || '')}</p></article>`).join('') || '<p class="muted">无</p>'}
        </section>
        <section class="org-section"><h4 class="org-section-title">经验记录 <small>${lessons.length}</small></h4>
          ${lessons.slice(-12).reverse().map((lesson) => `<article class="gov-item"><b>${escapeHtml(lesson.title || '')}</b>
            <small>${escapeHtml(lesson.roleId || '')} · ${escapeHtml(lesson.source || '')} · ${escapeHtml(lesson.status || '')}</small>
            <p>${escapeHtml(lesson.observation || '')}</p></article>`).join('') || '<p class="muted">无</p>'}
        </section>`;
      return;
    }
    const docs = gov.documents || [];
    if (!docs.length) {
      body.innerHTML = `<p class="muted">还没有评审文档。需要评审的文件应通过评审档案登记：每个版本会在项目工作区
        docs/archive/&lt;类型&gt;/ 下留一份带版本号和时间戳的副本；修改必须先复制新版本。</p>`;
      return;
    }
    body.innerHTML = docs.map((doc) => {
      const versions = (doc.versions || []).map((version) =>
        `<li><b>v${escapeHtml(version.version)}</b> · ${escapeHtml(version.status)} ·
          <code>${escapeHtml(version.file || '')}</code>
          ${version.sourceVersionId ? `<small>（复制自 ${escapeHtml(version.sourceVersionId)}）</small>` : ''}</li>`
      ).join('');
      const sessions = (doc.sessions || []).map((session) => {
        const meeting = session.meeting || {};
        const participants = (meeting.participants || [])
          .map((item) => item.roleId || `缺位岗位:${item.seat}`).join('、');
        const meetingLine = meeting.status
          ? `<small> · 评委：${escapeHtml(participants || '—')} · 会议状态：${escapeHtml(
            meeting.status === 'in_session' ? '会议中' : meeting.status === 'ended' ? '已结束' : '等待到齐'
          )}</small>`
          : '';
        return `<li>第 ${escapeHtml(session.round)} 轮 · ${escapeHtml(GOV_SESSION_STATUS[session.status] || session.status)}${meetingLine}
          ${(session.votes || []).map((vote) =>
            `<div class="gov-vote"><b>${escapeHtml(vote.seat || '')}</b>（${escapeHtml(vote.reviewer || '')}）：${escapeHtml(vote.verdict || '')}
              ${(vote.comments || []).map((comment) => `<span class="gov-comment">${escapeHtml(comment.text || '')}</span>`).join('')}</div>`
          ).join('') || '<span class="muted">尚未投票</span>'}</li>`
        ;
      }).join('');
      const arbitrations = (doc.arbitrations || []).map((item) =>
        `<li>${escapeHtml(item.id || '')} · 裁决人 ${escapeHtml(item.decider || '')} ·
          ${escapeHtml(GOV_DECISION[item.decision] || item.status || '')}
          ${item.note ? `<small>（${escapeHtml(item.note)}）</small>` : ''}</li>`
      ).join('');
      return `<article class="gov-item">
        <b>${escapeHtml(doc.title || '')}</b>
        <small>${escapeHtml(doc.typeLabel || doc.type || '')} · 作者 ${escapeHtml(doc.author || '')} ·
          ${escapeHtml(GOV_STATUS[doc.status] || doc.status || '')} · 当前 v${escapeHtml(doc.currentVersion || 1)}
          ${doc.currentPassRate !== null && doc.currentPassRate !== undefined ? ` · 通过率 ${escapeHtml(doc.currentPassRate)}%` : ''}</small>
        <p class="org-emp-meta">当前归档文件：<code>${escapeHtml(doc.currentFile || '')}</code></p>
        <details><summary>版本副本（${(doc.versions || []).length}）</summary><ul>${versions}</ul></details>
        <details><summary>评审轮次（${(doc.sessions || []).length}，最多 ${escapeHtml(gov.maxRounds || 3)} 轮）</summary><ul>${sessions || '<li class="muted">无评审轮次</li>'}</ul></details>
        ${arbitrations ? `<details><summary>裁决记录</summary><ul>${arbitrations}</ul></details>` : ''}
      </article>`;
    }).join('');
  }

  async function openHrCenter() {
    try {
      const res = await api('POST', '/api/talent/center', {});
      await switchGroup(res.group.id);
      toast('已打开人才中心：直接说缺什么人');
    } catch (err) { toast(err.message, 'error'); }
  }

  // ── M5.1：任务板 ───────────────────────────────────────────────────────
  const TASK_STATUS_META = {
    draft: '草稿', queued: '待跑', running: '进行中', blocked: '阻塞',
    review: '评审', qa: '验收', merge: '合并', conflict: '冲突',
    done: '完成', failed: '失败', paused: '暂停', cancelled: '取消', superseded: '已替代',
    suspended: '已挂起',
  };
  const TASK_KIND_META = {
    analysis: '分析', implementation: '实现', review: '评审',
    merge: '合并', resolve: '修复',
  };
  const LIFECYCLE_META = {
    recon: 'recon 中', planned: '已规划', active: '开发中', maintaining: '维护中',
  };
  const STAGE_LABELS = {
    initiation: '立项', requirements: '需求设计', design: '方案设计',
    development: '开发', testing: '测试', closeout: '结项', closed: '已关闭',
  };
  const TASK_STATUS_ORDER = [
    'running', 'queued', 'paused', 'review', 'qa', 'merge', 'conflict',
    'blocked', 'failed', 'draft', 'done', 'cancelled', 'superseded', 'suspended',
  ];
  const TASK_ACTIONS = {
    draft: [['入队', 'queued']],
    queued: [['开始', 'running'], ['暂停', 'paused']],
    running: [['送审', 'review'], ['暂停', 'paused'], ['失败', 'failed']],
    blocked: [['重新入队', 'queued']],
    review: [['通过', 'qa'], ['打回', 'running']],
    qa: [],
    merge: [],
    conflict: [],
    paused: [['继续', 'running'], ['取消', 'cancelled']],
    failed: [['重试', 'queued']],
  };

  function allTasks() {
    return app.state?.tasks || [];
  }

  function taskById(taskId) {
    return allTasks().find((task) => task.id === taskId) || null;
  }

  function taskByMessageId(messageId) {
    return allTasks().find((task) => task.assignMessageId === messageId) || taskById(messageId);
  }

  function taskDisplayName(taskOrId) {
    const task = typeof taskOrId === 'string' ? taskById(taskOrId) : taskOrId;
    if (!task) return typeof taskOrId === 'string' ? taskOrId : '';
    return task.name || task.title || task.id || '';
  }

  function localizeTaskRefs(text) {
    const pattern = /(?<![A-Za-z0-9])t-\d+(?![0-9])/g;
    let value = String(text || '');
    for (let pass = 0; pass < 3; pass += 1) {
      const next = value.replace(pattern, (id) => {
        const task = taskById(id);
        return task ? (task.name || task.title || id) : id;
      });
      if (next === value) break;
      value = next;
    }
    return value.replace(pattern, '相关任务');
  }

  function latestRun(taskId) {
    return (app.state?.runs || []).find((run) => run.taskId === taskId) || null;
  }

  function groupTitle(groupId) {
    return (app.state?.groups || []).find((g) => g.id === groupId)?.title || groupId;
  }

  function openTasks() {
    const overlay = $('#task-overlay');
    if (!overlay) return;
    overlay.hidden = false;
    if ($('#task-filter')) $('#task-filter').value = app.taskScope;
    renderTaskBoard();
  }

  function closeTasks() {
    const overlay = $('#task-overlay');
    if (overlay) overlay.hidden = true;
  }

  function renderTaskBoard() {
    const overlay = $('#task-overlay');
    if (!overlay || overlay.hidden) return;
    const board = $('#task-board');
    if (!board) return;
    app.taskScope = $('#task-filter')?.value || app.taskScope || 'group';
    const scope = app.taskScope;
    const tasks = allTasks().filter((task) => scope === 'all' || task.groupId === app.groupId);
    const count = $('#task-count');
    if (count) count.textContent = `${tasks.length} 个任务`;

    if (!tasks.length) {
      board.innerHTML = '<p class="muted">还没有任务。CTO 派活或组长拆任务后会出现在这里。</p>';
      const detail = $('#task-detail');
      if (detail) detail.innerHTML = '<p class="muted">点一个任务，看它的文件、验收与卡点。</p>';
      return;
    }

    const sections = TASK_STATUS_ORDER.map((status) => {
      const rows = tasks.filter((task) => task.status === status);
      if (!rows.length) return '';
      const items = rows.map((task) => {
        const pause = task.pause && (task.pause.message || task.pause.code);
        const closureState = task.closure && task.closure.state;
        return `<button type="button" class="task-item${task.id === app.taskSelected ? ' selected' : ''}" data-task="${escapeHtml(task.id)}">
          <span class="task-item-title">${escapeHtml(localizeTaskRefs(task.name || task.title))}</span>
          <span class="task-item-meta">
            <span>${escapeHtml(TASK_KIND_META[task.kind] || task.kind || '任务')}</span>
            <span>${escapeHtml(task.owner || '未指派')}</span>
            <span>${task.fileCount || 0} 文件</span>
            ${task.evidenceCount ? `<span>${task.evidenceCount} 证据</span>` : ''}
            ${scope === 'all' ? `<span>${escapeHtml(groupTitle(task.groupId))}</span>` : ''}
          </span>
          ${pause ? `<span class="task-item-pause">暂停：${escapeHtml(pause)}</span>` : ''}
          ${closureState === 'pending_receipt' ? '<span class="task-item-pause">待核验收口证据</span>' : (closureState === 'failed' ? '<span class="task-item-pause">收口核验失败</span>' : '')}
        </button>`;
      }).join('');
      return `<section class="task-column">
        <div class="task-column-head"><span class="task-status s-${status}">${TASK_STATUS_META[status] || status}</span>
          <span class="task-column-count">${rows.length}</span></div>
        ${items}
      </section>`;
    }).join('');

    const lifecycle = activeGroup()?.lifecycle;
    const banner = lifecycle === 'recon'
      ? '<p class="task-pause">项目在 recon 阶段：先完成六件套（项目说明 / 测试基线 / 文件归属 必填），实现任务会被拒绝。</p>'
      : '';
    board.innerHTML = banner + sections;

    $$('.task-item', board).forEach((el) => {
      el.addEventListener('click', () => {
        app.taskSelected = el.dataset.task;
        renderTaskBoard();
      });
    });

    if (!app.taskSelected || !taskById(app.taskSelected)) {
      app.taskSelected = tasks[0].id;
    }
    renderTaskDetail(app.taskSelected);
  }

  function renderTaskDetail(taskId) {
    const detail = $('#task-detail');
    if (!detail) return;
    const task = taskById(taskId);
    if (!task) {
      detail.innerHTML = '<p class="muted">点一个任务，看它的文件、验收与卡点。</p>';
      return;
    }
    let actions = (TASK_ACTIONS[task.status] || []).map(([label, target], index) => (
      `<button type="button" class="btn btn-mini ${index === 0 ? 'btn-primary' : 'btn-ghost'}"
        data-task-action="${escapeHtml(task.id)}" data-status="${escapeHtml(target)}">${escapeHtml(label)}</button>`
    )).join('');
    const merge = task.merge || {};
    const mergeState = merge.state || 'none';
    if (task.status === 'qa') {
      actions = `<button type="button" class="btn btn-mini btn-ghost"
          data-auto-check="${escapeHtml(task.id)}">跑自动检查</button>
        <button type="button" class="btn btn-mini btn-primary"
          data-qa="pass" data-task="${escapeHtml(task.id)}">QA 通过</button>
        <button type="button" class="btn btn-mini btn-ghost"
          data-qa="fail" data-task="${escapeHtml(task.id)}">打回</button>`;
    } else if (task.status === 'merge' && mergeState === 'none') {
      actions = `<button type="button" class="btn btn-mini btn-primary"
        data-merge-request="${escapeHtml(task.id)}">请求合并</button>`;
    } else if (task.status === 'merge' && mergeState === 'requested') {
      actions = `<button type="button" class="btn btn-mini btn-primary"
          data-merge-approve="1" data-task="${escapeHtml(task.id)}">批准合并</button>
        <button type="button" class="btn btn-mini btn-ghost"
          data-merge-approve="0" data-task="${escapeHtml(task.id)}">拒绝</button>`;
    } else if (task.status === 'merge' && mergeState === 'approved') {
      actions = '<span class="muted">已批准，等研发经理执行 merge_task.py</span>';
    }
    const conflict = task.conflict || {};
    if (task.status === 'conflict') {
      if (conflict.state === 'reported') {
        actions = `<button type="button" class="btn btn-mini btn-primary"
            data-conflict-auth="1" data-task="${escapeHtml(task.id)}">授权解冲突</button>
          <button type="button" class="btn btn-mini btn-ghost"
            data-conflict-auth="0" data-task="${escapeHtml(task.id)}">拒绝</button>`;
      } else if (conflict.state === 'authorized') {
        actions = `<button type="button" class="btn btn-mini btn-primary"
          data-conflict-submit="${escapeHtml(task.id)}">提交解冲突</button>`;
      }
    }
    if (task.status === 'merge' && (mergeState === 'requested' || mergeState === 'approved')) {
      actions += `<button type="button" class="btn btn-mini btn-ghost"
        data-conflict-report="${escapeHtml(task.id)}">报告冲突</button>`;
    }
    if (String(task.pause?.code || '').startsWith('GUARDRAIL_')) {
      actions = [['本次放行', 'allow_once'], ['调整阈值', 'raise_limit'],
        ['打回组员', 'rework'], ['终止任务', 'abort']].map(([label, action]) => (
        `<button type="button" class="btn btn-mini ${action === 'allow_once' ? 'btn-primary' : 'btn-ghost'}"
          data-guardrail="${action}" data-task="${escapeHtml(task.id)}">${label}</button>`
      )).join('');
    }
    const files = (task.files || []).map((file) => `<li>${escapeHtml(file)}</li>`).join('')
      || '<li class="muted">未认领文件</li>';
    const acceptance = (task.acceptance || []).map((item) => {
      const mark = item.status === 'pass' || item.done ? '✓' : (item.status === 'fail' ? '✗' : '○');
      return `<li>${mark} ${escapeHtml(item.text)}${item.type === 'auto' ? `（自动：${escapeHtml(item.check || '—')}）` : ''}</li>`;
    }).join('') || '<li class="muted">没有验收项</li>';
    const evidenceRows = (task.evidence || []).slice(-8).reverse().map((item) => (
      `<li><code>${escapeHtml(item.type || 'note')}</code> ${escapeHtml(item.command || item.summary || item.path || '—')}
        ${item.exitCode !== null && item.exitCode !== undefined ? `（exit ${item.exitCode}）` : ''}
        <span class="muted">· ${escapeHtml(item.source || 'agent')}</span></li>`
    )).join('') || '<li class="muted">还没有证据</li>';
    const qaInfo = task.qa
      ? `<h4>QA</h4><p>${escapeHtml(task.qa.by || 'qa')}：${escapeHtml(task.qa.decision)} · 机器证据 ${task.qa.evidenceCount || 0} 条</p>`
      : '';
    const deps = (task.dependsOn || []).map((id) => `<span class="talent-tag">${escapeHtml(localizeTaskRefs(taskDisplayName(id)))}</span>`).join('')
      || '<span class="muted">无</span>';
    const pause = task.pause
      ? `<div class="task-pause">${escapeHtml(task.pause.message || task.pause.code || '已暂停')}
          ${task.pause.actual ? `<br><span class="muted">实际：${escapeHtml(JSON.stringify(task.pause.actual))}</span>` : ''}
          ${task.pause.limit ? `<br><span class="muted">上限：${escapeHtml(JSON.stringify(task.pause.limit))}</span>` : ''}</div>`
      : '';
    const conflictInfo = task.conflict
      ? `<h4>冲突</h4>
        <p>状态：${escapeHtml(task.conflict.state || '—')} · 文件：${escapeHtml((task.conflict.files || []).join('、') || '—')}</p>
        ${task.conflict.summary ? `<p class="muted">${escapeHtml(task.conflict.summary)}</p>` : ''}`
      : '';
    const review = task.review && task.review.decision
      ? `<p>${escapeHtml(task.review.by || '')}：${escapeHtml(task.review.decision)}${task.review.comments?.length ? ` · ${escapeHtml(task.review.comments.join('；'))}` : ''}</p>`
      : '<p class="muted">还没有评审结论。</p>';
    const token = app.mergeToken && app.mergeToken.taskId === task.id ? app.mergeToken.token : '';
    const run = latestRun(task.id);
    const runInfo = run
      ? `<h4>运行</h4>
        <p><span class="task-status s-${escapeHtml(run.state || 'healthy')}">${escapeHtml(run.state || '—')}</span>
          ${escapeHtml(run.phase || '')} · 第 ${run.step || 0} 步 · 最后活动 ${run.silentSeconds || 0}s 前 · ${run.requests || 0} 请求</p>
        ${run.error ? `<p class="muted">${escapeHtml(run.error)}</p>` : ''}`
      : '';
    const mergeInfo = mergeState !== 'none'
      ? `<h4>合并</h4>
        <p>状态：${escapeHtml(mergeState)}${merge.request?.risk ? ` · 风险 ${escapeHtml(merge.request.risk)}` : ''}</p>
        ${merge.request ? `<p class="task-files">${escapeHtml((merge.request.diffHash || '').slice(0, 23))}… ·
          ${merge.request.diffStat?.files || 0} 文件 · +${merge.request.diffStat?.insertions || 0}/-${merge.request.diffStat?.deletions || 0}</p>
          <p class="muted">回滚：${escapeHtml(merge.request.rollback || '—')}</p>` : ''}
        ${token ? `<p class="task-files">令牌：${escapeHtml(token)}</p>` : ''}`
      : '';

    const closureState = task.closure && task.closure.state;
    const closureLabel = {verified: '已核验（系统）', pending_receipt: '待核验：等待合入回执', failed: '核验失败'}[closureState] || '';
    const closureInfo = closureState
      ? `<h4>收口核验</h4>
        <p>状态：${escapeHtml(closureLabel || closureState)}${task.closure.mainSha ? ` · main ${escapeHtml(String(task.closure.mainSha).slice(0, 12))}` : ''}${task.closure.method ? ` · 方式 ${escapeHtml(task.closure.method)}` : ''}</p>
        ${task.closure.reason ? `<p class="muted">${escapeHtml(task.closure.reason)}</p>` : ''}
        ${(task.closure.errors || []).length ? `<p class="task-item-pause">${escapeHtml((task.closure.errors || []).join('；'))}</p>` : ''}`
      : '';

    detail.innerHTML = `
      <h3 class="drawer-name">${escapeHtml(localizeTaskRefs(task.name || task.title))}</h3>
      <p class="talent-id">${escapeHtml(TASK_KIND_META[task.kind] || task.kind || '任务')}</p>
      <p><span class="task-status s-${escapeHtml(task.status)}">${TASK_STATUS_META[task.status] || task.status}</span>
        ${task.priority === 0 ? ' · P0' : ` · P${task.priority}`}</p>
      <h4>归属</h4>
      <p>群：${escapeHtml(groupTitle(task.groupId))} · 执行：${escapeHtml(task.owner || '—')} · 组长：${escapeHtml(task.leadId || '—')}</p>
      <h4>文件（${task.fileCount || 0}/30）</h4>
      <ul class="task-files">${files}</ul>
      <h4>验收</h4><ul>${acceptance}</ul>
      <h4>证据（${(task.evidence || []).length}）</h4><ul>${evidenceRows}</ul>
      ${qaInfo}
      <h4>依赖</h4><p>${deps}</p>
      <h4>评审</h4>${review}
      ${qaInfo}
      ${runInfo}
      ${conflictInfo}
      ${mergeInfo}
      ${closureInfo}
      ${pause}
      <div class="task-actions">${actions}</div>`;
    $$('[data-task-action]', detail).forEach((button) => {
      button.addEventListener('click', () => taskAction(button.dataset.taskAction, button.dataset.status));
    });
    $$('[data-merge-request]', detail).forEach((button) => {
      button.addEventListener('click', () => mergeRequest(button.dataset.mergeRequest));
    });
    $$('[data-merge-approve]', detail).forEach((button) => {
      button.addEventListener('click', () => mergeApprove(button.dataset.task, button.dataset.mergeApprove === '1'));
    });
    $$('[data-auto-check]', detail).forEach((button) => {
      button.addEventListener('click', () => runAutoChecks(button.dataset.autoCheck));
    });
    $$('[data-qa]', detail).forEach((button) => {
      button.addEventListener('click', () => qaDecide(button.dataset.task, button.dataset.qa));
    });
    $$('[data-conflict-report]', detail).forEach((button) => {
      button.addEventListener('click', () => reportConflict(button.dataset.conflictReport));
    });
    $$('[data-conflict-auth]', detail).forEach((button) => {
      button.addEventListener('click', () => authorizeConflict(button.dataset.task, button.dataset.conflictAuth === '1'));
    });
    $$('[data-conflict-submit]', detail).forEach((button) => {
      button.addEventListener('click', () => submitConflict(button.dataset.conflictSubmit));
    });
    $$('[data-guardrail]', detail).forEach((button) => {
      button.addEventListener('click', () => guardrailAction(button.dataset.task, button.dataset.guardrail));
    });
  }

  async function reportConflict(taskId) {
    const task = taskById(taskId);
    if (!task) return;
    const summary = window.prompt('冲突原因 / 影响面（给 BOSS 看）', '合并冲突：需要组长分析');
    if (summary === null) return;
    try {
      await api('POST', '/api/tasks/conflict', {
        taskId, files: task.files || [], summary, by: 'lead',
      });
      toast('已上报冲突，等 BOSS 授权');
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function authorizeConflict(taskId, approve) {
    try {
      await api('POST', '/api/tasks/conflict/authorize', { taskId, approve });
      toast(approve ? '已授权解冲突：只允许改冲突文件' : '已拒绝，任务回到开发');
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function submitConflict(taskId) {
    const summary = window.prompt('解冲突说明（可选）', '保留双方意图，已补测试') || '';
    try {
      const result = await api('POST', '/api/tasks/conflict/submit', { taskId, summary });
      if (result.paused) {
        toast('解冲突超过阈值，已暂停：看暂停原因再决定', 'warn');
      } else {
        toast('解冲突已提交，进入评审');
      }
      await refresh(true);
      renderTaskBoard();
      return result;
    } catch (err) { toast(err.message, 'error'); }
  }

  async function guardrailAction(taskId, action) {
    let value;
    if (action === 'raise_limit') {
      value = window.prompt('新的行数上限', '200');
      if (value === null) return;
    }
    try {
      await api('POST', '/api/guardrails/exception', { taskId, action, value });
      toast(action === 'allow_once' ? '本次放行，继续' : '已处理护栏暂停');
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function runAutoChecks(taskId) {
    try {
      const result = await api('POST', '/api/tasks/evidence/auto', { taskId }, 200000);
      const passed = (result.results || []).filter((row) => row.pass).length;
      toast(`自动检查完成：${passed}/${(result.results || []).length} 通过`);
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function qaDecide(taskId, decision) {
    try {
      const result = await api('POST', '/api/tasks/qa', { taskId, decision, by: 'qa' });
      toast(decision === 'pass' ? 'QA 通过：进入待合并' : 'QA 打回：任务回到开发');
      await refresh(true);
      renderTaskBoard();
      return result;
    } catch (err) { toast(err.message, 'error'); }
  }

  async function mergeRequest(taskId) {
    try {
      const result = await api('POST', '/api/tasks/merge-request', {
        taskId, risk: 'medium', by: 'lead',
      });
      const stat = result.request?.diffStat || {};
      toast(`已生成合并请求：${stat.files || 0} 文件，+${stat.insertions || 0}/-${stat.deletions || 0}`);
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function mergeApprove(taskId, approve) {
    try {
      const result = await api('POST', '/api/tasks/merge/approve', { taskId, approve });
      if (result.token) {
        app.mergeToken = { taskId, token: result.token };
        toast('已批准：令牌已生成，等研发经理执行 merge_task.py');
      } else {
        app.mergeToken = null;
        toast('已拒绝合并，任务回到开发');
      }
      await refresh(true);
      renderTaskBoard();
    } catch (err) { toast(err.message, 'error'); }
  }

  async function taskAction(taskId, status) {
    try {
      const task = taskById(taskId);
      if (status === 'running' && task && task.status === 'queued') {
        await api('POST', '/api/tasks/start', { taskId });
        toast(`任务「${localizeTaskRefs(taskDisplayName(taskId))}」已开始：派给 ${task.owner || '执行人'}`);
      } else {
        await api('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, { status, by: 'user' });
        toast(`任务「${localizeTaskRefs(taskDisplayName(taskId))}」→ ${TASK_STATUS_META[status] || status}`);
      }
      await refresh(true);
      renderTaskBoard();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ── 角色抽屉 ────────────────────────────────────────────────────────────
  function openDrawer(role) {
    const group = activeGroup();
    if (!group) return;
    const member = group.members.find((m) => m.role === role);
    if (!member) {
      toast('这个角色不在当前群聊里', 'warn');
      return;
    }
    app.drawerRole = role;
    const state = STATE_META[member.state] || STATE_META.idle;
    const orgEmp = orgEmployee(role);
    $('#drawer-avatar').innerHTML = avatarSvg(member, 72);
    $('#drawer-name').textContent = member.name;
    $('#drawer-title').textContent = [
      orgEmp ? `${orgEmp.positionName}${orgEmp.departmentName ? ` · ${orgEmp.departmentName}` : ''}` : '',
      member.title || '',
      state.label,
    ].filter(Boolean).join(' · ');
    const task = member.currentTask || (role === 'cto' ? '等你派活' : '暂无任务');
    const session = member.sessionId
      ? `${member.sessionId.slice(0, 14)}…（${member.driver || 'headless'}）`
      : '未接入独立会话';
    $('#drawer-state').textContent = `现在：${task} · 会话：${session}`;
    $('#drawer-quote').textContent = `“${member.quote || ''}”`;
    $('#drawer-duties').innerHTML = (member.duties || []).map((d) => `<li>${escapeHtml(d)}</li>`).join('');
    $('#drawer-rules').innerHTML =
      (member.can || []).map((c) => `<li class="rule-can">✓ ${escapeHtml(c)}</li>`).join('') +
      (member.cannot || []).map((c) => `<li class="rule-cannot">✗ ${escapeHtml(c)}</li>`).join('');
    $('#drawer-tools').innerHTML = (member.tools || []).length
      ? member.tools.map((t) => `<li title="${escapeHtml(t)}">${escapeHtml(TOOL_LABELS[t] || t)}</li>`).join('')
      : `<li class="muted">${role === 'user' ? '不需要工具（你只需要说话）' : '角色卡未登记工具'}</li>`;
    $('#drawer-task').textContent = task;
    const modelLine = $('#drawer-model');
    const modelSection = $('#drawer-model-section');
    if (modelSection) modelSection.hidden = role === 'user';
    if (modelLine) {
      modelLine.textContent = member.model || '—';
      modelLine.title = '角色卡默认值可在 app/store.py 的 ROLE_CARDS 里改；这里改的是覆盖值';
    }
    const runButton = $('#btn-run-role');
    if (runButton) {
      const independent = role !== 'user' && role !== 'cto';
      runButton.disabled = !independent;
      runButton.title = independent
        ? '用该角色自己的 DSH 会话执行一条指令'
        : 'BOSS / CTO 没有独立员工会话';
    }
    const docButton = $('#btn-role-doc');
    if (docButton) {
      docButton.disabled = role === 'user';
      docButton.title = role === 'user'
        ? 'BOSS 没有角色说明'
        : '下载按当前角色卡与组织架构生成的 Markdown 角色说明';
    }
    $('#drawer').hidden = false;
  }

  function closeDrawer() {
    $('#drawer').hidden = true;
    app.drawerRole = null;
  }

  // ── 新建群聊 ────────────────────────────────────────────────────────────
  const CREATE_ORDER = ['cto', 'pm', 'backend', 'frontend', 'electrical', 'qa', 'hr'];

  function roleRank(roleId) {
    const index = CREATE_ORDER.indexOf(roleId);
    return index < 0 ? 50 : index;
  }

  function poolRoles() {
    return ((app.state?.pool?.roles) || [])
      .filter((row) => row.roleId && row.roleId !== 'user' && row.active !== false);
  }

  function renderNewGroupRoles(selected) {
    const box = $('#new-group-roles');
    if (!box) return;
    const chosen = new Set(selected || ['cto']);
    const rows = poolRoles().sort(
      (a, b) => roleRank(a.roleId) - roleRank(b.roleId)
        || String(a.name || a.roleId).localeCompare(String(b.name || b.roleId))
    );
    const boss = `
      <label class="role-pick-item locked">
        <input type="checkbox" checked disabled />
        <span>BOSS</span><small>你 · 固定</small>
      </label>`;
    const rest = rows.map((row) => {
      const locked = row.roleId === 'cto';
      const checked = locked || chosen.has(row.roleId);
      return `
        <label class="role-pick-item${locked ? ' locked' : ''}">
          <input type="checkbox" value="${escapeHtml(row.roleId)}"
            ${checked ? 'checked' : ''} ${locked ? 'disabled' : ''} />
          <span>${escapeHtml(row.name || row.roleId)}</span>
          <small>${escapeHtml(row.title || row.family || '')}</small>
        </label>`;
    }).join('');
    box.innerHTML = boss + rest;
  }

  function openNewGroup() {
    const pad = String(new Date().getMonth() + 1).padStart(2, '0');
    const day = String(new Date().getDate()).padStart(2, '0');
    const root = (app.state && app.state.workspaceRoot) || '';
    const sep = root.includes('\\') ? '\\' : '/';
    $('#new-group-title').value = '';
    $('#new-group-workspace').value =
      root ? `${root.replace(/[\\/]+$/, '')}${sep}新项目-${pad}${day}` : '';
    $('#new-group-kind').value = 'project';
    renderNewGroupRoles(['cto']);
    $('#new-group-modal').hidden = false;
    $('#new-group-title').focus();
  }

  async function createGroup() {
    const title = ($('#new-group-title').value || '').trim();
    const workspace = ($('#new-group-workspace').value || '').trim();
    const kind = $('#new-group-kind').value;
    const roles = $$('#new-group-roles input[type="checkbox"]:checked')
      .map((el) => el.value).filter(Boolean);
    if (!title) { toast('先给群聊起个名字', 'warn'); return; }
    if (!workspace) { toast('要绑定一个工作区文件夹', 'warn'); return; }
    const button = $('#btn-create-group');
    if (button) button.disabled = true;
    try {
      const res = await api('POST', '/api/groups', {
        title, workspace, kind, roles, workflow: kind === 'project',
      });
      const modal = $('#new-group-modal');
      if (modal) modal.hidden = true;
      toast(`已建群：${res.group.title}，${res.group.members.length} 人进群`);
      await refresh(true);
      openScanModal(res.group.id);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      if (button) button.disabled = false;
    }
  }

  // ── 群成员管理：拉人 / 踢人 ─────────────────────────────────────────────
  function openMembers() {
    const group = activeGroup();
    if (!group) return;
    renderMembers(group);
    $('#members-modal').hidden = false;
  }

  function renderMembers(group) {
    if (!group) return;
    const box = $('#members-current');
    if (box) {
      box.innerHTML = group.members.map((member) => {
        const fixed = member.role === 'user' || member.role === 'cto';
        return `
          <div class="member-manage-row">
            <span class="member-manage-name">
              <b>${escapeHtml(member.name)}</b>
              <small>${escapeHtml(member.title || '')}</small>
            </span>
            <span class="member-manage-state">${SHORT_STATE[member.state] || '空闲'}</span>
            ${fixed ? '<span class="muted">固定</span>'
              : `<button type="button" class="btn btn-mini btn-danger" data-remove="${escapeHtml(member.role)}">移出</button>`}
          </div>`;
      }).join('');
    }
    const select = $('#members-add');
    if (select) {
      const have = new Set(group.members.map((member) => member.role));
      const rest = poolRoles()
        .filter((row) => !have.has(row.roleId))
        .sort((a, b) => roleRank(a.roleId) - roleRank(b.roleId));
      select.innerHTML = rest.length
        ? rest.map((row) => `<option value="${escapeHtml(row.roleId)}">${escapeHtml(row.name || row.roleId)}　${escapeHtml(row.title || '')}</option>`).join('')
        : '<option value="">没有可拉的人</option>';
    }
    const addButton = $('#btn-member-add');
    if (addButton) addButton.disabled = !(select && select.value);
  }

  async function addMember() {
    const group = activeGroup();
    const roleId = $('#members-add')?.value;
    if (!group || !roleId) return;
    try {
      await api('POST', '/api/members/add', { groupId: group.id, roleId });
      toast('已拉进群');
      await refresh(true);
      renderMembers(activeGroup());
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  async function removeMember(roleId) {
    const group = activeGroup();
    if (!group || !roleId) return;
    try {
      await api('POST', '/api/members/remove', { groupId: group.id, roleId });
      toast('已移出群');
      await refresh(true);
      renderMembers(activeGroup());
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ── 附件（M5.7） ───────────────────────────────────────────────────────
  const ATTACH_EXTS = new Set(['png', 'jpg', 'jpeg', 'webp', 'gif',
    'pdf', 'docx', 'xlsx', 'pptx', 'md', 'txt', 'csv']);
  const MAX_FILES = 5;
  const MAX_FILE_BYTES = 20 * 1024 * 1024;

  function fileExt(name) {
    return String(name || '').includes('.') ? String(name).split('.').pop().toLowerCase() : '';
  }

  function formatSize(bytes) {
    if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)}MB`;
    if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)}KB`;
    return `${bytes}B`;
  }

  function addFiles(fileList) {
    const incoming = Array.from(fileList || []);
    for (const file of incoming) {
      if (app.pendingFiles.length >= MAX_FILES) {
        toast(`最多 ${MAX_FILES} 个附件`, 'warn');
        break;
      }
      if (!ATTACH_EXTS.has(fileExt(file.name))) {
        toast(`不支持的文件类型：${file.name}`, 'warn');
        continue;
      }
      if (file.size > MAX_FILE_BYTES) {
        toast(`${file.name} 超过 20MB`, 'warn');
        continue;
      }
      app.pendingFiles.push(file);
    }
    renderAttachList();
  }

  function renderAttachList() {
    const list = $('#attach-list');
    if (!list) return;
    list.hidden = app.pendingFiles.length === 0;
    list.innerHTML = '';
    app.pendingFiles.forEach((file, index) => {
      const chip = document.createElement('span');
      chip.className = 'attach-chip';
      chip.innerHTML = `<span class="attach-name">${escapeHtml(file.name)}</span>
        <span>${formatSize(file.size)}</span>
        <button type="button" aria-label="移除">×</button>`;
      chip.querySelector('button').addEventListener('click', () => {
        app.pendingFiles.splice(index, 1);
        renderAttachList();
      });
      list.appendChild(chip);
    });
  }

  function clearAttachments() {
    app.pendingFiles = [];
    renderAttachList();
    const input = $('#file-input');
    if (input) input.value = '';
  }

  async function uploadAttachments(groupId) {
    if (!app.pendingFiles.length) return [];
    const form = new FormData();
    form.append('groupId', groupId);
    for (const file of app.pendingFiles) form.append('files', file, file.name);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 120000);
    try {
      const res = await fetch('/api/attachments', {
        method: 'POST', body: form, signal: controller.signal,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
      return data.attachments || [];
    } finally {
      clearTimeout(timer);
    }
  }

  // ── 发送 ────────────────────────────────────────────────────────────────
  async function send() {
    const input = $('#composer-input');
    const group = activeGroup();
    if (!group) { toast('先建一个群', 'warn'); return; }
    if (group.status === 'closed') { toast('这个群已归档，先重开', 'warn'); return; }
    const text = (input?.value || '').trim();
    if (!text && !app.pendingFiles.length) { toast('写点什么，或加个图片/文档', 'warn'); return; }
    try {
      const uploaded = await uploadAttachments(group.id);
      await api('POST', '/api/messages', {
        groupId: group.id, from: 'user', to: null, text,
        attachments: uploaded.map((item) => item.id), autoCto: true,
      });
      input.value = '';
      clearAttachments();
      toast(uploaded.length ? `已发送，含 ${uploaded.length} 个附件` : '已发送：CTO 会自己接单，理解后自动派工');
      await refresh(true);
      const list = $('#message-list');
      list.scrollTop = list.scrollHeight;
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  // ── 主题：亮 / 暗 ────────────────────────────────────────────────────────
  // 只动 <html data-theme>，颜色全部交给 styles.css 的变量；
  // 选过就存 localStorage，没选过就跟随系统。轮询 / 筛选 / 抽屉都不碰这里。
  const THEME_STORAGE_KEY = 'vc-theme';

  function systemTheme() {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return 'light';
    try {
      return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    } catch (err) {
      // 个别老浏览器 matchMedia 会抛错，退回浅色，不让首屏挂掉
      return 'light';
    }
  }

  function storedTheme() {
    try {
      const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
      return saved === 'dark' || saved === 'light' ? saved : null;
    } catch (err) {
      // 隐私模式 / 禁用存储 / 无 window：只是记不住，不影响本次切换
      return null;
    }
  }

  function paintTheme(theme) {
    const dark = theme === 'dark';
    const root = document.documentElement;
    if (root && root.dataset) root.dataset.theme = dark ? 'dark' : 'light';
    const button = $('#btn-theme');
    if (!button) return;
    button.textContent = dark ? '浅色' : '深色';
    button.setAttribute('aria-label', dark ? '切换到浅色主题' : '切换到深色主题');
    button.setAttribute('aria-pressed', String(dark));
    button.title = dark ? '当前是深色，点一下切回浅色' : '当前是浅色，点一下切到深色';
  }

  function toggleTheme() {
    const root = document.documentElement;
    const current = root && root.dataset ? root.dataset.theme : '';
    const next = current === 'dark' ? 'light' : 'dark';
    paintTheme(next);
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch (err) {
      // 存不下也照样切，下次进来退回跟随系统
    }
  }

  function initTheme() {
    paintTheme(storedTheme() || systemTheme());
    $('#btn-theme')?.addEventListener('click', toggleTheme);
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = (event) => {
      if (!storedTheme()) paintTheme(event.matches ? 'dark' : 'light');
    };
    if (media.addEventListener) media.addEventListener('change', onChange);
    else if (media.addListener) media.addListener(onChange);
  }

  // ── 导出纪要（T-6） ─────────────────────────────────────────────────────
  function exportMinutes() {
    const group = activeGroup();
    if (!group) { toast('先选一个群', 'warn'); return; }
    const now = new Date();
    const stamp = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}-${String(now.getHours()).padStart(2, '0')}${String(now.getMinutes()).padStart(2, '0')}`;
    const byTag = (tags) => group.messages.filter((m) => tags.includes(m.tag));
    const line = (m) => {
      const who = m.from === 'user' ? 'BOSS' : (m.from || '').toUpperCase();
      const to = m.to ? ` → @${m.to}` : '';
      return `- **${who}${to}**：${String(m.text).replace(/\n/g, ' ')}`;
    };
    const section = (title, tags, note) => {
      const items = byTag(tags);
      return [`## ${title}`, '', items.length ? items.map(line).join('\n') : `- ${note}`, ''].join('\n');
    };
    const md = [
      `# ${group.title} · 纪要`,
      '',
      `- 工作区：\`${group.workspace || '未绑定'}\``,
      `- 导出时间：${now.toLocaleString()}`,
      `- 消息数：${group.messages.length}　成员：${group.members.length} 人`,
      '',
      section('交付与结果', ['RESULT'], '还没有交付记录。'),
      section('拍板与同意', ['AGREE'], '还没有拍板记录。'),
      section('异议与待确认', ['OBJECT', 'ASK', 'CLARIFY'], '没有未决异议。'),
      section('关键动作（派工 / 留痕）', ['ASSIGN', 'ACTION'], '还没有派工或动作记录。'),
      '## 全部对话',
      '',
      group.messages.map((m) => {
        const tag = m.tag ? ` [${TAG_LABELS[m.tag] || m.tag}]` : '';
        const who = m.from === 'user' ? 'BOSS' : (m.from || '').toUpperCase();
        const to = m.to ? ` → @${m.to}` : '';
        return `- [${m.seq}] ${who}${to}${tag}：${String(m.text).replace(/\n/g, ' ')}`;
      }).join('\n'),
      '',
    ].join('\n');
    try {
      const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `${group.title}-纪要-${stamp}.md`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
      toast('已导出 Markdown 纪要');
    } catch (err) {
      toast(`导出失败：${err.message}`, 'error');
    }
  }

  // ── 任务时间线（M3.3） ─────────────────────────────────────────────────
  function openTimeline(taskId) {
    const group = activeGroup();
    if (!group || !taskId) return;
    const items = group.messages
      .filter((m) => m.id === taskId || m.task === taskId)
      .sort((a, b) => a.seq - b.seq);
    const head = $('#timeline-head');
    if (head) {
      const relatedTask = taskById(taskId) || allTasks().find((task) => task.assignMessageId === taskId);
      head.textContent = `任务「${relatedTask ? localizeTaskRefs(taskDisplayName(relatedTask)) : '记录'}」· ${items.length} 条记录`;
    }
    app.timelineTask = taskId;
    const list = $('#timeline-list');
    if (list) {
      list.innerHTML = items.length
        ? items.map((m) => `
            <div class="timeline-row">
              <span class="timeline-seq">[${m.seq}]</span>
              <span class="timeline-who">${escapeHtml(m.from)}${m.to ? ' → ' + escapeHtml(m.to) : ''}</span>
              <span class="timeline-tag">${TAG_LABELS[m.tag] || m.tag || ''}</span>
              <span class="timeline-text">${escapeHtml(localizeTaskRefs(m.text))}</span>
            </div>`).join('')
        : '<p class="muted">还没有这个任务的记录</p>';
    }
    $('#timeline-modal').hidden = false;
  }

  // ── 建群后：要不要扫项目（M5） ──────────────────────────────────────────
  function openScanModal(groupId) {
    app.pendingScanGroup = groupId;
    const modal = $('#scan-modal');
    if (modal) modal.hidden = false;
  }

  function closeScanModal() {
    const modal = $('#scan-modal');
    if (modal) modal.hidden = true;
    app.pendingScanGroup = null;
  }

  // ── 事件 ────────────────────────────────────────────────────────────────
  function bind() {
    $('#btn-scan-yes')?.addEventListener('click', async () => {
      const groupId = app.pendingScanGroup;
      if (!groupId) { closeScanModal(); return; }
      try {
        await api('POST', '/api/scan', { groupId });
        toast('已派 PM 扫描项目：先用 CodeMap 建图，再写项目说明.md');
        closeScanModal();
        await refresh(true);
      } catch (err) { toast(err.message, 'error'); }
    });
    $('#btn-scan-skip')?.addEventListener('click', closeScanModal);
    $('#btn-change-model')?.addEventListener('click', async () => {
      const role = app.drawerRole;
      if (!role || role === 'user') return;
      const member = (activeGroup() || { members: [] }).members.find((m) => m.role === role);
      const next = window.prompt(
        `给「${member ? member.name : role}」换一个模型 ID（留空恢复角色卡默认 ${member ? member.model : ''}）`,
        member ? member.model : ''
      );
      if (next === null) return;
      try {
        const res = await api('PATCH', '/api/roles/model', { role, model: next.trim() });
        toast(`${role} 现在用 ${res.model}`);
        await refresh(true);
        openDrawer(role);
      } catch (err) { toast(err.message, 'error'); }
    });
    $('#message-list')?.addEventListener('click', (event) => {
      const showAll = event.target.closest && event.target.closest('[data-show-all]');
      if (showAll) {
        app.filter = 'all';
        const select = $('#msg-filter');
        if (select) select.value = 'all';
        renderMessages();
        return;
      }
      const chip = event.target.closest && event.target.closest('.task-chip');
      if (chip) openTimeline(chip.dataset.task);
    });
    $('#btn-close-timeline')?.addEventListener('click', () => { $('#timeline-modal').hidden = true; });
    $('#btn-export-task')?.addEventListener('click', async () => {
      const task = app.timelineTask;
      if (!task) return;
      try {
        const res = await fetch(
          `/api/export?groupId=${encodeURIComponent(app.groupId)}&task=${encodeURIComponent(task)}`
        );
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data.message || `HTTP ${res.status}`);
        }
        const text = await res.text();
        const blob = new Blob([text], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = `task-${task}.md`;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2000);
        toast('已导出任务回放');
      } catch (err) { toast(err.message, 'error'); }
    });
    $('#btn-export')?.addEventListener('click', exportMinutes);
    $('#btn-rescan')?.addEventListener('click', async () => {
      const group = activeGroup();
      if (!group) { toast('先建一个群', 'warn'); return; }
      if (!window.confirm('重新扫描会更新 docs/company/项目说明.md，继续？')) return;
      try {
        await api('POST', '/api/scan', { groupId: group.id });
        toast('已派 PM 重新扫描项目');
        await refresh(true);
      } catch (err) {
        toast(err.message, 'error');
      }
    });
    $('#btn-pause')?.addEventListener('click', async () => {
      const action = app.state && app.state.paused ? 'resume' : 'pause';
      try {
        await api('PATCH', '/api/queue', { action });
        toast(action === 'pause' ? '已暂停调度：不再开新活' : '已继续调度');
        await refresh(true);
      } catch (err) { toast(err.message, 'error'); }
    });
    $('#btn-new-group')?.addEventListener('click', openNewGroup);
    $('#boss-avatar')?.addEventListener('click', () => openDrawer('user'));
    $('#btn-boss-todos')?.addEventListener('click', openTodos);
    $('#btn-todo-close')?.addEventListener('click', closeTodos);
    $('#todo-modal')?.addEventListener('click', (event) => {
      if (event.target === $('#todo-modal')) closeTodos();
    });
    $('#todo-list')?.addEventListener('click', (event) => {
      const item = event.target.closest && event.target.closest('.todo-item');
      if (!item) return;
      const next = item.dataset.todo || null;
      if (next !== app.todoSelected) {
        app.todoSelected = next;
        const input = $('#todo-reply-input');
        if (input) input.value = '';
      }
      renderTodos();
    });
    $('#todo-detail')?.addEventListener('change', (event) => {
      const targetInput = event.target.closest && event.target.closest('input[type="radio"], input[type="checkbox"]');
      if (!targetInput || !app.todoSelected) return;
      const detail = $('#todo-detail');
      if (!detail) return;
      app.todoChoices[app.todoSelected] = [...detail.querySelectorAll(
        'input[type="radio"]:checked, input[type="checkbox"]:checked'
      )].map((input) => input.value);
    });
    $('#btn-todo-send')?.addEventListener('click', sendTodoReply);
    $('#btn-pool')?.addEventListener('click', openTalent);
    $('#btn-employees')?.addEventListener('click', () => openOrg('employees'));
    $('#btn-governance')?.addEventListener('click', openGovernance);
    $('#btn-gov-close')?.addEventListener('click', closeGovernance);
    $('#governance-overlay')?.addEventListener('click', (event) => {
      if (event.target === $('#governance-overlay')) closeGovernance();
    });
    $('#btn-gov-docs')?.addEventListener('click', () => { app.govTab = 'documents'; renderGovernance(); });
    $('#btn-gov-knowledge')?.addEventListener('click', () => { app.govTab = 'knowledge'; renderGovernance(); });
    $('#btn-gov-growth')?.addEventListener('click', () => { app.govTab = 'growth'; renderGovernance(); });
    $('#gov-body')?.addEventListener('click', async (event) => {
      const acceptBtn = event.target.closest && event.target.closest('[data-growth-accept]');
      const rejectBtn = event.target.closest && event.target.closest('[data-growth-reject]');
      if (!acceptBtn && !rejectBtn) return;
      const card = (acceptBtn || rejectBtn).closest('.growth-item');
      const proposalId = acceptBtn ? acceptBtn.dataset.growthAccept : rejectBtn.dataset.growthReject;
      if (!proposalId) return;
      if (acceptBtn) {
        const title = (card?.querySelector('[data-growth-title]')?.value || '').trim();
        const body = (card?.querySelector('[data-growth-body]')?.value || '').trim();
        if (!title || !body) { toast('条目标题和实践内容都不能为空', 'warn'); return; }
        acceptBtn.disabled = true;
        try {
          const res = await api('POST', '/api/role-growth/accept', { proposalId, by: 'user', title, body });
          app.growth = res.growth;
          toast(`已采纳：${res.result.entry.title}（实践手册 v${res.result.entry.version}）`);
          await refresh(true);
          renderGovernance();
        } catch (err) {
          toast(err.message, 'error');
          acceptBtn.disabled = false;
        }
        return;
      }
      const note = window.prompt('驳回理由（选填，会记录在提案里，方便以后重提）：', '');
      if (note === null) return;
      rejectBtn.disabled = true;
      try {
        const res = await api('POST', '/api/role-growth/reject', { proposalId, by: 'user', note });
        app.growth = res.growth;
        toast('已驳回这条成长提案');
        await refresh(true);
        renderGovernance();
      } catch (err) {
        toast(err.message, 'error');
        rejectBtn.disabled = false;
      }
    });
    $('#btn-org-close')?.addEventListener('click', closeOrg);
    $('#org-overlay')?.addEventListener('click', (event) => {
      if (event.target === $('#org-overlay')) closeOrg();
    });
    $('#btn-org-employees')?.addEventListener('click', () => { app.orgTab = 'employees'; renderOrg(); });
    $('#btn-org-departments')?.addEventListener('click', () => { app.orgTab = 'departments'; renderOrg(); });
    $('#btn-hr')?.addEventListener('click', openHrCenter);
    $('#btn-tasks')?.addEventListener('click', openTasks);
    $('#btn-task-close')?.addEventListener('click', closeTasks);
    $('#task-overlay')?.addEventListener('click', (event) => {
      if (event.target === $('#task-overlay')) closeTasks();
    });
    $('#task-filter')?.addEventListener('change', renderTaskBoard);
    // T-11：入口已移除，HR 沟通统一走「人才中心」群
    $('#btn-talent-close')?.addEventListener('click', closeTalent);
    $('#talent-overlay')?.addEventListener('click', (event) => {
      if (event.target === $('#talent-overlay')) closeTalent();
    });
    $('#talent-search')?.addEventListener('input', renderTalent);
    $('#talent-industry')?.addEventListener('change', renderTalent);
    $('#talent-position')?.addEventListener('change', renderTalent);
    $('#talent-status')?.addEventListener('change', renderTalent);
    $('#btn-create-group')?.addEventListener('click', createGroup);
    $('#btn-close-new-group')?.addEventListener('click', () => { $('#new-group-modal').hidden = true; });
    $('#btn-members')?.addEventListener('click', openMembers);
    $('#btn-close-members')?.addEventListener('click', () => { $('#members-modal').hidden = true; });
    $('#btn-member-add')?.addEventListener('click', addMember);
    $('#members-current')?.addEventListener('click', (event) => {
      const button = event.target.closest('[data-remove]');
      if (button) removeMember(button.dataset.remove);
    });
    $('#msg-filter')?.addEventListener('change', (event) => {
      app.filter = event.target.value || 'key';
      renderMessages();
    });
    $('#btn-send')?.addEventListener('click', send);
    $('#btn-attach')?.addEventListener('click', () => $('#file-input')?.click());
    $('#file-input')?.addEventListener('change', (event) => {
      addFiles(event.target.files);
      event.target.value = '';
    });
    $('#composer')?.addEventListener('dragover', (event) => event.preventDefault());
    $('#composer')?.addEventListener('drop', (event) => {
      event.preventDefault();
      if (event.dataTransfer?.files?.length) addFiles(event.dataTransfer.files);
    });
    $('#composer-input')?.addEventListener('paste', (event) => {
      const files = event.clipboardData?.files;
      if (files && files.length) {
        event.preventDefault();
        addFiles(files);
      }
    });
    $('#composer-input')?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        send();
      }
    });
    $('#btn-drawer-close')?.addEventListener('click', closeDrawer);
    $('#drawer')?.addEventListener('click', (event) => {
      if (event.target === $('#drawer')) closeDrawer();
    });
    $('#btn-delete-group')?.addEventListener('click', async () => {
      const group = activeGroup();
      if (!group) return;
      const ok = window.confirm(
        `删除群聊「${group.title}」？\n\n` +
        `只会删掉看板里的这条群聊记录，工作区文件夹和里面的文件不会动。\n` +
        `${group.workspace || ''}`
      );
      if (!ok) return;
      try {
        const res = await api('POST', '/api/groups/delete', { groupId: group.id });
        app.groupId = null;
        toast(`已删除「${res.title}」${res.remaining ? '' : '，现在没有群聊了'}`);
        await refresh(true);
      } catch (err) {
        toast(err.message, 'error');
      }
    });
    $('#btn-role-doc')?.addEventListener('click', async () => {
      const role = app.drawerRole;
      if (!role || role === 'user') return;
      const button = $('#btn-role-doc');
      if (button) button.disabled = true;
      try {
        const res = await api('GET', `/api/roles/doc?roleId=${encodeURIComponent(role)}`);
        const blob = new Blob([res.markdown || ''], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = res.filename || `角色说明-${role}.md`;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2000);
        toast(`已导出角色说明：${anchor.download}`);
      } catch (err) {
        toast(err.message, 'error');
      } finally {
        if (button) button.disabled = app.drawerRole === 'user' || !app.drawerRole;
      }
    });
    $('#btn-run-role')?.addEventListener('click', async () => {
      const role = app.drawerRole;
      if (!role || role === 'user' || role === 'cto') return;
      const member = memberOf(role);
      const suggestion = member && member.sessionId
        ? '用一句话确认你理解最近的 CTO 指令，并说明你下一步做什么'
        : '确认你已入群，说明你的职责与接下来第一步要做什么';
      const text = window.prompt(`给 ${role} 一句指令（由它自己的会话执行）`, suggestion);
      if (!text) return;
      const button = $('#btn-run-role');
      if (button) { button.disabled = true; button.textContent = '派活中…'; }
      try {
        const res = await api(
          'POST', '/api/roles/run',
          { groupId: app.groupId, role, instruction: text },
          20000
        );
        toast(`已派给 ${role} 的独立会话，它说完会自己出现在群里`);
        closeDrawer();
        await refresh(true);
      } catch (err) {
        toast(err.message, 'error');
      } finally {
        if (button) { button.disabled = false; button.textContent = '让他说句话'; }
      }
    });
    $('#btn-toggle-status')?.addEventListener('click', async () => {
      const group = activeGroup();
      if (!group) return;
      const next = group.status === 'closed' ? 'active' : 'closed';
      try {
        await api('PATCH', '/api/groups', { groupId: group.id, status: next });
        toast(next === 'closed' ? '已归档：只读，可随时重开' : '已重开');
        await refresh(true);
      } catch (err) { toast(err.message, 'error'); }
    });
    // 「更多 / 管理」下拉：点菜单项或点外面、按 Esc 都收起；同一时间只开一个。
    document.querySelectorAll('details.more-menu').forEach((menu) => {
      menu.addEventListener('toggle', () => {
        if (!menu.open) return;
        document.querySelectorAll('details.more-menu[open]').forEach((other) => {
          if (other !== menu) other.removeAttribute('open');
        });
      });
      menu.addEventListener('click', (event) => {
        if (event.target.closest && event.target.closest('.more-panel button')) menu.removeAttribute('open');
      });
    });
    document.addEventListener('click', (event) => {
      document.querySelectorAll('details.more-menu[open]').forEach((menu) => {
        if (!menu.contains(event.target)) menu.removeAttribute('open');
      });
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        document.querySelectorAll('details.more-menu[open]').forEach((menu) => menu.removeAttribute('open'));
        closeDrawer();
        const modal = $('#new-group-modal');
        if (modal) modal.hidden = true;
        const timeline = $('#timeline-modal');
        if (timeline) timeline.hidden = true;
        const scan = $('#scan-modal');
        if (scan) scan.hidden = true;
        closeTodos();
        closeTalent();
        closeTasks();
        closeOrg();
        closeGovernance();
      }
    });
  }

  function startPolling() {
    clearInterval(app.timer);
    app.timer = setInterval(() => refresh(false), 2000);
  }

  initTheme();
  bind();
  refresh(true).then(startPolling);
})();
