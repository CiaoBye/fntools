function formatBackupDate(ts) {
  if (!ts) return '暂无';
  const m = String(ts).match(/^\d{4}-(\d{2}-\d{2})[ T](\d{2}:\d{2})/);
  return m ? `${m[1]} ${m[2]}` : String(ts);
}

/* ---------- 总览 ----------
   先回答「现在一切正常吗」：异常置顶并可一键跳转；其余是关键指标、常用操作与最近活动。
   只复用 /api/patches 的状态；Emby 连通性、备份、日志三项异步补上，失败不影响首屏。 */
let overviewSeq = 0;
function renderOverview() {
  const seq = ++overviewSeq;
  const vis = visiblePatches();
  const enabled = vis.filter(patchEnabled);
  const broken = vis.filter(p => rowState(p) === 'error');
  $('#ov-sub').textContent = `${enabled.length} 项功能已开启` + (broken.length ? ` · ${broken.length} 项需处理` : '');

  const alerts = broken.map(p => `<div class="ov-alert">${icon('alert', 18)}
      <b>${esc(FEATURE_UI[p.meta.id]?.title || p.meta.name)} · 需处理</b><span>${esc(patchStatusText(p))}</span>
      <button class="btn btn-sm" data-nav="logs">查看日志</button>
      ${canReapply(p)
        ? `<button class="btn btn-sm primary" data-act="reapply" data-id="${esc(p.meta.id)}">预演并重新应用</button>`
        : `<button class="btn btn-sm primary" data-patch-open="${esc(p.meta.id)}" data-nav="group:${esc(patchGroupOf(p))}">去处理</button>`}</div>`).join('');
  let banner = '';
  if (!broken.length) {
    banner = enabled.length
      ? `<div class="ov-ok">${icon('check', 18)}所有已开启的功能运行正常</div>`
      : `<div class="recommend-banner"><span>还没有开启任何功能。推荐功能都可以随时关闭并还原。</span>
          <button class="btn btn-sm primary" id="btn-enable-recommended">开启推荐功能</button></div>`;
  }

  const quick = enabled.filter(p => p.status?.enabled && p.status?.available).map(p => {
    const ui = FEATURE_UI[p.meta.id] || {};
    const pr = typeof ui.primary === 'function' ? ui.primary(p) : ui.primary;
    return pr && !pr.act.endsWith('manage') && !pr.act.endsWith('open-web')
      ? `<button class="btn btn-sm" data-act="${esc(pr.act)}" data-id="${esc(p.meta.id)}">${esc(ui.title || p.meta.name)}：${esc(pr.label)}</button>` : '';
  }).join('');

  const embyOn = Boolean(CONFIG.emby_url && CONFIG.emby_token_set) ||
    PATCHES.some(p => ['emby-poster-sync', 'library-cover-sync'].includes(p.meta.id) && patchEnabled(p));
  const kpi = (label, id, value) =>
    `<div class="ov-kpi"><span class="ov-kpi__label">${label}</span><span class="ov-kpi__value" id="${id}">${value}</span></div>`;
  $('#ov-body').innerHTML = `${alerts ? `<div class="ov-alerts">${alerts}</div>` : ''}${banner}
    <div class="panel ov-kpis">
      ${kpi('已开启功能', 'ov-enabled', `${enabled.length} / ${vis.length}`)}
      ${kpi('Emby 连接', 'ov-emby', embyOn ? '检测中…' : '未配置')}
      ${kpi('最近备份', 'ov-backup', '<span class="skeleton"></span>')}
    </div>
    <div class="ov-actions">
      <span class="ov-actions__label">常用操作</span>${quick}
      <button class="btn btn-sm" data-nav="backups">创建 / 回滚备份</button>
    </div>
    <section class="panel">
      <div class="ov-panel__head"><h3 class="ov-title">最近活动</h3></div>
      <div id="ov-activity"><div class="ov-skeleton"><span class="skeleton"></span><span class="skeleton"></span><span class="skeleton"></span></div></div>
    </section>`;

  const live = () => seq === overviewSeq && currentView === 'home';
  const setKpi = (id, text, cls, title = '') => {
    const el = live() && $(id);
    if (el) {
      el.textContent = text;
      if (cls) el.dataset.tone = cls; else delete el.dataset.tone;
      if (title) el.title = title; else el.removeAttribute('title');
    }
  };
  if (embyOn) {
    api('/api/test/emby', { method: 'POST', body: {} })
      .then(r => setKpi('#ov-emby', r.ok ? '在线' : '离线', r.ok ? 'ok' : 'err'))
      .catch(() => setKpi('#ov-emby', '离线', 'err'));
  }
  api('/api/backups').then(r => {
    const latest = (r.backups || []).map(b => b.created_at).filter(Boolean).sort().pop();
    setKpi('#ov-backup', formatBackupDate(latest), '', latest || '');
  }).catch(() => setKpi('#ov-backup', '—'));
  api('/api/logs?type=app&lines=300').then(r => {
    const rows = [];
    for (const raw of (r.lines || []).slice().reverse()) {
      const m = LOG_RE.exec(String(raw).trim());
      if (!m || m[3] === 'http') continue;
      const lv = (m[2] || '').toUpperCase();
      if (lv === 'DEBUG') continue;
      rows.push(`<div class="ov-act ${lv === 'ERROR' ? 'err' : lv.startsWith('WARN') ? 'warn' : ''}">
        <time>${esc(m[1].slice(11, 16))}</time><i class="ov-act__dot"></i><span>${esc(m[4])}</span></div>`);
      if (rows.length >= 6) break;
    }
    const el = live() && $('#ov-activity');
    if (el) el.innerHTML = rows.join('') || '<div class="empty-state"><b>暂无活动</b>开启功能或执行操作后，这里会记录最近发生的事。</div>';
  }).catch(() => { const el = live() && $('#ov-activity'); if (el) el.innerHTML = '<div class="empty-state"><b>日志加载失败</b>可到「日志」页查看原始记录。</div>'; });
}

const VALID_TABS = new Set(['home', 'backups', 'logs', 'config']);
function navigate(view) {
  if (!view || (!VALID_TABS.has(view) && !view.startsWith('group:'))) {
    view = 'home';
  }
  if (view.startsWith('group:')) {
    if (NAV.length && !NAV.some(g => 'group:' + g.id === view)) view = 'group:' + NAV[0].id;
    else if (!NAV.length) view = 'home';
  }
  currentView = view;
  try { localStorage.setItem(VIEW_KEY, view); } catch (_) {}
  const tab = view === 'group:docker' ? 'icons' : (view.startsWith('group:') ? 'patches' : view);
  ['home', 'icons', 'patches', 'config', 'backups', 'logs'].forEach(t =>
    $('#tab-' + t).classList.toggle('hidden', t !== tab));
  document.body.classList.toggle('view-icons', tab === 'icons');
  document.querySelectorAll('.nav-item[data-nav]').forEach(b => {
    if (b.dataset.nav === view) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  if (tab === 'home') renderOverview();
  if (tab === 'icons') renderIconsPage();
  if (tab === 'patches') renderPatchGroup();
  if (tab === 'backups') loadBackups();
  if (tab === 'logs') loadLogs();
}

let navBooted = false;
let patchesReqSeq = 0;
async function loadPatches(prefetched = null) {
  const seq = ++patchesReqSeq;
  const res = prefetched || await api('/api/patches');
  if (seq !== patchesReqSeq) return;
  PATCHES = res.patches || [];
  renderNav();
  if (!navBooted) {
    navBooted = true;
    navigate(currentView);        // 恢复上次打开的页面
  } else if (currentView === 'group:docker') {
    renderIconsPage({ refreshActiveTab: false });
  } else if (currentView.startsWith('group:')) {
    renderPatchGroup();
  } else if (currentView === 'home') {
    renderOverview();
  }
}

/* ---------- 后台设置表单绑定 ---------- */
function syncSecretInput(el) {
  const k = el.dataset.k || el.dataset.fk;
  if (!k) return;
  if (el.dataset.origPlaceholder === undefined) el.dataset.origPlaceholder = el.placeholder || '';
  const isSet = Boolean(CONFIG[k + '_set']);
  el.value = '';
  delete el.dataset.cleared;
  el.placeholder = isSet ? '已配置，留空保持不变；输入新值覆盖' : el.dataset.origPlaceholder;
  const clearBtn = el.closest('.secret-input-wrap')?.querySelector(`[data-clear-secret="${k}"]`);
  if (clearBtn) clearBtn.classList.toggle('hidden', !isSet);
}

function renderConfigForm() {
  setConfigDirty(false);
  document.querySelectorAll('#tab-config [data-k]').forEach(el => {
    const k = el.dataset.k;
    if (SECRET_FIELDS.has(k)) {
      syncSecretInput(el);
      return;
    }
    const v = CONFIG[k] ?? '';
    if (el.dataset.bool) {
      el.value = (v === true || v === 'true') ? 'true' : 'false';
    } else if (el.dataset.array) {
      el.value = Array.isArray(v) ? v.join(',') : v;
    } else {
      el.value = v;
    }
  });
}

function collectConfigFields(root, attr = 'k') {
  const out = {};
  root.querySelectorAll(`[data-${attr}]`).forEach(el => {
    const key = el.dataset[attr];
    let v = el.value.trim();
    if (el.dataset.secret || SECRET_FIELDS.has(key)) {
      if (el.dataset.cleared === '1' && v === '') out[key] = '';
      else if (v !== '') out[key] = v;
      return;
    }
    if (el.dataset.bool) {
      v = (v === 'true' || v === true);
    } else if (el.dataset.array) {
      v = v ? v.split(',').map(s => s.trim()).filter(Boolean) : [];
    } else if (el.type === 'number' && v === '' && el.dataset.min) {
      return;
    } else if (el.type === 'number') {
      v = v === '' ? 0 : Number(v);
    }
    out[key] = v;
  });
  return out;
}

function collectConfigFromTabs() {
  return collectConfigFields($('#tab-config'), 'k');
}

/* ---------- 备份列表 ---------- */
function backupStatus(b) {
  if (b.reverted || b.phase === 'reverted') return '<span class="badge off">已回滚</span>';
  if (b.phase === 'rollback-pending') return '<span class="badge warn">回滚未完成</span>';
  if (b.phase === 'pending') return '<span class="badge warn">应用未完成</span>';
  return b.applied ? '<span class="badge ok">已应用</span>' : '<span class="badge warn">未完成</span>';
}

let backupsReqSeq = 0;
async function loadBackups() {
  const seq = ++backupsReqSeq;
  const res = await api('/api/backups');
  if (seq !== backupsReqSeq) return;
  const nameOf = (id) => (PATCHES.find(p => p.meta.id === id)?.meta.name) || id;
  const rows = (res.backups || []).map(b => `<tr>
    <td class="muted nowrap cell-mono" title="${esc(b.backup_id)}">${esc(String(b.backup_id).split('-').pop())}</td>
    <td><b>${esc(nameOf(b.patch_id))}</b></td>
    <td class="muted nowrap">${esc(b.created_at)}</td>
    <td class="nowrap">${esc(b.items)} 项</td>
    <td class="nowrap">${backupStatus(b)}</td>
    <td class="nowrap">
      <div class="cell-actions">
        ${b.reverted ? '' : `<button class="btn btn-sm" data-rb="${esc(b.backup_id)}">预演回滚</button>`}
        ${b.in_use_by
          ? `<button class="btn btn-sm ghost" disabled title="${esc(nameOf(b.in_use_by))} 当前生效的恢复点：停用该功能或先回滚后才能删除">删除</button>`
          : `<button class="btn btn-sm ghost" data-del-backup="${esc(b.backup_id)}" data-applied="${Boolean(!b.reverted)}" title="删除此备份记录">删除</button>`}
      </div>
    </td>
  </tr>`).join('');
  $('#backup-body').innerHTML = rows || '<tr><td colspan="6"><div class="empty-state"><b>还没有备份记录</b>每次启用功能前，工具箱都会先自动快照，之后可在这里预演并还原。</div></td></tr>';
}

/* ---------- 日志 / 环境 ---------- */
let lastLogLines = [];
async function loadLogs() {
  const type = $('#log-type').value;
  const res = await api(`/api/logs?type=${type}&lines=300`);
  lastLogLines = res.lines || [];
  renderLogs(lastLogLines);
}

/* ---------- 日志解析与渲染 ----------
   原始格式：[2026-09-22 09:45:18] [INFO] [http] 127.0.0.1 "GET / HTTP/1.1" 200 -
   之前整段塞进 <pre>，一屏同色小字找不到重点。现拆成三栏并按级别着色：
   时间（弱化、常显）· 级别（色码徽标）· 内容（标签突显 + 关键词高亮）。 */
const LOG_RE = /^\[([\d\-: ]+)\]\s*\[(\w+)\]\s*(?:\[([^\]]+)\])?\s*([\s\S]*)$/;

function renderLogs(lines) {
  const view = $('#log-view');
  if (!lines.length) {
    view.innerHTML = '<div class="log-empty">暂无日志</div>';
    return;
  }
  const filter = (view.dataset.filter || '').toUpperCase();
  const rows = [];
  for (const raw of lines) {
    const m = LOG_RE.exec(String(raw).trim());
    let time = '', level = 'INFO', tag = '', msg = String(raw);
    if (m) { time = m[1]; level = (m[2] || 'INFO').toUpperCase(); tag = m[3] || ''; msg = m[4] || ''; }
    const kind = level === 'WARN' ? 'WARNING' : level;
    if (filter && kind !== filter) continue;
    const cls = ({ ERROR: 'err', WARNING: 'warn', INFO: 'info', DEBUG: 'dbg' })[kind] || 'dbg';
    rows.push(
      '<div class="log-row ' + cls + '">' +
        '<span class="log-time" title="' + esc(time) + '">' + esc(time.slice(11) || time) + '</span>' +
        '<span class="log-lv">' + esc(kind === 'WARNING' ? 'WARN' : kind) + '</span>' +
        '<span class="log-msg">' +
          (tag ? '<span class="log-tag">' + esc(tag) + '</span>' : '') +
          highlightLog(esc(msg)) +
        '</span>' +
      '</div>');
  }
  view.innerHTML = rows.join('') || '<div class="log-empty">当前筛选下没有日志</div>';
  view.scrollTop = 0;
}

/** 高亮日志里的关键信息：HTTP 状态码（仅匹配请求引号后的状态位）、失败字样、成功字样。 */
function highlightLog(text) {
  return text
    .replace(/(&quot;\s+)(5\d\d)\b/g, '$1<b class="log-hl err">$2</b>')
    .replace(/(&quot;\s+)(4\d\d)\b/g, '$1<b class="log-hl warn">$2</b>')
    .replace(/(&quot;\s+)(200|204|304)\b/g, '$1<b class="log-hl ok">$2</b>')
    .replace(/(失败|错误|异常|未找到|不支持)/g, '<b class="log-hl err">$1</b>')
    .replace(/(已启用|已生效|已启动|已停止|成功|就绪)/g, '<b class="log-hl ok">$1</b>');
}

async function loadEnv() {
  const env = await api('/api/env');
  // 面板只取版本号渲染左上角徽标。运行环境明细属于排障信息，
  // 需要时用 `fntools doctor` 看（比界面里那几行更全），不再占用首页版面；
  // 徽标也不再附带运行身份（root）—— 那同样是排障信息，不是日常要读的。
  $('#ver').textContent = 'v' + env.app_version;
}


/* ---------- 统一事件处理 ---------- */
/* 设置页「有未保存的修改」提示：任何输入触发，表单重新渲染（启动、保存成功）时复位。 */
function setConfigDirty(dirty) {
  const hint = $('#save-hint');
  if (!hint) return;
  hint.classList.toggle('is-dirty', dirty);
  hint.textContent = dirty ? '有未保存的修改' : '修改后点击保存生效';
}

document.addEventListener('input', (e) => {
  if (e.target.closest('#tab-config')) setConfigDirty(true);
});

document.addEventListener('input', (e) => {
  const input = e.target.closest('input[data-k], input[data-fk]');
  if (!input) return;
  const k = input.dataset.k || input.dataset.fk;
  if (SECRET_FIELDS.has(k) && input.value !== '') {
    delete input.dataset.cleared;
  }
});

document.addEventListener('click', async (e) => {
  const clearSecretBtn = e.target.closest('[data-clear-secret]');
  if (clearSecretBtn) {
    const input = clearSecretBtn.closest('.secret-input-wrap')?.querySelector('input');
    if (input) {
      input.value = '';
      input.dataset.cleared = '1';
      setConfigDirty(true);
      input.placeholder = '已标记清除，保存后生效';
      clearSecretBtn.classList.add('hidden');
      input.focus();
    }
    return;
  }

  // 侧栏导航与正文里的「前往设置」链接
  const navBtn = e.target.closest('[data-nav], [data-nav-link]');
  if (navBtn) {
    e.preventDefault();
    const patchOpen = navBtn.dataset.patchOpen;
    if (patchOpen) {
      openRows.add(patchOpen);
      const iconTabMap = {
        'docker-icon-manager': 'images',
        'compose-icons': 'compose',
        'fnos-app-icons': 'apps',
      };
      if (iconTabMap[patchOpen]) {
        openIconWorkbench(iconTabMap[patchOpen]).catch(() => {});
        return;
      }
    }
    navigate(navBtn.dataset.nav || navBtn.dataset.navLink);
    return;
  }

  // 展开 / 收起功能栏：局部切换 DOM，不销毁其他已展开行里未保存的表单
  const head = e.target.closest('.feature-head');
  if (head && (e.target.closest('[data-expand]') ||
      !e.target.closest('button, label, input, select, a'))) {
    const row = head.closest('.feature-row');
    const id = row.dataset.feature;
    const isOpen = openRows.has(id);
    if (isOpen) {
      openRows.delete(id);
      row.classList.remove('is-open');
      row.querySelector('.feature-detail')?.remove();
    } else {
      openRows.add(id);
      row.classList.add('is-open');
      const p = PATCHES.find(x => x.meta.id === id);
      if (p) {
        const ui = FEATURE_UI[id] || {};
        const st = p.status || {};
        const usable = Boolean(st.available) && (!ui.needsEnabled || st.enabled);
        row.insertAdjacentHTML('beforeend', featureDetail(p, ui, usable));
      }
    }
    const chevron = row.querySelector('[data-expand]');
    const pName = PATCHES.find(x => x.meta.id === id)?.meta.name || '';
    if (chevron) {
      chevron.setAttribute('aria-expanded', String(!isOpen));
      chevron.setAttribute('aria-label', `${!isOpen ? '收起' : '展开'}${pName}`);
    }
    return;
  }

  // 首次使用：开启推荐功能
  const recBtn = e.target.closest('#btn-enable-recommended');
  if (recBtn) {
    enableRecommended(recBtn);
    return;
  }

  // 一键清理已回滚记录
  const pruneBtn = e.target.closest('#btn-prune-reverted');
  if (pruneBtn) {
    if (!await askConfirm({
    title: '清理已回滚记录',
    desc: '将删除所有状态为「已回滚」的历史备份记录及其磁盘快照。',
    note: '这些快照已经回滚过，删除后不再需要；不影响当前生效的补丁。',
    confirmText: '清理',
  })) return;
    pruneBtn.disabled = true;
    try {
      const r = await api('/api/backups/prune-reverted', { method: 'POST', body: {} });
      toast(r.message || `已清理 ${r.count || 0} 条记录`, r.ok ? 'ok' : 'err');
      await loadBackups();
    } catch (err) {
      toast('清理备份失败：' + err.message, 'err');
    } finally {
      pruneBtn.disabled = false;
    }
    return;
  }

  // 删除指定备份
  const delBtn = e.target.closest('[data-del-backup]');
  if (delBtn) {
    const bid = delBtn.dataset.delBackup;
    const isApplied = delBtn.dataset.applied === 'true';
    const msg = isApplied
      ? '该备份尚未回滚，删除后将无法通过此快照还原。确认删除该备份记录？'
      : '确认删除该备份记录？';
    if (!await askConfirm({
    title: '删除这条备份',
    desc: msg,
    danger: true,
    confirmText: '删除',
  })) return;
    delBtn.disabled = true;
    try {
      const r = await api(`/api/backups/${encodeURIComponent(bid)}`, { method: 'DELETE' });
      toast(r.ok ? '备份记录已删除' : ('删除失败：' + (r.error || '未知错误')), r.ok ? 'ok' : 'err');
      await loadBackups();
    } catch (err) {
      toast('删除备份失败：' + err.message, 'err');
    } finally {
      delBtn.disabled = false;
    }
    return;
  }

  // 回滚指定备份
  const rbBtn = e.target.closest('[data-rb]');
  if (rbBtn) {
    showBackupPreview(rbBtn.dataset.rb);
    return;
  }

  // 补丁动作按钮
  const actBtn = e.target.closest('[data-act]');
  if (!actBtn) return;
  const act = actBtn.dataset.act;
  const pid = actBtn.dataset.id;

  if (act === 'dry-run') {
    actBtn.disabled = true;
    try {
      const r = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: { dry_run: true } });
      toast(`预演完成：${r.message || '就绪'}`, r.ok ? 'ok' : 'err');
      (r.actions || []).forEach(a => toast('· ' + a));
      (r.warnings || []).forEach(a => toast('! ' + a, 'err'));
    } catch (err) {
      toast('预演失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'reapply') {
    const patch = PATCHES.find(p => p.meta.id === pid);
    if (!patch || !canReapply(patch)) return;
    actBtn.disabled = true;
    try {
      const path = `/api/patches/${encodeURIComponent(pid)}/enable`;
      const plan = await api(path, { method: 'POST', body: { dry_run: true } });
      if (!plan.ok || plan.warnings?.some(warning => /预演|清理/.test(warning))) {
        toast([plan.message, ...(plan.warnings || [])].filter(Boolean).join(' · ') || '兼容性检查未通过', 'err');
        return;
      }
      actBtn.disabled = false;
      const proceed = await askConfirm({
        title: `重新应用${patch.meta.name}`, desc: plan.message, list: plan.actions || [],
        note: ['执行时会再次检查当前版本与文件。', ...(plan.warnings || [])].join(' '), confirmText: '重新应用',
      });
      if (!proceed) return;
      actBtn.disabled = true;
      const r = await api(path, { method: 'POST', body: {} });
      toast(r.ok ? `重新应用成功：${r.message || ''}` : `重新应用失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
      await loadPatches();
    } catch (err) {
      toast('重新应用失败：' + err.message, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'poster-exceptions') {
    showPosterExceptions();
  } else if (act === 'lyrics-import-candidates') {
    showLyricsImportCandidates();
  } else if (act === 'video-nfo') {
    showVideoNfo();
  } else if (act === 'diagnose') {
    actBtn.disabled = true;
    try {
      const r = await api('/api/patch-custom/emby-poster-sync/diagnose', { method: 'POST', body: { limit: 30 } });
      if (!r.ok) { toast('诊断失败：' + (r.error || '未知原因'), 'err'); return; }
      showDiagnose(r);
    } catch (err) {
      toast('诊断失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'poll' || act === 'poll-force') {
    const force = act === 'poll-force';
    if (force && !await askConfirm({
    title: '全量重新同步 Emby 海报',
    desc: '将重新处理全部 Emby 条目，已匹配影片的海报、背景和 Logo 会被 Emby 当前图片覆盖，耗时较长。',
    confirmText: '开始重新同步',
  })) return;
    actBtn.disabled = true;
    try {
      const r = await api('/api/patch-custom/emby-poster-sync/poll', { method: 'POST', body: { dry_run: false, force } });
      const extra = r.message ? `　${r.message}` : '';
      toast(`扫描完成：检查 ${r.checked || 0}，变化 ${r.changed || 0}，同步 ${r.synced?.length || 0}，未匹配 ${r.unmatched?.length || 0}，失败 ${r.errors?.length || 0}${extra}`,
            r.ok === false || r.errors?.length ? 'err' : 'ok');
      await loadPatches();
    } catch (err) {
      toast('扫描失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'poster-unlock') {
    const base = '/api/patch-custom/emby-poster-sync/unlock-locked';
    actBtn.disabled = true;
    try {
      const plan = await api(base, { method: 'POST', body: { dry_run: true } });
      if (!plan.count) { toast('没有需要解除的锁定（只处理本版本起由工具箱同步过的条目）'); return; }
      if (!await askConfirm({
        title: '解除海报锁定',
        desc: `将解除 ${plan.count} 个条目由工具箱同步时加上的图片锁定，图片本身不变；之后飞牛影视「刷新元数据」可能用刮削图覆盖。`,
        confirmText: '解除锁定',
      })) return;
      const r = await api(base, { method: 'POST', body: { dry_run: false } });
      toast(`已解除 ${r.unlocked?.length || 0} 个，失败 ${r.errors?.length || 0}`, r.errors?.length ? 'err' : 'ok');
      (r.errors || []).forEach(e => toast(`! ${e.name || e.guid}：${e.error}`, 'err'));
    } catch (err) {
      toast('解除锁定失败：' + err.message, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'danmaku-sync') {
    actBtn.disabled = true;
    try {
      const r = await api('/api/patches/danmaku/enable', { method: 'POST', body: {} });
      toast(r.ok ? (r.message || '已应用') : ('应用失败：' + (r.message || '未知原因')), r.ok ? 'ok' : 'err');
      (r.warnings || []).forEach(w => toast('! ' + w, 'err'));
    } catch (err) {
      toast('应用失败：' + err.message, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'danmaku-test') {
    actBtn.disabled = true;
    try {
      const r = await api('/api/patch-custom/danmaku/status');
      toast(r.reachable ? `${r.message}（${r.server} ${r.version}）` : (r.message || '无法连接御坂'),
            r.reachable ? 'ok' : 'err');
    } catch (err) {
      toast('测试失败：' + err.message, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'libcover-plan' || act === 'libcover-sync' || act === 'libcover-restore') {
    const base = '/api/patch-custom/library-cover-sync';
    if (act === 'libcover-restore' && !await askConfirm({
      title: '还原默认封面',
      desc: '已同步的媒体库将恢复为飞牛自动拼图封面；若保持启用，下次检查会再次同步。',
      confirmText: '还原',
    })) return;
    actBtn.disabled = true;
    try {
      const r = await api(`${base}/${act === 'libcover-plan' ? 'plan' : act === 'libcover-sync' ? 'sync' : 'restore-default'}`,
                          { method: 'POST', body: {} });
      if (act === 'libcover-plan') {
        if (r.ok === false) { toast('预览失败：' + (r.message || '未知原因'), 'err'); return; }
        (r.items || []).forEach(i => toast(`${i.title} ← ${i.file ? i.file.split('/').pop() : '—'}：${i.reason || i.action}`));
      } else if (act === 'libcover-sync') {
        toast(`同步完成：已同步 ${r.synced?.length || 0} 个，失败 ${r.errors?.length || 0}`, r.errors?.length ? 'err' : 'ok');
        (r.errors || []).forEach(e => toast(`! ${e.title}：${e.error}`, 'err'));
      } else {
        toast(`已还原 ${r.restored?.length || 0} 个，失败 ${r.errors?.length || 0}`, r.errors?.length ? 'err' : 'ok');
      }
      await loadPatches();
    } catch (err) {
      toast('操作失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'upgrade-patch') {
    actBtn.disabled = true;
    try {
      const r = await api(`/api/patches/${actBtn.dataset.id}/enable`, { method: 'POST', body: {} });
      toast(r.ok ? `已平滑升级：${r.message || '生效'}` : `升级失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
      await loadPatches();
    } catch (err) {
      toast('升级失败：' + err, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'music-metadata-drift') {
    const label = actBtn.textContent;
    actBtn.disabled = true;
    actBtn.textContent = '检测中…';
    toast('正在对比文件内嵌标签与飞牛库里的值，请稍候…', '');
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/metadata-drift');
      if (!r.ok) throw new Error(r.error || '检测失败');
      showMetadataDrift(r.data);
    } catch (err) {
      toast('检测失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
      actBtn.textContent = label;
    }
  } else if (act === 'music-fill-missing-years') {
    actBtn.disabled = true;
    const label = actBtn.textContent;
    actBtn.textContent = '读取歌曲时间…';
    try {
      const token = readMusicToken();
      if (!token) throw new Error('请先在当前浏览器登录飞牛音乐，再回来补全年份');
      const preview = await api('/api/patch-custom/music-artist-enhancer/missing-years');
      if (!preview.ok) throw new Error(preview.error || '扫描失败');
      const items = preview.data?.items || [];
      if (!items.length) {
        const checked = preview.data?.checked || 0;
        toast(checked ? `检查了 ${checked} 首年份为空的歌曲，内嵌时间字段没有可补年份` : '曲库里没有空缺年份', '');
        return;
      }
      const samples = items.slice(0, 6).map(i => `${i.title || '未命名歌曲'}：${i.year}`).join('；');
      if (!await askConfirm({
        title: '补齐空缺年份',
        desc: `从歌曲内嵌的时间字段找到 ${items.length} 首可补年份的曲目。${samples ? `示例：${samples}${items.length > 6 ? '……' : ''}` : ''}`,
        list: [
          '只补飞牛音乐里目前为空的年份，不覆盖已有年份',
          '年份只读取歌曲自身的 YEAR / DATE / RELEASEDATE 等时间字段',
          '标题、专辑、歌手、封面、收藏、播放历史和歌单均不改动',
        ],
        confirmText: '补全年份',
      })) return;

      let refreshed = 0, failed = 0, alreadySet = 0;
      const batchSize = 100;
      for (let i = 0; i < items.length; i += batchSize) {
        actBtn.textContent = `补齐中 ${Math.min(i + batchSize, items.length)} / ${items.length}`;
        const r = await api('/api/patch-custom/music-artist-enhancer/refresh-missing-years', {
          method: 'POST',
          body: { guids: items.slice(i, i + batchSize).map(x => x.guid), token },
        });
        if (!r.ok) throw new Error(r.error || r.data?.error || '写入失败');
        refreshed += r.data?.refreshed || 0;
        failed += r.data?.failed_count || 0;
        alreadySet += r.data?.already_set || 0;
      }
      toast(`年份补齐完成：写入 ${refreshed} 首${alreadySet ? `，跳过已有年份 ${alreadySet} 首` : ''}${failed ? `，失败 ${failed} 首` : ''}`, failed ? 'err' : 'ok');
      await loadPatches();
    } catch (err) {
      toast('补全年份失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
      actBtn.textContent = label;
    }
  } else if (act === 'music-import-local' || act === 'music-force-refresh') {
    const force = act === 'music-force-refresh';
    if (force && !await askConfirm({
    title: '重导本地封面',
    desc: '忽略时间戳，把本地 artist.jpg 全部重新导入一遍。',
    list: [
      '只处理歌手封面，不改动曲目标题 / 歌手 / 风格等内嵌信息',
      '已是最新的歌手会一并重导，耗时略长',
    ],
    confirmText: '重导封面',
  })) {
      return;
    }
    actBtn.disabled = true;
    toast(force ? '正在强制刷新本地封面...' : '正在扫描本地 artist.jpg 并导入官方封面库...', '');
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/scan-import-local', {
        method: 'POST',
        body: { force },
      });
      if (r.ok && r.data) {
        const upToDate = r.data.up_to_date_count || 0;
        toast(force
          ? `强制刷新完成！已重新导入 ${r.data.imported_count || 0} 位歌手封面。`
          : `导入完成：新导入 ${r.data.imported_count || 0} 位${upToDate ? `，${upToDate} 位已是最新` : ''}。`, 'ok');
      } else {
        toast('导入未完成：' + (r.error || '未知原因'), 'err');
      }
      await loadPatches();
    } catch (err) {
      toast('导入失败：' + err, 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'save-feature') {
    const row = actBtn.closest('.feature-row');
    const body = collectConfigFields(row, 'fk');
    actBtn.disabled = true;
    try {
      const r = await api('/api/config', { method: 'POST', body });
      if (!r.ok) throw new Error(r.error || '保存失败');
      CONFIG = r.config || { ...CONFIG, ...body };
      row.querySelectorAll('[data-secret]').forEach(syncSecretInput);
      // 已开启的功能重新应用一次，让新设置立即生效（如网页按钮的显示、演职人员过滤范围）
      const p = PATCHES.find(x => x.meta.id === pid);
      if (p?.status?.enabled) {
        const res = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: {} });
        if (!res.ok) throw new Error(res.message || '重新应用失败');
      }
      toast('设置已保存', 'ok');
      await loadPatches();
    } catch (err) {
      toast('保存失败：' + (err.message || err), 'err');
    } finally {
      actBtn.disabled = false;
    }
  } else if (act === 'music-open-web') {
    window.open(`${musicWebOrigin()}/music/artists`, '_blank');
  } else if (act === 'docker-manage') {
    openIconWorkbench('images').catch(err => toast('打开图标工作台失败：' + err.message, 'err'));
  } else if (act === 'docker-auto') {
    dockerAutoMatch().catch(err => toast('自动匹配失败：' + err.message, 'err'));
  } else if (act === 'docker-cache-all') {
    dockerCacheAll().catch(err => toast('图标库下载失败：' + err.message, 'err'));
  } else if (act === 'appicon-manage') {
    openIconWorkbench('apps').catch(err => toast('打开图标工作台失败：' + err.message, 'err'));
  } else if (act === 'compose-manage') {
    openIconWorkbench('compose').catch(err => toast('打开图标工作台失败：' + err.message, 'err'));
  }
});

/* 飞牛音乐与 fnOS 网页同端口（http 5666 / https 5667），面板独立运行在 18080。
   「打开飞牛音乐」需指向音乐服务的绝对地址；面板被反代到其它端口时沿用当前地址。 */
let MUSIC_WEB = null;
function musicWebOrigin() {
  const statusWeb = (typeof PATCHES !== 'undefined' && Array.isArray(PATCHES))
    ? PATCHES.find(x => x.meta?.id === 'music-artist-cover')?.status?.details?.music_web
    : null;
  const web = MUSIC_WEB || statusWeb || {};
  const panelPort = String(web.panel_port || 18080);
  if (location.port !== panelPort) return location.origin;
  const port = location.protocol === 'https:' ? (web.https_port || 5667) : (web.http_port || 5666);
  return `${location.protocol}//${location.hostname}:${port}`;
}

/* ---------- Switch Toggle 事件 ---------- */
document.addEventListener('change', async (e) => {
  const toggle = e.target.closest('[data-act="toggle"]');
  if (!toggle) return;
  const pid = toggle.dataset.id;
  const wantEnable = toggle.checked;

  const confirmRule = FEATURE_UI[pid]?.confirmToggle;
  if (confirmRule) {
    const promptOpts = typeof confirmRule === 'function'
      ? confirmRule(wantEnable)
      : (wantEnable ? {
        title: '净化歌手列表',
        desc: '将全库曲目的歌手对齐为专辑艺术家，重写歌手关联。',
        list: ['合唱 / 客串歌手 → 统一归入对应专辑的主艺术家', '没有独立专辑的客串歌手 → 从歌手列表移除'],
        note: '执行前会逐行记录原始关联，关闭开关即可还原。',
        danger: true,
        confirmText: '开始净化',
      } : {
        title: '还原原始歌手',
        desc: '按净化时的逐行记录还原曲目与歌手的关联。',
        note: '净化后又被修改过的数据会保留并提示，不会强行覆盖。',
        confirmText: '还原',
      });
    if (promptOpts && !await askConfirm(promptOpts)) {
      toggle.checked = !wantEnable;
      return;
    }
  }

  toggle.disabled = true;
  try {
    if (wantEnable) {
      const r = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: {} });
      toast(r.ok ? `已启用：${r.message || '生效'}` : `启用失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
      if (!r.ok) toggle.checked = false;
    } else {
      const r = await api(`/api/patches/${pid}/disable`, { method: 'POST', body: {} });
      toast(r.ok ? `已停用：${r.message || '完成'}` : `停用失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
      if (!r.ok) toggle.checked = true;
    }
    await loadPatches();
  } catch (err) {
    toast('操作失败：' + err, 'err');
    toggle.checked = !wantEnable;
  } finally {
    toggle.disabled = false;
  }
});

/* ---------- 一键开启推荐 (含 UI 优化) ---------- */
async function enableRecommended(btn) {
  btn.disabled = true;
  try {
    const res = await api('/api/patches/enable-recommended', { method: 'POST', body: {} });
    if (res.ok && res.results) {
      let count = 0;
      for (const item of res.results) {
        if (item.ok) {
          count++;
          toast(`[推荐] ${item.name}：${item.message}`, 'ok');
        } else {
          toast(`[推荐] ${item.name} 失败：${item.message}`, 'err');
        }
      }
      toast(`推荐功能处理完毕，已生效 ${count} 项`, 'ok');
    } else {
      toast('一键开启推荐功能未成功：' + (res.error || '未知错误'), 'err');
    }
    await loadPatches();
  } catch (e) {
    toast('请求失败：' + e, 'err');
  } finally {
    btn.disabled = false;
  }
}

/* ---------- 刷新 / 保存 / 回滚全部 ---------- */
$('#refresh').onclick = async () => {
  const btn = $('#refresh');
  if (btn.disabled) return;
  btn.disabled = true;
  btn.classList.add('is-spinning');
  try {
    const tasks = [loadPatches(), loadBackups(), loadEnv()];
    if (currentView === 'group:docker') tasks.push(ensureIconWorkbench().activate({ refreshActiveTab: true, refreshUsed: true }));
    await Promise.all(tasks);
    toast('已刷新最新状态', 'ok');
  } catch (err) {
    toast('刷新失败：' + err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.classList.remove('is-spinning');
  }
};

$('#save-config').onclick = async () => {
  const btn = $('#save-config');
  // 保存会连带重新应用受影响的已启用补丁，可能要好几秒 ——
  // 只禁用按钮不给文字反馈，用户会以为没点上（提交反馈是表单类交互的硬要求）。
  const label = btn.querySelector('span') || btn;
  const original = label.textContent;
  btn.disabled = true;
  label.textContent = '正在保存…';
  try {
    const data = collectConfigFromTabs();
    const changedKeys = Object.keys(data).filter(k =>
      SECRET_FIELDS.has(k) || JSON.stringify(data[k]) !== JSON.stringify(CONFIG[k]));
    const affectedIds = new Set();
    for (const k of changedKeys) {
      (CONFIG_PATCH_DEPS[k] || []).forEach(id => affectedIds.add(id));
    }

    const r = await api('/api/config', { method: 'POST', body: data });
    if (r.ok) {
      CONFIG = r.config || CONFIG;
      toast('设置已保存', 'ok');
      // 地址改了却没给新凭据：后端已清空旧凭据，防止发往新地址
      if (r.cleared?.length) toast(`地址已变更，已清空对应凭据（${r.cleared.join('、')}），请重新填写`, 'warn');
      renderConfigForm();

      // 仅重新应用依赖本次变动配置项的已启用补丁，不误触无关或实验性功能
      const activeInjects = PATCHES.filter(p => p.status?.enabled && affectedIds.has(p.meta.id));
      if (activeInjects.length > 0) {
        label.textContent = '同步已启用功能…';
        toast('正在为相关已启用功能同步最新设置...', '');
        const failures = [];
        for (const p of activeInjects) {
          try {
            const res = await api(`/api/patches/${p.meta.id}/enable`, { method: 'POST', body: {} });
            if (!res.ok) failures.push(`${p.meta.name}：${res.message || '重新应用失败'}`);
          } catch (e) {
            failures.push(`${p.meta.name}：${e.message || e}`);
          }
        }
        await loadPatches();
        if (failures.length) {
          toast('部分功能重新应用失败：' + failures.join('；'), 'err');
        } else {
          toast('相关功能已自动重新应用', 'ok');
        }
      } else {
        await loadPatches();
      }
    } else {
      toast('保存失败：' + (r.error || '未知错误'), 'err');
    }
  } catch (err) {
    toast('保存发生异常：' + (err.message || err), 'err');
  } finally {
    btn.disabled = false;
    label.textContent = original;
  }
};

$('#rollback-all').onclick = async () => {
  if (!await askConfirm({
    title: '回滚全部补丁',
    desc: '所有被补丁修改过的文件都会精确还原到修改前的状态。',
    list: ['页面增强与系统文件改动 → 还原到修改前', '影视、音乐页面里新增的按钮会消失'],
    note: '已同步到影视或音乐里的图片不会因此恢复，需要在那里手动改回。',
    danger: true,
    confirmText: '全部还原',
  })) return;
  const btn = $('#rollback-all');
  btn.disabled = true;
  try {
    const r = await api('/api/rollback-all', { method: 'POST', body: {} });
    const results = r.results || [];
    const skipped = results.reduce((sum, x) => sum + (x.skipped?.length || 0), 0);
    const errors = results.reduce((sum, x) => sum + (x.errors?.length || 0), 0)
      + (r.disabled || []).filter(x => !x.ok).length;
    toast(`回滚${skipped || errors || !r.ok ? '部分完成' : '完成'}：${results.length} 个补丁，跳过 ${skipped}，失败 ${errors}`,
      skipped || errors || !r.ok ? 'err' : 'ok');
    await Promise.all([loadPatches(), loadBackups()]);
  } catch (err) {
    toast('全部回滚失败：' + err.message, 'err');
  } finally {
    btn.disabled = false;
  }
};

// 就地测试连接：结果直接显示在按钮旁（同时保留 toast），不必猜是否成功
function bindConnTest(btnSel, resultSel, url, name) {
  const btn = $(btnSel), out = $(resultSel), label = btn.textContent;
  btn.onclick = async () => {
    btn.disabled = true;
    btn.textContent = '测试中…';
    out.className = 'test-result';
    out.textContent = '';
    try {
      const r = await api(url, { method: 'POST', body: collectConfigFromTabs() });
      const msg = r.message || r.error || (r.ok ? '连接成功' : '连接失败');
      out.className = 'test-result ' + (r.ok ? 'ok' : 'err');
      out.textContent = (r.ok ? '✓ ' : '✕ ') + msg;
      toast(`${name}：${msg}`, r.ok ? 'ok' : 'err');
    } catch (err) {
      out.className = 'test-result err';
      out.textContent = '✕ ' + err.message;
      toast(`${name} 测试失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  };
}
bindConnTest('#test-emby', '#test-emby-result', '/api/test/emby', 'Emby');
bindConnTest('#test-media', '#test-media-result', '/api/test/media', '飞牛影视');

$('#load-logs').onclick = () => loadLogs().catch(err => toast('加载日志失败：' + err.message, 'err'));
$('#log-type').onchange = () => loadLogs().catch(err => toast('加载日志失败：' + err.message, 'err'));

// 级别筛选：只影响展示，不重新请求
$('#log-filters').onclick = (e) => {
  const chip = e.target.closest('.log-chip');
  if (!chip) return;
  document.querySelectorAll('#log-filters .log-chip').forEach(c => c.classList.toggle('active', c === chip));
  $('#log-view').dataset.filter = chip.dataset.level || '';
  renderLogs(lastLogLines);
};

